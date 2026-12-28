"""This machine's network, through NetworkManager (nmcli): for the settings page's NETWORK card, so Wi-Fi
can be picked and its password typed on the bunker's own screen (or from the app) with no keyboard or
desktop settings.

radio_web.py runs in the desktop user's session, where NetworkManager's polkit rules let the logged-in
user scan, connect and save networks without a password (checked with `nmcli general permissions`).

Connecting can take the bunker off the network the request came in on, so it runs in the background
and its outcome is kept in `job` for the next GET /network. Saved passwords are never sent back.

Setup hotspot (Watcher): when the bunker has had no network for HOTSPOT_GRACE_S (a new machine, or one
moved to another house) it opens its own Wi-Fi network, so a phone can join it and set the real Wi-Fi
from the app or a browser at http://10.42.0.1:8092/settings. It closes when a real network is back.
While it is up and nobody is joined to it, it steps aside every HOTSPOT_RETRY_S to look for a saved
network (a router that was only off for a while). hotspot.json (per machine, not in git) holds
{"enabled": true, "ssid": ..., "password": ...}; the defaults are below.

    python3 network.py            status
    python3 network.py scan       Wi-Fi networks in range
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time

from pathlib import Path

import platforms

NMCLI = "nmcli"
HERE = Path(__file__).resolve().parent
HOTSPOT_FILE = HERE / "hotspot.json"
HOTSPOT_CON = "Bunker-Setup-Hotspot"     # its NetworkManager profile
HOTSPOT_PASSWORD = "bunkerradio"         # default; change it in hotspot.json
HOTSPOT_ADDRESS = "10.42.0.1"           # NetworkManager's address for a shared (hotspot) connection
HOTSPOT_GRACE_S = 120                   # no network this long (a boot's autoconnect takes ~30 s) before it opens
HOTSPOT_RETRY_S = 300                   # with nobody joined, look for a saved network this often
WATCH_S = 15
_RUNTIME = platforms.runtime_dir()
SCAN_CACHE = _RUNTIME / "bunker-wifi-scan.json"     # the last scan: one Wi-Fi adapter can't scan while it is a hotspot
_job = {}                       # {"op", "target", "state": "running"|"ok"|"failed", "error", "t"}
_lock = threading.Lock()


class NetError(Exception):
    pass


def _split(line):
    """nmcli -t fields: ':' separated, with '\\:' for a colon inside a value."""
    out, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


def _nm(*args, timeout=20, check=True):
    try:
        r = subprocess.run([NMCLI, *args], capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise NetError("NetworkManager (nmcli) is not installed")
    except subprocess.TimeoutExpired:
        raise NetError("NetworkManager did not answer in time")
    if check and r.returncode:
        msg = (r.stderr or r.stdout).strip().splitlines()
        raise NetError(_friendly(msg[-1] if msg else f"nmcli failed ({r.returncode})"))
    return r.stdout


def _friendly(msg):
    m = msg.replace("Error: ", "").strip()
    low = m.lower()
    if "secrets were required" in low or "802-1x" in low or "psk" in low and "invalid" in low:
        return "wrong password"
    if "no network with ssid" in low:
        return "that network is not in range"
    if "not authorized" in low or "insufficient privileges" in low:
        return "not allowed: the bunker's desktop user must be logged in"
    return m


def _rows(out):
    return [_split(l) for l in out.splitlines() if l.strip()]


def _ip(device):
    try:
        out = _nm("-g", "IP4.ADDRESS", "device", "show", device, timeout=5)
    except NetError:
        return ""
    return out.split("|")[0].strip().split("/")[0]


def status():
    if platforms.SUPERVISED:        # somebody's own computer: the system's network settings, not ours
        return {"managed": "macOS" if platforms.IS_MAC else "Windows" if platforms.IS_WIN else "Linux"}
    devices = []
    for dev, typ, state, conn in _rows(_nm("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device")):
        if typ not in ("wifi", "ethernet"):
            continue
        d = {"device": dev, "type": typ, "state": state.split(" ")[0], "connection": conn,
             "hotspot": conn == HOTSPOT_CON}
        if d["state"] == "connected":
            d["ip"] = _ip(dev)
        if typ == "wifi" and d["state"] == "connected":
            for inuse, ssid, signal in _rows(_nm("-t", "-f", "IN-USE,SSID,SIGNAL", "device", "wifi", "list",
                                                 "ifname", dev, "--rescan", "no", check=False)):
                if inuse == "*":
                    d["ssid"], d["signal"] = ssid, int(signal or 0)
                    break
        devices.append(d)
    try:
        radio = _nm("radio", "wifi", timeout=5).strip() == "enabled"
    except NetError:
        radio = None
    try:
        conn = _nm("networking", "connectivity", timeout=10).strip()     # full | limited | portal | none
    except NetError:
        conn = "unknown"
    with _lock:
        job = dict(_job)
    cfg = hotspot_config()
    hs = {"enabled": cfg["enabled"], "ssid": cfg["ssid"], "password": cfg["password"], "active": hotspot_active(),
          "address": HOTSPOT_ADDRESS}
    return {"devices": devices, "wifi_on": radio, "connectivity": conn, "saved": saved_wifi(), "job": job or None,
            "hotspot": hs}


def saved_wifi():
    """Names of the saved Wi-Fi networks (their connection profiles)."""
    try:
        rows = _rows(_nm("-t", "-f", "NAME,TYPE", "connection", "show", timeout=10))
    except NetError:
        return []
    return [name for name, typ in rows if typ == "802-11-wireless" and name != HOTSPOT_CON]


def scan():
    """Wi-Fi networks in range, strongest first, one row per name. While the setup hotspot is up the
    adapter can't scan: the list from just before it opened."""
    if hotspot_active():
        try:
            return json.loads(SCAN_CACHE.read_text())
        except (OSError, ValueError):
            return []
    nets = _scan()
    try:
        SCAN_CACHE.write_text(json.dumps(nets))
    except OSError:
        pass
    return nets


def _scan():
    rows = _rows(_nm("-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "yes",
                     timeout=30))
    saved = set(saved_wifi())
    best = {}
    for inuse, ssid, signal, security in rows:
        if not ssid:
            continue        # hidden networks: typed by name instead
        n = {"ssid": ssid, "signal": int(signal or 0), "secure": bool(security.strip() and security != "--"),
             "security": security, "in_use": inuse == "*", "saved": ssid in saved}
        old = best.get(ssid)
        if not old or n["signal"] > old["signal"] or n["in_use"]:
            n["in_use"] = n["in_use"] or bool(old and old["in_use"])
            best[ssid] = n
    return sorted(best.values(), key=lambda n: (not n["in_use"], -n["signal"]))


def _wifi_device():
    for dev, typ, _state, _conn in _rows(_nm("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device")):
        if typ == "wifi":
            return dev
    raise NetError("no Wi-Fi adapter found")


def _run_job(op, target, fn):
    with _lock:
        if _job.get("state") == "running" and time.time() - _job.get("t", 0) < 120:
            raise NetError("busy: " + _job["op"] + " " + _job.get("target", ""))
        _job.clear()
        _job.update(op=op, target=target, state="running", error="", t=time.time())

    def work():
        try:
            fn()
            result = {"state": "ok"}
        except NetError as e:
            result = {"state": "failed", "error": str(e)}
        with _lock:
            _job.update(result, t=time.time())

    threading.Thread(target=work, daemon=True).start()
    return {"ok": True, "pending": True}


def act(req):
    """POST /network. Connecting runs in the background (see the module notes)."""
    op = req.get("op")
    if op == "connect":
        ssid = str(req.get("ssid") or "").strip()
        password = str(req.get("password") or "")
        if not ssid:
            raise NetError("pick a network")
        if password and not 8 <= len(password) <= 63:
            raise NetError("a Wi-Fi password is 8 to 63 characters")
        dev = _wifi_device()

        def connect():
            if hotspot_active():
                # one adapter: close the setup hotspot and look around before joining
                hotspot_stop()
                time.sleep(3)
                _nm("device", "wifi", "rescan", "ifname", dev, timeout=15, check=False)
                time.sleep(6)
            if not password and ssid in saved_wifi():
                _nm("connection", "up", "id", ssid, timeout=60)     # saved: its own password
                return
            if ssid in saved_wifi():
                _nm("connection", "delete", "id", ssid, timeout=15, check=False)    # replace the old password
            args = ["device", "wifi", "connect", ssid, "ifname", dev]
            if password:
                args += ["password", password]
            if req.get("hidden"):
                args += ["hidden", "yes"]
            try:
                _nm(*args, timeout=60)
            except NetError:
                # a failed attempt leaves a profile with the wrong password behind; drop it
                _nm("connection", "delete", "id", ssid, timeout=15, check=False)
                raise
        return _run_job("connect", ssid, connect)
    if op in ("up", "down"):
        dev = str(req.get("device") or "")
        known = {d for d, *_ in _rows(_nm("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"))}
        if dev not in known:
            raise NetError("unknown network device")
        return _run_job(op, dev, lambda: _nm("device", "connect" if op == "up" else "disconnect", dev, timeout=60))
    if op == "forget":
        ssid = str(req.get("ssid") or "")
        if ssid not in saved_wifi():
            raise NetError("not a saved network")
        _nm("connection", "delete", "id", ssid, timeout=15)
        return {"ok": True}
    if op == "hotspot":
        cfg = hotspot_config()
        if "enabled" in req:
            cfg["enabled"] = bool(req["enabled"])
        if req.get("password"):
            pw = str(req["password"])
            if not 8 <= len(pw) <= 63:
                raise NetError("a Wi-Fi password is 8 to 63 characters")
            cfg["password"] = pw
        if req.get("ssid"):
            cfg["ssid"] = str(req["ssid"]).strip()[:32]
        HOTSPOT_FILE.write_text(json.dumps(cfg, indent=1))
        if hotspot_active() and (not cfg["enabled"] or req.get("password") or req.get("ssid")):
            hotspot_stop()      # off, or to come back with the new name or password
        return {"ok": True}
    if op == "wifi":
        _nm("radio", "wifi", "on" if req.get("on") else "off", timeout=15)
        return {"ok": True}
    raise NetError("unknown request")


# ---------------------------------------------------------------- setup hotspot

def hotspot_config():
    try:
        c = json.loads(HOTSPOT_FILE.read_text())
    except (OSError, ValueError):
        c = {}
    name = ""
    try:
        name = Path(f"/sys/class/net/{_wifi_device()}/address").read_text().strip().replace(":", "")[-4:].upper()
    except (OSError, NetError):
        pass
    name = name or socket.gethostname().split(".")[0][-4:].upper()      # the Wi-Fi adapter's last 4 hex digits
    return {"enabled": bool(c.get("enabled", True)), "ssid": str(c.get("ssid") or f"BUNKER-RADIO-{name}")[:32],
            "password": str(c.get("password") or HOTSPOT_PASSWORD)}


def hotspot_active():
    try:
        out = _nm("-t", "-f", "NAME", "connection", "show", "--active", timeout=5)
    except NetError:
        return False
    return HOTSPOT_CON in out.splitlines()


def hotspot_start():
    cfg = hotspot_config()
    dev = _wifi_device()
    try:
        SCAN_CACHE.write_text(json.dumps(_scan()))      # for the settings page while it can't scan
    except (OSError, NetError):
        pass
    _nm("connection", "delete", "id", HOTSPOT_CON, timeout=15, check=False)
    _nm("device", "wifi", "hotspot", "ifname", dev, "con-name", HOTSPOT_CON, "ssid", cfg["ssid"],
        "password", cfg["password"], timeout=40)
    _nm("connection", "modify", HOTSPOT_CON, "connection.autoconnect", "no", timeout=10, check=False)
    print(f"network: setup hotspot {cfg['ssid']} on {dev} ({HOTSPOT_ADDRESS})", flush=True)


def hotspot_stop():
    _nm("connection", "down", "id", HOTSPOT_CON, timeout=20, check=False)
    print("network: setup hotspot closed", flush=True)


def _hotspot_clients(dev):
    try:
        r = subprocess.run(["iw", "dev", dev, "station", "dump"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    return r.stdout.count("Station ")


class Watcher:
    """Opens the setup hotspot when there's no network (see the module notes). One thread in radio_web."""

    def __init__(self):
        self.lost_since = None
        self.opened_at = 0.0

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                self.step()
            except Exception as e:      # never take the web bridge down
                print("network watcher:", repr(e), flush=True)
            time.sleep(WATCH_S)

    def step(self):
        rows = _rows(_nm("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"))
        wifi = [r for r in rows if r[1] == "wifi"]
        online = any(r[1] in ("wifi", "ethernet") and r[2].startswith("connected") and r[3] != HOTSPOT_CON
                     for r in rows)
        active = any(r[3] == HOTSPOT_CON for r in rows)
        now = time.monotonic()
        with _lock:
            busy = _job.get("state") == "running"
        if online:
            self.lost_since = None
            if active:
                hotspot_stop()          # wired came up beside it
            return
        if busy or not wifi:
            return
        if active:
            if not self.opened_at:
                self.opened_at = now    # already up when the bridge (re)started: give it its full time
            if not hotspot_config()["enabled"]:
                hotspot_stop()
            elif now - self.opened_at > HOTSPOT_RETRY_S and saved_wifi() and not _hotspot_clients(wifi[0][0]):
                # nobody is setting it up: give a saved network (its router back on) the chance to come back
                hotspot_stop()
                self.lost_since = now - HOTSPOT_GRACE_S + 60     # a minute to reconnect, then the hotspot again
            return
        self.lost_since = self.lost_since or now
        if now - self.lost_since >= HOTSPOT_GRACE_S and hotspot_config()["enabled"]:
            try:
                hotspot_start()
                self.opened_at = now
            except NetError as e:
                print("network: setup hotspot failed:", e, flush=True)
                self.lost_since = now       # try again after another grace period


if __name__ == "__main__":
    print(json.dumps(scan() if sys.argv[1:] == ["scan"] else status(), indent=1))
