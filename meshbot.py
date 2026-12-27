"""The MESH tab's little chat bot: what this node answers when someone asks in a private channel that
has it turned on, or a person added to its list by direct message, and the alerts it sends by itself. The helper
passes on what was said (meshcore_link.py's Link._asked) and keeps the settings (its `bot` and
`botset` commands); what comes back from answer() is sent to whoever asked.

    wx, weather, clima, tiempo      the status board's weather, in one message
    power, energia, solar           solar, home, grid and battery
    grid, luz                       is the grid up, and how long the battery lasts
    status, estado                  which services are down
    ping                            how the request got here: hops and signal
    help, ayuda                     this list

Each channel and each person has its own list of the words answered there. A person may also be given the
words that work the bunker (meshcontrol.py); a channel never is, as anyone in it can use any name.

    Alerts(...).start()             grid, battery, traffic heard and DMR texts, to the chats chosen in TOOLS
"""

import json
import os
import re
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

WORDS = {"wx": "wx", "weather": "wx", "clima": "wx", "tiempo": "wx",
         "power": "power", "energia": "power", "energía": "power", "solar": "power",
         "grid": "grid", "luz": "grid", "status": "status", "estado": "status",
         "ping": "ping", "help": "help", "ayuda": "help"}
INFO = ["wx", "power", "grid", "status", "ping"]      # what a channel or a person may be given; help comes with any
ASK = re.compile(r"[!/.]?\s*(\w+)\s*[?!.]*")
NAMED = re.compile(r"@\[([^\]]*)\]\s*")
OLDEST = {"weather": 3600, "power": 900, "system": 900}     # seconds: a reading older than this is not given
MOST_BYTES = 140            # a LoRa message is ~150


def wanted(text, me):
    """What a message asks for ("wx"), or None. The whole message has to be the request, so talk about
    the weather (or another bot's answer) sets nothing off; one addressed to another node isn't ours."""
    text = text.strip()
    to = NAMED.match(text)
    if to:
        if to.group(1).strip().lower() != me.strip().lower():
            return None
        text = text[to.end():]
    m = ASK.fullmatch(text.strip())
    return WORDS.get(m.group(1).lower()) if m else None


def clock(at, zone=""):
    try:
        when = datetime.fromtimestamp(at, ZoneInfo(zone) if zone else None)
    except (KeyError, ValueError, OSError):
        when = datetime.fromtimestamp(at)
    return when.strftime("%I:%M %p").lstrip("0")


def short(text):
    return text.encode("utf-8")[:MOST_BYTES].decode("utf-8", "ignore")


def weather(d, at, zone=""):
    """The board's weather as one short line of plain characters (a LoRa message is ~150 bytes)."""
    n = lambda k: f"{d[k]:.0f}"      # noqa: E731
    has = lambda k: d.get(k) is not None      # noqa: E731
    out = []
    if has("temp_f"):
        out.append(f"{n('temp_f')}F" + (f" feels {n('feels_f')}F" if has("feels_f") and abs(d["feels_f"] - d["temp_f"]) >= 2 else ""))
    if has("humidity"):
        out.append(f"hum {n('humidity')}%")
    if has("wind_mph"):
        out.append(("calm" if d["wind_mph"] < 0.5 else f"wind {d.get('wind_dir') or ''} {n('wind_mph')}".replace("  ", " ") + " mph")
                   + (f" gust {n('gust_mph')}" if has("gust_mph") and d["gust_mph"] > d["wind_mph"] + 2 else ""))
    if has("rain_today_in"):
        out.append(f"rain today {d['rain_today_in']:.2f} in")
    if d.get("rain_rate_in"):
        out.append(f"now {d['rain_rate_in']:.2f} in/h")
    if has("uv"):
        out.append(f"UV {n('uv')}")
    if has("pressure_inhg"):
        out.append(f"{d['pressure_inhg']:.2f} inHg")
    return f"WX {clock(at, zone)}: " + ", ".join(out) if out else ""


def battery(d):
    """["battery 85%", "12 h left"], what is known of it."""
    out = [f"battery {d['battery_pct']:.0f}%"] if d.get("battery_pct") is not None else []
    return out + ([f"{d['hours_left']:.0f} h left"] if out and d.get("hours_left") is not None else [])


def flows(d):
    """["solar 2.0", "home 0.7"], in kW."""
    return [f"{name} {d[k]:.1f}" for name, k in (("solar", "solar_kw"), ("home", "home_kw")) if d.get(k) is not None]


def kw(d):
    return [x + " kW" for x in flows(d)]


def power(d, at, zone=""):
    out, g = flows(d), d.get("grid_kw")
    if d.get("grid_up") is False:
        out.append("grid DOWN")
    elif g is not None:
        out.append("grid 0.0" if abs(g) < 0.05 else f"grid {'import' if g > 0 else 'export'} {abs(g):.1f}")
    out = [", ".join(out) + " kW"] if out else []
    return f"POWER {clock(at, zone)}: " + ", ".join(out + battery(d)) if out or battery(d) else ""


def grid(d, at, zone=""):
    if d.get("grid_up") is None:
        return ""
    return f"GRID {'UP' if d['grid_up'] else 'DOWN'} {clock(at, zone)}" + "".join(", " + x for x in battery(d))


def services(d, at, zone=""):
    down, n = [str(x) for x in d.get("failed") or []], len(d.get("services") or [])
    if not n and not down:
        return ""
    return f"STATUS {clock(at, zone)}: " + (f"{max(n - len(down), 0)} of {n} up. DOWN: " + ", ".join(down) if down else f"all {n} up")


def ping(ask):
    """How the request got here. A route the sender already knew carries no count of its hops."""
    h, snr = ask.get("hops"), ask.get("snr")
    out = ["direct" if h == 0 else f"{h} hop{'s' if h > 1 else ''}" if h and h > 0 else "by a known route"]
    if snr is not None:
        out.append(f"SNR {snr:g} dB")
    return f"PONG {ask.get('who') or ''}: ".replace(" :", ":") + ", ".join(out)


SECTIONS = {"wx": ("weather", weather, "WX: no weather data right now"), "power": ("power", power, "POWER: no data right now"),
            "grid": ("power", grid, "GRID: no data right now"), "status": ("system", services, "STATUS: no data right now")}


def answer(what, ask, board):
    """The answer to send. board() is the status board (status.Board)."""
    if what == "help":
        say = {"radio": "radio (on/off)", "tune": "tune gmrs 1", "monitor": "monitor (on/off)", "screen": "screen (on/off)"}
        return short("You can send: " + ", ".join(say.get(w, w) for w in ask["words"]))
    if what == "ping":
        return short(ping(ask))
    section, say, none = SECTIONS[what]
    b = board()
    data, at = b.reading(section)
    text = say(data, at, b.cfg.get("timezone") or "") if data and time.time() - at < OLDEST[section] else ""
    return short(text or none)


# what a person or a channel may be sent without asking
ALERTS = ["grid", "battery", "radio", "monitor", "texts", "mytexts"]


def pieces(head, text, most=4):
    """A DMR text (up to 500 characters) as messages that fit, numbered if there are several."""
    if len((head + text).encode()) <= MOST_BYTES:
        return [head + text]
    out, room = [], MOST_BYTES - len(head.encode()) - 6
    while text and len(out) < most:
        part = text.encode()[:room].decode("utf-8", "ignore")
        if len(part) < len(text) and " " in part[room // 2:]:
            part = part[:part.rindex(" ")]
        out.append(part)
        text = text[len(part):].lstrip()
    return [f"{head}({i}/{len(out)}) {x}" for i, x in enumerate(out, 1)]


class Alerts:
    """What the bot sends by itself, to the chats given each kind in TOOLS:

        grid, battery       the grid down and back, the battery low (the board's power source)
        radio, monitor      somebody is heard on the radio, or on the second receiver: once for a conversation,
                            and again after so many minutes with nobody there
        texts, mytexts      the DMR texts received, all or those to this station's ID

    ears (radio_web.py): radio_states(), monitor_state(), texts(), channel(freq, mode). What was last told of the grid, the battery and the
    texts is kept in a file, so a restart in the middle of an outage neither repeats it nor misses its end."""

    EVERY = 20              # seconds between looks at the power
    SURE = 45               # a change counts once two readings this far apart agree
    MARGIN = 5              # % over the limit before a low battery can be told again
    AGAIN, TRIES = 300, 3   # a direct message not delivered: again after, and times in all
    LASTS = {"radio": 900, "monitor": 900}      # seconds after which news not sent is old; an hour for the rest
    MOST = {"texts": 30}    # of a kind in an hour, 12 for the rest; past it the power's news waits, the rest is dropped
    BURST, GAP = 1, 3       # seconds somebody has to be on; a shorter silence is the same burst

    def __init__(self, link, board, file, ears):
        self.link, self.board, self.file, self.ears = link, board, file, ears
        self.seen, self.queue, self.told = {}, [], {}
        self.burst, self.names, self.last = None, {}, {}
        self.lock, self.news = threading.Lock(), threading.Event()
        try:
            self.state = dict(json.loads(file.read_text()))
        except (OSError, ValueError, TypeError):
            self.state = {}

    def start(self):
        for fn in (self._loop, self._radio, self._poll):
            threading.Thread(target=self._always, args=(fn,), daemon=True).start()

    @staticmethod
    def _always(fn):
        while True:
            try:
                fn()
            except Exception as e:
                print("mesh alerts:", type(e).__name__, e, flush=True)
            time.sleep(3)

    def to(self, *kinds):
        """The chats that get any of these kinds."""
        return [c for c, ks in (self.link.bot_settings().get("alerts") or {}).items() if set(ks) & set(kinds)]

    def zone(self):
        return self.board().cfg.get("timezone") or ""

    # ---- the power

    def _loop(self):
        at = -self.EVERY
        while True:
            self.news.wait(max(0.5, min(self.EVERY, at + self.EVERY - time.monotonic())))
            self.news.clear()
            if time.monotonic() - at >= self.EVERY:
                at = time.monotonic()
                self.step()
            else:
                self._send()

    def _keep(self, **new):
        with self.lock:
            state = {k: v for k, v in {**self.state, **new}.items() if v is not None}
            if state != self.state:
                self.state = state
                self.file.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.file.with_suffix(".tmp")
                tmp.write_text(json.dumps(state))
                os.replace(tmp, self.file)

    def _sure(self, kind, now_is, at):
        """Has it been so in readings far enough apart?"""
        was = self.seen.get(kind)
        if not was or was[0] != now_is:
            self.seen[kind] = (now_is, at)
            return False
        return at - was[1] >= self.SURE

    def step(self):
        on = {k: bool(self.to(k)) for k in ("grid", "battery")}
        for k in on:
            if not on[k]:                       # off: start afresh when it is turned on again
                self.seen.pop(k, None)
                self._keep(**{k: None})
        if any(on.values()):
            d, at = self.board().reading("power")
            if d and time.time() - at < OLDEST["power"]:
                self._look(self.link.bot_settings().get("below") or 30, on, d, at, self.zone())
        self._send()

    def _look(self, below, on, d, at, zone):
        up, pct = d.get("grid_up"), d.get("battery_pct")
        if on["grid"] and up is not None and up != self.state.get("grid", True) and self._sure("grid", up, at):
            if self._tell("grid", f"GRID {'BACK' if up else 'DOWN'} {clock(at, zone)}: " + ", ".join(battery(d) + kw(d))):
                self._keep(grid=up)
        elif on["grid"] and up is not None and up == self.state.get("grid", True):
            self.seen.pop("grid", None)
        if on["battery"] and pct is not None:
            low = pct <= below
            if self.state.get("battery"):
                if pct >= min(below + self.MARGIN, 100):
                    self._keep(battery=None)
                    self.seen.pop("battery", None)
            elif self._sure("battery", low, at) and low:
                more = [] if up is None else [f"grid {'UP' if up else 'DOWN'}"]
                if self._tell("battery", f"BATTERY LOW {clock(at, zone)}: " + ", ".join(battery(d) + more + kw(d))):
                    self._keep(battery=True)

    # ---- the receivers

    def _radio(self):
        """The radio's own states, several a second, while someone is told of its traffic."""
        while self.to("radio"):
            for st in self.ears.radio_states():
                if not self.to("radio"):
                    return
                if st:
                    self.radio_state(st, time.time())
            time.sleep(3)

    def radio_state(self, st, now):
        freq, label = st["freq"], st.get("label") or ""
        if not st.get("open") or (st.get("squelch") or 0) <= 0:         # squelch wide open: it "hears" all the time
            if not st.get("scan") and st.get("state") == "RX":
                self.names = {freq: label}      # on DMR the label is who is talking, while they do
            return
        b = self.burst
        self.burst = b = [freq, b[1] if b and b[0] == freq and now - b[2] <= self.GAP else now, now]
        if now - b[1] >= self.BURST:
            self.heard("radio", freq, st.get("mode") or "", self.names.get(freq, label), label, now)

    def _poll(self):
        while True:
            time.sleep(2)
            self.look_monitor(time.time())
            self.look_texts(time.time())

    def look_monitor(self, now):
        if not self.to("monitor"):
            return
        st = self.ears.monitor_state()
        for e in reversed(st.get("log") or []):
            if e["dur"] >= self.BURST and now - (e["t"] + e["dur"]) < 10 and (st.get("squelch") or 0) > 0:
                self.heard("monitor", st["freq"], st.get("mode") or "", st.get("name") or "", e.get("caller") or "", e["t"] + e["dur"])

    def heard(self, kind, freq, mode, name, who, at):
        """Somebody was on there until `at`: news if the channel had been quiet."""
        quiet = (self.link.bot_settings().get("quiet") or 10) * 60
        was, self.last[kind, freq] = self.last.get((kind, freq), 0), at
        if len(self.last) > 500:
            self.last = {k: t for k, t in self.last.items() if at - t < 7200}
        if at - was > quiet:
            name = name or self.ears.channel(freq, mode)
            self._tell(kind, f"{kind.upper()} heard {clock(at, self.zone())}: {name + ' ' if name else ''}{freq / 1e6:.4f} {mode}".rstrip()
                       + (f", {who}" if who and who != name else ""))

    def look_texts(self, now):
        if not self.to("texts", "mytexts"):
            return self._keep(texts=None)
        since = self.state.get("texts")
        if since is None:                       # just turned on: from now on
            return self._keep(texts=now)
        new = [m for m in self.ears.texts() if m["t"] > since]
        for m in sorted(new, key=lambda m: m["t"]):
            if now - m["t"] < 3600:
                to = self.to("texts", *(["mytexts"] if m.get("to_me") else []))
                self._tell("texts", pieces(f"DMR TEXT {clock(m['t'], self.zone())} from {m['src']}: ", m["text"]), to)
        if new:
            self._keep(texts=max(m["t"] for m in new))

    # ---- sending

    def _tell(self, kind, texts, to=None):
        now, texts = time.time(), [texts] if isinstance(texts, str) else texts
        to = self.to(kind) if to is None else to
        with self.lock:
            told = self.told[kind] = [t for t in self.told.get(kind, []) if now - t < 3600]
            if len(told) >= self.MOST.get(kind, 12):
                return False
            told.append(now)
            if kind != "texts":                 # older news of the same is out of date
                self.queue = [q for q in self.queue if q["kind"] != kind]
            self.queue += [{"kind": kind, "conv": c, "text": short(x.strip().rstrip(":")), "at": now, "next": 0, "tries": 0, "id": None}
                           for c in to for x in texts]
        self.news.set()
        return True

    def _send(self):
        """Send what waits: each once to a channel, up to TRIES times to a contact that doesn't confirm it."""
        now, left = time.time(), []
        with self.lock:
            work, self.queue = self.queue, []
        for q in work:
            kinds = ("texts", "mytexts") if q["kind"] == "texts" else (q["kind"],)
            if now - q["at"] > self.LASTS.get(q["kind"], 3600) or q["conv"] not in self.to(*kinds):
                continue
            try:
                if q["id"] and q["conv"].startswith("dm:"):
                    st = self.link.sent_state(q["conv"], q["id"])
                    if st == "delivered" or (st != "sending" and q["tries"] >= self.TRIES):
                        continue
                    if st == "sending" or now < q["next"]:
                        left.append(q)
                        continue
                m = self.link.bot_send(q["conv"], q["text"])
                q.update(id=m["id"], tries=q["tries"] + 1, next=now + self.AGAIN)
                if q["conv"].startswith("dm:"):
                    left.append(q)
            except Exception:                   # the node is away: at the next look
                left.append(q)
        with self.lock:
            self.queue = left + self.queue

    def test(self):
        """A test alert now, to every chat that gets any (the TOOLS page's button)."""
        to = self.to(*ALERTS)
        for c in to:
            self.link.bot_send(c, f"TEST alert from the bunker, {clock(time.time(), self.zone())}")
        return {"sent": len(to)}
