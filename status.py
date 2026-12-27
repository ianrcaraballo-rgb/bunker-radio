"""Bunker status board for the console's upper right (web/status.html), served by radio_web.py.

The same sections as the E-ink screen on bunker-web (its /api/epaper feed): system status, power,
weather, calendar, Meshtastic and water. Each section can take its data from the bunker feed or
from a provider of its own, picked per screen with a right-click on the tile:

  power       bunker | powerwall (local gateway, PW2/PW+) | solaredge (cloud API) | enphase (Envoy) |
              solarman (Solarman cloud OpenAPI: Deye, Sofar... loggers) | json
  weather     bunker | wunderground (PWS API) | ecowitt (local gateway) | openmeteo | nws | json
  calendar    bunker | google (Google Calendar's "secret address in iCal format") | ics (iCloud or any iCal link)
  meshtastic  bunker | usb | ble | mqtt   (status_mesh.py in venv-status: needs the meshtastic package)
              | meshcore (a MeshCore companion node: meshcore_link.py, set up in the console's MESH tab)
  water       bunker (bunker-web's /api/water, which the ESP32 sensor POSTs to) | json
  system      bunker | local (this machine's own radio services)

Any section's default provider can also be "off" in status.json: its tile is left off the board.
"title" names the board in its header. With "bunker" set to "" (a machine away from the bunker)
the bunker feed is not offered, and a tile with no source of its own shows NOT SET UP until one
is picked. Each provider's settings can be filled in on the board itself (right-click a tile,
SET UP); they are saved to status.json (see FIELDS and save_settings).

Addresses, keys and URLs live in status.json beside this file (per machine, never packaged; see
status.example.json). Each provider is polled at its own pace in the background, only while a
screen is showing it, so a slow or dead one never holds up the page.

Only the standard library here.
"""

import base64
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import meshcore_link
import platforms

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "status.json"
MESH_PY = HERE / "venv-status" / "bin" / "python"
MESH_HELPER = HERE / "status_mesh.py"
RUN = platforms.runtime_dir()
# every Meshtastic message heard here, one JSON object per line (status_mesh.py writes, mesh_search reads)
MESH_LOG = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "bunker-radio" / "meshtastic-messages.jsonl"
UA = "bunker-console/1"
TIMEOUT = 8

DEFAULTS = {
    "bunker": "",                 # a bunker dashboard to take tiles from (http://<address>:8089); "" none
    "title": "BUNKER RADIO",
    "timezone": "",               # "" this machine's own (set with the location)
    "power": {"provider": "bunker",
              "powerwall": {"host": "", "email": "", "password": ""},
              "solaredge": {"site_id": "", "api_key": ""},
              "enphase": {"host": "envoy.local", "token": ""},
              "solarman": {"email": "", "password": "", "app_id": "", "app_secret": "", "station_id": "",
                           "server": "globalapi.solarmanpv.com"},
              "json": {"url": ""}},
    "weather": {"provider": "openmeteo",
                "wunderground": {"station": "", "api_key": ""},
                "ecowitt": {"host": ""},
                "openmeteo": {},
                "nws": {"station": ""},
                "json": {"url": ""}},
    "calendar": {"provider": "bunker", "days": 30, "max": 8,
                 "google": [],     # [{"name": "Family", "url": "https://calendar.google.com/calendar/ical/.../basic.ics"}]
                 "ics": []},       # [{"name": "Home", "url": "webcal://p..-caldav.icloud.com/published/2/..."}]
    "meshtastic": {"provider": "bunker", "window_min": 15, "tab": "meshtastic",   # tab: what the MESH tab opens on
                   "bunker": {"channels": ""},       # the bunker node's channel names, in order (its feed has numbers)
                   "usb": {"port": ""},              # "" = first Meshtastic node found
                   "ble": {"address": ""},
                   "meshcore": dict(meshcore_link.DEFAULTS),
                   "mqtt": {"host": "mqtt.meshtastic.org", "port": 1883, "user": "meshdev",
                            "password": "large4cats", "region": "US", "area": "", "topic": "", "key": "AQ==",
                            "radius_nm": 60}},     # topic "" = msh/<region>/<area>/#
    "water": {"provider": "bunker", "json": {"url": ""}},
    "system": {"provider": "local"},
}
PROVIDERS = {
    "power": ["bunker", "powerwall", "solaredge", "enphase", "solarman", "json"],
    "weather": ["bunker", "wunderground", "ecowitt", "openmeteo", "nws", "json"],
    "calendar": ["bunker", "google", "ics"],
    "meshtastic": ["bunker", "usb", "ble", "mqtt", "meshcore"],
    "water": ["bunker", "json"],
    "system": ["bunker", "local"],
}
# what each provider needs, for the board's SET UP form: (key, label, kind); kind "secret" is
# never sent back to the page, "list" is the calendar's "Name | URL" lines, "number" a number
FIELDS = {
    ("power", "powerwall"): [("host", "Gateway address (IP)", "text"), ("email", "Email", "text"),
                             ("password", "Gateway password", "secret")],
    ("power", "solaredge"): [("site_id", "Site ID", "text"), ("api_key", "API key", "secret")],
    ("power", "enphase"): [("host", "Envoy address", "text"), ("token", "Access token", "secret")],
    ("power", "solarman"): [("email", "SOLARMAN app login (e-mail)", "text"), ("password", "SOLARMAN app password", "secret"),
                            ("app_id", "API app ID", "text"), ("app_secret", "API app secret", "secret"),
                            ("station_id", "Plant (station) ID (blank: the first one)", "text"),
                            ("server", "API server", "text")],
    ("power", "json"): [("url", "URL", "text")],
    ("weather", "wunderground"): [("station", "Station ID", "text"), ("api_key", "API key", "secret")],
    ("weather", "ecowitt"): [("host", "Gateway address (IP)", "text")],
    ("weather", "nws"): [("station", "NWS station (e.g. KNYC)", "text")],
    ("weather", "json"): [("url", "URL", "text")],
    ("calendar", "google"): [("google", "Calendars, one per line:  Name | Google Calendar link", "list")],
    ("calendar", "ics"): [("ics", "Calendars, one per line:  Name | iCal URL", "list")],
    ("meshtastic", "bunker"): [("channels", "Channel names in order (0, 1, 2...), comma separated", "text")],
    ("meshtastic", "usb"): [("port", "Serial port (blank: first node found)", "text")],
    ("meshtastic", "ble"): [("address", "Bluetooth address", "text")],
    ("meshtastic", "meshcore"): [("connect", "Connected by", "select"),
                                 ("port", "USB port (blank: found by itself)", "text"),
                                 ("host", "Address on this network (tcp)", "text"), ("tcp_port", "Port (tcp)", "number")],
    ("meshtastic", "mqtt"): [("region", "LoRa region (as set on the nodes)", "select"),
                             ("area", "Area within the region (optional, e.g. PR or FL; blank = whole region)", "text"),
                             ("key", "Channel key (AQ== = the default LongFast channel)", "text"),
                             ("radius_nm", "Only count nodes within (nm of this location)", "number"),
                             ("host", "MQTT server", "text"), ("port", "Port", "number"), ("user", "User", "text"),
                             ("password", "Password", "secret")],
    ("water", "json"): [("url", "URL", "text")],
}
# Meshtastic's region codes; the public server sorts traffic under msh/<region>/
MESH_REGIONS = ["US", "EU_868", "EU_433", "ANZ", "ANZ_433", "NZ_865", "CN", "JP", "KR", "TW", "IN", "TH", "RU",
                "UA_433", "UA_868", "MY_433", "MY_919", "SG_923", "PH_433", "PH_868", "PH_915", "KZ_433", "KZ_863",
                "NP_865", "BR_902", "LORA_24"]
OPTIONS = {("meshtastic", "mqtt", "region"): MESH_REGIONS, ("meshtastic", "meshcore", "connect"): ["usb", "tcp"]}
# shown under each SET UP form
HELP = {
    ("calendar", "google"): "One line per calendar: Name | link. Best is the calendar's 'Secret address in iCal format' "
                            "(it keeps the calendar private): on a computer, calendar.google.com > gear > Settings > "
                            "pick the calendar under 'Settings for my calendars' > Integrate calendar > copy it. On a "
                            "phone, open calendar.google.com in the browser and choose 'Desktop site' in the browser "
                            "menu first (the Google Calendar app can't show it). A public calendar works with any "
                            "link to it: its settings page, a share link or its calendar ID.",
    ("calendar", "ics"): "iCloud: Calendar app > share the calendar > Public Calendar > copy the link (webcal://...). "
                         "Any other iCal (.ics) link works too.",
    ("power", "powerwall"): "Tesla Powerwall 2 / Powerwall+ gateway on this network; the password is the gateway's "
                            "customer password (often the last 5 characters of its serial). Powerwall 3 has no local access.",
    ("power", "solaredge"): "SolarEdge monitoring portal > Admin > Site Access > API Access: the site ID and API key.",
    ("power", "enphase"): "Envoy on this network (envoy.local or its IP) and a token from entrez.enphaseenergy.com.",
    ("power", "solarman"): "The same account the SOLARMAN Smart / Business app signs in with, plus an API app ID and "
                           "secret: Solarman gives these on request (ask Solarman support to enable OpenAPI access for "
                           "your account; they reply by e-mail). The password is sent only as its SHA-256 hash. "
                           "Leave the plant ID blank to use the account's first plant; the server stays "
                           "globalapi.solarmanpv.com unless Solarman names another.",
    ("weather", "wunderground"): "Your own station's ID and an API key from wunderground.com > My Profile > API Keys.",
    ("weather", "ecowitt"): "An Ecowitt gateway (GW1100/GW2000) on this network, by IP address.",
    ("weather", "nws"): "A US National Weather Service observation station (4 letters, e.g. KNYC for New York).",
    ("meshtastic", "bunker"): "The bunker's node sends channel numbers only: name them here as its channels are set "
                              "(e.g. LongFast, Channel 1, E-comm2, Lizardi2). Blank: Channel 0, Channel 1...",
    ("meshtastic", "usb"): "Plug a Meshtastic node into a USB port. Leave the port blank to find it.",
    ("meshtastic", "ble"): "The node's Bluetooth address (pair it once with: bluetoothctl).",
    ("meshtastic", "meshcore"): "A MeshCore companion node: USB companion firmware on a USB port, or Wi-Fi companion "
                                "firmware by its address (tcp). Everything else is in the console's MESH tab.",
    ("meshtastic", "mqtt"): "Messages heard by nodes that upload to the internet. Pick the region your area's nodes use; "
                            "the area narrows it to a state or country channel if your community uses one. "
                            "The server, user and password are those of the public Meshtastic server unless you run your own.",
    ("water", "json"): "A URL answering with a pressure reading in JSON (psi).",
}
NO_SETUP_NOTE = {("weather", "openmeteo"): "uses this machine's location",
                 ("system", "local"): "watches this machine's radio services"}
LOCAL_SERVICES = (("bunker-radio.service", "Radio"), ("bunker-radio-web.service", "Console"),
                  ("bunker-deck.service", "Stream Deck"))
LABELS = {"bunker": "BUNKER", "powerwall": "POWERWALL", "solaredge": "SOLAREDGE", "enphase": "ENPHASE", "solarman": "SOLARMAN",
          "json": "JSON URL", "wunderground": "WUNDERGROUND", "ecowitt": "ECOWITT", "openmeteo": "OPEN-METEO",
          "nws": "NWS", "ics": "ICAL / ICLOUD", "google": "GOOGLE", "usb": "USB NODE", "ble": "BLUETOOTH", "mqtt": "MQTT", "meshcore": "MESHCORE", "local": "THIS MACHINE"}
EVERY = {"bunker": 15, "powerwall": 10, "solaredge": 300, "enphase": 15, "solarman": 120, "json": 10, "wunderground": 120,
         "ecowitt": 30, "openmeteo": 600, "nws": 600, "ics": 900, "google": 900, "usb": 3, "ble": 3, "mqtt": 3, "meshcore": 3, "local": 10}
WANT_FOR = 90          # keep polling a provider this long after a screen last asked for it
STALE = 3600           # forget data this old when its provider keeps failing


class SettingsError(Exception):
    pass


def providers(section, cfg):
    """The sources offered for a section: the bunker feed only where a bunker is configured."""
    return [p for p in PROVIDERS[section] if p != "bunker" or cfg.get("bunker")]


def _where(section, provider):
    """Where a provider's settings sit: the calendar keeps its list on the section itself."""
    return () if section == "calendar" else (provider,)


def settings_view():
    """Everything the SET UP forms show; secrets only as set / not set."""
    cfg = load_config()
    out = {"title": cfg.get("title") or "", "timezone": cfg.get("timezone") or "", "sections": {}}
    for section in PROVIDERS:
        provs = {}
        for p in providers(section, cfg):
            node = cfg[section]
            for k in _where(section, p):
                node = node.get(k) if isinstance(node.get(k), dict) else {}
            fields = []
            for key, label, kind in FIELDS.get((section, p), []):
                v = node.get(key)
                if kind == "select":
                    fields.append({"key": key, "label": label, "kind": kind, "value": "" if v is None else str(v),
                                   "options": OPTIONS.get((section, p, key), [])})
                    continue
                if kind == "secret":
                    fields.append({"key": key, "label": label, "kind": kind, "value": "", "set": bool(v)})
                elif kind == "list":
                    lines = [f'{x.get("name", "")} | {x.get("url", "")}' for x in v or [] if isinstance(x, dict)]
                    fields.append({"key": key, "label": label, "kind": kind, "value": "\n".join(lines)})
                else:
                    fields.append({"key": key, "label": label, "kind": kind, "value": "" if v is None else str(v)})
            provs[p] = {"label": LABELS[p], "fields": fields, "note": NO_SETUP_NOTE.get((section, p), ""),
                        "help": HELP.get((section, p), "")}
        out["sections"][section] = {"default": cfg[section].get("provider") or "bunker", "providers": provs}
    return out


GOOGLE_ICS = re.compile(r"^https://calendar\.google\.com/calendar/ical/[^/\s]+/(public|private-[0-9a-f]+)/basic\.ics$")
GOOGLE_PRIVATE_HELP = ("this calendar is private, so Google only gives it out through its secret address. On a computer "
                       "(or a phone browser in desktop mode): calendar.google.com > gear > Settings > pick the calendar > "
                       "Integrate calendar > copy 'Secret address in iCal format' and paste that here")


def _b64_id(text):
    """Google's settings and share links carry the calendar ID in URL-safe base64."""
    try:
        v = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    return v if re.fullmatch(r"[\w.+#-]+@[\w.-]+", v) else None


def google_ics(text):
    """The iCal address for whatever Google Calendar link was pasted: the secret or public iCal address
    as it is; a settings page (.../r/settings/calendar/<id>), a share link (?cid=), an embed link (?src=)
    or a bare calendar ID (name@gmail.com, ...@group.calendar.google.com) becomes the calendar's
    public address, which works when the calendar is shared publicly."""
    u = re.sub(r"^webcal://", "https://", text.strip())
    u = re.sub(r"^http://", "https://", u)
    if GOOGLE_ICS.match(u):
        return u
    cid = None
    m = re.search(r"/settings/calendar/([A-Za-z0-9_-]+)", u)
    if m:
        cid = _b64_id(m.group(1))
    m = None if cid else re.search(r"[?&](cid|src)=([^&#\s]+)", u)
    if m:
        v = urllib.parse.unquote(m.group(2))
        cid = v if "@" in v else _b64_id(v)
    if not cid and re.fullmatch(r"[\w.+#-]+@[\w.-]+", u):
        cid = u
    if not cid:
        raise SettingsError("that is not a Google Calendar link: paste the calendar's 'Secret address in iCal "
                            "format', its settings page address, or its calendar ID")
    return f"https://calendar.google.com/calendar/ical/{urllib.parse.quote(cid, safe='@')}/public/basic.ics"


def _check_google(name, url):
    """Fetch it once while the person is still at the form, so a private calendar is explained now."""
    try:
        body = http(url, raw=True, timeout=15).decode("utf-8", "replace")
    except Fail as e:
        if "/public/" in url and str(e) in ("HTTP 404", "HTTP 403"):
            raise SettingsError(f"{name}: {GOOGLE_PRIVATE_HELP}") from None
        if str(e) in ("HTTP 404", "HTTP 403"):
            raise SettingsError(f"{name}: Google doesn't know that address (a secret address changes when it is "
                                "reset): copy it again") from None
        return              # offline or Google busy: keep it, the board retries
    if "BEGIN:VCALENDAR" not in body:
        raise SettingsError(f"{name}: Google didn't answer with a calendar; {GOOGLE_PRIVATE_HELP}")


def save_settings(req):
    """{"section", "provider", "fields": {key: value}, "use": true} saves a provider's settings
    (a blank secret keeps the old one) and, with "use", makes it the section's default;
    {"title": "..."} renames the board."""
    import location        # its lock: location.py writes status.json too
    cfg = load_config()
    if "title" in req:
        title = str(req.get("title") or "").strip()[:32]
        location.update_json(CONFIG_FILE, lambda d: d.update(title=title))
        return
    section, p = req.get("section"), req.get("provider")
    if section not in PROVIDERS or p not in providers(section, cfg):
        raise SettingsError("unknown source")
    given = req.get("fields") or {}
    if not isinstance(given, dict):
        raise SettingsError("bad fields")
    clean = {}
    for key, label, kind in FIELDS.get((section, p), []):
        if key not in given:
            continue
        v = given[key]
        if kind == "secret":
            v = str(v or "")[:500]
            if not v:
                continue                    # left blank: keep what is there
        elif kind == "select":
            v = str(v or "")
            if v not in OPTIONS.get((section, p, key), []):
                raise SettingsError(f"{label}: pick one from the list")
        elif kind == "list":
            v = [{"name": n.strip()[:40] or "Calendar", "url": u.strip()[:1000]}
                 for n, _, u in (line.rpartition("|") if "|" in line else ("", "", line)
                                 for line in str(v or "").splitlines()) if u.strip()]
        elif kind == "number":
            v = str(v or "").strip()
            try:
                v = float(v) if "." in v else int(v) if v else None
            except ValueError:
                raise SettingsError(f"{label}: not a number") from None
            if v is None:
                continue
        else:
            v = str(v or "").strip()[:500]
        if (section, p) == ("calendar", "google") and kind == "list":
            for x in v:
                try:
                    x["url"] = google_ics(x["url"])
                except SettingsError as e:
                    raise SettingsError(f"{x['name']}: {e}") from None
                _check_google(x["name"], x["url"])
        if (section, p, key) == ("meshtastic", "mqtt", "area"):
            v = re.sub(r"[^A-Za-z0-9_-]", "", v)[:20]
        clean[key] = v
    if (section, p) == ("meshtastic", "meshcore"):
        clean["on"] = True

    def change(d):
        node = d.setdefault(section, {})
        if not isinstance(node, dict):
            node = d[section] = {}
        for k in _where(section, p):
            if not isinstance(node.get(k), dict):
                node[k] = {}
            node = node[k]
        node.update(clean)
        if req.get("use"):
            d[section]["provider"] = p
    location.update_json(CONFIG_FILE, change)


def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        user = json.loads(CONFIG_FILE.read_text())
    except FileNotFoundError:
        user = {}
    except (OSError, ValueError) as e:
        print(f"status.json ignored: {e}", flush=True)
        user = {}

    def merge(a, b):
        for k, v in b.items():
            if isinstance(v, dict) and isinstance(a.get(k), dict):
                merge(a[k], v)
            else:
                a[k] = v
    merge(cfg, user)
    return cfg


def home():
    try:
        sys.path.insert(0, str(HERE))
        import adsb
        h = adsb.load_config()["home"]
    except Exception:
        h = None
    if not h:
        raise Fail("location not set: right-click the scope or the header")
    return float(h["lat"]), float(h["lon"])


# ---------------------------------------------------------------- http helpers

class Fail(Exception):
    pass


_NOVERIFY = ssl.create_default_context()
_NOVERIFY.check_hostname = False
_NOVERIFY.verify_mode = ssl.CERT_NONE      # Powerwall and Envoy gateways use self-signed certificates


def http(url, data=None, headers=None, insecure=False, raw=False, timeout=TIMEOUT):
    h = {"User-Agent": UA, "Accept": "application/json, text/calendar, */*"}
    h.update(headers or {})
    if isinstance(data, (dict, list)):
        data = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_NOVERIFY if insecure else None) as r:
            body = r.read(8_000_000)
    except urllib.error.HTTPError as e:
        raise Fail(f"HTTP {e.code}") from e
    except urllib.error.URLError as e:
        why = e.reason
        raise Fail("no reply" if "timed out" in str(why) else
                   "refused" if isinstance(why, ConnectionRefusedError) else str(why)[:50]) from e
    except TimeoutError as e:
        raise Fail("no reply") from e
    except OSError as e:
        raise Fail(str(e)[:50]) from e
    if raw:
        return body
    try:
        return json.loads(body)
    except ValueError as e:
        raise Fail("bad reply") from e


def num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        m = re.search(r"-?\d+(?:\.\d+)?", v)
        return float(m.group()) if m else None
    return None


def rnd(v, n=1):
    v = num(v)
    return None if v is None else round(v, n)


COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def compass(deg):
    deg = num(deg)
    return None if deg is None else COMPASS[int((deg % 360) / 22.5 + 0.5) % 16]


def need(*vals):
    """A provider's settings: say which one is missing."""
    for name, v in vals:
        if not v:
            raise Fail(f"set {name} in status.json")


# ---------------------------------------------------------------- bunker feed (the E-ink's data)

class Bunker:
    """/api/epaper (what the E-ink shows) plus /api/status for a little more detail."""

    def __init__(self):
        self.lock = threading.Lock()
        self.at = 0.0
        self.doc = None
        self.err = None

    def get(self, base):
        with self.lock:
            if time.monotonic() - self.at < EVERY["bunker"] - 1 and (self.doc or self.err):
                if self.doc is None:
                    raise Fail(self.err)
                return self.doc
            self.at = time.monotonic()
            try:
                ep = http(base.rstrip("/") + "/api/epaper")
                try:
                    st = http(base.rstrip("/") + "/api/status")
                except Fail:
                    st = {}
                self.doc, self.err = {"epaper": ep, "status": st}, None
            except Fail as e:
                self.doc, self.err = None, str(e)
                raise
            return self.doc


BUNKER = Bunker()


def bunker_power(cfg):
    d = BUNKER.get(cfg["bunker"])
    p, s = d["epaper"].get("powerwall") or {}, d["status"].get("powerwall") or {}
    if not p and not s:
        raise Fail("no power data")
    kw = lambda w: None if num(w) is None else round(num(w) / 1000, 2)   # noqa: E731
    return {"battery_pct": rnd(p.get("battery_pct", s.get("soc")), 0), "solar_kw": rnd(p.get("solar_kw")) if
            p.get("solar_kw") is not None else kw(s.get("solar")),
            "home_kw": rnd(p.get("home_kw")) if p.get("home_kw") is not None else kw(s.get("home")),
            "grid_kw": kw(s.get("grid")), "battery_kw": kw(s.get("battery")),
            "daily_net_kwh": rnd(p.get("daily_net_kwh")), "grid_up": None if not s.get("grid_status") else
            s.get("grid_status") == "UP", "reserve_pct": rnd(s.get("reserve"), 0),
            "hours_left": rnd(s.get("time_remaining")), "site": s.get("site") or ""}


def bunker_weather(cfg):
    d = BUNKER.get(cfg["bunker"])
    w, s = d["epaper"].get("weather") or {}, d["status"].get("weather") or {}
    if not w and not s:
        raise Fail("no weather data")
    return {"temp_f": rnd(w.get("temperature_f", s.get("temp"))), "feels_f": rnd(s.get("heat_index_F")),
            "humidity": rnd(w.get("humidity_pct", s.get("humidity")), 0), "dewpoint_f": rnd(s.get("dewpoint_F")),
            "wind_mph": rnd(w.get("wind_mph")), "gust_mph": rnd(s.get("wind_gust_mph", s.get("windGust"))),
            "wind_deg": rnd(w.get("wind_direction_deg"), 0), "wind_dir": w.get("wind_direction"),
            "rain_today_in": rnd(w.get("rain_today_in"), 2), "rain_rate_in": rnd(s.get("precip_rate_in_hr"), 2),
            "uv": rnd(w.get("uv_index")), "pressure_inhg": rnd(s.get("pressure_inHg"), 2),
            "station": " ".join(x for x in (s.get("id"), s.get("neighborhood")) if x) or "BUNKER WX"}


def bunker_calendar(cfg):
    c = BUNKER.get(cfg["bunker"])["epaper"].get("calendar") or {}
    if not c.get("available", True):
        raise Fail("calendar unavailable")
    return {"events": [{k: e.get(k) for k in ("start", "date", "time", "title", "calendar", "all_day")}
                       for e in c.get("events") or []][:cfg["calendar"]["max"]]}


class BunkerMeshLog:
    """The bunker's feed carries only its latest message (and its last packet). Every new one seen
    is kept here and in the message log (transport BUNKER), so the tile has a list and the search
    has them; the channel is known when the last packet was that message."""

    def __init__(self):
        self.lock, self.msgs, self.seen, self.loaded = threading.Lock(), [], set(), False

    def _load(self):
        self.loaded = True
        try:
            with MESH_LOG.open("rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 256 * 1024))
                lines = f.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return
        for line in reversed(lines):
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("transport") == "BUNKER":
                self.msgs.append({k: m.get(k) for k in ("sender", "text", "private", "channel", "received", "id")})
                if m.get("id"):
                    self.seen.add(m["id"])
                if len(self.msgs) >= 100:
                    break

    def add(self, m):
        with self.lock:
            if not self.loaded:
                self._load()
            if m.get("id") and m["id"] in self.seen:
                return
            if not m.get("id") and any((x["sender"], x["text"], x["received"]) == (m["sender"], m["text"], m["received"])
                                       for x in self.msgs[:10]):
                return
            if m.get("id"):
                self.seen.add(m["id"])
            self.msgs.insert(0, m)
            self.msgs.sort(key=lambda x: x.get("received") or "", reverse=True)
            del self.msgs[100:]
            try:
                MESH_LOG.parent.mkdir(parents=True, exist_ok=True)
                with MESH_LOG.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(dict(m, transport="BUNKER", sender_id=m.get("sender_id"), ts=round(time.time())),
                                       ensure_ascii=False) + "\n")
            except OSError:
                pass

    def list(self):
        with self.lock:
            if not self.loaded:
                self._load()
            return [dict(x) for x in self.msgs]


BUNKER_MESH = BunkerMeshLog()


class BunkerMeshApi:
    """bunker-web's /api/meshtastic/history (the last 100 text messages, with channel numbers) and
    /api/meshtastic/map (nodes with positions), each fetched at most every EVERY seconds."""
    EVERY = 30

    def __init__(self):
        self.lock, self.cache = threading.Lock(), {}

    def get(self, base, path):
        key = (base, path)
        with self.lock:
            at, data = self.cache.get(key, (0, None))
            if data is not None and time.monotonic() - at < self.EVERY:
                return data
        data = http(base.rstrip("/") + path, timeout=15)
        with self.lock:
            self.cache[key] = (time.monotonic(), data)
        return data


BUNKER_MESH_API = BunkerMeshApi()
BROADCAST = 4294967295


def bunker_channel_names(cfg):
    names = [n.strip() for n in str((cfg["meshtastic"].get("bunker") or {}).get("channels") or "").split(",")]
    return {i: n for i, n in enumerate(names) if n}


def bunker_meshtastic(cfg):
    d = BUNKER.get(cfg["bunker"])
    m, st = d["epaper"].get("meshtastic") or {}, d["status"]
    if not m:
        raise Fail("no mesh data")
    sm = st.get("meshtastic") or {}
    local = sm.get("local_node") or {}
    me = local.get("num")
    names = bunker_channel_names(cfg)
    chan = lambda i: "" if i is None else names.get(i) or f"Channel {i}"   # noqa: E731
    try:
        hist = BUNKER_MESH_API.get(cfg["bunker"], "/api/meshtastic/history?hours=72").get("messages") or []
    except Fail:
        hist = []                          # an older bunker-web: only the latest message, below
    for x in hist:
        if x.get("text"):
            frm = x.get("from")
            BUNKER_MESH.add({"sender": (x.get("from_name") or "").strip() or (f"!{frm:08x}" if isinstance(frm, int) else str(frm)),
                             "text": x["text"], "received": x.get("received_local"), "channel": chan(x.get("channel")),
                             "private": x.get("to") not in (None, BROADCAST) and x.get("to") == me,
                             "id": x.get("packet_id"), "sender_id": f"!{frm:08x}" if isinstance(frm, int) else None})
    bm = st.get("meshtastic_message") or {}
    if bm.get("text") and not hist:
        frm = bm.get("from")
        BUNKER_MESH.add({"sender": (bm.get("from_name") or "").strip() or str(frm), "text": bm["text"],
                         "received": bm.get("received_local"), "channel": "",
                         "private": bm.get("to") not in (None, BROADCAST) and bm.get("to") == me,
                         "id": bm.get("packet_id"), "sender_id": f"!{frm:08x}" if isinstance(frm, int) else None})
    msgs = sorted(BUNKER_MESH.list(), key=lambda x: x.get("received") or "", reverse=True)
    return {"online": bool(m.get("online")), "active_nodes": m.get("active_nodes"),
            "window_min": m.get("active_window_minutes"), "total_nodes": sm.get("node_count"),
            "node_name": (local.get("user") or {}).get("longName") or "",
            "battery_pct": (local.get("deviceMetrics") or {}).get("batteryLevel"),
            "transport": (sm.get("transport") or "").upper(), "messages": msgs,
            "channels": list(names.values()) + sorted({x["channel"] for x in msgs if x.get("channel")} - set(names.values()))}


def bunker_mesh_nodes(cfg):
    """The bunker node's map: every node it has a position for (bunker-web /api/meshtastic/map)."""
    d = BUNKER_MESH_API.get(cfg["bunker"], "/api/meshtastic/map")
    now, out = time.time(), []
    for n in d.get("nodes") or []:
        lat, lon = num(n.get("latitude")), num(n.get("longitude"))
        if not lat or not lon:
            continue
        age = num(n.get("age_seconds"))
        heard = now - age if age is not None else num(n.get("lastHeard")) or 0
        out.append({"id": n.get("id") or "", "name": n.get("longName") or "", "short": n.get("shortName") or "",
                    "lat": round(lat, 5), "lon": round(lon, 5), "heard": round(heard), "me": bool(n.get("is_local"))})
    return out


def _water(latest, fresh, age):
    l = latest or {}
    return {"online": bool(fresh), "pressure_psi": rnd(l.get("pressure_psi")), "state": l.get("state"),
            "fault": l.get("fault"), "age_s": age, "rssi": l.get("rssi")}


def bunker_water(cfg):
    """The ESP32 sensor (~/ESP32-WaterPressure on the uConsole) POSTs every 30 s to bunker-web's /api/water;
    its GET gives the latest report (RED/YELLOW/GREEN, fault, age). Stale after 180 s."""
    try:
        w = http(cfg["bunker"].rstrip("/") + "/api/water", timeout=5)
        if isinstance(w, dict) and "fresh" in w:
            return _water(w.get("latest"), w.get("fresh"), w.get("age_s"))
    except Fail:
        pass
    w = BUNKER.get(cfg["bunker"])["epaper"].get("water") or {}
    return _water(w, w.get("online") or w.get("pressure_psi") is not None, w.get("age_s"))


def bunker_system(cfg):
    d = BUNKER.get(cfg["bunker"])["epaper"]
    b = d.get("bunker_status") or {}
    return {"headline": b.get("headline") or "--", "ok": bool(b.get("ok")), "failed": b.get("failed") or [],
            "services": b.get("services") or [], "generated": d.get("generated")}


# ---------------------------------------------------------------- power

class Powerwall:
    """Tesla gateway's local API (Powerwall 2 / Powerwall+). A Powerwall 3 has no LAN API: use the bunker feed."""
    token = None

    def get(self, c):
        need(("power.powerwall.host", c["host"]), ("power.powerwall.password", c["password"]))
        base = "https://" + c["host"].replace("https://", "").rstrip("/")
        for attempt in (1, 2):
            if not self.token:
                r = http(base + "/api/login/Basic", {"username": "customer", "email": c.get("email") or "",
                                                     "password": c["password"], "force_sm_off": False}, insecure=True)
                self.token = r.get("token") or Fail("login refused")
                if isinstance(self.token, Fail):
                    self.token = None
                    raise Fail("login refused")
            hdr = {"Authorization": "Bearer " + self.token, "Cookie": "AuthCookie=" + self.token}
            try:
                agg = http(base + "/api/meters/aggregates", headers=hdr, insecure=True)
                soe = http(base + "/api/system_status/soe", headers=hdr, insecure=True)
                grid = http(base + "/api/system_status/grid_status", headers=hdr, insecure=True)
                break
            except Fail as e:
                if "401" in str(e) or "403" in str(e):
                    self.token = None
                    if attempt == 1:
                        continue
                raise
        w = lambda k: round((num((agg.get(k) or {}).get("instant_power")) or 0) / 1000, 2)   # noqa: E731
        pct = num(soe.get("percentage"))
        return {"battery_pct": None if pct is None else round(max(0, (pct - 5) / 0.95)),   # as the Tesla app shows it
                "solar_kw": w("solar"), "home_kw": w("load"), "grid_kw": w("site"), "battery_kw": w("battery"),
                "daily_net_kwh": None, "grid_up": grid.get("grid_status") == "SystemGridConnected",
                "reserve_pct": None, "site": c["host"]}


POWERWALL = Powerwall()


def solaredge(c):
    need(("power.solaredge.site_id", c["site_id"]), ("power.solaredge.api_key", c["api_key"]))
    f = http(f"https://monitoringapi.solaredge.com/site/{urllib.parse.quote(str(c['site_id']))}/currentPowerFlow"
             f"?api_key={urllib.parse.quote(c['api_key'])}").get("siteCurrentPowerFlow") or {}
    k = 0.001 if (f.get("unit") or "kW").upper() == "W" else 1
    p = lambda n: rnd((num((f.get(n) or {}).get("currentPower")) or 0) * k, 2)   # noqa: E731
    links = {(x.get("from", "").upper(), x.get("to", "").upper()) for x in f.get("connections") or []}
    grid = p("GRID") or 0
    grid = grid if ("GRID", "LOAD") in links else -grid if ("LOAD", "GRID") in links or ("PV", "GRID") in links else 0
    st = f.get("STORAGE") or {}
    batt = num(st.get("currentPower")) or 0
    batt = batt * k if ("STORAGE", "LOAD") in links else -batt * k if ("PV", "STORAGE") in links else 0
    return {"battery_pct": rnd(st.get("chargeLevel"), 0), "solar_kw": p("PV"), "home_kw": p("LOAD"),
            "grid_kw": grid, "battery_kw": rnd(batt, 2), "daily_net_kwh": None,
            "grid_up": None if not f.get("GRID") else (f["GRID"].get("status") or "").lower() != "idle" or None,
            "reserve_pct": None, "site": f"SolarEdge {c['site_id']}"}


def enphase(c):
    need(("power.enphase.host", c["host"]), ("power.enphase.token", c["token"]))
    d = http(f"https://{c['host']}/production.json?details=1", headers={"Authorization": "Bearer " + c["token"]},
             insecure=True)
    prod = next((x for x in d.get("production") or [] if x.get("type") == "eim"), None) or \
        next(iter(d.get("production") or []), {})
    cons = {x.get("measurementType"): x for x in d.get("consumption") or []}
    st = next(iter(d.get("storage") or []), {})
    kw = lambda x: None if num((x or {}).get("wNow")) is None else round(num(x["wNow"]) / 1000, 2)   # noqa: E731
    return {"battery_pct": rnd(st.get("percentFull"), 0), "solar_kw": kw(prod),
            "home_kw": kw(cons.get("total-consumption")), "grid_kw": kw(cons.get("net-consumption")),
            "battery_kw": kw(st), "daily_net_kwh": None, "grid_up": None, "reserve_pct": None,
            "site": f"Envoy {c['host']}"}


class Solarman:
    """Solarman cloud OpenAPI (the plants the SOLARMAN apps show): a token from the app login and an
    API app ID/secret, kept until Solarman refuses it; then the plant's live figures."""

    def __init__(self):
        self.lock, self.token, self.key, self.station = threading.Lock(), None, None, None

    @staticmethod
    def _ok(d, what):
        if not isinstance(d, dict):
            raise Fail(f"Solarman {what}: bad reply")
        if d.get("success") is False or (d.get("code") not in (None, "", 0, "0") and not d.get("access_token")
                                          and d.get("success") is not True):
            raise Fail(f"Solarman {what}: {str(d.get('msg') or d.get('code'))[:50]}")
        return d

    def _login(self, base, c):
        import hashlib
        body = {"appSecret": c["app_secret"], "password": hashlib.sha256(c["password"].encode()).hexdigest()}
        body["email" if "@" in c["email"] else "username"] = c["email"]
        d = self._ok(http(f"{base}/account/v1.0/token?appId={urllib.parse.quote(str(c['app_id']))}&language=en", body),
                     "login")
        if not d.get("access_token"):
            raise Fail("Solarman login: no token")
        self.token = d["access_token"]

    def _post(self, base, path, body):
        return http(f"{base}{path}?language=en", body, headers={"Authorization": "bearer " + self.token})

    def get(self, c):
        need(("power.solarman.email", c["email"]), ("power.solarman.password", c["password"]),
             ("power.solarman.app_id", c["app_id"]), ("power.solarman.app_secret", c["app_secret"]))
        server = (c.get("server") or "globalapi.solarmanpv.com").strip().rstrip("/")
        base = server if server.startswith(("https://", "http://")) else "https://" + server
        key = (server, c["email"], c["password"], c["app_id"], c["app_secret"], str(c.get("station_id") or ""))
        with self.lock:
            if key != self.key:
                self.token, self.key, self.station = None, key, None
            for attempt in (0, 1):
                try:
                    if not self.token:
                        self._login(base, c)
                    if not self.station:
                        self.station = str(c.get("station_id") or "").strip()
                    if not self.station:
                        plants = self._ok(self._post(base, "/station/v1.0/list", {"page": 1, "size": 20}), "plants")
                        first = next(iter(plants.get("stationList") or []), None)
                        if not first:
                            raise Fail("Solarman: no plant on this account")
                        self.station = str(first.get("id"))
                        self.name = first.get("name") or ""
                    d = self._ok(self._post(base, "/station/v1.0/realTime", {"stationId": int(self.station)
                                            if self.station.isdigit() else self.station}), "live data")
                    break
                except Fail as e:
                    if attempt or "login" in str(e):
                        raise
                    self.token = None          # an expired token: sign in again, once
        kw = lambda *names: next((round(num(d[n]) / 1000, 2) for n in names if num(d.get(n)) is not None), None)  # noqa: E731
        buy, sell = kw("purchasePower"), kw("wirePower", "gridSellPower")
        grid = round((buy or 0) - (sell or 0), 2) if buy is not None or sell is not None else kw("gridPower")
        dis, chg = kw("dischargePower"), kw("chargePower")
        batt = round((dis or 0) - (chg or 0), 2) if dis is not None or chg is not None else kw("batteryPower")
        return {"battery_pct": rnd(d.get("batterySoc"), 0), "solar_kw": kw("generationPower"),
                "home_kw": kw("usePower", "consumptionPower"), "grid_kw": grid, "battery_kw": batt,
                "daily_net_kwh": None, "grid_up": None, "reserve_pct": None,
                "site": f"Solarman {getattr(self, 'name', '') or self.station}"}


SOLARMAN = Solarman()


def json_url(c, name):
    need((f"{name}.json.url", c.get("url")))
    d = http(c["url"])
    if not isinstance(d, dict):
        raise Fail("not a JSON object")
    return d


# ---------------------------------------------------------------- weather

def wunderground(c):
    need(("weather.wunderground.station", c["station"]), ("weather.wunderground.api_key", c["api_key"]))
    d = http("https://api.weather.com/v2/pws/observations/current?" + urllib.parse.urlencode(
        {"stationId": c["station"], "format": "json", "units": "e", "numericPrecision": "decimal", "apiKey": c["api_key"]}))
    o = (d.get("observations") or [None])[0] or Fail("no observation")
    if isinstance(o, Fail):
        raise o
    i = o.get("imperial") or {}
    return {"temp_f": rnd(i.get("temp")), "feels_f": rnd(i.get("heatIndex")), "humidity": rnd(o.get("humidity"), 0),
            "dewpoint_f": rnd(i.get("dewpt")), "wind_mph": rnd(i.get("windSpeed")), "gust_mph": rnd(i.get("windGust")),
            "wind_deg": rnd(o.get("winddir"), 0), "wind_dir": compass(o.get("winddir")),
            "rain_today_in": rnd(i.get("precipTotal"), 2), "rain_rate_in": rnd(i.get("precipRate"), 2),
            "uv": rnd(o.get("uv")), "pressure_inhg": rnd(i.get("pressure"), 2),
            "station": " ".join(x for x in (o.get("stationID"), o.get("neighborhood")) if x)}


def _unit_val(item, kind):
    """An Ecowitt live-data value ("86.0", unit "F" / "25.3 C" / "3.4 m/s") in imperial units."""
    if item is None:
        return None
    s = f"{item.get('val', '')} {item.get('unit', '')}".strip()
    v = num(s)
    if v is None:
        return None
    u = s.lower()
    if kind == "t" and re.search(r"(?<![a-z])c\b|℃", u):
        return v * 9 / 5 + 32
    if kind == "w":
        if "m/s" in u:
            return v * 2.23694
        if "km/h" in u or "kmh" in u:
            return v * 0.621371
        if "knot" in u or "kts" in u:
            return v * 1.15078
    if kind == "r" and "mm" in u:
        return v / 25.4
    if kind == "p":
        if "hpa" in u or "mbar" in u:
            return v * 0.02953
        if "mmhg" in u:
            return v * 0.03937
    return v


def ecowitt(c):
    need(("weather.ecowitt.host", c["host"]))
    d = http(f"http://{c['host']}/get_livedata_info")
    items = {x.get("id"): x for x in (d.get("common_list") or [])}
    rain = {x.get("id"): x for x in (d.get("piezoRain") or d.get("rain") or [])}
    wh = (d.get("wh25") or [{}])[0]
    temp, wind = _unit_val(items.get("0x02"), "t"), _unit_val(items.get("0x0B"), "w")
    deg = num((items.get("0x0A") or {}).get("val"))
    return {"temp_f": rnd(temp), "feels_f": rnd(_unit_val(items.get("3"), "t")),
            "humidity": rnd(num((items.get("0x07") or {}).get("val")), 0), "dewpoint_f": rnd(_unit_val(items.get("0x03"), "t")),
            "wind_mph": rnd(wind), "gust_mph": rnd(_unit_val(items.get("0x0C"), "w")), "wind_deg": rnd(deg, 0),
            "wind_dir": compass(deg), "rain_today_in": rnd(_unit_val(rain.get("0x10"), "r"), 2),
            "rain_rate_in": rnd(_unit_val(rain.get("0x0E"), "r"), 2), "uv": rnd(num((items.get("0x17") or {}).get("val"))),
            "pressure_inhg": rnd(_unit_val({"val": wh.get("rel") or wh.get("abs"), "unit": wh.get("unit", "")}, "p")
                                 if wh else None, 2), "station": f"ECOWITT {c['host']}"}


def openmeteo(c):
    lat, lon = home()
    d = http("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
        "latitude": lat, "longitude": lon, "timezone": "auto", "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph", "precipitation_unit": "inch", "forecast_days": 1, "daily": "precipitation_sum",
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,dew_point_2m,precipitation,"
                   "wind_speed_10m,wind_direction_10m,wind_gusts_10m,uv_index,pressure_msl,weather_code"}))
    cur = d.get("current") or {}
    if not cur:
        raise Fail("no current weather")
    return {"temp_f": rnd(cur.get("temperature_2m")), "feels_f": rnd(cur.get("apparent_temperature")),
            "humidity": rnd(cur.get("relative_humidity_2m"), 0), "dewpoint_f": rnd(cur.get("dew_point_2m")),
            "wind_mph": rnd(cur.get("wind_speed_10m")), "gust_mph": rnd(cur.get("wind_gusts_10m")),
            "wind_deg": rnd(cur.get("wind_direction_10m"), 0), "wind_dir": compass(cur.get("wind_direction_10m")),
            "rain_today_in": rnd(((d.get("daily") or {}).get("precipitation_sum") or [None])[0], 2),
            "rain_rate_in": rnd(cur.get("precipitation"), 2), "uv": rnd(cur.get("uv_index")),
            "pressure_inhg": rnd((num(cur.get("pressure_msl")) or 0) * 0.02953, 2) if cur.get("pressure_msl") else None,
            "station": f"MODEL {lat:.2f},{lon:.2f}"}


def nws(c):
    need(("weather.nws.station", c["station"]))
    p = http(f"https://api.weather.gov/stations/{urllib.parse.quote(c['station'])}/observations/latest",
             headers={"Accept": "application/geo+json"}).get("properties") or {}
    v = lambda k: num((p.get(k) or {}).get("value"))   # noqa: E731
    f = lambda k: None if v(k) is None else round(v(k) * 9 / 5 + 32, 1)   # noqa: E731
    mph = lambda k: None if v(k) is None else round(v(k) * 0.621371, 1)   # noqa: E731
    feels = f("heatIndex") if v("heatIndex") is not None else f("windChill")
    return {"temp_f": f("temperature"), "feels_f": feels, "humidity": rnd(v("relativeHumidity"), 0),
            "dewpoint_f": f("dewpoint"), "wind_mph": mph("windSpeed"), "gust_mph": mph("windGust"),
            "wind_deg": rnd(v("windDirection"), 0), "wind_dir": compass(v("windDirection")), "rain_today_in": None,
            "rain_rate_in": None if v("precipitationLastHour") is None else round(v("precipitationLastHour") / 25.4, 2),
            "uv": None, "pressure_inhg": None if v("barometricPressure") is None else
            round(v("barometricPressure") / 3386.39, 2),
            "station": f"NWS {c['station']}", "sky": (p.get("textDescription") or "").upper()}


# ---------------------------------------------------------------- calendar (iCalendar)

def _unfold(text):
    return re.sub(r"\r?\n[ \t]", "", text).splitlines()


def _prop(line):
    name, _, value = line.partition(":")
    parts = name.split(";")
    params = dict(p.split("=", 1) for p in parts[1:] if "=" in p)
    return parts[0].upper(), {k.upper(): v.strip('"') for k, v in params.items()}, value


def _when(value, params, tz):
    """-> (datetime aware, all_day)"""
    v = value.strip()
    if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", v):
        d = datetime.strptime(v[:8], "%Y%m%d")
        return d.replace(tzinfo=tz), True
    if v.endswith("Z"):
        return datetime.strptime(v, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc), False
    try:
        z = ZoneInfo(params["TZID"]) if "TZID" in params else tz
    except Exception:
        z = tz
    return datetime.strptime(v[:15], "%Y%m%dT%H%M%S").replace(tzinfo=z), False


DAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def _expand(start, rule, until_window, tz):
    """Occurrences of an RRULE from `start` up to the window's end (common cases: DAILY, WEEKLY with BYDAY,
    MONTHLY by day or by BYDAY like 2TU/-1FR, YEARLY; INTERVAL, COUNT, UNTIL)."""
    r = dict(p.split("=", 1) for p in rule.split(";") if "=" in p)
    freq, step = r.get("FREQ", ""), int(r.get("INTERVAL", "1") or 1)
    count = int(r["COUNT"]) if r.get("COUNT") else None
    until = None
    if r.get("UNTIL"):
        until, _ = _when(r["UNTIL"], {}, tz)
    byday = [d for d in r.get("BYDAY", "").split(",") if d]
    bymd = [int(x) for x in r.get("BYMONTHDAY", "").split(",") if x]
    n, out = 0, []

    def take(t):
        nonlocal n
        if t < start:
            return True
        if (until and t > until) or (count is not None and n >= count) or t > until_window:
            return False
        n += 1
        out.append(t)
        return True

    if freq == "DAILY":
        t = start
        for _ in range(5000):
            if not take(t):
                break
            t += timedelta(days=step)
    elif freq == "WEEKLY":
        days = sorted(DAYS.index(d[-2:]) for d in byday) or [start.weekday()]
        week = start - timedelta(days=start.weekday())
        for _ in range(2000):
            stop = False
            for wd in days:
                if not take(week + timedelta(days=wd)):
                    stop = True
                    break
            if stop:
                break
            week += timedelta(weeks=step)
    elif freq in ("MONTHLY", "YEARLY"):
        y, m = start.year, start.month
        for _ in range(1200):
            cands = []
            if freq == "YEARLY" and not byday and not bymd:
                cands = [start.day]
            elif bymd:
                cands = bymd
            elif byday:
                import calendar as cal
                for d in byday:
                    mm = re.fullmatch(r"([+-]?\d+)?([A-Z]{2})", d)
                    if not mm:
                        continue
                    ordn, wd = int(mm.group(1) or 0), DAYS.index(mm.group(2))
                    days_in = cal.monthrange(y, m)[1]
                    hits = [dd for dd in range(1, days_in + 1) if date(y, m, dd).weekday() == wd]
                    if ordn == 0:
                        cands += hits
                    elif -len(hits) <= ordn <= len(hits) and ordn:
                        cands.append(hits[ordn - 1 if ordn > 0 else ordn])
            else:
                cands = [start.day]
            stop = False
            for dd in sorted(set(cands)):
                try:
                    t = start.replace(year=y, month=m, day=dd if dd > 0 else 1)
                except ValueError:
                    continue
                if not take(t):
                    stop = True
                    break
            if stop:
                break
            if freq == "MONTHLY":
                m += step
                y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
            else:
                y += step
    else:
        take(start)
    return out


def parse_ics(text, cal_name, tz, now, horizon):
    events, overrides, cancelled = [], set(), set()
    blocks, cur = [], None
    for line in _unfold(text):
        if line == "BEGIN:VEVENT":
            cur = []
        elif line == "END:VEVENT" and cur is not None:
            blocks.append(cur)
            cur = None
        elif cur is not None:
            cur.append(_prop(line))
    for props in blocks:
        p = {}
        for name, params, value in props:
            p.setdefault(name, []).append((params, value))
        if "RECURRENCE-ID" in p and "UID" in p:
            rid, _ = _when(p["RECURRENCE-ID"][0][1], p["RECURRENCE-ID"][0][0], tz)
            overrides.add((p["UID"][0][1], rid))
    for props in blocks:
        p = {}
        for name, params, value in props:
            p.setdefault(name, []).append((params, value))
        if "DTSTART" not in p:
            continue
        uid = (p.get("UID") or [({}, "")])[0][1]
        status = (p.get("STATUS") or [({}, "")])[0][1].upper()
        start, all_day = _when(p["DTSTART"][0][1], p["DTSTART"][0][0], tz)
        title = (p.get("SUMMARY") or [({}, "(no title)")])[0][1].replace("\\,", ",").replace("\\n", " ").replace("\\;", ";")
        if status == "CANCELLED":
            if "RECURRENCE-ID" in p:
                cancelled.add((uid, start))
            continue
        if "RRULE" in p and "RECURRENCE-ID" not in p:
            ex = set()
            for params, value in p.get("EXDATE", []):
                for v in value.split(","):
                    ex.add(_when(v, params, tz)[0])
            times = [t for t in _expand(start, p["RRULE"][0][1], horizon, tz) if t not in ex and (uid, t) not in overrides]
        else:
            times = [start]
        for t in times:
            end = t + (timedelta(days=1) if all_day else timedelta(0))
            if end <= now or t > horizon:
                continue
            events.append((t, all_day, title, cal_name, uid))
    return [e for e in events if (e[4], e[0]) not in cancelled]


def ics_calendar(cfg, key="ics"):
    c = cfg["calendar"]
    cals = [x for x in c.get(key) or [] if x.get("url")]
    need((f"calendar.{key} (a list of {{name, url}})", cals))
    tz = ZoneInfo(cfg["timezone"]) if cfg.get("timezone") else datetime.now().astimezone().tzinfo
    now = datetime.now(tz)
    horizon = now + timedelta(days=int(c.get("days", 30)))
    events, errors = [], []
    for x in cals:
        url = re.sub(r"^webcal://", "https://", x["url"].strip())
        try:
            body = http(url, raw=True, timeout=15).decode("utf-8", "replace")
            if "BEGIN:VCALENDAR" not in body:
                raise Fail("not an iCal file")
            events += parse_ics(body, x.get("name") or "", tz, now, horizon)
        except Fail as e:
            errors.append(f"{x.get('name') or 'calendar'}: {e}")
    if errors and not events:
        raise Fail("; ".join(errors)[:80])
    events.sort(key=lambda e: e[0])
    out = []
    for t, all_day, title, cal_name, _ in events[:int(c.get("max", 8))]:
        lt = t.astimezone(tz) if not all_day else t
        out.append({"start": lt.date().isoformat() if all_day else lt.isoformat(), "date": f"{lt:%b} {lt.day}".upper(),
                    "time": "ALL DAY" if all_day else f"{lt:%I:%M %p}".lstrip("0"), "title": title, "calendar": cal_name,
                    "all_day": all_day})
    return {"events": out, "warning": "; ".join(errors)[:80] if errors else None}


# ---------------------------------------------------------------- meshtastic (helper process)

def meshcore_port(cfg):
    """The serial port the MeshCore companion has (or is set to), or ""."""
    c = cfg["meshtastic"].get("meshcore") or {}
    if not c.get("on") or c.get("connect") == "tcp":
        return ""
    return c.get("port") or (meshcore_link.LINK.parts.get("link") or {}).get("port") or ""


class MeshHelper:
    """status_mesh.py, run with venv-status's Python, one per transport in use (two screens may
    show different ones: a USB node here, MQTT there), each writing its state to a file."""

    def __init__(self):
        self.procs, self.lock = {}, threading.Lock()

    @property
    def proc(self):
        return any(p.poll() is None for p in self.procs.values())

    def file(self, transport):
        return RUN / f"bunker-status-mesh-{transport}.json"

    def ensure(self, transport, cfg):
        with self.lock:
            proc = self.procs.get(transport)
            if proc and proc.poll() is None:
                return
            if not MESH_PY.exists():
                raise Fail("meshtastic not installed (venv-status)")
            conf = dict(cfg["meshtastic"][transport], window_min=cfg["meshtastic"].get("window_min", 15), log=str(MESH_LOG))
            if transport == "mqtt":
                conf["home"] = home()
            if transport == "usb":
                conf["avoid"] = meshcore_port(cfg)      # the MeshCore node looks just like a Meshtastic one
            self.procs[transport] = subprocess.Popen(
                [str(MESH_PY), str(MESH_HELPER), transport, json.dumps(conf), str(self.file(transport))],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    def stop(self, keep=()):
        """Stop the helpers, except those for the transports in keep."""
        with self.lock:
            for transport, proc in list(self.procs.items()):
                if transport in keep:
                    continue
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                del self.procs[transport]

    def read(self, transport, cfg):
        if transport == "ble" and not Path("/sys/class/bluetooth").exists():
            raise Fail("no Bluetooth adapter on this machine")
        if transport == "ble":
            need(("meshtastic.ble.address", cfg["meshtastic"]["ble"].get("address")))
        self.ensure(transport, cfg)
        try:
            d = json.loads(self.file(transport).read_text())
        except (OSError, ValueError):
            raise Fail("connecting...")
        if time.time() - d.get("written", 0) > 30:
            raise Fail("helper not answering")
        if d.get("error"):
            raise Fail(d["error"])
        return d


MESH = MeshHelper()


def mesh_search(q="", channel="", limit=200):
    """Messages in the log, newest first: every word of q in the text, sender or channel
    (any case), and from that channel when one is named. Also the channels the log knows."""
    words = [w for w in str(q).lower().split() if w][:8]
    limit = max(1, min(int(limit or 200), 1000))
    found, chans, total = [], {}, 0
    try:
        with MESH_LOG.open(encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        lines = []
    for line in reversed(lines):
        try:
            m = json.loads(line)
        except ValueError:
            continue
        total += 1
        ch = str(m.get("channel") or "")
        chans[ch] = chans.get(ch, 0) + 1
        if channel == "direct":
            if not m.get("private"):
                continue
        elif channel and ch != channel:
            continue
        hay = " ".join(str(m.get(k) or "") for k in ("text", "sender", "sender_id", "channel")).lower()
        if all(w in hay for w in words) and len(found) < limit:
            found.append({k: m.get(k) for k in ("received", "sender", "sender_id", "channel", "private", "text", "transport")})
    return {"results": found, "total": total, "channels": sorted(c for c in chans if c),
            "file": str(MESH_LOG)}


# ---------------------------------------------------------------- water

def json_water(c):
    """Any URL answering like bunker-web's /api/water, or with the reading itself."""
    d = json_url(c, "water")
    if "latest" in d or "fresh" in d:
        return _water(d.get("latest"), d.get("fresh", True), d.get("age_s"))
    psi = next((d.get(k) for k in ("pressure_psi", "psi", "pressure") if d.get(k) is not None), None)
    return _water(dict(d, pressure_psi=psi), True, d.get("age_s", 0))


# ---------------------------------------------------------------- dispatch

def local_system(cfg):
    """This machine's own radio services, in the shape of bunker_system: one that is
    installed but not running puts its name in the header."""
    services = []
    for unit, name in LOCAL_SERVICES:
        if not (Path.home() / ".config/systemd/user" / unit).exists():
            continue
        try:
            r = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True, timeout=5)
            up = r.stdout.strip() in ("active", "activating", "reloading")
        except (OSError, subprocess.TimeoutExpired):
            up = False
        services.append({"name": name, "online": up})
    failed = [x["name"] for x in services if not x["online"]]
    return {"headline": "ALL OK" if not failed else "DOWN", "ok": not failed, "failed": failed,
            "services": services, "generated": time.time()}


def fetch(section, provider, cfg):
    s = cfg[section]
    if (section, provider) == ("system", "local"):
        return local_system(cfg)
    if provider == "bunker":
        return globals()["bunker_" + section](cfg)
    if section == "power":
        return {"powerwall": lambda: POWERWALL.get(s["powerwall"]), "solaredge": lambda: solaredge(s["solaredge"]),
                "enphase": lambda: enphase(s["enphase"]), "solarman": lambda: SOLARMAN.get(s["solarman"]),
                "json": lambda: json_url(s["json"], "power")}[provider]()
    if section == "weather":
        return {"wunderground": lambda: wunderground(s["wunderground"]), "ecowitt": lambda: ecowitt(s["ecowitt"]),
                "openmeteo": lambda: openmeteo(s["openmeteo"]), "nws": lambda: nws(s["nws"]),
                "json": lambda: json_url(s["json"], "weather")}[provider]()
    if section == "calendar":
        return ics_calendar(cfg, provider)
    if (section, provider) == ("meshtastic", "meshcore"):
        try:
            return meshcore_link.LINK.tile()
        except meshcore_link.LinkError as e:
            raise Fail(str(e)) from None
    if section == "meshtastic":
        return MESH.read(provider, cfg)
    if section == "water":
        return json_water(s["json"])
    raise Fail("unknown provider")


def configured(section, provider, cfg):
    """(ready, what's missing) without asking anything over the network."""
    s = cfg[section].get(provider) if isinstance(cfg[section].get(provider), dict) else {}
    need_keys = {("power", "powerwall"): ["host", "password"], ("power", "solaredge"): ["site_id", "api_key"],
                 ("power", "enphase"): ["host", "token"], ("power", "json"): ["url"],
                 ("power", "solarman"): ["email", "password", "app_id", "app_secret"], ("weather", "json"): ["url"],
                 ("weather", "wunderground"): ["station", "api_key"], ("weather", "ecowitt"): ["host"],
                 ("weather", "nws"): ["station"], ("water", "json"): ["url"], ("meshtastic", "ble"): ["address"]}
    for k in need_keys.get((section, provider), []):
        if not s.get(k):
            return False, f"set {k}"
    if section == "calendar" and provider in ("ics", "google") and \
            not [x for x in cfg["calendar"].get(provider) or [] if x.get("url")]:
        return False, "add calendars"
    if section == "meshtastic" and provider in ("usb", "ble", "mqtt") and not MESH_PY.exists():
        return False, "needs venv-status"
    if (section, provider) == ("meshtastic", "meshcore"):
        if not meshcore_link.python():
            return False, "package not installed"
        if not s.get("on"):
            return False, "connect it in the MESH tab"
    if (section, provider) == ("meshtastic", "ble") and not Path("/sys/class/bluetooth").exists():
        return False, "no Bluetooth here"
    return True, ""


class Board:
    def __init__(self):
        self.cfg = load_config()
        self.mtime = self._mtime()
        self.lock = threading.Lock()
        self.far_nodes = {"nodes": [], "tried": -99, "busy": False}      # the bunker's, for the MESH tab
        self.slots = {}          # (section, provider) -> dict(ok, msg, data, at, tried, wanted, busy)
        threading.Thread(target=self._loop, daemon=True).start()

    @staticmethod
    def _mtime():
        try:
            return CONFIG_FILE.stat().st_mtime
        except OSError:
            return 0

    def _reload(self):
        m = self._mtime()
        if m != self.mtime:
            self.cfg, self.mtime = load_config(), m
            with self.lock:
                for s in self.slots.values():
                    s["tried"] = 0
            MESH.stop()
            meshcore_link.LINK.apply(self.cfg)

    def _slot(self, key):
        return self.slots.setdefault(key, {"ok": False, "msg": "starting", "data": None, "at": 0, "tried": 0,
                                           "wanted": 0, "busy": False})

    def _refresh(self, key):
        section, provider = key
        try:
            data, err = fetch(section, provider, self.cfg), None
        except Fail as e:
            data, err = None, str(e)
        except Exception as e:               # a provider's bug must not take the board down
            data, err = None, f"{type(e).__name__}: {e}"[:80]
        with self.lock:
            s = self._slot(key)
            s["busy"] = False
            if err is None:
                s.update(ok=True, msg="", data=data, at=time.time())
            else:
                s.update(ok=False, msg=err)
                if s["data"] is not None and time.time() - s["at"] > STALE:
                    s["data"] = None

    def _loop(self):
        while True:
            try:
                self._reload()
                now = time.monotonic()
                mesh_wanted = set()
                with self.lock:
                    due = []
                    for key, s in self.slots.items():
                        if now - s["wanted"] > WANT_FOR:
                            continue
                        if key[0] == "meshtastic" and key[1] != "bunker":
                            mesh_wanted.add(key[1])
                        helper = key[0] == "meshtastic" and key[1] != "bunker"     # reads a local file: no back-off
                        # a failing source: no faster than every 30 s, and no slower than every 2 min (a
                        # first try before the location was found shouldn't leave the tile empty 10 min)
                        every = EVERY[key[1]] if s["ok"] or not s["tried"] or helper else max(30, min(EVERY[key[1]], 120))
                        if not s["busy"] and now - s["tried"] >= every:
                            s["busy"], s["tried"] = True, now
                            due.append(key)
                for key in due:
                    threading.Thread(target=self._refresh, args=(key,), daemon=True).start()
                if set(MESH.procs) - mesh_wanted:
                    MESH.stop(keep=mesh_wanted)  # nobody is looking at those: let the node / broker go
            except Exception as e:
                print("status loop:", e, flush=True)
            time.sleep(1)

    def snapshot(self, choice):
        self._reload()
        out, now = {}, time.monotonic()
        for section, provs in PROVIDERS.items():
            provs = providers(section, self.cfg)
            want = choice.get(section) or self.cfg[section].get("provider") or "bunker"
            if want not in provs and want != "off":
                want = self.cfg[section].get("provider") or "bunker"       # a screen's old pick that's gone
            if want == "bunker" and "bunker" not in provs:
                want = "none"
            if want == "none":
                menu = []
                for p in provs:
                    ready, why = configured(section, p, self.cfg)
                    menu.append({"id": p, "label": LABELS[p], "ready": ready, "why": why, "state": ""})
                out[section] = {"provider": "none", "label": "NOT SET UP", "ok": False,
                                "msg": "right-click (or hold) to pick a source", "data": None, "age_s": None,
                                "providers": menu, "default": "none"}
                continue
            if want == "off" and not choice.get(section):
                out[section] = {"provider": "off", "label": "", "ok": True, "msg": "", "data": None,
                                "age_s": None, "providers": [], "default": "off"}
                continue
            key = (section, want)
            with self.lock:
                s = self._slot(key)
                first = s["wanted"] == 0
                s["wanted"] = now
                if first and not s["busy"]:
                    s["busy"], s["tried"] = True, now
                    threading.Thread(target=self._refresh, args=(key,), daemon=True).start()
                ok, msg, data, at = s["ok"], s["msg"], s["data"], s["at"]
            menu = []
            for p in provs:
                ready, why = configured(section, p, self.cfg)
                with self.lock:
                    other = self.slots.get((section, p))
                state = "ok" if other and other["ok"] else "bad" if other and other["tried"] and not other["ok"] else ""
                menu.append({"id": p, "label": LABELS[p], "ready": ready, "why": why, "state": state})
            out[section] = {"provider": want, "label": LABELS[want], "ok": ok, "msg": msg, "data": data,
                            "age_s": round(time.time() - at) if at else None, "providers": menu,
                            "default": self.cfg[section].get("provider") or "bunker"}
        return {"sections": out, "time": time.time(), "timezone": self.cfg.get("timezone"),
                "title": str(self.cfg.get("title") or "")[:32]}


    def reading(self, section, wait=20):
        """(data, when it was read) of a section from its default source, for the mesh chat bot: waits for a
        fresh one, and after that long gives the last there is, or (None, 0)."""
        self._reload()
        want, end = self.cfg[section].get("provider") or "bunker", time.monotonic() + wait
        if want not in providers(section, self.cfg):
            return None, 0
        while True:
            with self.lock:
                s = self._slot((section, want))
                s["wanted"] = time.monotonic()          # the loop fetches it if it is due
                data, at, ok = s["data"], s["at"], s["ok"]
            if (ok and time.time() - at < EVERY[want] + 30) or time.monotonic() > end:
                return data, at
            time.sleep(0.5)

    def mesh_nodes(self, pick=""):
        """Meshtastic nodes with a position, for the radar scope, from the transport this screen's
        message tile uses (pick) or the board's default. Asking keeps that helper running."""
        self._reload()
        provs = providers("meshtastic", self.cfg)
        want = pick if pick in provs else self.cfg["meshtastic"].get("provider")
        if want not in provs:
            return {"ok": False, "nodes": [], "msg": "no Meshtastic source picked on the board"}
        if want == "meshcore":
            try:
                return {"ok": True, "msg": "", "transport": want, "nodes": meshcore_link.LINK.nodes(), "time": time.time()}
            except meshcore_link.LinkError as e:
                return {"ok": False, "msg": f"meshcore: {e}", "nodes": []}
        if want == "bunker":
            try:
                return {"ok": True, "msg": "", "transport": "bunker", "nodes": bunker_mesh_nodes(self.cfg), "time": time.time()}
            except Fail as e:
                return {"ok": False, "msg": f"bunker: {e}", "nodes": []}
        key, now = ("meshtastic", want), time.monotonic()
        with self.lock:
            s = self._slot(key)
            first = s["wanted"] == 0
            s["wanted"] = now
            if first and not s["busy"]:
                s["busy"], s["tried"] = True, now
                threading.Thread(target=self._refresh, args=(key,), daemon=True).start()
            ok, msg, data = s["ok"], s["msg"], s["data"]
        return {"ok": ok, "msg": msg, "transport": want, "nodes": (data or {}).get("nodes") or [], "time": time.time()}

    def meshtastic(self, pick=""):
        """The MESH tab's Meshtastic side: one source's messages and nodes (read only here)."""
        self._reload()
        provs = [p for p in providers("meshtastic", self.cfg) if p != "meshcore"]
        own = self.cfg["meshtastic"].get("provider")
        ready = [p for p in provs if configured("meshtastic", p, self.cfg)[0]]
        want = pick if pick in provs else own if own in provs else ready[0] if ready else ""
        out = {"source": want, "ok": False, "msg": "no Meshtastic source set up", "data": None, "nodes": [],
               "sources": [{"id": p, "label": LABELS[p], "ready": p in ready} for p in provs]}
        if not want:
            return out
        key, now = ("meshtastic", want), time.monotonic()
        with self.lock:
            s = self._slot(key)
            first, s["wanted"] = s["wanted"] == 0, now
            if first and not s["busy"]:
                s["busy"], s["tried"] = True, now
                threading.Thread(target=self._refresh, args=(key,), daemon=True).start()
            out.update(ok=s["ok"], msg=s["msg"], data=s["data"])
        if want != "bunker":
            out["nodes"] = self.mesh_nodes(want).get("nodes") or []
            return out
        with self.lock:                  # the bunker's node list can take many seconds: never wait for it
            n = self.far_nodes
            if not n["busy"] and now - n["tried"] > 30:
                n["busy"], n["tried"] = True, now
                threading.Thread(target=self._far_nodes, daemon=True).start()
            out["nodes"] = n["nodes"]
        return out

    def _far_nodes(self):
        got = self.mesh_nodes("bunker")
        with self.lock:
            n = self.far_nodes
            n["busy"], n["tried"] = False, time.monotonic()
            if got.get("ok"):
                n["nodes"] = got["nodes"]


def save_mesh(req):
    """The MESH tab's own choices: {"network": "meshtastic"|"meshcore"} and, for the MeshCore node,
    {"on", "connect", "port", "host", "tcp_port"}."""
    import location
    conf = {}
    if "on" in req:
        conf["on"] = bool(req["on"])
    if "connect" in req:
        if req["connect"] not in ("usb", "tcp"):
            raise SettingsError("connect by usb or tcp")
        conf["connect"] = req["connect"]
    if "port" in req:
        conf["port"] = str(req["port"] or "").strip()
        if conf["port"] and not re.fullmatch(r"(/dev/[\w./:+-]{1,200}|COM\d{1,3})", conf["port"], re.I):
            raise SettingsError("that is not a serial port")
    if "host" in req:
        conf["host"] = str(req["host"] or "").strip()
        if conf["host"] and not re.fullmatch(r"[A-Za-z0-9._:-]{1,100}", conf["host"]):
            raise SettingsError("that is not an address")
    if "tcp_port" in req:
        try:
            conf["tcp_port"] = int(req["tcp_port"] or 5000)
        except (TypeError, ValueError):
            raise SettingsError("port: not a number") from None
        if not 0 < conf["tcp_port"] < 65536:
            raise SettingsError("port: 1 to 65535")
    network = req.get("network")
    if network not in (None, "meshtastic", "meshcore"):
        raise SettingsError("meshtastic or meshcore")

    def change(d):
        node = d.get("meshtastic")
        if not isinstance(node, dict):
            node = d["meshtastic"] = {}
        if network:
            node["tab"] = network
        if conf:
            mc = node.get("meshcore")
            node["meshcore"] = {**(mc if isinstance(mc, dict) else {}), **conf}
    location.update_json(CONFIG_FILE, change)
    board()._reload()


BOARD = None


def board():
    global BOARD
    if BOARD is None:
        BOARD = Board()
    return BOARD


if __name__ == "__main__":       # python3 status.py [section provider] : one fetch, printed
    cfg = load_config()
    pairs = [(sys.argv[1], sys.argv[2])] if len(sys.argv) > 2 else [(s, cfg[s].get("provider", "bunker")) for s in PROVIDERS]
    for sec, prov in pairs:
        try:
            print(f"{sec}/{prov}:", json.dumps(fetch(sec, prov, cfg))[:400])
        except Fail as e:
            print(f"{sec}/{prov}: FAIL {e}")
    MESH.stop()
