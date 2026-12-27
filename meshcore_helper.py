#!/usr/bin/env python3
"""The MeshCore companion: owns the LoRa node (USB, or Wi-Fi/TCP) for the console's MESH tab.

Started by meshcore_link.py (inside the bridge) with a Python that has the `meshcore` package
(venv-status on the bunker, venv on a Mac or a PC). A companion node talks to one client at a
time, so this one process stays connected, takes every message as it arrives and does what the
screens ask. One JSON object per line:

  stdin   {"id": 7, "cmd": "send", "args": {...}}          -> cmd_send() below
  stdout  {"id": 7, "ok": true, "data": ...} or {"id": 7, "ok": false, "error": "..."}
          {"part": "link"|"device"|"channels"|"contacts"|"found"|"convs"|"notify"|"bot"|"botset", "data": ...}   when it changes
          {"ask": {"conv", "idx" or "key", "who", "text", "me", "ts", "hops", "snr"}}   said in a private channel whose bot is on,
          or by a person the bot answers (the bridge answers it: meshbot.py)

It ends when stdin closes. Its one argument is the connection:
  {"connect": "usb"|"tcp", "port": "", "host": "", "tcp_port": 5000, "avoid": [...], "data": "<folder>"}

Kept in the data folder: meshcore-messages.jsonl (every message, sent or received; the last line
with an id wins) and meshcore-state.json (what has been read, which chats notify, where
the bot answers, the nodes heard but not added).
Channel secrets, the node's private key and its Bluetooth PIN never go out in the parts: only the
answers to `channel_secret` and `export_key` carry one, and the bridge gives those only to this
machine's own screen.
"""

import asyncio
import glob
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from meshcore import EventType, MeshCore

import meshbot
import meshcontrol

logging.getLogger("meshcore").setLevel(logging.CRITICAL)      # it may log message text

CONF = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
DATA = Path(CONF.get("data") or Path.home() / ".local/share/bunker-radio")
LOG = DATA / "meshcore-messages.jsonl"
STATE = DATA / "meshcore-state.json"
PUBLIC_SECRET = bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72")     # MeshCore's "Public" channel
TYPES = {1: "chat", 2: "repeater", 3: "room", 4: "sensor"}
MAX_KEPT = 20000          # messages held (and kept in the log when it is tidied)
MAX_FOUND = 300
DM_BYTES, CHANNEL_BYTES = 156, 160      # the firmware's limits; a channel's include "<my name>: "
# USB makers of LoRa boards with USB of their own, then the serial chips others use
NATIVE_USB, SERIAL_CHIPS = {0x239A, 0x303A, 0x2886, 0x2E8A}, {0x10C4, 0x1A86}

# the bot: the people it answers by direct message {their whole key: [words]}; the words of each channel it is
# on in {conv: [words]} (absent: all of meshbot.INFO); what each chat is sent by itself {conv: [meshbot.ALERTS]},
# with the battery low at "below" % and traffic told again after "quiet" minutes without any
BOTSET = {"people": {}, "channels": {}, "alerts": {}, "below": 30, "quiet": 10}

out_lock = threading.Lock()


class Bad(Exception):
    """An answer for the person at the screen."""


def emit(obj):
    line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    with out_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


ERRORS = {1: "this node's firmware can't do that", 2: "the node doesn't know that contact or channel",
          3: "the node is full", 4: "the node can't do that right now", 5: "the node couldn't save it",
          6: "the node refused that value"}


def check(ev, what="the node didn't answer"):
    if ev is None:
        raise Bad(what)
    if ev.type == EventType.DISABLED:
        raise Bad("this node's firmware has that turned off")
    if ev.is_error():
        p = ev.payload if isinstance(ev.payload, dict) else {}
        raise Bad(ERRORS.get(p.get("error_code")) or what)
    return ev.payload


def hexkey(v, n=64):
    v = str(v or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{%d}" % n, v):
        raise Bad("not a valid key")
    return v


def integer(v, lo, hi, what):
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise Bad(f"{what}: not a number") from None
    if not lo <= v <= hi:
        raise Bad(f"{what}: {lo} to {hi}")
    return v


def decimal(v, lo, hi, what):
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise Bad(f"{what}: not a number") from None
    if not lo <= v <= hi:
        raise Bad(f"{what}: {lo:g} to {hi:g}")
    return v


def cut(text, n):
    """At most n bytes of UTF-8, never half a character."""
    return text.encode("utf-8")[:n].decode("utf-8", "ignore")


def list_ports():
    """[{port, name, native}] of the USB serial devices that could be a LoRa node, likeliest first."""
    from serial.tools import list_ports as lp
    by_id = {os.path.realpath(p): p for p in glob.glob("/dev/serial/by-id/*")}
    out = []
    for p in lp.comports():
        if p.vid not in NATIVE_USB | SERIAL_CHIPS:
            continue
        out.append({"port": by_id.get(os.path.realpath(p.device), p.device),
                    "name": " ".join(x for x in (p.manufacturer, p.product) if x) or p.description or p.device,
                    "native": p.vid in NATIVE_USB})
    return sorted(out, key=lambda x: not x["native"])


class Store:
    """The messages, in memory and in the log."""

    def __init__(self):
        self.msgs, self.by_id, self.seq = [], {}, 0
        self.read, self.found = {}, {}
        self.notify = {}                        # conv -> "me" | "none"; the rest notify of every message
        self.bot = []                           # the private channels (conv) where this node answers requests
        self.botset = json.loads(json.dumps(BOTSET))
        self.old = {}                           # {"dm", "control"} of the first version: see people_from_favorites
        DATA.mkdir(parents=True, exist_ok=True)
        lines = 0
        try:
            with LOG.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    lines += 1
                    try:
                        m = json.loads(line)
                        old = self.by_id.get(m["id"])
                        if old:
                            old.update(m)
                        else:
                            self.by_id[m["id"]] = m
                            self.msgs.append(m)
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            pass
        self.msgs.sort(key=lambda m: m.get("n", 0))
        for m in self.msgs:
            self.seq = max(self.seq, m.get("n", 0))
            if m.get("st") == "sending":            # cut off by a restart: nobody is waiting for that ACK now
                m["st"] = "unknown"
        if len(self.msgs) > MAX_KEPT or lines > len(self.msgs) * 2 + 200:
            self.msgs = self.msgs[-MAX_KEPT:]
            self.by_id = {m["id"]: m for m in self.msgs}
            self.rewrite()
        try:
            d = json.loads(STATE.read_text())
            self.read, self.found = dict(d.get("read") or {}), dict(d.get("found") or {})
            self.notify = dict(d.get("notify") or {})
            self.bot = [str(k) for k in d.get("bot") or []]
            b = d.get("botset") or {}
            self.botset.update({k: v for k, v in b.items() if k in BOTSET})
            kinds = [k for k in ("grid", "battery") if b.get(k)]        # the first version: one list of chats for both
            if kinds and "alerts" not in b:
                self.botset["alerts"] = {c: list(kinds) for c in b.get("to") or []}
            self.old = {k: b[k] for k in ("dm", "control") if b.get(k)}
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def rewrite(self):
        tmp = LOG.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            for m in self.msgs:
                f.write(json.dumps(m, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, LOG)

    def save(self, m):
        new = not LOG.exists()
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(m, ensure_ascii=False, separators=(",", ":")) + "\n")
        if new:
            os.chmod(LOG, 0o600)

    def save_state(self):
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"read": self.read, "found": self.found, "notify": self.notify,
                                   "bot": self.bot, "botset": {**self.botset, **self.old}}, ensure_ascii=False))
        os.replace(tmp, STATE)

    def add(self, conv, who, text, mine=False, **extra):
        self.seq += 1
        m = {"id": f"{int(time.time()):x}{secrets.token_hex(3)}", "n": self.seq, "conv": conv, "out": mine, "who": who,
             "text": text, "at": round(time.time(), 1), **{k: v for k, v in extra.items() if v is not None}}
        self.msgs.append(m)
        self.by_id[m["id"]] = m
        if len(self.msgs) > MAX_KEPT + 500:
            for x in self.msgs[:500]:
                self.by_id.pop(x["id"], None)
            del self.msgs[:500]
        self.save(m)
        return m

    def convs(self, me=""):
        """conv -> unread, ping (the unread ones it notifies of), count, last."""
        out, named = {}, re.compile(r"(?<!\w)" + re.escape(me) + r"(?!\w)", re.I) if me else None
        for m in self.msgs:
            c = out.setdefault(m["conv"], {"unread": 0, "ping": 0, "count": 0})
            c["count"] += 1
            c["last"] = m
            if not m["out"] and m["n"] > self.read.get(m["conv"], 0):
                c["unread"] += 1
                mode = self.notify.get(m["conv"], "all")
                if mode == "all" or (mode == "me" and named and named.search(m["text"])):
                    c["ping"] += 1
        return out


class Companion:
    def __init__(self):
        self.store = Store()
        self.mc = None
        self.sent_parts = {}
        self.link = {"phase": "starting", "error": "", "port": "", "since": 0}
        self.contacts, self.channels, self.device = {}, [], {}
        self.secrets = {}                       # channel idx -> secret (never emitted)
        self.heard, self.logins, self.acks, self.rx = {}, {}, {}, []
        self.rx_n = 0
        self.awaiting = {}                      # (timestamp, text) -> my channel message, to count its repeats
        self.dirty = set()
        self.need = set()                       # "contacts", "all_contacts", "messages", "stats"
        self.wake, self.gone = asyncio.Event(), asyncio.Event()
        self.dm_locks, self.tasks = {}, set()
        self.caught_up = False                  # the messages the node held while nothing was connected are in

    # ------------------------------------------------------------ what the screens see

    def mark(self, *parts):
        self.dirty.update(parts)
        self.wake.set()

    def want(self, *what):
        self.need.update(what)
        self.wake.set()

    def set_link(self, phase, error="", port=None):
        self.link.update(phase=phase, error=error, since=round(time.time()))
        if port is not None:
            self.link["port"] = port
        self.flush("link")

    def flush(self, *parts):
        for name in parts or sorted(self.dirty):
            self.dirty.discard(name)
            data = getattr(self, "part_" + name)()
            sig = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
            if self.sent_parts.get(name) != sig:
                self.sent_parts[name] = sig
                emit({"part": name, "data": data})

    def part_link(self):
        return dict(self.link)

    def part_device(self):
        return self.device

    def part_channels(self):
        return self.channels

    def part_found(self):
        return sorted((x for k, x in self.store.found.items() if k not in self.contacts),
                      key=lambda x: -x.get("heard", 0))

    def part_convs(self):
        return self.store.convs(self.device.get("name") or "")

    def part_notify(self):
        return self.store.notify

    def part_bot(self):
        return self.store.bot

    def part_botset(self):
        return self.store.botset

    def part_contacts(self):
        now, out = time.time(), []
        for k, c in self.contacts.items():
            flags = c.get("flags", 0)
            size = max(c.get("out_path_hash_mode", 0), 0) + 1
            path = c.get("out_path") or ""
            out.append({"key": k, "name": c.get("adv_name") or k[:8], "type": TYPES.get(c.get("type"), "chat"),
                        "fav": bool(flags & 1), "tele": (flags >> 1) & 7, "hops": c.get("out_path_len", -1),
                        "path": [path[i:i + 2 * size] for i in range(0, len(path), 2 * size)],
                        "lat": c.get("adv_lat") or None, "lon": c.get("adv_lon") or None,
                        # a node's own clock may be wrong: when it was heard here beats when it says it spoke
                        "heard": round(self.heard.get(k) or (c.get("last_advert") if (c.get("last_advert") or 0) <= now + 60
                                                             else min(c.get("lastmod") or 0, now)) or 0),
                        "conv": "dm:" + k[:12], "login": self.logins.get(k)})
        return out

    # ------------------------------------------------------------ the connection

    async def run(self):
        tries = 0
        while True:
            wait = 5
            try:
                if CONF.get("connect") == "tcp":
                    host, port = CONF.get("host") or "", int(CONF.get("tcp_port") or 5000)
                    if not host:
                        raise Bad("set the node's address")
                    where = f"{host}:{port}"
                    self.set_link("connecting", self.link["error"], where)
                    mc = await asyncio.wait_for(MeshCore.create_tcp(host, port, default_timeout=6), 20)
                    if mc is None:
                        raise Bad(f"{where} didn't answer as a MeshCore companion")
                else:
                    mc = await self.open_usb(tries)
                tries = 0
                try:
                    await self.session(mc)
                finally:
                    self.mc = None
                    try:
                        await asyncio.wait_for(mc.disconnect(), 5)
                    except Exception:
                        pass
                raise Bad("the node went away")
            except Bad as e:
                err = str(e)
            except (asyncio.TimeoutError, TimeoutError):
                err = "the node didn't answer"
            except PermissionError:
                err = "no permission for the serial port (add this user to the 'dialout' group)"
            except (OSError, ConnectionError) as e:
                err = f"can't open the node: {getattr(e, 'strerror', None) or e}"[:120]
            except Exception as e:
                err = f"{type(e).__name__}: {e}"[:120]
            tries += 1
            if "answer as a MeshCore" in err:
                wait = 30                       # something else is on that port: don't keep poking it
            self.set_link("error", err)
            await asyncio.sleep(wait)

    async def open_usb(self, tries):
        named = CONF.get("port") or ""
        if named:
            if not (os.path.exists(named) or named.upper().startswith("COM")):
                raise Bad("the node is not plugged in")
            ports = [named]
        else:
            avoid = {os.path.realpath(p) for p in CONF.get("avoid") or [] if p}
            found = [p for p in list_ports() if os.path.realpath(p["port"]) not in avoid]
            native = [p["port"] for p in found if p["native"]]
            ports = native or [p["port"] for p in found]
            if not ports:
                raise Bad("no LoRa node plugged in")
        port = ports[tries % len(ports)]
        self.set_link("connecting", self.link["error"], port)
        mc = await asyncio.wait_for(MeshCore.create_serial(port, 115200, default_timeout=6), 30)
        if mc is None:
            raise Bad(f"{port.rsplit('/', 1)[-1]} didn't answer as a MeshCore companion (is it USB companion firmware?)")
        return mc

    def one_at_a_time(self, mc):
        """A node answers OK or ERROR without saying to what, so commands go to it one by one.
        (What travels over the air is waited for outside this: messages still flow meanwhile.)"""
        lock, owner = asyncio.Lock(), [None]
        send, get_contacts = mc.commands.send, mc.commands.get_contacts

        def guarded(fn):
            async def call(*a, **k):
                me = asyncio.current_task()
                if owner[0] is me:
                    return await fn(*a, **k)
                async with lock:
                    owner[0] = me
                    try:
                        return await fn(*a, **k)
                    finally:
                        owner[0] = None
            return call
        mc.commands.send, mc.commands.get_contacts = guarded(send), guarded(get_contacts)

    async def session(self, mc):
        self.one_at_a_time(mc)
        self.gone.clear()
        self.caught_up = False
        mc.set_decrypt_channel_logs(True)
        E = EventType
        for ev, fn in ((E.DISCONNECTED, self.on_gone), (E.CONTACT_MSG_RECV, self.on_dm), (E.CHANNEL_MSG_RECV, self.on_channel),
                       (E.MESSAGES_WAITING, lambda e: self.want("messages")), (E.ADVERTISEMENT, self.on_advert),
                       (E.PATH_UPDATE, lambda e: self.want("contacts")), (E.NEW_CONTACT, self.on_new),
                       (E.CONTACT_DELETED, self.on_deleted), (E.CONTACTS_FULL, self.on_full),
                       (E.ACK, self.on_ack), (E.RX_LOG_DATA, self.on_rx)):
            mc.subscribe(ev, fn)
        self.mc = mc
        now = int(time.time())
        t = await mc.commands.get_time()
        if not t.is_error() and t.payload.get("time", 0) < now - 1:      # the node refuses to go back in time
            await mc.commands.set_time(now)
        await self.read_device()
        await self.read_channels()
        await self.read_contacts(full=True)
        self.people_from_favorites()
        self.set_link("online")
        self.mark("device", "channels", "contacts", "found", "convs", "notify", "bot", "botset")
        self.need = {"messages", "stats"}
        last = {"stats": time.monotonic(), "all_contacts": time.monotonic(), "messages": time.monotonic(), "clock": time.monotonic()}
        while not self.gone.is_set():
            self.flush()
            try:
                await asyncio.wait_for(self.wake.wait(), 5)
                await asyncio.sleep(0.25)               # let a burst settle: one update, not twenty
            except (asyncio.TimeoutError, TimeoutError):
                pass
            self.wake.clear()
            mono = time.monotonic()
            for what, every in (("stats", 60), ("all_contacts", 900), ("messages", 60), ("clock", 6 * 3600)):
                if mono - last[what] > every:
                    self.need.add(what)
            need, self.need = self.need, set()
            for what in need:
                last[what] = mono
            if "messages" in need:
                if await self.drain() and not self.caught_up:
                    await asyncio.sleep(0.5)            # the last ones' events
                    self.caught_up = True
            if "all_contacts" in need or "contacts" in need:
                await self.read_contacts(full="all_contacts" in need)
            if "stats" in need:
                await self.read_stats()
            if "clock" in need:
                await mc.commands.set_time(int(time.time()))

    def people_from_favorites(self):
        """The first version answered all favorites, and let some control the bunker: the same, as a list of people."""
        old = self.store.old
        if not old or not self.contacts:
            return
        for k, c in self.contacts.items():
            if c.get("flags", 0) & 1 and TYPES.get(c.get("type")) == "chat":
                words = (meshbot.INFO if old.get("dm") or k in old.get("control", []) else []) + \
                    (meshcontrol.WORDS if k in old.get("control", []) else [])
                if words:
                    self.store.botset["people"].setdefault(k, words)
        self.store.old = {}
        self.store.save_state()

    def on_gone(self, ev):
        self.gone.set()
        self.wake.set()

    # ------------------------------------------------------------ reading the node

    async def read_device(self):
        c, d = self.mc.commands, {}
        check(await c.send_appstart(timeout=6))
        s = self.mc.self_info
        q = await c.send_device_query()
        q = {} if q.is_error() else q.payload
        d.update(key=s["public_key"], name=s["name"].rstrip("\0"), lat=s["adv_lat"], lon=s["adv_lon"], tx=s["tx_power"],
                 max_tx=s["max_tx_power"], freq=s["radio_freq"], bw=s["radio_bw"], sf=s["radio_sf"], cr=s["radio_cr"],
                 multi_acks=s["multi_acks"], share_location=s["adv_loc_policy"], manual_add=s["manual_add_contacts"],
                 tele_base=s["telemetry_mode_base"], tele_loc=s["telemetry_mode_loc"], tele_env=s["telemetry_mode_env"],
                 model=q.get("model", ""), firmware=q.get("ver", ""), build=q.get("fw_build", ""), fw=q.get("fw ver"),
                 max_contacts=q.get("max_contacts") or 100, max_channels=q.get("max_channels") or 8,
                 repeat=q.get("repeat"), hash_mode=q.get("path_hash_mode"),
                 channel_bytes=CHANNEL_BYTES - 2 - len(s["name"].rstrip("\0").encode()), dm_bytes=DM_BYTES)
        for name, ask in (("autoadd", c.get_autoadd_config), ("scope", c.get_default_flood_scope),
                          ("vars", c.get_custom_vars), ("tuning", c.get_tuning)):
            r = await ask()
            p = None if r.is_error() else r.payload
            if name == "autoadd":
                d["autoadd"], d["autoadd_hops"] = (p or {}).get("config"), (p or {}).get("max_hops")
            elif name == "scope":
                d["scope"] = None if p is None else p.get("scope_name", "")
            else:
                d[name] = p
        d["stats"] = self.device.get("stats") or {}
        self.device = d
        self.mark("device")

    async def read_stats(self):
        c, out = self.mc.commands, {}
        for ask in (c.get_bat, c.get_stats_core, c.get_stats_radio, c.get_stats_packets):
            r = await ask()
            if not r.is_error():
                out.update(r.payload)
        self.device = dict(self.device, stats=out)
        self.mark("device")

    async def read_channels(self):
        out, self.secrets = [], {}
        for i in range(self.device.get("max_channels") or 8):
            r = await self.mc.commands.get_channel(i)
            if r.is_error():
                break
            name, secret = r.payload["channel_name"], bytes(r.payload["channel_secret"])
            if not name:
                continue
            self.secrets[i] = secret
            kind = "public" if secret == PUBLIC_SECRET else \
                "hashtag" if secret == hashlib.sha256(name.encode()).digest()[:16] else "private"
            out.append({"idx": i, "name": name, "kind": kind, "conv": "ch:" + hashlib.sha256(secret).hexdigest()[:10]})
        self.channels = out
        self.mark("channels")

    async def read_contacts(self, full=False):
        since = 0 if full else getattr(self, "lastmod", 0)
        r = await self.mc.commands.get_contacts(lastmod=since)
        if r.is_error():
            return
        if full:
            self.contacts = dict(r.payload)
        else:
            self.contacts.update(r.payload)
        self.lastmod = r.attributes.get("lastmod", 0) or since
        self.mark("contacts", "found")

    async def drain(self):
        """Every message the node is holding; the events file them (on_dm, on_channel). True: it has no more."""
        for _ in range(500):
            r = await self.mc.commands.get_msg()
            if r.type == EventType.NO_MORE_MSGS:
                return True
            if r.is_error():
                return False

    # ------------------------------------------------------------ what the node tells

    def contact(self, prefix):
        return next((c for k, c in self.contacts.items() if k.startswith(prefix)), None) if prefix else None

    def when(self, ts):
        """A message the node held while nothing was connected keeps its sender's time."""
        now = time.time()
        return ts if ts and now - 14 * 86400 < ts < now - 90 else None

    def on_dm(self, ev):
        p = ev.payload
        if p.get("txt_type") == 1:                      # a repeater's answer to a command: cmd_cli waits for it
            return
        c = self.contact(p["pubkey_prefix"])
        who = (c or {}).get("adv_name") or p["pubkey_prefix"]
        extra = {}
        if p.get("txt_type") == 2:                      # a room's post: who wrote it is a key prefix
            a = self.contact(p.get("signature") or "")
            mine = (self.device.get("key") or "-").startswith(p.get("signature") or "?")
            extra["room"], who = who, self.device.get("name") if mine else (a or {}).get("adv_name") or p.get("signature") or who
        hops = p.get("path_len")
        self.store.add("dm:" + p["pubkey_prefix"], who, p["text"], ts=p.get("sender_timestamp"), snr=p.get("SNR"),
                       hops=-1 if hops == 255 else hops, held=self.when(p.get("sender_timestamp")), **extra)
        if c:
            self.heard[c["public_key"]] = time.time()
            if self.store.botset["people"].get(c["public_key"]) and self.caught_up and p.get("txt_type", 0) == 0:
                self.asked(p, "dm:" + p["pubkey_prefix"], who, p["text"], key=c["public_key"])
        self.mark("convs", "contacts")

    def on_channel(self, ev):
        p = ev.payload
        ch = next((c for c in self.channels if c["idx"] == p["channel_idx"]), None)
        who, sep, text = p["text"].partition(": ")
        if not sep:
            who, text = "", p["text"]
        hops = p.get("path_len")
        self.store.add(ch["conv"] if ch else f"ch:#{p['channel_idx']}", who, text, ts=p.get("sender_timestamp"), snr=p.get("SNR"),
                       rssi=p.get("RSSI"), hops=-1 if hops == 255 else hops, path=p.get("path") or None,
                       held=self.when(p.get("sender_timestamp")), chan=(ch or {}).get("name"))
        self.mark("convs")
        # the bot answers what is asked now, not what waited in the node (told by caught_up, not by the
        # sender's clock, which may be slow), and never itself
        if ch and ch["kind"] == "private" and ch["conv"] in self.store.bot and self.caught_up \
                and who and who != self.device.get("name"):
            self.asked(p, ch["conv"], who, text, idx=ch["idx"])

    def asked(self, p, conv, who, text, **to):
        hops = p.get("path_len")
        emit({"ask": {"conv": conv, "who": who, "text": text, "me": self.device.get("name") or "", "ts": p.get("sender_timestamp"),
                      "hops": -1 if hops == 255 else hops, "snr": p.get("SNR"), **to}})

    def on_advert(self, ev):
        self.heard[ev.payload["public_key"]] = time.time()
        self.want("contacts")

    def remember_found(self, c, **more):
        k = c["public_key"]
        old = self.store.found.get(k) or {}
        self.store.found[k] = {"key": k, "name": c.get("adv_name") or old.get("name") or k[:8], "type": TYPES.get(c.get("type"), "chat"),
                               "lat": c.get("adv_lat") or None, "lon": c.get("adv_lon") or None,
                               "advert": c.get("last_advert") or 0, "heard": round(time.time()),
                               **{k2: old.get(k2) for k2 in ("snr", "hops") if old.get(k2) is not None}, **more}
        if len(self.store.found) > MAX_FOUND:
            for x in sorted(self.store.found.values(), key=lambda x: x.get("heard", 0))[:MAX_FOUND // 10]:
                self.store.found.pop(x["key"], None)
        self.mark("found")

    def on_new(self, ev):
        self.remember_found(ev.payload)
        self.store.save_state()
        self.want("contacts")

    def on_deleted(self, ev):
        k = ev.payload["pubkey"]
        self.contacts.pop(k, None)
        self.mc and self.mc.contacts.pop(k, None)
        self.mark("contacts", "found")

    def on_full(self, ev):
        self.device = dict(self.device, contacts_full=True)
        self.mark("device")

    def on_ack(self, ev):
        self.acks[ev.payload.get("code")] = ev.payload.get("trip_time")
        if len(self.acks) > 200:
            for k in list(self.acks)[:100]:
                self.acks.pop(k)

    def source(self, p):
        """The key of who made a packet, when it can be known: an advert has it, a channel message has a name."""
        if p.get("adv_key"):
            return p["adv_key"]
        who, sep, _ = (p.get("message") or "").partition(": ")
        if not sep:
            return ""
        if who == self.device.get("name"):
            return self.device["key"]
        ks = [k for k, c in self.contacts.items() if c.get("adv_name") == who]
        return ks[0] if len(ks) == 1 else ""

    def on_rx(self, ev):
        """Every packet the node's radio hears (the PACKETS view)."""
        p = ev.payload
        size = p.get("path_hash_size") or 1
        path = p.get("path") or ""
        if p.get("payload_typename") == "TRACE":
            path = ""                                   # a trace carries signal levels there, not repeaters
        self.rx_n += 1
        self.rx.append({"n": self.rx_n, "t": round(time.time(), 1), "snr": p.get("snr"), "rssi": p.get("rssi"),
                        "type": p.get("payload_typename", "?"), "route": p.get("route_typename", "?"), "len": p.get("payload_length"),
                        "path": [path[i:i + 2 * size] for i in range(0, len(path), 2 * size)],
                        "about": p.get("adv_name") or p.get("chan_name") or "", "text": p.get("message") or "",
                        "h": f'{p.get("pkt_hash") or 0:08x}', "src": self.source(p)})
        del self.rx[:-400]
        if p.get("payload_type") == 4 and p.get("adv_key"):
            k = p["adv_key"]
            self.heard[k] = time.time()
            if k in self.contacts:
                self.mark("contacts")
            elif k != self.device.get("key"):
                self.remember_found({"public_key": k, "adv_name": p.get("adv_name"), "type": p.get("adv_type"),
                                     "adv_lat": p.get("adv_lat"), "adv_lon": p.get("adv_lon"),
                                     "last_advert": p.get("adv_timestamp")}, snr=p.get("snr"), hops=p.get("path_len"))
        elif p.get("payload_type") == 5 and p.get("message"):
            m = self.awaiting.get((p.get("sender_timestamp"), p["message"]))
            if m:                                       # my own channel message, passed on by a repeater
                m["rpt"] = m.get("rpt", 0) + 1
                self.store.save(m)
                self.mark("convs")

    # ------------------------------------------------------------ commands: messages

    def node(self):
        if not self.mc or self.link["phase"] != "online":
            raise Bad(self.link["error"] or "the node is not connected yet")
        return self.mc.commands

    def known(self, a):
        c = self.contacts.get(hexkey(a.get("key")))
        if not c:
            raise Bad("that node is not in the contacts")
        return c

    def slot(self, a):
        i = integer(a.get("idx"), 0, 255, "channel")
        ch = next((c for c in self.channels if c["idx"] == i), None)
        if not ch:
            raise Bad("no such channel")
        return ch

    async def cmd_messages(self, a):
        conv, before = str(a.get("conv") or ""), a.get("before")
        limit = max(1, min(int(a.get("limit") or 150), 500))
        found = [m for m in self.store.msgs if m["conv"] == conv and (not before or m["n"] < before)]
        return {"conv": conv, "messages": found[-limit:], "more": len(found) > limit}

    async def cmd_recent(self, a):
        """The newest messages received, for the status board."""
        got = [m for m in self.store.msgs[-2000:] if not m["out"]]
        return got[-max(1, min(int(a.get("limit") or 40), 200)):][::-1]

    async def cmd_search(self, a):
        words = [w for w in str(a.get("q") or "").lower().split() if w][:8]
        out = []
        for m in reversed(self.store.msgs):
            hay = f'{m["text"]} {m["who"]} {m.get("chan") or ""}'.lower()
            if words and all(w in hay for w in words):
                out.append(m)
                if len(out) >= 200:
                    break
        return {"messages": out}

    async def cmd_read(self, a):
        conv = str(a.get("conv") or "")
        last = max((m["n"] for m in self.store.msgs if m["conv"] == conv), default=0)
        if self.store.read.get(conv, 0) < last:
            self.store.read[conv] = last
            self.store.save_state()
            self.mark("convs")
            self.flush("convs")

    async def cmd_notify(self, a):
        """{"conv", "mode"}: "all" its messages, only those with this node's name ("me"), or "none"."""
        conv, mode = str(a.get("conv") or ""), a.get("mode")
        if mode not in ("all", "me", "none") or not re.fullmatch(r"(ch|dm):#?[0-9a-f]{1,12}", conv):
            raise Bad("bad request")
        self.store.notify.pop(conv, None)
        if mode != "all":
            self.store.notify[conv] = mode
        self.store.save_state()
        self.flush("notify", "convs")

    async def cmd_bot(self, a):
        """{"conv", "on"}: whether this node answers requests ("wx") in a private channel."""
        ch = next((c for c in self.channels if c["conv"] == a.get("conv")), None)
        if not isinstance(a.get("on"), bool) or not ch:
            raise Bad("bad request")
        if a["on"] and ch["kind"] != "private":
            raise Bad("the bot answers in private channels only")
        self.store.bot = [k for k in self.store.bot if k != ch["conv"]] + ([ch["conv"]] if a["on"] else [])
        self.store.save_state()
        self.flush("bot")

    async def cmd_botset(self, a):
        """Either of {"below": 5-95 %, "quiet": 1-240 minutes} (see BOTSET)."""
        b = self.store.botset
        self.store.botset = {**b, "below": integer(a.get("below", b["below"]), 5, 95, "battery level"),
                             "quiet": integer(a.get("quiet", b["quiet"]), 1, 240, "quiet time")}
        self.store.save_state()
        self.flush("botset")

    async def cmd_bot_words(self, a):
        """{"key": contact, "words": [...], "alerts": [...]}: what a person may send the bot by direct message, and what
        it sends them by itself. {"conv": private channel, ...}: the same for a channel, where no words turns its bot
        off. Without "alerts" those stay as they are."""
        words, alerts, b = a.get("words"), a.get("alerts"), json.loads(json.dumps(self.store.botset))
        channel = str(a.get("conv") or "").startswith("ch:")
        may = meshbot.INFO + ([] if channel else meshcontrol.WORDS)
        if not isinstance(words, list) or any(w not in may for w in words):
            raise Bad("a channel can't be given that" if channel and isinstance(words, list) else "bad request")
        if alerts is not None and (not isinstance(alerts, list) or any(x not in meshbot.ALERTS for x in alerts)):
            raise Bad("bad request")
        words = [w for w in may if w in words]
        if channel:
            conv = a["conv"]
            if not any(c["conv"] == conv and c["kind"] == "private" for c in self.channels):
                raise Bad("the bot answers in private channels only")
            if words:
                b["channels"][conv] = words
            await self.cmd_bot({"conv": conv, "on": bool(words)})
        elif words or alerts:
            c = self.known(a)
            if TYPES.get(c.get("type")) != "chat":
                raise Bad("only a person can be added")
            conv = "dm:" + c["public_key"][:12]
            b["people"][c["public_key"]] = words
        else:                                   # off the list, also one no longer in the contacts
            key = str(a.get("key"))
            conv, alerts = "dm:" + key[:12], []
            b["people"].pop(key, None)
        if alerts is not None:
            b["alerts"].pop(conv, None)
            if alerts:
                b["alerts"][conv] = [x for x in meshbot.ALERTS if x in alerts]
        self.store.botset = b
        self.store.save_state()
        self.flush("botset")

    async def cmd_forget(self, a):
        """Delete a conversation's messages from this machine."""
        conv = str(a.get("conv") or "")
        self.store.msgs = [m for m in self.store.msgs if m["conv"] != conv]
        self.store.by_id = {m["id"]: m for m in self.store.msgs}
        self.store.rewrite()
        self.mark("convs")
        self.flush("convs")

    async def cmd_send(self, a):
        """{"text", "key": contact} or {"text", "idx": channel}. Answers at once; the message's "st" then
        goes sending -> delivered | failed (direct), or sent, with "rpt" repeats heard (channel)."""
        c, text = self.node(), str(a.get("text") or "").strip()
        if not text:
            raise Bad("nothing to send")
        ts, me = int(time.time()), self.device["name"]
        if a.get("idx") is not None:
            ch = self.slot(a)
            if len(text.encode()) > self.device["channel_bytes"]:
                raise Bad(f"too long: {self.device['channel_bytes']} bytes at most")
            key = (ts, f"{me}: {text}")
            m = self.store.add(ch["conv"], me, text, True, ts=ts, st="sending", chan=ch["name"])
            self.awaiting[key] = m
            asyncio.get_running_loop().call_later(120, self.awaiting.pop, key, None)
            r = await c.send_chan_msg(ch["idx"], text, ts)
            m["st"] = "failed" if r.is_error() else "sent"
            self.store.save(m)
            self.mark("convs")
            self.flush("convs")
            check(r)
            return m
        to = self.known(a)
        if len(text.encode()) > DM_BYTES:
            raise Bad(f"too long: {DM_BYTES} bytes at most")
        m = self.store.add("dm:" + to["public_key"][:12], me, text, True, ts=ts, st="sending")
        t = asyncio.create_task(self.deliver(to, m))
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        self.mark("convs")
        self.flush("convs")
        return m

    async def deliver(self, to, m):
        """Up to 3 tries along the known path, then flooding, as the companion apps do."""
        k = to["public_key"]
        try:
            async with self.dm_locks.setdefault(k, asyncio.Lock()):
                mc = self.mc
                r = await mc.commands.send_msg_with_retry(k, m["text"], timestamp=m["ts"], max_attempts=4, flood_after=2) if mc else None
            m["st"] = "delivered" if r else "failed"
            if r:
                trip = self.acks.get(r.payload["expected_ack"].hex())
                if trip:
                    m["trip"] = trip
                self.heard[k] = time.time()
        except Exception:
            m["st"] = "failed"
        self.store.save(m)
        self.mark("convs")
        self.want("contacts")

    # ------------------------------------------------------------ commands: contacts

    async def cmd_advert(self, a):
        check(await self.node().send_advert(flood=bool(a.get("flood"))))

    async def changed(self, r):
        check(r)
        await self.read_contacts(full=True)
        self.flush("contacts", "found")

    async def cmd_contact_add(self, a):
        """One of the nodes heard (part "found")."""
        c, f = self.node(), self.store.found.get(hexkey(a.get("key")))
        if not f:
            raise Bad("that node hasn't been heard")
        types = {v: k for k, v in TYPES.items()}
        await self.changed(await c.add_contact(self.card(f["key"], f["name"], types.get(f["type"], 1), f.get("lat"), f.get("lon"), f.get("advert"))))
        self.store.found.pop(f["key"], None)
        self.store.save_state()

    @staticmethod
    def card(key, name, kind, lat=None, lon=None, advert=None):
        return {"public_key": key, "type": kind, "flags": 0, "out_path": "", "out_path_len": -1, "out_path_hash_mode": 0,
                "adv_name": cut(name or key[:8], 31), "last_advert": int(advert or 0), "adv_lat": lat or 0, "adv_lon": lon or 0}

    async def cmd_found_clear(self, a):
        self.store.found.clear()
        self.store.save_state()
        self.mark("found")
        self.flush("found")

    async def cmd_import(self, a):
        """A meshcore:// link: a contact's card, or the app's contact/add and channel/add links."""
        c, link = self.node(), str(a.get("link") or "").strip()
        if not link.lower().startswith("meshcore://"):
            raise Bad("paste a meshcore:// link")
        body = link[11:]
        u = urllib.parse.urlparse("x://" + body)
        q = dict(urllib.parse.parse_qsl(u.query))
        where = (u.netloc + u.path).strip("/").lower()
        if where == "contact/add":
            key = hexkey(q.get("public_key"))
            await self.changed(await c.add_contact(self.card(key, q.get("name"), integer(q.get("type") or 1, 1, 4, "type"))))
            return {"added": "contact", "name": q.get("name") or key[:8]}
        if where == "channel/add":
            await self.cmd_channel_add({"name": q.get("name"), "secret": q.get("secret")})
            return {"added": "channel", "name": q.get("name")}
        try:
            raw = bytes.fromhex(body)
        except ValueError:
            raise Bad("that link is damaged: copy it again") from None
        check(await c.import_contact(raw), "the node didn't accept that card")
        await asyncio.sleep(1)
        await self.read_contacts(full=True)
        return {"added": "contact", "name": ""}

    async def cmd_contact_link(self, a):
        """The links to share: for another app to paste, and for a phone to scan. No key: this node's own."""
        c = self.node()
        if a.get("key"):
            who = self.known(a)
            key, name, kind = who["public_key"], who["adv_name"], who["type"]
        else:
            key, name, kind = self.device["key"], self.device["name"], 1
        r = await c.export_contact(key if a.get("key") else None)
        q = urllib.parse.urlencode({"name": name, "public_key": key, "type": kind}, quote_via=urllib.parse.quote)
        return {"name": name, "scan": "meshcore://contact/add?" + q, "card": "" if r.is_error() else r.payload["uri"]}

    async def cmd_contact_share(self, a):
        """Hand the contact to the nodes in direct range."""
        check(await self.node().share_contact(self.known(a)["public_key"]))

    async def cmd_contact_remove(self, a):
        k = self.known(a)["public_key"]
        r = await self.node().remove_contact(k)
        if not r.is_error():
            self.mc.contacts.pop(k, None)
        await self.changed(r)

    async def cmd_contact_flags(self, a):
        """{"fav": bool} and/or {"tele": bits}: battery 1, position 2, sensors 4 this contact may ask for."""
        c = dict(self.known(a))
        flags = c["flags"]
        if "fav" in a:
            flags = flags | 1 if a["fav"] else flags & ~1
        if "tele" in a:
            flags = (flags & ~0x0E) | integer(a["tele"], 0, 7, "telemetry") << 1
        await self.changed(await self.node().change_contact_flags(c, flags))

    async def cmd_path_reset(self, a):
        await self.changed(await self.node().reset_path(self.known(a)["public_key"]))

    async def cmd_path_set(self, a):
        """{"path": "a1,b2"}: the repeaters to go through, by the start of their keys; "" is direct."""
        hops = [h.strip().lower() for h in str(a.get("path") or "").split(",") if h.strip()]
        size = len(hops[0]) if hops else 2
        if size not in (2, 4, 6) or any(not re.fullmatch(r"[0-9a-f]{%d}" % size, h) for h in hops):
            raise Bad("the path is the first 1, 2 or 3 bytes of each repeater's key, e.g. a1,b2")
        if len(hops) * size // 2 > 64 or len(hops) > 63:
            raise Bad("that path is too long")
        await self.changed(await self.node().change_contact_path(dict(self.known(a)), "".join(hops), path_hash_mode=size // 2 - 1))

    async def cmd_path_find(self, a):
        c = self.node()
        r = await c.send_path_discovery_sync(self.known(a)["public_key"], min_timeout=15)
        if r is None:
            raise Bad("no answer: it may be out of reach")
        await self.read_contacts(full=True)
        p = r.payload

        def hops(way):
            n = max(p.get(f"{way}_path_hash_len") or 1, 1) * 2
            h = p.get(f"{way}_path") or ""
            return [h[i:i + n] for i in range(0, len(h), n)]
        return {"out": hops("out"), "in": hops("in")}

    async def cmd_advert_path(self, a):
        p = check(await self.node().get_advert_path(hexkey(a.get("key"))), "no advert from it is remembered")
        n = max(p.get("path_hash_mode", 0), 0) * 2 + 2
        return {"at": p["timestamp"], "path": [p["path"][i:i + n] for i in range(0, len(p["path"]), n)]}

    # ------------------------------------------------------------ commands: over the air, to one node

    async def cmd_login(self, a):
        """Rooms and repeaters. The password is passed on and not kept."""
        c, to = self.node(), self.known(a)
        k, done = to["public_key"], asyncio.get_running_loop().create_future()

        def answer(ev):
            pre = ev.payload.get("pubkey_prefix")
            if (not pre or k.startswith(pre)) and not done.done():
                done.set_result(ev)
        async with c._mesh_request_lock:
            subs = [self.mc.subscribe(t, answer) for t in (EventType.LOGIN_SUCCESS, EventType.LOGIN_FAILED)]
            try:
                p = check(await c.send_login(k, cut(str(a.get("password") or ""), 15)))
                try:
                    ev = await asyncio.wait_for(done, max(12, p["suggested_timeout"] / 600))
                except (asyncio.TimeoutError, TimeoutError):
                    raise Bad("no answer: out of reach, or the wrong password") from None
            finally:
                for s in subs:
                    s.unsubscribe()
        if ev.type == EventType.LOGIN_FAILED:
            raise Bad("it refused the login")
        perm = ev.payload.get("acl_permissions")
        role = "admin" if ev.payload.get("is_admin") or (perm or 0) & 3 == 3 else {0: "guest", 1: "read only", 2: "read / write"}.get((perm or 0) & 3, "guest")
        self.logins[k] = {"role": role, "at": round(time.time())}
        self.heard[k] = time.time()
        self.mark("contacts")
        self.flush("contacts")
        return self.logins[k]

    async def cmd_logout(self, a):
        k = self.known(a)["public_key"]
        r = await self.node().send_logout(k)
        self.logins.pop(k, None)
        self.mark("contacts")
        self.flush("contacts")
        check(r)

    async def ask(self, a, name, **k):
        to = self.known(a)
        r = await getattr(self.node(), name)(to["public_key"], min_timeout=12, **k)
        if r is None:
            raise Bad("no answer: it may be out of reach, or it wants a login first")
        self.heard[to["public_key"]] = time.time()
        self.mark("contacts")
        return r

    async def cmd_status(self, a):
        return await self.ask(a, "req_status_sync")

    async def cmd_telemetry(self, a):
        return {"readings": await self.ask(a, "req_telemetry_sync")}

    async def cmd_neighbours(self, a):
        r = await self.ask(a, "fetch_all_neighbours", pubkey_prefix_length=6)
        for n in r["neighbours"]:
            n["name"] = (self.contact(n["pubkey"]) or {}).get("adv_name") or ""
        return {"total": r["neighbours_count"], "neighbours": r["neighbours"]}

    async def cmd_acl(self, a):
        r = await self.ask(a, "req_acl_sync")
        me = self.device["key"]
        return {"list": [dict(x, name="me" if me.startswith(x["key"]) else (self.contact(x["key"]) or {}).get("adv_name") or "") for x in r]}

    async def cmd_owner(self, a):
        return await self.ask(a, "req_owner_info_sync")

    async def cmd_cli(self, a):
        """A console command to a repeater or room (after an admin login), and its answer."""
        c, to = self.node(), self.known(a)
        cmd = str(a.get("command") or "").strip()
        if not cmd:
            raise Bad("type a command")
        if len(cmd.encode()) > DM_BYTES:
            raise Bad("that command is too long")
        k, done = to["public_key"], asyncio.get_running_loop().create_future()

        def answer(ev):
            if ev.payload.get("txt_type") == 1 and k.startswith(ev.payload["pubkey_prefix"]) and not done.done():
                done.set_result(ev.payload["text"])
        async with c._mesh_request_lock:
            sub = self.mc.subscribe(EventType.CONTACT_MSG_RECV, answer)
            try:
                p = check(await c.send_cmd(k, cmd, dst_type=to["type"]))
                try:
                    return {"answer": await asyncio.wait_for(done, max(15, p["suggested_timeout"] / 500))}
                except (asyncio.TimeoutError, TimeoutError):
                    raise Bad("no answer (some commands, like reboot, never give one; others need an admin login)") from None
            finally:
                sub.unsubscribe()

    async def cmd_trace(self, a):
        """{"key"}: there and back along its path; or {"path": "a1,b2,a1"} as written. SNR of every hop."""
        c = self.node()
        if a.get("key"):
            to = self.known(a)
            if to["out_path_len"] < 0:
                raise Bad("no path to it yet: use FIND PATH first")
            size = min(to["out_path_hash_mode"], 1) + 1         # a trace can't use 3-byte hops: their first 2 do
            step = (to["out_path_hash_mode"] + 1) * 2
            way = [to["out_path"][i:i + step][:size * 2] for i in range(0, len(to["out_path"]), step)]
            if to["type"] == 2:             # out, turn at the repeater itself, and back
                way = way + [to["public_key"][:size * 2]] + way[::-1]
            else:                           # only repeaters pass a trace on: turn at the last one before it
                way = way + way[-2::-1]
        else:
            way = [h.strip().lower() for h in str(a.get("path") or "").split(",") if h.strip()]
        if not way or len({len(h) for h in way}) != 1 or not all(re.fullmatch(r"([0-9a-f]{2}){1,2}|[0-9a-f]{8}", h) for h in way):
            raise Bad("a trace goes through repeaters: give the first bytes of their keys, e.g. a1,b2,a1")
        tag, done = secrets.randbelow(0xFFFFFFFE) + 1, asyncio.get_running_loop().create_future()
        sub = self.mc.subscribe(EventType.TRACE_DATA, lambda ev: ev.payload["tag"] == tag and not done.done() and done.set_result(ev.payload))
        try:
            p = check(await c.send_trace(tag=tag, path=",".join(way)))
            try:
                r = await asyncio.wait_for(done, max(12, p["suggested_timeout"] / 600))
            except (asyncio.TimeoutError, TimeoutError):
                raise Bad("the trace didn't come back: a hop on the way didn't hear it") from None
        finally:
            sub.unsubscribe()
        return {"hops": [dict(h, name=(self.contact(h.get("hash")) or {}).get("adv_name") if h.get("hash") else self.device["name"])
                         for h in r.get("path") or []]}

    async def cmd_discover(self, a):
        """Which repeaters, rooms and sensors hear this node directly, right now."""
        c = self.node()
        tag, found = secrets.randbelow(0xFFFFFFFE) + 1, {}

        def answer(ev):
            p = ev.payload
            if p["tag"] == tag.to_bytes(4, "little").hex():
                k = p["pubkey"]
                known = self.contact(k) or {}
                f = self.store.found.get(k) or {}
                found[k] = {"key": k, "type": TYPES.get(p["node_type"], "?"), "name": known.get("adv_name") or f.get("name") or "",
                            "snr": p["SNR"], "rssi": p["RSSI"], "snr_there": p["SNR_in"], "contact": bool(known)}
        sub = self.mc.subscribe(EventType.DISCOVER_RESPONSE, answer)
        try:
            check(await c.send_node_discover_req(1 << 2 | 1 << 3 | 1 << 4, prefix_only=False, tag=tag))
            await asyncio.sleep(8)
        finally:
            sub.unsubscribe()
        return {"nodes": sorted(found.values(), key=lambda x: -x["snr"])}

    async def cmd_packets(self, a):
        since = int(a.get("since") or 0)
        return {"packets": [p for p in self.rx if p["n"] > since], "n": self.rx_n}

    # ------------------------------------------------------------ commands: channels

    def free_slot(self):
        used = {c["idx"] for c in self.channels}
        i = next((i for i in range(self.device["max_channels"]) if i not in used), None)
        if i is None:
            raise Bad("the node has no room for another channel")
        return i

    async def cmd_channel_add(self, a):
        """{"name": "#test"} a hashtag channel (its name is its key); {"public": true}; {"name", "secret": hex}
        joins a private one; {"name"} alone makes a new private one."""
        c, name = self.node(), cut(str(a.get("name") or "").strip(), 31)
        if a.get("public"):
            name, secret = "Public", PUBLIC_SECRET
        elif name.startswith("#"):
            name = name.lower()
            if not re.fullmatch(r"#[a-z0-9-]+", name):
                raise Bad("a hashtag channel has letters, numbers and dashes only")
            secret = hashlib.sha256(name.encode()).digest()[:16]
        elif not name:
            raise Bad("give the channel a name")
        elif a.get("secret"):
            secret = bytes.fromhex(hexkey(a["secret"], 32))
        else:
            secret = secrets.token_bytes(16)
        if secret in self.secrets.values():
            raise Bad("the node already has that channel")
        check(await c.set_channel(self.free_slot(), name, secret))
        await self.read_channels()
        self.flush("channels")

    async def cmd_channel_remove(self, a):
        ch = self.slot(a)
        check(await self.node().set_channel(ch["idx"], "", bytes(16)))
        await self.read_channels()
        self.flush("channels")

    async def cmd_channel_secret(self, a):
        """To share a channel. The bridge gives a private one's only to this machine's own screen."""
        ch = self.slot(a)
        s = self.secrets[ch["idx"]].hex()
        q = urllib.parse.urlencode({"name": ch["name"], "secret": s}, quote_via=urllib.parse.quote)
        return {"name": ch["name"], "secret": s, "scan": "meshcore://channel/add?" + q}

    # ------------------------------------------------------------ commands: this node

    async def cmd_set(self, a):
        """Any of the node's settings, by the names in part "device"."""
        c, d = self.node(), self.device
        a = {k: v for k, v in a.items() if v is not None}
        if "name" in a:
            name = str(a["name"]).strip()
            if not name or len(name.encode()) > 31:
                raise Bad("a name has 1 to 31 bytes")
            check(await c.set_name(name))
        if "lat" in a or "lon" in a:
            check(await c.set_coords(decimal(a.get("lat"), -90, 90, "latitude"), decimal(a.get("lon"), -180, 180, "longitude")))
        if {"freq", "bw", "sf", "cr", "repeat"} & set(a):
            v = {k: a.get(k, d.get(k)) for k in ("freq", "bw", "sf", "cr", "repeat")}
            check(await c.set_radio(decimal(v["freq"], 150, 2500, "frequency (MHz)"), decimal(v["bw"], 7, 500, "bandwidth (kHz)"),
                                    integer(v["sf"], 5, 12, "spreading factor"), integer(v["cr"], 5, 8, "coding rate"),
                                    None if v["repeat"] is None else bool(v["repeat"])),
                  "the node refused those radio settings")
        if "tx" in a:
            check(await c.set_tx_power(integer(a["tx"], -9, d["max_tx"], "power (dBm)")))
        for key, fn, hi in (("tele_base", c.set_telemetry_mode_base, 2), ("tele_loc", c.set_telemetry_mode_loc, 2),
                            ("tele_env", c.set_telemetry_mode_env, 2), ("share_location", c.set_advert_loc_policy, 2),
                            ("multi_acks", c.set_multi_acks, 3)):
            if key in a:
                check(await fn(integer(a[key], 0, hi, key)))
        if "manual_add" in a:
            check(await c.set_manual_add_contacts(bool(a["manual_add"])))
        if "autoadd" in a or "autoadd_hops" in a:
            check(await c.set_autoadd_config(integer(a.get("autoadd", d.get("autoadd") or 0), 0, 255, "auto-add"),
                                             None if a.get("autoadd_hops") is None else integer(a["autoadd_hops"], 0, 64, "hops")))
        if "hash_mode" in a:
            check(await c.set_path_hash_mode(integer(a["hash_mode"], 0, 2, "path hash size")))
        if "scope" in a:
            scope = str(a["scope"]).strip()
            if len(scope.encode()) > 29:
                raise Bad("that region name is too long")
            check(await c.set_default_flood_scope(scope or None))
        if "rx_delay" in a or "airtime" in a:
            t = d.get("tuning") or {}
            check(await c.set_tuning(integer(a.get("rx_delay", t.get("rx_delay", 0)), 0, 20000, "RX delay"),
                                     integer(a.get("airtime", t.get("airtime_factor", 1000)), 0, 9000, "airtime factor")))
        if isinstance(a.get("vars"), dict):
            for k, v in a["vars"].items():
                if k not in (d.get("vars") or {}):
                    raise Bad("the node has no such setting")
                check(await c.set_custom_var(str(k), str(v)[:60]))
        await self.read_device()
        self.flush("device")
        return self.device

    async def cmd_refresh(self, a):
        self.node()
        await self.read_device()
        await self.read_channels()
        await self.read_contacts(full=True)
        await self.read_stats()
        self.flush()

    async def cmd_reboot(self, a):
        await self.node().reboot()

    async def cmd_set_pin(self, a):
        pin = integer(a.get("pin"), 0, 999999, "PIN")
        if 0 < pin < 100000:
            raise Bad("a PIN has 6 digits (0: a random one on the node's screen)")
        check(await self.node().set_devicepin(pin))

    async def cmd_export_key(self, a):
        return {"private_key": check(await self.node().export_private_key())["private_key"].hex()}

    async def cmd_import_key(self, a):
        check(await self.node().import_private_key(bytes.fromhex(hexkey(a.get("private_key"), 128))), "the node refused that key")
        await self.read_device()

    async def cmd_factory_reset(self, a):
        c = self.node()
        if a.get("confirm") != self.device["name"]:
            raise Bad("type the node's name to confirm")
        check(await c.confirm_factory_reset(await c.request_factory_reset()))

    async def cmd_ports(self, a):
        return {"ports": list_ports()}


async def main():
    comp, loop = Companion(), asyncio.get_running_loop()
    comp.flush("link", "convs", "found")
    lines = asyncio.Queue()

    def read_stdin():
        for line in sys.stdin:
            loop.call_soon_threadsafe(lines.put_nowait, line)
        loop.call_soon_threadsafe(lines.put_nowait, None)
    threading.Thread(target=read_stdin, daemon=True).start()

    async def handle(req):
        try:
            fn = getattr(comp, "cmd_" + str(req.get("cmd")), None)
            if not fn:
                raise Bad("unknown command")
            emit({"id": req.get("id"), "ok": True, "data": await fn(req.get("args") or {})})
        except Bad as e:
            emit({"id": req.get("id"), "ok": False, "error": str(e)})
        except Exception as e:
            emit({"id": req.get("id"), "ok": False, "error": f"{type(e).__name__}: {e}"[:160]})

    runner, jobs = asyncio.create_task(comp.run()), set()
    while (line := await lines.get()) is not None:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        t = asyncio.create_task(handle(req))
        jobs.add(t)
        t.add_done_callback(jobs.discard)
    if comp.mc:
        try:
            await asyncio.wait_for(comp.mc.disconnect(), 3)
        except Exception:
            pass
    runner.cancel()
    os._exit(0)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")
    asyncio.run(main())
