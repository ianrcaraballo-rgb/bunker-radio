"""The bridge's side of MeshCore: keeps meshcore_helper.py running while it is turned on, holds
what it reports and passes commands to it (see the helper for both).

    LINK.apply(cfg)            start, stop or restart it to match status.json's meshtastic.meshcore
                               {"on": true, "connect": "usb"|"tcp", "port": "", "host": "", "tcp_port": 5000}
    LINK.state(boot, since)    the parts that changed after that revision, for the pages' polling
    LINK.call(cmd, args)       run a command and wait for its answer
    LINK.tile(), LINK.nodes()  the status board's tile and the radar's nodes, as the Meshtastic sources give them

Only the standard library here; the helper needs the `meshcore` package.
"""

import importlib.util
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
HELPER = HERE / "meshcore_helper.py"
VENV_PY = HERE / "venv-status" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
DATA = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "bunker-radio"
DEFAULTS = {"on": False, "connect": "usb", "port": "", "host": "", "tcp_port": 5000}
WINDOW_MIN = 15
# answered only to this machine's own screen: the bridge has no login, and these hand over (or erase)
# the node's identity or a private channel
LOCAL_ONLY = {"export_key", "import_key", "factory_reset", "set_pin"}
SLOW = 100                  # seconds a command may take: some wait for a far node to answer


class LinkError(Exception):
    pass


def python():
    """A Python with the meshcore package, or None."""
    for lib in (HERE / "venv-status").glob("lib/python3*/site-packages/meshcore"):
        if lib.is_dir() and VENV_PY.exists():
            return str(VENV_PY)
    if (HERE / "venv-status" / "Lib" / "site-packages" / "meshcore").is_dir():
        return str(VENV_PY)
    return sys.executable if importlib.util.find_spec("meshcore") else None


class Link:
    def __init__(self):
        self.lock = threading.RLock()
        self.conf, self.avoid = dict(DEFAULTS), []
        self.proc, self.run = None, 0
        self.boot = secrets.token_hex(4)
        self.rev, self.parts, self.revs = 0, {}, {}
        self.waiting, self.next_id = {}, 0

    # ---- the process

    def apply(self, cfg):
        m = cfg.get("meshtastic") or {}
        conf = {**DEFAULTS, **(m.get("meshcore") or {})}
        avoid = [x for x in [(m.get("usb") or {}).get("port")] if x]
        with self.lock:
            if (conf, avoid) == (self.conf, self.avoid) and (self.proc is not None) == bool(conf["on"]):
                return
            self.conf, self.avoid = conf, avoid
            self.run += 1
            self._stop()
            if conf["on"]:
                threading.Thread(target=self._keep, args=(self.run,), daemon=True).start()
            else:
                self._part("link", {"phase": "off", "error": "", "port": "", "since": round(time.time())})

    def _stop(self):
        proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            try:
                proc.stdin.close()          # it lets the port go and ends
                proc.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()

    def _keep(self, run):
        """Keep the helper up for as long as this start of it is the current one."""
        while True:
            py = python()
            with self.lock:
                if run != self.run:
                    return
                if not py:
                    self._part("link", {"phase": "error", "error": "the MeshCore package is not installed", "port": "",
                                        "since": round(time.time())})
                else:
                    conf = dict(self.conf, avoid=self.avoid, data=str(DATA))
                    self.proc = proc = subprocess.Popen(
                        [py, str(HELPER), json.dumps(conf)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if py:
                for line in proc.stdout:
                    try:
                        self._line(json.loads(line))
                    except ValueError:
                        continue
                proc.wait()
                with self.lock:
                    for w in self.waiting.values():
                        w["reply"] = {"ok": False, "error": "the MeshCore service stopped"}
                        w["done"].set()
                    self.waiting.clear()
                    if run != self.run:
                        return
                    self._part("link", {"phase": "error", "error": "restarting", "port": "", "since": round(time.time())})
            time.sleep(5 if py else 30)

    def _line(self, d):
        with self.lock:
            if "part" in d:
                self._part(d["part"], d["data"])
            elif d.get("id") in self.waiting:
                w = self.waiting.pop(d["id"])
                w["reply"] = d
                w["done"].set()

    def _part(self, name, data):
        self.rev += 1
        self.parts[name], self.revs[name] = data, self.rev

    # ---- what the pages use

    def state(self, boot="", since=0):
        with self.lock:
            if boot != self.boot:
                since = 0
            parts = {n: d for n, d in self.parts.items() if self.revs[n] > since}
            return {"boot": self.boot, "rev": self.rev, "on": bool(self.conf["on"]), "installed": bool(self.proc or python()),
                    "conf": {k: self.conf[k] for k in DEFAULTS}, "parts": parts}

    def badge(self):
        with self.lock:
            convs = self.parts.get("convs") or {}
            return {"on": bool(self.conf["on"]), "phase": (self.parts.get("link") or {}).get("phase", "off"),
                    # what notifies, by each chat's setting; "all" counts every message not read
                    "unread": sum(c["ping"] for c in convs.values()), "all": sum(c["unread"] for c in convs.values()),
                    "direct": sum(c["ping"] for k, c in convs.items() if k.startswith("dm:"))}

    def call(self, cmd, args=None, timeout=SLOW):
        with self.lock:
            proc = self.proc
            if not proc or proc.poll() is not None:
                raise LinkError("MeshCore is off" if not self.conf["on"] else "the MeshCore service is starting")
            self.next_id += 1
            i = self.next_id
            w = self.waiting[i] = {"done": threading.Event(), "reply": None}
            try:
                proc.stdin.write(json.dumps({"id": i, "cmd": cmd, "args": args or {}}) + "\n")
                proc.stdin.flush()
            except (OSError, ValueError):
                self.waiting.pop(i, None)
                raise LinkError("the MeshCore service is restarting") from None
        if not w["done"].wait(timeout):
            with self.lock:
                self.waiting.pop(i, None)
            raise LinkError("no answer")
        if not w["reply"].get("ok"):
            raise LinkError(w["reply"].get("error") or "failed")
        return w["reply"].get("data")

    def request(self, cmd, args, local):
        """A page's command, held to what that page may ask."""
        if not isinstance(args, dict):
            raise LinkError("bad request")
        if cmd in LOCAL_ONLY and not local:
            raise LinkError("only from the bunker's own screen")
        if cmd == "channel_secret" and not local:
            with self.lock:
                ch = next((c for c in self.parts.get("channels") or [] if c["idx"] == args.get("idx")), None)
            if not ch or ch["kind"] == "private":
                raise LinkError("a private channel's key is shown only on the bunker's own screen")
        return self.call(cmd, args)

    # ---- the status board and the radar

    def _online(self):
        with self.lock:
            link, p = self.parts.get("link") or {}, dict(self.parts)
            on = self.conf["on"]
        if not on:
            raise LinkError("connect it in the MESH tab")
        if link.get("phase") != "online" and not p.get("contacts"):
            raise LinkError(link.get("error") or "connecting...")
        return link, p

    def tile(self):
        link, p = self._online()
        now, contacts, dev = time.time(), p.get("contacts") or [], p.get("device") or {}
        names = [c["name"] for c in p.get("channels") or []]
        msgs = []
        for m in self.call("recent", {"limit": 40}, 10):
            msgs.append({"sender": m["who"] or "Unknown", "text": m["text"], "private": m["conv"].startswith("dm:"),
                         "channel": m.get("chan") or "", "id": m["id"],
                         "received": datetime.fromtimestamp(m.get("held") or m["at"]).astimezone().isoformat(timespec="seconds")})
        mv = (dev.get("stats") or {}).get("level")
        return {"online": link.get("phase") == "online", "total_nodes": len(contacts), "window_min": WINDOW_MIN,
                "active_nodes": sum(1 for c in contacts if now - c["heard"] <= WINDOW_MIN * 60),
                "node_name": dev.get("name") or "", "transport": "MESHCORE", "channels": names, "messages": msgs,
                "battery_pct": None if not mv else max(0, min(100, round((mv - 3300) / 9)))}

    def nodes(self):
        _, p = self._online()
        dev = p.get("device") or {}
        out = [{"id": c["key"][:8], "name": c["name"], "short": c["name"][:8], "lat": c["lat"], "lon": c["lon"],
                "heard": c["heard"], "me": False} for c in p.get("contacts") or [] if c["lat"] and c["lon"]]
        if dev.get("lat") and dev.get("lon"):
            out.append({"id": dev["key"][:8], "name": dev["name"], "short": dev["name"][:8], "lat": dev["lat"], "lon": dev["lon"],
                        "heard": round(time.time()), "me": True})
        return out


LINK = Link()
