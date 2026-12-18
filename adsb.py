"""ADS-B traffic for the console's radar scope (web/adsb.html), served by radio_web.py.

Three sources, tried in this order when the scope is on AUTO:

  local   a second RTL-SDR on this machine running readsb or dump1090-fa
          (deploy/install-adsb.sh); read straight from its aircraft.json.
  lan     the main bunker ADS-B receiver over the LAN: the dashboard's
          /api/aircraft/live, or any dump1090/readsb aircraft.json URL.
  online  free, keyless aggregators, queried around the home position: adsb.fi first, adsb.lol when
          adsb.fi isn't answering. Each is asked at most once per `min_interval` seconds, whoever is
          watching, and less often when it says it is running out of requests: adsb.lol allows 500 a
          day (its x-ratelimit-* headers), so at 5 s it was used up in 40 minutes and then refused
          for hours, which looked like the radar dropping out (2026-12-18). One that refuses (HTTP
          429/403) is left alone until it says it will answer again.

The sources are fetched in the background, one thread each, while a scope is watching (asked
for data in the last IDLE_S seconds): a slow or dead one never holds up the page. A source's last
good list is kept for KEEP_S (ONLINE_KEEP_S online) after it stops answering, with each aircraft's
age counted on, so a missed reply doesn't empty the scope.

Everything is normalised to one small record per aircraft. Settings come from the
defaults below, overridden by adsb.json beside this file (per machine, optional):

  {"home": {"lat": 40.7128, "lon": -74.006}, "serial": "1090",
   "lan": ["http://192.168.1.50:8089/api/aircraft/live"],
   "online": {"enabled": true, "auto": true, "radius_nm": 150}}

Only the standard library: urllib for HTTP, files read directly.
"""

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

CONFIG_FILE = Path(__file__).with_name("adsb.json")
DEFAULTS = {
    "home": None,                 # set from Settings > LOCATION (location.py); else the LAN feed's
    "serial": "",                 # serial of the ADS-B dongle; radio.py leaves it alone
    "local": ["/run/bunker-adsb/aircraft.json", "/run/readsb/aircraft.json", "/run/dump1090-fa/aircraft.json",
              "/run/dump1090-mutability/aircraft.json", "http://127.0.0.1:8080/data/aircraft.json"],
    "lan": [],                    # network feeds: a dump1090/readsb aircraft.json, or a bunker dashboard
    "online": {"enabled": True, "auto": True, "radius_nm": 150, "min_interval": 5,
               "url": ""},          # an aircraft API of your own instead of the providers below

    "range_nm": 50,               # scope range at first start (the page remembers changes)
    # One dongle for both the radio and ADS-B (a machine without a second one): picking LOCAL on
    # the scope borrows it while the radio is off (radio_web.py starts bunker-adsb.service).
    "shared": False,
    "source": "auto",
}
ORDER = ("local", "lan", "online")
LABELS = {"local": "LOCAL RX", "lan": "BUNKER RX", "online": "ONLINE"}
# readsb-style aggregator APIs, tried in this order ({lat}, {lon}, {radius} in nm, at most 250)
PROVIDERS = [("adsb.fi", "https://opendata.adsb.fi/api/v2/lat/{lat}/lon/{lon}/dist/{radius}"),
             ("adsb.lol", "https://api.adsb.lol/v2/point/{lat}/{lon}/{radius}")]
BUDGET_RESERVE = 20     # requests of a daily allowance left alone (other machines, a page reload)
BLOCK_S = 600           # a provider that refuses with no hint of when to come back: left this long
IDLE_S = 30             # no scope asking for this long: the fetch threads rest
KEEP_S = 30             # a local/LAN source's last list, kept this long after it stops answering
ONLINE_KEEP_S = 120     # ...and an online one's (positions are dead-reckoned on the scope)
TIMEOUT = 2.5            # LAN and local: on this network, or not answering
ONLINE_TIMEOUT = 8       # adsb.lol over the internet: a slow line, or IPv6 tried first, needs longer
STALE_FILE = 30          # an aircraft.json not rewritten for this long: its decoder is down
MAX_POS_AGE = 60         # drop aircraft whose last position is older than this (s)
RETRY = 10               # after a failure, don't try that source again for this long (s)
LAN_EVERY = 1.0          # LAN/local are polled at most this often, however many pages ask
UA = "bunker-radio-scope/1"


def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        user = json.loads(CONFIG_FILE.read_text())
    except FileNotFoundError:
        user = {}
    except (OSError, ValueError) as e:
        print(f"adsb.json ignored: {e}", flush=True)
        user = {}
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    for k in ("local", "lan"):
        if isinstance(cfg[k], str):
            cfg[k] = [cfg[k]] if cfg[k] else []
    return cfg


def _get(url, timeout=TIMEOUT, headers=None):
    """(document, file mtime or None). headers: a dict to fill with the reply's headers (HTTP)."""
    if url.startswith(("http://", "https://")):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if headers is not None:
                headers.update({k.lower(): v for k, v in r.headers.items()})
            return json.loads(r.read(4_000_000)), None
    p = Path(url)
    st = p.stat()
    return json.loads(p.read_text()), st.st_mtime


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _actype(raw):
    t = str(raw.get("t") or "")
    if not t:                  # the dashboard puts the ICAO type in "type"; readsb uses it for adsb_icao etc.
        t = str(raw.get("type") or "")
        t = t if len(t) <= 4 else ""
    return t


def normalise(raw):
    """readsb / dump1090-fa / adsb.lol / bunker dashboard record -> scope record."""
    lat, lon = _num(raw.get("lat")), _num(raw.get("lon"))
    if lat is None or lon is None:
        lat, lon = _num(raw.get("rr_lat")), _num(raw.get("rr_lon"))   # rough position
        if lat is None:
            return None
    age = _num(raw.get("seen_pos"))
    if age is None:
        age = _num(raw.get("seen")) or 0
    if age > MAX_POS_AGE:
        return None
    alt = raw.get("alt_baro", raw.get("altitude"))
    gnd = alt == "ground"
    alt = 0 if gnd else _num(alt)
    if alt is None:
        alt = _num(raw.get("alt_geom"))
    sq = str(raw.get("squawk") or "")
    emerg = raw.get("emergency")
    return {
        "hex": str(raw.get("hex", "")).lower().lstrip("~"),
        "flight": str(raw.get("flight") or "").strip(),
        "reg": str(raw.get("r") or raw.get("registration") or ""),
        "type": _actype(raw),
        "lat": round(lat, 5), "lon": round(lon, 5),
        "alt": alt, "gnd": gnd,
        "gs": _num(raw.get("gs")) if _num(raw.get("gs")) is not None else _num(raw.get("speed")),
        "trk": next((_num(raw.get(k)) for k in ("track", "true_heading", "mag_heading", "nav_heading")
                     if _num(raw.get(k)) is not None), None),
        "vr": _num(raw.get("baro_rate")) if _num(raw.get("baro_rate")) is not None else _num(raw.get("geom_rate")),
        "sq": sq,
        "emerg": sq in ("7500", "7600", "7700") or (emerg not in (None, "", "none")),
        "mil": bool(raw.get("military")) or bool((_num(raw.get("dbFlags")) or 0) & 1),
        "age": round(age, 1),
    }


class Source:
    def __init__(self, name):
        self.name = name
        self.lock = threading.Lock()
        self.ok = False
        self.msg = "not tried"
        self.where = ""
        self.when = 0.0          # last fetch attempt
        self.data = None         # last good reply
        self.data_at = 0.0       # monotonic
        self.data_wall = 0.0     # time.time() of the last good reply, to age its aircraft
        self.home = None

    def status(self):
        return {"ok": self.ok, "msg": self.msg, "where": self.where, "label": LABELS[self.name]}


class Feeds:
    def __init__(self):
        self.cfg = load_config()
        self.cfg_mtime = self._mtime()
        self.sources = {n: Source(n) for n in ORDER}
        # per provider: {"blocked_until", "remaining", "reset_at", "last"} (monotonic times)
        self.providers = {name: {"blocked_until": 0.0, "remaining": None, "reset_at": 0.0, "last": 0.0}
                          for name, _ in PROVIDERS}
        self.wanted_at = 0.0
        self.threads = False

    @staticmethod
    def _mtime():
        try:
            return CONFIG_FILE.stat().st_mtime
        except OSError:
            return 0

    def _reload(self):
        m = self._mtime()
        if m != self.cfg_mtime:
            self.cfg, self.cfg_mtime = load_config(), m
            for s in self.sources.values():
                s.when = 0       # settings changed: try everything afresh

    def enabled(self, name):
        if name == "online":
            return bool(self.cfg["online"].get("enabled"))
        return bool(self.cfg[name])

    def home(self):
        h = self.cfg.get("home") or {}
        if _num(h.get("lat")) is not None and _num(h.get("lon")) is not None:
            return {"lat": h["lat"], "lon": h["lon"], "from": "settings"}
        lan = self.sources["lan"].home
        if lan:
            return {**lan, "from": "lan"}
        return None

    # ---- fetching ----
    def _fetch_list(self, src, urls):
        last = "no address set"
        for url in urls:
            try:
                doc, mtime = _get(url)
            except FileNotFoundError:
                last = "no receiver running"
                continue
            except (OSError, ValueError) as e:
                last = _why(e)
                continue
            if not isinstance(doc, dict):
                last = "not an aircraft list"
                continue
            if mtime is not None and time.time() - mtime > STALE_FILE:
                last = f"decoder stopped ({int(time.time() - mtime)} s old)"
                continue
            if doc.get("online") is False:
                last = "receiver reports offline"
                continue
            raw = doc.get("aircraft", doc.get("ac"))
            if not isinstance(raw, list):
                last = "not an aircraft list"
                continue
            h = doc.get("home") or {}
            if _num(h.get("lat")) is not None and _num(h.get("lon")) is not None:
                src.home = {"lat": h["lat"], "lon": h["lon"]}
            src.where = _short(url)
            return [a for a in map(normalise, (r for r in raw if isinstance(r, dict))) if a], None
        return None, last

    def _providers(self):
        o = self.cfg["online"]
        if o.get("url"):
            return [(_short(o["url"]), o["url"])]
        return PROVIDERS

    def _due(self, name, every):
        """May this provider be asked now? Spaces requests out to last a daily allowance."""
        st = self.providers.setdefault(name, {"blocked_until": 0.0, "remaining": None, "reset_at": 0.0, "last": 0.0})
        now = time.monotonic()
        if now < st["blocked_until"]:
            return False
        if st["remaining"] is not None and st["reset_at"] > now:
            left = max(1, st["remaining"] - BUDGET_RESERVE)
            every = max(every, (st["reset_at"] - now) / left)
        return now - st["last"] >= every

    def _note_limits(self, name, headers, refused=False):
        st = self.providers[name]
        now = time.monotonic()
        try:
            st["remaining"] = int(str(headers.get("x-ratelimit-remaining", "")).split(",")[0])
            st["reset_at"] = now + float(str(headers.get("x-ratelimit-reset", "")).split(",")[0])
        except ValueError:
            pass
        if refused:
            wait = headers.get("retry-after")
            try:
                wait = float(wait)
            except (TypeError, ValueError):
                wait = st["reset_at"] - now if st["reset_at"] > now else BLOCK_S
            st["blocked_until"] = now + max(60.0, min(wait, 86400.0))

    def _fetch_online(self, src, every):
        """From the first provider that may be asked and answers. (aircraft, None), (None, why), or
        (None, None) when none is due yet (the last list stands)."""
        home = self.home()
        if not home:
            return None, "no home position"
        o = self.cfg["online"]
        radius = max(1, min(250, int(o.get("radius_nm", 150))))
        why, asked = [], False
        for name, tmpl in self._providers():
            if not self._due(name, every):
                st = self.providers[name]
                if time.monotonic() < st["blocked_until"]:
                    why.append(f"{name} refusing for {int((st['blocked_until'] - time.monotonic()) / 60) + 1} min")
                    continue
                if src.ok:
                    return None, None       # the provider in use isn't due yet: keep its list
                continue
            asked = True
            url = tmpl.format(lat=round(home["lat"], 4), lon=round(home["lon"], 4), radius=radius)
            headers = {}
            self.providers[name]["last"] = time.monotonic()
            try:
                doc, _ = _get(url, ONLINE_TIMEOUT, headers)
            except urllib.error.HTTPError as e:
                self._note_limits(name, {k.lower(): v for k, v in (e.headers or {}).items()},
                                  refused=e.code in (403, 429))
                why.append(f"{name} {_why(e)}")
                continue
            except (OSError, ValueError) as e:
                why.append(f"{name} {_why(e)}")
                continue
            self._note_limits(name, headers)
            raw = doc.get("ac", doc.get("aircraft")) if isinstance(doc, dict) else None
            if not isinstance(raw, list):
                why.append(f"{name} bad reply")
                continue
            src.where = name
            return [a for a in map(normalise, (r for r in raw if isinstance(r, dict))) if a], None
        if not asked and not why:
            return None, None
        return None, "; ".join(why) or "waiting"

    def poll(self, name):
        """Fresh data from one source, respecting its rate limit and back-off."""
        src = self.sources[name]
        with src.lock:
            if not self.enabled(name):
                src.ok, src.msg, src.data = False, "switched off", None
                return src
            now = time.monotonic()
            every = max(2.0, float(self.cfg["online"].get("min_interval", 5))) if name == "online" else LAN_EVERY
            if name != "online":       # online paces itself per provider (_due)
                if not src.ok and src.when and now - src.when < max(every, RETRY):
                    return src                 # failed recently: don't hammer it
                if src.when and now - src.when < every:
                    return src                 # fresh enough
            src.when = now
            if name == "online":
                data, err = self._fetch_online(src, every)
                if data is None and err is None:
                    return src                 # no provider due yet
            else:
                data, err = self._fetch_list(src, self.cfg[name])
            keep = ONLINE_KEEP_S if name == "online" else KEEP_S
            if err:
                if name == "local" and err in ("connection refused", "no receiver running"):
                    err = "no receiver running"
                if src.data is not None and now - src.data_at <= keep:
                    src.msg = f"{len(src.data)} aircraft, {int(now - src.data_at)} s old ({err})"
                else:
                    src.ok, src.msg, src.data = False, err, None
            else:
                src.ok, src.data, src.data_at, src.data_wall = True, data, now, time.time()
                src.msg = f"{len(data)} aircraft" + (f" · {src.where}" if name == "online" else "")
            return src

    def _watch(self):
        """Background fetching, one thread a source, while a scope asks for data."""
        if self.threads:
            return
        self.threads = True

        def run(name):
            while True:
                if time.monotonic() - self.wanted_at > IDLE_S:
                    time.sleep(1)
                    continue
                try:
                    self.poll(name)
                except Exception as e:      # never let one bad reply end the thread
                    print(f"adsb {name}: {e!r}", flush=True)
                time.sleep(0.5)

        for name in ORDER:
            threading.Thread(target=run, args=(name,), daemon=True).start()

    def snapshot(self, want="auto"):
        """What the scope shows. Reads what the background threads fetched; the first call after a
        quiet spell fetches inline so the scope isn't empty for its first second."""
        self._reload()
        first = time.monotonic() - self.wanted_at > IDLE_S
        self.wanted_at = time.monotonic()
        self._watch()
        want = want if want in ORDER else "auto"
        if first:
            for name in (ORDER if want == "auto" else (want,)):
                self.poll(name)
        chosen = None
        if want == "auto":
            # the first source that answers with aircraft; failing that, the first that answers at
            # all (a receiver that hears nothing still beats "no source")
            empty = None
            for name in ORDER:
                if name == "online" and not self.cfg["online"].get("auto", True):
                    continue
                src = self.sources[name]
                if src.ok and src.data:
                    chosen = name
                    break
                if src.ok and empty is None:
                    empty = name
            chosen = chosen or empty
        else:
            chosen = want
        src = self.sources[chosen] if chosen else None
        aircraft = []
        if src and src.data:
            gone = time.time() - src.data_wall      # count the ages on since the list was fetched
            aircraft = [{**a, "age": round(a["age"] + gone, 1)} for a in src.data if a["age"] + gone <= MAX_POS_AGE + ONLINE_KEEP_S]
        return {
            "want": want,
            "src": chosen,
            "ok": bool(src and src.ok),
            "msg": src.msg if src else "no source answering",
            "where": src.where if src else "",
            "label": LABELS.get(chosen, "NO SOURCE"),
            "home": self.home(),
            "aircraft": aircraft,
            "sources": {n: {**self.sources[n].status(), "enabled": self.enabled(n)} for n in ORDER},
            "range_nm": self.cfg.get("range_nm", 50),
            "default_source": self.cfg.get("source", "auto"),
            "time": time.time(),
        }


# ---------------------------------------------------------------- the settings page

SOURCES = ("auto", "local", "lan", "online")
RANGES = (5, 10, 25, 50, 100, 200)


def settings_view():
    c = load_config()
    o = c["online"]
    return {"source": c.get("source", "auto"), "range_nm": c.get("range_nm", 50), "shared": bool(c.get("shared")),
            "lan": "\n".join(c["lan"]), "online_enabled": bool(o.get("enabled")), "online_auto": bool(o.get("auto", True)),
            "radius_nm": o.get("radius_nm", 150), "home": FEEDS.home(), "sources": SOURCES, "ranges": RANGES}


def save_settings(req):
    """The settings page's ADS-B card, merged into adsb.json (other keys kept)."""
    import location                    # its lock: one writer of the settings files at a time
    src = str(req.get("source") or "auto")
    if src not in SOURCES:
        raise ValueError("pick a source from the list")
    try:
        rng = int(req.get("range_nm") or 50)
        radius = int(req.get("radius_nm") or 150)
    except (TypeError, ValueError):
        raise ValueError("range and radius must be numbers") from None
    if rng not in RANGES:
        raise ValueError("pick a range from the list")
    if not 10 <= radius <= 250:
        raise ValueError("the online radius is 10 to 250 nm")
    lan = [u.strip() for u in str(req.get("lan") or "").splitlines() if u.strip()]
    for u in lan:
        if not u.startswith(("http://", "https://")) or len(u) > 300:
            raise ValueError(f"not a web address: {u[:40]}")

    def change(d):
        d.update(source=src, range_nm=rng, shared=bool(req.get("shared")), lan=lan)
        o = d.get("online") if isinstance(d.get("online"), dict) else {}
        o.update(enabled=bool(req.get("online_enabled")), auto=bool(req.get("online_auto")), radius_nm=radius)
        d["online"] = o
    location.update_json(CONFIG_FILE, change)


def _short(url):
    return url.split("/")[2] if "://" in url else url


def _why(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        e = e.reason
    if isinstance(e, (TimeoutError,)) or "timed out" in str(e):
        return "no reply"
    if isinstance(e, ConnectionRefusedError):
        return "connection refused"
    if isinstance(e, ValueError):
        return "bad reply"
    return (getattr(e, "strerror", None) or str(e) or type(e).__name__)[:60]


FEEDS = Feeds()

if __name__ == "__main__":       # quick check from a shell: python3 adsb.py [source]
    import sys
    snap = FEEDS.snapshot(sys.argv[1] if len(sys.argv) > 1 else "auto")
    print(json.dumps({k: v for k, v in snap.items() if k != "aircraft"}, indent=1))
    for a in snap["aircraft"][:10]:
        print(a)
