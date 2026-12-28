#!/usr/bin/env python3
"""On-screen radio face: a small web bridge to radio.py.

Serves the tactical radio face (web/radio.html, drawn for the lower third of a
1920x1080 screen) and a console page (web/console.html) that puts the face in the
lower third and leaves the rest for other displays. The browser gets the radio's
state as Server-Sent Events and sends commands with POST /cmd; both go through
the radio's JSON control socket (127.0.0.1:8091), the same one the Stream Deck uses.

    GET  /            console page (face in the lower third)
    GET  /radio       the face alone, for an iframe or a window
    GET  /uconsole/install   installer for the uConsole remote:  curl -fsSL http://<bunker>:8092/uconsole/install | bash
    GET  /uconsole    the console for a ClockworkPi uConsole (1280x720, keyboard): a compact radio with
                      listening on that machine, and the radar, status, mesh, face and settings in tabs
    GET  /events      radio state, one JSON object per event
    GET  /audio       the received audio, raw PCM S16_LE mono 48 kHz (radio.py's tap on 127.0.0.1:8093);
                      /audio?codec=ulaw sends it as 8 kHz G.711 mu-law instead (64 kbit/s, for cellular),
                      squelched but before the speaker's volume and mute: for the iPhone/iPad app
    GET  /info        {"name", "audio": {...}}: what the companion app shows in its receiver list
    GET  /groups      preset groups (DMR presets: color code, slot, talkgroup, encryption type; never the key)
    GET  /dmr/messages   DMR texts the radio decoded, newest first: {"my_id", "messages": [...]}; ?limit=100
    POST /dmr/settings   {"my_id": 3112345}: this station's DMR ID (texts to it are flagged "to_me")
    POST /dmr/messages/clear   forget the stored texts
    GET  /status      bunker status board (upper right of the console; see status.py)
    GET  /status/data sections as JSON; ?power=..&weather=.. picks each section's provider
    GET  /update/check  is a newer version on GitHub? {"dev", "current", "latest", "behind", "changes", "error"}
    POST /update/run    start update.sh (pull, reinstall the user part); GET /update/status follows it
    GET  /web-version {"version"}: changes when an update changed the pages; open pages then reload (web/fresh.js)
    GET  /mesh/nodes  Meshtastic nodes with a position, for the scope; ?pick=usb|ble|mqtt (the tile's transport)
    GET  /mesh/log    the Meshtastic message log searched: ?q=words&ch=<channel>|direct&limit=200
    GET  /mesh/search the message search page (over the status board)
    GET  /mesh        the MESH tab: MeshCore (everything its companion apps do) and Meshtastic (to read)
    GET  /mesh/core?boot=&since=   the MeshCore node: what changed since that revision (meshcore_link.py), and
                      "local": is this the machine's own screen
    GET  /mesh/badge  {"on", "phase", "unread", "direct"}: unread MeshCore messages
    POST /mesh/core   {"cmd", "args"}: a MeshCore command (cmd_* in meshcore_helper.py); answers {"ok", "data"|"error"}
    POST /mesh/settings  {"network": "meshtastic"|"meshcore"} and/or {"on", "connect", "port", "host", "tcp_port"}
    GET  /mesh/meshtastic?pick=   one Meshtastic source's messages and nodes
    GET  /adsb        ADS-B radar scope (upper area of the console)
    GET  /adsb/settings  the settings page's ADS-B card, with every source tried now and its state
    POST /adsb/settings  {"source", "range_nm", "shared", "lan", "online_enabled", "online_auto", "radius_nm"}
    GET  /adsb/data   aircraft as JSON; ?src=auto|local|lan|online (see adsb.py)
    GET  /location    where this machine is (see location.py); the dialog is /location/page
    POST /location    {"op": "detect"} | {"op": "search", "text": ..} | {"op": "save", "lat", "lon", "name", "timezone"}
    GET  /status/settings   the status board's SET UP forms (secrets left out)
    POST /status/settings   {"section", "provider", "fields", "use"} or {"title"} (see status.save_settings)
    GET  /settings    the settings page (radio receiver, location, status sources, layout)
    GET  /sdr         which receiver the radio uses (sdr.json): {"source": "local"} or network host/port
    POST /sdr         {"source": "local"|"network", "host", "port"}: saved; a running radio restarts on it
    POST /sdr/test    {"host", "port"}: is an rtl_tcp server there? (a bunker radio mutes while asked)
    POST /layout      {"panels": [...]}: the console's upper displays
    GET  /layout      which displays fill the console's upper area (console.json "panels")
    POST /adsb/receiver  {"on": true|false}: with adsb.json "shared", lend the one dongle to ADS-B
                      (bunker-adsb.service) or give it back (rtl_tcp); refused while the radio uses it
    GET  /power       {"radio": "on"|"off"|"starting"|"stopping", "sdr": "on"|"off"|"missing"}
    GET  /screen      this machine's screen: {"on": true|false|null (can't tell)}; 404 where it can't be switched
    POST /screen      {"on": true|false}: switch it, as the deck's SCREEN key does; the radio plays on
    GET  /network     this machine's network (network.py): devices, Wi-Fi on/off, internet, saved Wi-Fi, last job
    GET  /network/wifi   Wi-Fi networks in range (a fresh scan, a few seconds)
    POST /network     {"op": "connect", "ssid", "password", "hidden"} | {"op": "up"|"down", "device"} |
                      {"op": "forget", "ssid"} | {"op": "wifi", "on"} | {"op": "hotspot", "enabled", "ssid", "password"};
                      connecting runs in the background. With no network for 2 minutes the bunker opens a
                      setup hotspot (network.Watcher): join it and use http://10.42.0.1:8092/settings
    GET  /osk.js      the on-screen keyboard the pages load (it shows only on this machine's own screen)
    GET  /monitor     the dual-band monitor on the second SDR (monitor.py): {"config": {...}, "status": {...}}
    POST /monitor     {"on", "freq", "mode", "name", "audio", "volume", "squelch"}, any of them: what it watches
    POST /cmd         {"cmd": ...} as deck.py sends them
    POST /presets     {"op": "save"|"delete"|"move"|"sort"|"group_new"|"group_rename"|
                       "group_delete"|"group_reset", ...}: preset editing (see plan.py)
                      {"op": "copy", "group", "indexes": [0, 3], "freqs": [..], "to_group"}: whole presets, DMR
                      keys included; answers {"ok", "copied", "skipped"}
    POST /power       {"on": true|false}: start or stop bunker-radio.service, as the deck's
                      RADIO key does (the dongle's USB power is switched on first if off)

Listens on 127.0.0.1:8092 (the kiosk browser runs on the same machine); set
BUNKER_WEB_BIND=0.0.0.0 to reach it from the LAN.
"""

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from array import array
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import adsb
import dmr_inbox
import location
import meshbot
import meshcontrol
import meshcore_link
import network
import plan
import platforms
import sdr_roles
import status
from plan import BANDS, MODES, load_groups

CONTROL = ("127.0.0.1", 8091)
AUDIO_TAP = ("127.0.0.1", 8093)
AUDIO_FORMAT = {"encoding": "s16le", "rate": 48_000, "channels": 1}
ULAW_DOWN = 6       # 48 kHz to 8 kHz for /audio?codec=ulaw


def _ulaw_table():
    """G.711 mu-law byte for every signed 16-bit sample (index = sample + 32768)."""
    t = bytearray(65536)
    for i in range(65536):
        s = i - 32768
        sign = 0x80 if s < 0 else 0
        m = min(abs(s), 32635) + 0x84
        exp = 7
        while exp > 0 and not m & (0x4000 >> (7 - exp)):
            exp -= 1
        t[i] = ~(sign | (exp << 4) | ((m >> (exp + 3)) & 0x0F)) & 0xFF
    return bytes(t)


ULAW = _ulaw_table()


class UlawDown:
    """48 kHz S16_LE in, 8 kHz mu-law out: each 6 samples averaged (a plain low-pass, enough for
    voice) and companded to one byte. About a twelfth of the full stream's data."""

    def __init__(self):
        self.rest = b""

    def __call__(self, chunk):
        data = self.rest + chunk
        n = len(data) // (2 * ULAW_DOWN) * (2 * ULAW_DOWN)
        self.rest = data[n:]
        a = array("h")
        a.frombytes(data[:n])
        return bytes(ULAW[sum(a[i:i + ULAW_DOWN]) // ULAW_DOWN + 32768] for i in range(0, len(a), ULAW_DOWN))
AUDIO_IDLE = 2.0        # with no audio this long (scanning, radio off), send a little silence: keeps the stream alive
BIND = os.environ.get("BUNKER_WEB_BIND", "127.0.0.1")
PORT = int(os.environ.get("BUNKER_WEB_PORT", "8092"))
WEB = Path(__file__).with_name("web")
PAGES = {"/": "console.html", "/console": "console.html", "/radio": "radio.html",
         "/adsb": "adsb.html", "/status": "status.html", "/location/page": "location.html",
         "/settings": "settings.html", "/mesh/search": "mesh-search.html", "/mesh": "mesh.html", "/uconsole": "uconsole.html"}
# the version of the pages, taken as this bridge starts: an update restarts it, and open pages then reload (web/fresh.js)
WEB_VERSION = hashlib.sha256(b"".join(p.name.encode() + p.read_bytes() for p in sorted(WEB.glob("*"))
                                      if p.suffix in (".html", ".js"))).hexdigest()[:12]
# the uConsole remote's launcher, handed out by /uconsole/install (curl ... | bash on the uConsole)
UCONSOLE = Path(__file__).with_name("deploy") / "uconsole"
UCONSOLE_FILES = {"bunker-remote.sh": UCONSOLE / "bunker-remote.sh",
                  "bunker-remote.desktop": UCONSOLE / "bunker-remote.desktop",
                  "bunker-radio.svg": UCONSOLE.parent / "launchers" / "bunker-radio.svg"}
SDR_FILE = Path(__file__).with_name("sdr.json")
TUNERS = {1: "E4000", 2: "FC0012", 3: "FC0013", 4: "FC2580", 5: "R820T", 6: "R828D"}
LAYOUT_FILE = Path(__file__).with_name("console.json")   # per machine: {"panels": ["/adsb", "/status"]}
PANELS = ("/adsb", "/status")
# what the face may ask the radio to do: everything the deck and the TFT can, no more
COMMANDS = {"band", "mode", "scan", "sq", "tune", "step", "step_size", "gain", "volume", "mute",
            "noise_filter", "filter_bw", "bias_t", "scope_tune", "preset", "scan_group", "skip", "lockout", "entry", "preset_add",
            "preset_remove", "seek"}
KEEPALIVE = 15.0
RADIO_SERVICE = "bunker-radio.service"
DASHCTL = "/usr/local/bin/dashctl"      # switches the dongle's USB power (the deck's SDR key)


def layout():
    """The console's upper displays, left to right: one or two of PANELS."""
    try:
        panels = json.loads(LAYOUT_FILE.read_text()).get("panels")
    except (OSError, ValueError, AttributeError):
        panels = None
    panels = [p for p in (panels if isinstance(panels, list) else []) if p in PANELS][:2]
    return {"panels": panels or list(PANELS)}


def sdr_get():
    try:
        d = json.loads(SDR_FILE.read_text())
    except (OSError, ValueError):
        d = {}
    return {"source": d.get("source") if d.get("source") in ("local", "network") else "local",
            "host": str(d.get("host") or ""), "port": int(d.get("port") or 1234)}


def _host_port(req):
    host = str(req.get("host") or "").strip()[:100]
    if not host or any(c in host for c in " /?#@"):
        raise ValueError("bad host")
    port = int(req.get("port") or 1234)
    if not 0 < port < 65536:
        raise ValueError("bad port")
    return host, port


def sdr_save(req):
    src = req.get("source")
    if src == "network":
        host, port = _host_port(req)
        d = {"source": "network", "host": host, "port": port}
    elif src == "local":
        old = sdr_get()
        d = {"source": "local", "host": old["host"], "port": old["port"]}     # remembered for next time
    else:
        raise ValueError("bad source")
    tmp = SDR_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(SDR_FILE)
    if platforms.service_active("radio"):
        platforms.service_restart("radio")
        return {"restarted": True}
    return {"restarted": False}


def sdr_test(req):
    """Connect, read rtl_tcp's 12-byte header, hang up."""
    host, port = _host_port(req)
    try:
        with socket.create_connection((host, port), timeout=4) as s:
            s.settimeout(6)
            hdr = b""
            while len(hdr) < 12:
                chunk = s.recv(12 - len(hdr))
                if not chunk:
                    break
                hdr += chunk
    except socket.timeout:
        return {"ok": False, "error": f"{host}:{port} did not answer"}
    except OSError as e:
        return {"ok": False, "error": f"{host}:{port}: {e.strerror or e}"}
    if hdr[:4] != b"RTL0":
        return {"ok": False, "error": f"{host}:{port} answered, but it is not an rtl_tcp server"}
    tuner = TUNERS.get(int.from_bytes(hdr[4:8], "big"), "unknown")
    gains = int.from_bytes(hdr[8:12], "big")
    return {"ok": True, "tuner": tuner, "gains": gains}


ADSB_SERVICE = "bunker-adsb.service"       # readsb, installed by the standalone installer
RTL_TCP_SERVICE = "rtl_tcp.service"


def _sys_active(unit):
    if platforms.SUPERVISED:
        return False
    r = _run("systemctl", "is-active", unit, timeout=5)
    return bool(r) and r.stdout.strip() in ("active", "activating")


def radio_has_dongle():
    return platforms.service_active("radio") and sdr_get()["source"] == "local"


def _monitor_let_go(timeout=4.0):
    """Ask monitor.py to close the second dongle for ADS-B, and wait until it has."""
    try:
        sdr_roles.MONITOR_YIELD.touch()
    except OSError:
        return
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = monitor_status()
        if not st.get("dongle"):
            return
        time.sleep(0.2)


def _monitor_resume():
    try:
        sdr_roles.MONITOR_YIELD.unlink()
    except OSError:
        pass


def adsb_receiver(on):
    """Start readsb on the dongle sdr_roles picks for ADS-B: a second one runs beside the radio
    (the dual-band monitor gives it up first, and takes it back after); this machine's only one is
    lent while the radio is off, and given back to rtl_tcp after."""
    if platforms.SUPERVISED:
        return {"ok": False, "error": "the ADS-B receiver (readsb) runs on Linux bunkers only: use ONLINE"}
    index, shared = sdr_roles.adsb_index()
    if on:
        if index is None:
            return {"ok": False, "error": "no SDR plugged in"}
        if shared and radio_has_dongle():
            return {"ok": False, "error": "the radio is using the SDR: turn the radio off first"}
        try:
            sdr_roles.write_adsb_env(index)
        except OSError as e:
            return {"ok": False, "error": f"could not note the ADS-B dongle: {e}"}
        if not shared:
            _monitor_let_go()
        if shared:
            _run("sudo", "-n", "/usr/bin/systemctl", "stop", RTL_TCP_SERVICE, timeout=20)
        elif _sys_active(ADSB_SERVICE):
            _run("sudo", "-n", "/usr/bin/systemctl", "stop", ADSB_SERVICE, timeout=20)   # onto the right dongle
        r = _run("sudo", "-n", "/usr/bin/systemctl", "start", ADSB_SERVICE, timeout=20)
        if not r or r.returncode:
            if shared and not radio_has_dongle():
                _run("sudo", "-n", "/usr/bin/systemctl", "start", RTL_TCP_SERVICE, timeout=20)
            _monitor_resume()
            return {"ok": False, "error": "could not start the ADS-B receiver (is readsb installed?)"}
        return {"ok": True, "dongle": index, "shared": shared}
    if _sys_active(ADSB_SERVICE):
        _run("sudo", "-n", "/usr/bin/systemctl", "stop", ADSB_SERVICE, timeout=20)
        if not radio_has_dongle():
            _run("sudo", "-n", "/usr/bin/systemctl", "start", RTL_TCP_SERVICE, timeout=20)
    _monitor_resume()
    return {"ok": True}


MONITOR_FILE = Path(__file__).with_name("monitor.json")
MONITOR_SERVICE = "bunker-monitor.service"


def monitor_config():
    try:
        c = json.loads(MONITOR_FILE.read_text())
        return c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return {}


def monitor_status():
    """monitor.py's state file; "STOPPED" when the service isn't writing it."""
    try:
        st = json.loads(sdr_roles.MONITOR_STATUS.read_text())
    except (OSError, ValueError):
        st = None
    if not isinstance(st, dict) or time.time() - st.get("t", 0) > 5:
        return {"state": "STOPPED", "msg": "the monitor service is not running", "dongle": "", "log": []}
    return st


def monitor_save(req):
    """Merge a change into monitor.json. Turning it on needs a channel."""
    c = monitor_config()
    if "freq" in req:
        freq = int(req["freq"])
        if not 500_000 <= freq <= 1_766_000_000:
            raise ValueError("frequency out of range")
        c["freq"] = freq
        c["name"] = ""      # a new channel's name comes with it, or none
    if "mode" in req:
        if req["mode"] not in MODES:
            raise ValueError("unknown mode")
        c["mode"] = req["mode"]
    if "name" in req:
        c["name"] = str(req["name"] or "")[:24]
    for k in ("on", "audio"):
        if k in req:
            c[k] = bool(req[k])
    if "volume" in req:
        c["volume"] = min(1.0, max(0.0, float(req["volume"])))
    if "squelch" in req:
        c["squelch"] = None if req["squelch"] is None else min(60.0, max(0.0, float(req["squelch"])))
    if c.get("on") and not c.get("freq"):
        raise ValueError("pick a channel to monitor first")
    tmp = MONITOR_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(c, indent=1))
    tmp.replace(MONITOR_FILE)
    if c.get("on"):
        platforms.service_start("monitor")     # in case it was stopped
    return c


_dongle_cache = [0.0, []]


def _dongles_now():
    """The dongles' serials, read again at most every 5 s (the scope asks every second)."""
    if time.monotonic() - _dongle_cache[0] > 5:
        _dongle_cache[:] = [time.monotonic(), sdr_roles.serials()]
    return _dongle_cache[1]


def adsb_explain(snap):
    """On a shared dongle, say why LOCAL has nothing, instead of 'no receiver running'."""
    if not adsb.FEEDS.cfg.get("shared"):
        return snap
    loc = snap["sources"]["local"]
    found = _dongles_now()
    index, shared = sdr_roles.adsb_index(found)
    snap["dongles"] = len(found)
    if not loc["ok"]:
        if index is None:
            loc["msg"] = "no SDR plugged in"
        elif shared and radio_has_dongle():
            loc["msg"] = "SDR in use by the radio"
        elif not _sys_active(ADSB_SERVICE):
            loc["msg"] = "pick LOCAL to use this machine's SDR" if shared else "pick LOCAL to start the second SDR"
        if snap["src"] == "local":
            snap["msg"] = loc["msg"]
    return snap


def layout_save(req):
    panels = [p for p in req.get("panels") or [] if p in PANELS][:2]
    if not panels:
        raise ValueError("pick at least one display")
    tmp = LAYOUT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"panels": panels}))
    tmp.replace(LAYOUT_FILE)


def send_reload():
    """Tell a running radio to reread the presets; it bumps groups_rev for the deck."""
    try:
        send_command({"cmd": "reload"})
    except OSError:
        pass                    # radio off: it reads them when it starts


def preset_op(req):
    """One edit to the presets; what it answers besides "ok"."""
    op, g = req.get("op"), req.get("group")
    idx = req.get("index")
    idx = None if idx is None else int(idx)
    out = {}
    if op == "save":
        copy = req.get("copy_of")
        plan.save_preset(g, idx, req.get("preset") or {}, req.get("to_group"), None if copy is None else int(copy))
    elif op == "copy":
        copied, skipped = plan.copy_presets(g, req.get("indexes"), req.get("to_group"), req.get("freqs"))
        out = {"copied": copied, "skipped": skipped}
    elif op == "delete":
        plan.delete_preset(g, idx)
    elif op == "move":
        plan.move_preset(g, idx, int(req.get("to", 0)))
    elif op == "sort":
        plan.sort_group(g, req.get("by", "freq"))
    elif op == "group_new":
        plan.new_group(g)
    elif op == "group_rename":
        plan.rename_group(g, req.get("name"))
    elif op == "group_delete":
        plan.delete_group(g)
    elif op == "group_reset":
        plan.reset_group(g)
    else:
        raise plan.PresetError("unknown operation")
    send_reload()
    return out


def _run(*args, timeout=20):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


# ---------------------------------------------------------------- updates from GitHub (install.sh)

HERE = Path(__file__).resolve().parent
UPDATE_UNIT = "bunker-radio-update"
UPDATE_LOG = platforms.runtime_dir() / "bunker-radio-update.log"
GIT_ENV = dict(os.environ, GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15",
               GIT_TERMINAL_PROMPT="0")


def _git(*args, timeout=20):
    try:
        r = subprocess.run(["git", "-C", str(HERE), *args], capture_output=True, text=True, timeout=timeout, env=GIT_ENV)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _commit(ref):
    line = _git("log", "-1", "--format=%h%x09%cs%x09%s", ref)
    if not line:
        return None
    h, d, subj = (line.split("\t") + ["", "", ""])[:3]
    return {"hash": h, "date": d, "subject": subj}


RELEASE_FILE = HERE / "release.json"      # an install from the public release (update_release.py)
_release_job = [None]                     # the running update_release.py


def _release_check():
    import update_release
    try:
        rel = update_release.info()
        new = update_release.latest(rel["repo"])
        behind, lines = (0, []) if new["hash"] == rel.get("commit") else update_release.changes(rel["repo"], rel["commit"])
    except Exception as e:
        return {"ok": False, "error": f"could not reach GitHub ({e.__class__.__name__})"}
    cur = {"hash": (rel.get("commit") or "")[:7], "date": rel.get("date") or "", "subject": rel.get("subject") or ""}
    return {"ok": True, "dev": False, "current": cur, "latest": dict(new, hash=new["hash"][:7]), "behind": behind,
            "ahead": 0, "changes": lines, "error": None}


def update_check():
    if RELEASE_FILE.exists():
        return _release_check()
    if not (HERE / ".git").exists():
        return {"ok": False, "error": "this copy was installed from a package, not from GitHub: run install.sh once in a terminal"}
    dev = _git("config", "--get", "bunker.dev") == "true"
    out = {"ok": True, "dev": dev, "current": _commit("HEAD"), "latest": None, "behind": 0, "changes": [], "error": None}
    if _git("fetch", "-q", "origin", "main", timeout=45) is None:
        out.update(ok=False, error="GitHub did not answer, or this machine's key is not in the repository's deploy keys")
        return out
    out["latest"] = _commit("origin/main")
    out["behind"] = int(_git("rev-list", "--count", "HEAD..origin/main") or 0)
    out["ahead"] = int(_git("rev-list", "--count", "origin/main..HEAD") or 0)
    log = _git("log", "--format=%cs  %s", "HEAD..origin/main", "-n", "30")
    out["changes"] = log.splitlines() if log else []
    return out


def update_running():
    if RELEASE_FILE.exists():
        p = _release_job[0]
        return bool(p and p.poll() is None)
    r = _run("systemctl", "--user", "is-active", UPDATE_UNIT + ".service", timeout=5)
    return bool(r) and r.stdout.strip() in ("active", "activating")


def update_run():
    if _git("config", "--get", "bunker.dev") == "true":
        return {"ok": False, "error": "this is the development machine: publish with git push"}
    if update_running():
        return {"ok": True, "already": True}
    if RELEASE_FILE.exists():
        log = open(UPDATE_LOG, "w")
        _release_job[0] = subprocess.Popen([sys.executable, "-u", str(HERE / "update_release.py")], cwd=str(HERE),
                                           stdout=log, stderr=subprocess.STDOUT)
        threading.Thread(target=_release_done, args=(_release_job[0], log), daemon=True).start()
        return {"ok": True}
    # its own unit: the update restarts this web service, and must outlive it
    cmd = f'bash "{HERE}/update.sh" > "{UPDATE_LOG}" 2>&1; echo "EXIT $?" >> "{UPDATE_LOG}"'
    UPDATE_LOG.write_text("")
    r = _run("systemd-run", "--user", "--collect", f"--unit={UPDATE_UNIT}", "bash", "-c", cmd, timeout=15)
    if not r or r.returncode:
        return {"ok": False, "error": "could not start the update" + (f": {r.stderr.strip()[:80]}" if r else "")}
    return {"ok": True}


def _release_done(p, log):
    code = p.wait()
    log.close()
    with open(UPDATE_LOG, "a") as f:
        f.write(f"EXIT {code}\n")


def update_status():
    try:
        text = UPDATE_LOG.read_text(errors="replace")
    except OSError:
        text = ""
    lines = text.splitlines()
    code = next((int(x[5:]) for x in reversed(lines) if x.startswith("EXIT ") and x[5:].strip().lstrip("-").isdigit()), None)
    return {"running": update_running() and code is None, "exit": code,
            "log": "\n".join(x for x in lines if not x.startswith("EXIT "))[-4000:],
            "needs_root": code == 10, "current": _commit("HEAD")}


class Power:
    """bunker-radio.service on and off from the face, the way the deck does it."""

    def __init__(self):
        self.busy = None        # "starting" / "stopping" while a switch runs
        self.lock = threading.Lock()

    def state(self):
        active = platforms.service_active("radio")
        sdr = "unknown"
        r = _run(DASHCTL, "status", timeout=5) if os.access(DASHCTL, os.X_OK) else None
        for line in (r.stdout.splitlines() if r else []):
            k, _, v = line.partition("=")
            if k == "sdr":
                sdr = v
        return {"radio": self.busy or ("on" if active else "off"), "sdr": sdr}

    def switch(self, on):
        with self.lock:
            if self.busy:
                return False
            self.busy = "starting" if on else "stopping"
        threading.Thread(target=self._switch, args=(on,), daemon=True).start()
        return True

    def _switch(self, on):
        try:
            if on:
                r = _run(DASHCTL, "status", timeout=5) if os.access(DASHCTL, os.X_OK) else None
                if r and "sdr=off" in r.stdout.split():
                    _run(DASHCTL, "sdr", "on", timeout=30)
                platforms.service_start("radio")
            else:
                platforms.service_stop("radio")
        finally:
            self.busy = None


POWER = Power()


class Screen:
    """This machine's screen on and off, through dashctl; the radio's TFT follows it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.dark = False           # the TFT was sent off, and something is watching for the screen's return

    @staticmethod
    def can():
        return os.access(DASHCTL, os.X_OK)

    @staticmethod
    def _state(r):
        words = r.stdout.split() if r else []
        return True if "screen=on" in words else False if "screen=off" in words else None

    def state(self):
        return self._state(_run(DASHCTL, "status", timeout=5))

    def set(self, on):
        with self.lock:
            now = self._state(_run(DASHCTL, "screen", "on" if on else "off", timeout=10))
            if now is None:
                now = self.state()
            if now is on:
                self._tft(on)
            if now is False and not self.dark:
                self.dark = True
                threading.Thread(target=self._until_on, daemon=True).start()
        return now

    def _tft(self, on):
        try:
            send_command({"cmd": "display", "on": on})
        except OSError:
            pass                    # the radio is off, and its TFT with it

    def _until_on(self):
        """The deck, a key press or the desktop may wake the screen as well: the TFT comes back with it."""
        while True:
            time.sleep(3)
            with self.lock:
                if self.state():
                    self.dark = False
                    return self._tft(True)


SCREEN = Screen()


def send_command(cmd):
    with socket.create_connection(CONTROL, timeout=2) as s:
        s.sendall((json.dumps(cmd) + "\n").encode())


def radio_state(until=None, wait=4):
    """What the radio says it is doing: the first state it sends, or the first that until(state) likes
    (after `wait` seconds, the last one). OSError when it isn't running."""
    end, last, buf = time.monotonic() + wait, None, b""
    with socket.create_connection(CONTROL, timeout=2) as s:
        s.settimeout(1)
        while time.monotonic() < end:
            try:
                chunk = s.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            *lines, buf = (buf + chunk).split(b"\n")
            for line in lines:
                last = json.loads(line)
                if until is None or until(last):
                    return last
    if last is None:
        raise OSError("no state from the radio")
    return last


class MeshOps:
    """What meshcontrol.py works the bunker with."""
    modes, limits = MODES, (500_000, 1_766_000_000)
    command, radio = staticmethod(send_command), staticmethod(radio_state)
    groups, texts, board = staticmethod(plan.load_groups), staticmethod(dmr_inbox.messages), staticmethod(status.board)
    power, has_screen = POWER.switch, staticmethod(Screen.can)

    @staticmethod
    def radio_states():
        """Each state the radio sends (None when it has been quiet), until it stops."""
        buf = b""
        try:
            with socket.create_connection(CONTROL, timeout=2) as s:
                while True:
                    try:
                        chunk = s.recv(65536)
                    except socket.timeout:
                        yield None
                        continue
                    if not chunk:
                        return
                    *lines, buf = (buf + chunk).split(b"\n")
                    for line in lines:
                        yield json.loads(line)
        except OSError:
            return

    @staticmethod
    def powered():
        return POWER.state()["radio"]

    @staticmethod
    def monitor(on):
        monitor_save({"on": on})

    @staticmethod
    def monitoring():
        return monitor_config(), monitor_status()

    @staticmethod
    def screen(on=None):
        return SCREEN.state() if on is None else SCREEN.set(on)

    monitor_state = staticmethod(monitor_status)

    @staticmethod
    def channel(freq, mode):
        """The name of the preset there, or "": the radio forgets it when it restarts."""
        return next((p.name for ps in plan.load_groups().values() for p in ps if (p.freq, p.mode) == (freq, mode)), "")


class Handler(BaseHTTPRequestHandler):
    server_version = "BunkerRadioWeb/1"

    def log_message(self, fmt, *args):     # quiet: the face polls nothing, but keep the journal clean
        pass

    def _reply(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass                # the browser went away (page closed or reloaded)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in PAGES:
            try:
                self._reply(200, (WEB / PAGES[path]).read_bytes(), "text/html; charset=utf-8")
            except OSError:
                self._reply(404, "missing page", "text/plain")
        elif path == "/uconsole/install":
            # the installer, told where this bunker is (the address the uConsole just reached it at)
            host = re.sub(r"[^A-Za-z0-9.:\[\]-]", "", self.headers.get("Host") or "")
            try:
                script = (UCONSOLE / "install.sh").read_text()
            except OSError:
                return self._reply(404, "missing installer", "text/plain")
            self._reply(200, script.replace('BUNKER="${BUNKER:-}"', f'BUNKER="{host}"', 1), "text/x-shellscript")
        elif path.startswith("/uconsole/files/") and path[16:] in UCONSOLE_FILES:
            try:
                self._reply(200, UCONSOLE_FILES[path[16:]].read_bytes(), "application/octet-stream")
            except OSError:
                self._reply(404, "missing file", "text/plain")
        elif path == "/groups":
            groups, custom = load_groups(keep_empty=True), plan.custom_groups()
            self._reply(200, json.dumps({
                "modes": MODES,
                "bands": [{"name": b.name, "mode": b.mode, "lo": b.lo, "hi": b.hi} for b in BANDS],
                "groups": [{"name": n, "custom": n in custom,
                            "presets": [{"freq": p.freq, "mode": p.mode, "name": p.name, "tone": p.tone, "skip": p.skip,
                                         **({"dmr": plan.public_dmr(p.dmr)} if p.dmr else {})}
                                        for p in groups[n]]} for n in sorted(groups)]}))
        elif path == "/dmr/messages":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                limit = max(1, min(500, int(q.get("limit", ["100"])[0])))
            except ValueError:
                limit = 100
            self._reply(200, json.dumps({"my_id": dmr_inbox.my_id(), "messages": dmr_inbox.messages(limit)}))
        elif path in ("/osk.js", "/qr.js"):
            try:
                self._reply(200, (WEB / path[1:]).read_bytes(), "text/javascript; charset=utf-8")
            except OSError:
                self._reply(404, "missing", "text/plain")
        elif path == "/fresh.js":
            try:
                self._reply(200, (WEB / "fresh.js").read_text(encoding="utf-8").replace("@VERSION@", WEB_VERSION), "text/javascript; charset=utf-8")
            except OSError:
                self._reply(404, "missing", "text/plain")
        elif path == "/web-version":
            self._reply(200, json.dumps({"version": WEB_VERSION}))
        elif path in ("/network", "/network/wifi"):
            try:
                out = network.status() if path == "/network" else {"networks": network.scan()}
                self._reply(200, json.dumps(out))
            except network.NetError as e:
                self._reply(503, json.dumps({"ok": False, "error": str(e)}))
        elif path == "/monitor":
            self._reply(200, json.dumps({"config": monitor_config(), "status": monitor_status()}))
        elif path == "/power":
            self._reply(200, json.dumps(POWER.state()))
        elif path == "/sdr":
            self._reply(200, json.dumps(sdr_get()))
        elif path == "/location":
            self._reply(200, json.dumps(location.get()))
        elif path == "/status/settings":
            self._reply(200, json.dumps(status.settings_view()))
        elif path == "/layout":
            self._reply(200, json.dumps(layout()))
        elif path == "/adsb/map.json":         # built by deploy/build_map.py; map-local.json around this machine's location
            try:
                local = WEB / "map-local.json"
                self._reply(200, (local if local.exists() else WEB / "map.json").read_bytes())
            except OSError:
                self._reply(404, '{"error":"no map; run deploy/build_map.py"}')
        elif path == "/update/check":
            self._reply(200, json.dumps(update_check()))
        elif path == "/update/status":
            self._reply(200, json.dumps(update_status()))
        elif path == "/mesh/nodes":
            q = dict(urllib.parse.parse_qsl(self.path.partition("?")[2]))
            self._reply(200, json.dumps(status.board().mesh_nodes(q.get("pick", "")), separators=(",", ":")))
        elif path == "/mesh/meshtastic":
            q = dict(urllib.parse.parse_qsl(self.path.partition("?")[2]))
            self._reply(200, json.dumps(status.board().meshtastic(q.get("pick", "")), separators=(",", ":")))
        elif path == "/screen":
            if SCREEN.can():
                self._reply(200, json.dumps({"on": SCREEN.state()}))
            else:
                self._reply(404, '{"error":"this machine\'s screen can\'t be switched"}')
        elif path == "/mesh/badge":
            self._reply(200, json.dumps(meshcore_link.LINK.badge()))
        elif path == "/mesh/core":
            q = dict(urllib.parse.parse_qsl(self.path.partition("?")[2]))
            since = int(q["since"]) if q.get("since", "").isdigit() else 0
            out = meshcore_link.LINK.state(q.get("boot", ""), since)
            out.update(local=self._own_screen(), tab=status.board().cfg["meshtastic"].get("tab"))
            self._reply(200, json.dumps(out, ensure_ascii=False, separators=(",", ":")))
        elif path == "/mesh/log":
            q = dict(urllib.parse.parse_qsl(self.path.partition("?")[2]))
            try:
                limit = int(q.get("limit") or 200)
            except ValueError:
                limit = 200
            self._reply(200, json.dumps(status.mesh_search(q.get("q", ""), q.get("ch", ""), limit),
                                        ensure_ascii=False, separators=(",", ":")))
        elif path == "/status/data":
            q = dict(urllib.parse.parse_qsl(self.path.partition("?")[2]))
            self._reply(200, json.dumps(status.board().snapshot(q), separators=(",", ":")))
        elif path == "/adsb/settings":
            out = adsb.settings_view()
            for name in adsb.ORDER:                 # each source tried now, so the page says why one is down
                adsb.FEEDS.poll(name)
            snap = adsb_explain(adsb.FEEDS.snapshot("auto"))
            out.update(sources=snap["sources"], auto_pick=snap["src"], dongles=snap.get("dongles", len(_dongles_now())),
                       adsb_running=_sys_active(ADSB_SERVICE))
            self._reply(200, json.dumps(out))
        elif path == "/adsb/data":
            q = dict(kv.split("=", 1) for kv in self.path.partition("?")[2].split("&") if "=" in kv)
            snap = adsb_explain(adsb.FEEDS.snapshot(q.get("src", "auto")))
            snap["shared"] = bool(adsb.FEEDS.cfg.get("shared"))
            self._reply(200, json.dumps(snap, separators=(",", ":")))
        elif path == "/events":
            self._events()
        elif path == "/audio":
            self._audio()
        elif path == "/info":
            self._reply(200, json.dumps({"name": socket.gethostname(), "audio": AUDIO_FORMAT, "codecs": ["s16le", "ulaw"]}))
        else:
            self._reply(404, "not found", "text/plain")

    def _same_site(self):
        """Not a page of some other site in this browser asking (apps send no Origin)."""
        origin = self.headers.get("Origin")
        return not origin or urllib.parse.urlparse(origin).netloc == (self.headers.get("Host") or "")

    def _own_screen(self):
        """Asked from this machine itself, by its own name for itself."""
        host = (urllib.parse.urlparse("//" + (self.headers.get("Host") or "")).hostname or "").lower()
        return self.client_address[0] in ("127.0.0.1", "::1") and host in ("127.0.0.1", "localhost", "::1") and self._same_site()

    def _body(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(min(n, 8192)))
        if not isinstance(body, dict):
            raise ValueError
        return body

    def do_POST(self):
        if self.path == "/presets":
            try:
                return self._reply(200, json.dumps({"ok": True, **preset_op(self._body())}))
            except plan.PresetError as e:
                return self._reply(400, json.dumps({"ok": False, "error": str(e)}))
            except (ValueError, TypeError, json.JSONDecodeError):
                return self._reply(400, '{"ok":false,"error":"bad request"}')
        if self.path in ("/mesh/core", "/mesh/settings"):
            if not self._same_site():
                return self._reply(403, '{"ok":false,"error":"not from another site"}')
            try:
                req = self._body()
                if self.path == "/mesh/settings":
                    status.save_mesh(req)
                    return self._reply(200, '{"ok":true}')
                data = meshcore_link.LINK.request(str(req.get("cmd")), req.get("args") or {}, self._own_screen())
                return self._reply(200, json.dumps({"ok": True, "data": data}, ensure_ascii=False))
            except (meshcore_link.LinkError, status.SettingsError) as e:
                return self._reply(409, json.dumps({"ok": False, "error": str(e)}))
            except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
                return self._reply(400, '{"ok":false,"error":"bad request"}')
        if self.path == "/screen":
            if not self._same_site():
                return self._reply(403, '{"ok":false,"error":"not from another site"}')
            if not SCREEN.can():
                return self._reply(404, '{"ok":false,"error":"this machine\'s screen can\'t be switched"}')
            try:
                want = self._body().get("on")
            except (ValueError, json.JSONDecodeError):
                want = None
            if not isinstance(want, bool):
                return self._reply(400, '{"ok":false,"error":"bad request"}')
            now = SCREEN.set(want)
            out = {"ok": now is want, "on": now}
            if now is not want:
                out["error"] = "the screen did not switch"
            return self._reply(200 if out["ok"] else 409, json.dumps(out))
        if self.path == "/dmr/settings":
            try:
                dmr_inbox.set_my_id(self._body().get("my_id"))
            except (ValueError, TypeError, AttributeError) as e:
                return self._reply(400, json.dumps({"ok": False, "error": str(e) or "bad request"}))
            return self._reply(200, json.dumps({"ok": True, "my_id": dmr_inbox.my_id()}))
        if self.path == "/dmr/messages/clear":
            dmr_inbox.clear()
            return self._reply(200, '{"ok":true}')
        if self.path == "/update/run":
            out = update_run()
            return self._reply(200 if out["ok"] else 409, json.dumps(out))
        if self.path == "/adsb/settings":
            try:
                adsb.save_settings(self._body())
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self._reply(400, json.dumps({"ok": False, "error": str(e) or "bad request"}))
            return self._reply(200, '{"ok":true}')
        if self.path == "/network":
            try:
                out = network.act(self._body())
            except network.NetError as e:
                return self._reply(409, json.dumps({"ok": False, "error": str(e)}))
            except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
                return self._reply(400, '{"ok":false,"error":"bad request"}')
            return self._reply(200, json.dumps(out))
        if self.path == "/monitor":
            try:
                cfg = monitor_save(self._body())
            except (ValueError, TypeError, AttributeError, json.JSONDecodeError) as e:
                return self._reply(400, json.dumps({"ok": False, "error": str(e) or "bad request"}))
            return self._reply(200, json.dumps({"ok": True, "config": cfg}))
        if self.path == "/adsb/receiver":
            try:
                out = adsb_receiver(bool(self._body().get("on")))
            except (ValueError, json.JSONDecodeError):
                return self._reply(400, '{"ok":false,"error":"bad request"}')
            return self._reply(200 if out["ok"] else 409, json.dumps(out))
        if self.path in ("/sdr", "/sdr/test", "/layout"):
            try:
                req = self._body()
                if self.path == "/sdr":
                    out = {"ok": True, **sdr_save(req)}
                elif self.path == "/sdr/test":
                    out = sdr_test(req)
                else:
                    layout_save(req)
                    out = {"ok": True}
                return self._reply(200, json.dumps(out))
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self._reply(400, json.dumps({"ok": False, "error": str(e) or "bad request"}))
        if self.path == "/location":
            try:
                req = self._body()
                op = req.get("op")
                if op == "detect":
                    out = location.detect()
                elif op == "search":
                    out = {"results": location.search(req.get("text"))}
                elif op == "save":
                    out = location.save(req.get("lat"), req.get("lon"), req.get("name"), req.get("timezone") or "",
                                        source=req.get("source") if req.get("source") in ("detected", "search") else "manual")
                else:
                    return self._reply(400, '{"ok":false,"error":"unknown operation"}')
                return self._reply(200, json.dumps({"ok": True, **out}))
            except location.LocationError as e:
                return self._reply(400, json.dumps({"ok": False, "error": str(e)}))
            except (ValueError, json.JSONDecodeError):
                return self._reply(400, '{"ok":false,"error":"bad request"}')
        if self.path == "/status/settings":
            try:
                status.save_settings(self._body())
                return self._reply(200, '{"ok":true}')
            except status.SettingsError as e:
                return self._reply(400, json.dumps({"ok": False, "error": str(e)}))
            except (ValueError, TypeError, json.JSONDecodeError):
                return self._reply(400, '{"ok":false,"error":"bad request"}')
        if self.path == "/power":
            try:
                ok = POWER.switch(bool(self._body().get("on")))
            except (ValueError, json.JSONDecodeError):
                return self._reply(400, '{"ok":false,"error":"bad request"}')
            return self._reply(200 if ok else 409, json.dumps({"ok": ok}))
        if self.path != "/cmd":
            return self._reply(404, "not found", "text/plain")
        try:
            n = int(self.headers.get("Content-Length", 0))
            cmd = json.loads(self.rfile.read(min(n, 4096)))
            if not isinstance(cmd, dict) or cmd.get("cmd") not in COMMANDS:
                return self._reply(400, '{"ok":false,"error":"unknown command"}')
            send_command(cmd)
            self._reply(200, '{"ok":true}')
        except (ValueError, json.JSONDecodeError):
            self._reply(400, '{"ok":false,"error":"bad request"}')
        except OSError:
            self._reply(503, '{"ok":false,"error":"radio not running"}')

    def _events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            while True:
                try:
                    with socket.create_connection(CONTROL, timeout=KEEPALIVE) as s:
                        self.wfile.write(b'data: {"_link":"up"}\n\n')
                        self.wfile.flush()
                        buf = b""
                        while True:
                            try:
                                chunk = s.recv(65536)
                            except socket.timeout:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                                continue
                            if not chunk:
                                break
                            buf += chunk
                            *lines, buf = buf.split(b"\n")
                            if lines:
                                # only the newest state matters; skip any backlog
                                self.wfile.write(b"data: " + lines[-1] + b"\n\n")
                                self.wfile.flush()
                except OSError as e:
                    if isinstance(e, (BrokenPipeError, ConnectionResetError)) and not self._alive():
                        return
                self.wfile.write(b'data: {"_link":"down"}\n\n')
                self.wfile.flush()
                time.sleep(2)
        except (BrokenPipeError, ConnectionResetError):
            return      # the browser went away

    def _audio(self):
        query = urllib.parse.parse_qs(self.path.partition("?")[2])
        if query.get("codec") == ["ulaw"]:
            enc, fmt = UlawDown(), "ulaw;rate=8000;channels=1"
        else:
            enc, fmt = (lambda b: b), "s16le;rate=48000;channels=1"
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("X-Audio-Format", fmt)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        silence = bytes(AUDIO_FORMAT["rate"] // 50 * 2)       # 20 ms
        try:
            while True:
                try:
                    with socket.create_connection(AUDIO_TAP, timeout=AUDIO_IDLE) as s:
                        while True:
                            try:
                                chunk = s.recv(65536)
                            except socket.timeout:
                                self.wfile.write(enc(silence))
                                self.wfile.flush()
                                continue
                            if not chunk:
                                break
                            self.wfile.write(enc(chunk))
                            self.wfile.flush()
                except OSError as e:
                    if isinstance(e, (BrokenPipeError, ConnectionResetError)) and not self._alive_audio(enc(silence)):
                        return
                self.wfile.write(enc(silence))  # radio off or restarting: wait for it
                self.wfile.flush()
                time.sleep(AUDIO_IDLE)
        except (BrokenPipeError, ConnectionResetError):
            return      # the app went away

    def _alive_audio(self, silence):
        try:
            self.wfile.write(silence)
            self.wfile.flush()
            return True
        except OSError:
            return False

    def _alive(self):
        try:
            self.wfile.write(b": ping\n\n")
            self.wfile.flush()
            return True
        except OSError:
            return False


def _restart_watch():
    """Installs from the release: update_release.py leaves a flag; let the radio and the monitor go and exit, and
    launcher.py starts this again with the new code."""
    flag = platforms.runtime_dir() / "bunker-restart"
    flag.unlink(missing_ok=True)
    while True:
        time.sleep(2)
        if flag.exists():
            flag.unlink(missing_ok=True)
            print("restarting for an update", flush=True)
            time.sleep(1)       # the update page reads the end of the log first
            platforms.SUPERVISOR.stop_all()
            os._exit(3)


def main():
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    if BIND != "127.0.0.1" and not platforms.SUPERVISED:     # only a bridge a phone can reach is worth a setup hotspot
        network.Watcher().start()
    if platforms.SUPERVISED:            # an install from the release: this process runs the radio and the monitor itself
        platforms.SUPERVISOR.start("radio")
        if monitor_config().get("on"):
            platforms.SUPERVISOR.start("monitor")
        if BIND != "127.0.0.1":
            platforms.announce(PORT)
    srv.daemon_threads = True
    if platforms.SUPERVISED:
        threading.Thread(target=_restart_watch, daemon=True).start()
    meshcore_link.LINK.bot = lambda what, ask: meshbot.answer(what, ask, status.board)
    meshcore_link.LINK.alerts = meshbot.Alerts(meshcore_link.LINK, status.board, meshcore_link.DATA / "meshbot.json", MeshOps)
    meshcore_link.LINK.alerts.start()
    meshcore_link.LINK.control = meshcontrol.Control(MeshOps, meshcore_link.DATA / "meshbot-control.json")
    meshcore_link.LINK.apply(status.load_config())      # a MeshCore node is listened to all the time, not only while a page is open
    location.first_start()      # a machine with no position yet finds one
    print(f"radio face on http://{BIND}:{PORT}/", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
