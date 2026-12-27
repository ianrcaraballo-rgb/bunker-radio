"""The MESH tab's little chat bot: what this node answers when someone asks in a private channel that
has it turned on, or a favorite by direct message, and the alerts it sends by itself. The helper
passes on what was said (meshcore_link.py's Link._asked) and keeps the settings (its `bot` and
`botset` commands); what comes back from answer() is sent to whoever asked.

    wx, weather, clima, tiempo      the status board's weather, in one message
    power, energia, solar           solar, home, grid and battery
    grid, luz                       is the grid up, and how long the battery lasts
    status, estado                  which services are down
    ping                            how the request got here: hops and signal
    help, ayuda                     this list

    Alerts(link, board).start()     grid down / back and battery low, to the chats chosen in TOOLS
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
        return "Send me one word: wx, power, grid, status, ping"
    if what == "ping":
        return short(ping(ask))
    section, say, none = SECTIONS[what]
    b = board()
    data, at = b.reading(section)
    text = say(data, at, b.cfg.get("timezone") or "") if data and time.time() - at < OLDEST[section] else ""
    return short(text or none)


class Alerts:
    """Watches the board's power source while an alert is on. What was last told is kept in a file, so a
    restart in the middle of an outage neither repeats it nor misses the end of it."""

    EVERY = 20              # seconds between looks
    SURE = 45               # a change counts once two readings this far apart agree
    MARGIN = 5              # % over the limit before a low battery can be told again
    AGAIN, TRIES, LASTS = 300, 3, 3600      # a direct message not delivered: again after, times, and give up
    MOST = 12               # an hour; past it the news waits

    def __init__(self, link, board, file):
        self.link, self.board, self.file = link, board, file
        self.seen, self.queue, self.told = {}, [], []
        try:
            self.state = dict(json.loads(file.read_text()))
        except (OSError, ValueError, TypeError):
            self.state = {}

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            time.sleep(self.EVERY)
            try:
                self.step()
            except Exception as e:
                print("mesh alerts:", e, flush=True)

    def _keep(self, **new):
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
        conf = self.link.bot_settings()
        on = {k: bool(conf.get(k) and conf.get("to")) for k in ("grid", "battery")}
        for k in on:
            if not on[k]:                       # off: start afresh when it is turned on again
                self.seen.pop(k, None)
                self._keep(**{k: None})
                self.queue = [q for q in self.queue if q["kind"] != k]
        if any(on.values()):
            b = self.board()
            d, at = b.reading("power")
            if d and time.time() - at < OLDEST["power"]:
                self._look(conf, on, d, at, b.cfg.get("timezone") or "")
        self._send()

    def _look(self, conf, on, d, at, zone):
        up, pct = d.get("grid_up"), d.get("battery_pct")
        if on["grid"] and up is not None and up != self.state.get("grid", True) and self._sure("grid", up, at):
            if self._tell("grid", f"GRID {'BACK' if up else 'DOWN'} {clock(at, zone)}: ", battery(d) + kw(d), conf["to"]):
                self._keep(grid=up)
        elif on["grid"] and up is not None and up == self.state.get("grid", True):
            self.seen.pop("grid", None)
        if on["battery"] and pct is not None:
            low = pct <= conf["below"]
            if self.state.get("battery"):
                if pct >= min(conf["below"] + self.MARGIN, 100):
                    self._keep(battery=None)
                    self.seen.pop("battery", None)
            elif self._sure("battery", low, at) and low:
                more = [] if up is None else [f"grid {'UP' if up else 'DOWN'}"]
                if self._tell("battery", f"BATTERY LOW {clock(at, zone)}: ", battery(d) + more + kw(d), conf["to"]):
                    self._keep(battery=True)

    def _tell(self, kind, head, facts, to):
        now = time.time()
        self.told = [t for t in self.told if now - t < 3600]
        if len(self.told) >= self.MOST:
            return False
        self.told.append(now)
        self.queue = [q for q in self.queue if q["kind"] != kind]       # older news of the same is out of date
        text = short((head + ", ".join(facts)).strip().rstrip(":"))
        self.queue += [{"kind": kind, "conv": c, "text": text, "at": now, "next": 0, "tries": 0, "id": None} for c in to]
        return True

    def _send(self):
        """Send what waits: each once to a channel, up to TRIES times to a contact that doesn't confirm it."""
        now, left = time.time(), []
        for q in self.queue:
            if now - q["at"] > self.LASTS:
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
        self.queue = left

    def test(self):
        """A test alert to the chats chosen, now (the TOOLS page's button)."""
        to, sent = self.link.bot_settings().get("to") or [], 0
        d, at = self.board().reading("power")
        facts = [grid(d, at, self.board().cfg.get("timezone") or "")] if d and time.time() - at < OLDEST["power"] else []
        for c in to:
            self.link.bot_send(c, short("TEST alert from the bunker" + "".join(". " + x for x in facts if x)))
            sent += 1
        return {"sent": sent}
