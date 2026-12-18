"""Where this machine is: the home position the ADS-B scope, the weather and the radar map
are centred on. Served by radio_web.py as /location (the dialog is web/location.html).

The position lives in adsb.json "home" ({"lat", "lon", "name", "source"}); the time zone
found with it goes to status.json "timezone" (the status board's clock). Three ways to set it:

  detect   from this connection's public IP address (ipapi.co, then ipinfo.io): the town
           the internet provider is in, so a few km off at best
  search   a town, city or postal code (Open-Meteo's geocoding, keyless)
  manual   latitude and longitude, e.g. read off a map

A machine with no position yet (adsb.json "home": null) detects one by itself on start.
After a change the radar's background map is rebuilt around the new position into
web/map-local.json (deploy/build_map.py, a minute or two, in the background).

Only the standard library.
"""

import json
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import platforms

HERE = Path(__file__).resolve().parent
ADSB_FILE = HERE / "adsb.json"
STATUS_FILE = HERE / "status.json"
MAP_LOCAL = HERE / "web" / "map-local.json"
MAP_LOG = Path("/tmp") / f"bunker-radio-map-{Path.home().name}.log"
UA = "bunker-radio-location/1"
TIMEOUT = 8
LOCK_FILE = HERE / ".settings.lock"     # status.py writes status.json too


class LocationError(Exception):
    pass


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read(1_000_000))
    except (OSError, ValueError) as e:
        raise LocationError(f"no answer from {urllib.parse.urlsplit(url).hostname}") from e


def _read(path):
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise LocationError(f"{path.name} is not valid JSON") from e


def _write(path, d):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(path)


def _locked():
    return platforms.locked(LOCK_FILE)      # fcntl on Linux/Mac, msvcrt on Windows


def update_json(path, change):
    """Read a settings file, let change(dict) edit it, write it back; one writer at a time."""
    with _locked():
        d = _read(path)
        change(d)
        _write(path, d)


def _valid(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        raise LocationError("latitude and longitude must be numbers") from None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        raise LocationError("that is not a position on Earth")
    return round(lat, 5), round(lon, 5)


# ---------------------------------------------------------------- the three ways

def detect():
    """Approximate position from the public IP address."""
    errors = []
    try:
        d = _get("https://ipapi.co/json/")
        if d.get("latitude") is not None:
            name = ", ".join(x for x in (d.get("city"), d.get("region"), d.get("country_name")) if x)
            return {"lat": d["latitude"], "lon": d["longitude"], "name": name, "timezone": d.get("timezone") or ""}
        errors.append("ipapi.co: " + str(d.get("reason") or "no position"))
    except LocationError as e:
        errors.append(str(e))
    try:
        d = _get("https://ipinfo.io/json")
        lat, _, lon = str(d.get("loc") or "").partition(",")
        if lat and lon:
            name = ", ".join(x for x in (d.get("city"), d.get("region"), d.get("country")) if x)
            return {"lat": float(lat), "lon": float(lon), "name": name, "timezone": d.get("timezone") or ""}
        errors.append("ipinfo.io: no position")
    except LocationError as e:
        errors.append(str(e))
    raise LocationError("; ".join(errors))


def search(text):
    """Places matching a town, city or postal code, best first."""
    text = str(text or "").strip()[:80]
    if len(text) < 2:
        raise LocationError("type at least two letters")
    d = _get("https://geocoding-api.open-meteo.com/v1/search?" +
             urllib.parse.urlencode({"name": text, "count": 8, "language": "en", "format": "json"}))
    out = []
    for r in d.get("results") or []:
        name = ", ".join(x for x in (r.get("name"), r.get("admin1"), r.get("country")) if x)
        out.append({"lat": r["latitude"], "lon": r["longitude"], "name": name, "timezone": r.get("timezone") or ""})
    return out


# ---------------------------------------------------------------- reading and saving

def get():
    adsb = _read(ADSB_FILE)
    h = adsb.get("home")
    status = _read(STATUS_FILE)
    out = {"set": bool(h), "timezone": status.get("timezone") or "", "map": MAP.state()}
    if h:
        out.update(lat=h.get("lat"), lon=h.get("lon"), name=h.get("name") or "", source=h.get("source") or "manual")
    return out


def save(lat, lon, name="", timezone="", source="manual", rebuild_map=True):
    lat, lon = _valid(lat, lon)
    name = str(name or "").strip()[:80] or f"{lat:.4f}, {lon:.4f}"
    update_json(ADSB_FILE, lambda d: d.update(home={"lat": lat, "lon": lon, "name": name, "source": source}))
    if timezone and _valid_tz(timezone):
        update_json(STATUS_FILE, lambda d: d.update(timezone=timezone))
    if rebuild_map:
        MAP.build(lat, lon)
    return get()


def _valid_tz(tz):
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- the radar's background map

class MapBuilder:
    def __init__(self):
        self.proc = None
        self.failed = False

    def state(self):
        if self.proc and self.proc.poll() is None:
            return "building"
        if self.proc:
            self.failed = self.proc.returncode != 0
            self.proc = None
        return "failed" if self.failed else "ok" if MAP_LOCAL.exists() else "packaged"

    def build(self, lat, lon):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        try:
            log = open(MAP_LOG, "w")
            self.proc = subprocess.Popen(
                [sys.executable, "-u", str(HERE / "deploy" / "build_map.py"), "--lat", str(lat), "--lon", str(lon),
                 "--out", str(MAP_LOCAL)], stdout=log, stderr=subprocess.STDOUT, cwd=str(HERE))
            self.failed = False
        except OSError:
            self.failed = True


MAP = MapBuilder()


def first_start():
    """No position yet (no adsb.json, or no "home" in it): find one from the IP address. Every 30 s at first
    (the network may still be coming up after boot), then every 10 min for as long as it takes, so a
    machine started offline still gets one."""
    def run():
        for attempt in range(10 ** 6):
            try:
                if _read(ADSB_FILE).get("home"):
                    return
                d = detect()
                save(d["lat"], d["lon"], d["name"], d["timezone"], source="detected")
                print(f"location: detected {d['name']} ({d['lat']}, {d['lon']})", flush=True)
                return
            except LocationError as e:
                if attempt < 10 or attempt % 6 == 0:
                    print("location: detect failed:", e, flush=True)
            time.sleep(30 if attempt < 10 else 600)
    threading.Thread(target=run, daemon=True).start()

