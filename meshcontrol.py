"""The words that work the bunker by direct message, for the people given them in MESH > TOOLS >
BOT & ALERTS (nobody has any until then), besides meshbot.py's.

    radio                       what the radio is tuned to; radio on | radio off
    tune gmrs 1                 a preset by its name, or by words of its group and name
    tune 146.52 [fm|am|...]     a frequency in MHz
    monitor                     what the second receiver watches; monitor on | monitor off
    screen on | screen off      this machine's screen
    cal                         the next events of the calendar
    dmr                         the last DMR texts received

A message is only ever acted on once, in the order they were written, and soon after: one recorded
off the air and played again later does nothing.
"""

import json
import os
import re
import threading
import time
import unicodedata

WORDS = ["radio", "tune", "monitor", "screen", "cal", "dmr"]
SWITCHES = {"radio", "monitor", "screen"}
READS = {"cal": "cal", "calendar": "cal", "calendario": "cal", "dmr": "dmr"}
SAID = re.compile(r"[!/.]?\s*(\w+)(?:\s+(.*?))?\s*[?!.]*", re.S)
FREQ = re.compile(r"(\d{1,4}(?:\.\d{1,6})?)\s*(?:mhz)?\s*([a-z]+)?", re.I)
FRESH = 600                 # seconds between the sender's clock and this one
RADIO_WAIT = 30             # the longest the radio takes to start or stop


def wanted(text):
    """("tune", "gmrs 1"), or None: ordinary talk that starts with one of the words is left alone."""
    m = SAID.fullmatch(text.strip())
    if not m:
        return None
    word, rest = m.group(1).lower(), (m.group(2) or "").strip()
    if word in SWITCHES and rest.lower() in ("", "on", "off"):
        return word, rest.lower()
    if word in READS and not rest:
        return READS[word], ""
    if word == "tune" and 0 < len(rest) <= 40:
        return word, rest
    return None


def plain(text):
    """Lower case, no accents, words of letters and numbers: "R-MARIC/Maricao" -> "r maric maricao"."""
    text = unicodedata.normalize("NFD", str(text)).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9.]+", text))


def mhz(freq):
    return f"{freq / 1e6:.4f}".rstrip("0").ljust(len(str(int(freq / 1e6))) + 4, "0")


def find(text, groups):
    """[(group, index, preset)] of the best kind of match: the name itself, group and name, then words of
    both. The same channel in two groups counts once."""
    want, words = plain(text), plain(text).split()
    every = [(g, i, p) for g, ps in groups.items() for i, p in enumerate(ps)]
    if not want:
        return []
    for fits in (lambda g, p: plain(p.name) == want, lambda g, p: f"{plain(g)} {plain(p.name)}" == want,
                 lambda g, p: all(w in f"{plain(g)} {plain(p.name)}".split() for w in words),
                 lambda g, p: all(w in f"{plain(g)} {plain(p.name)}" for w in words)):
        found = {}
        for g, i, p in every:
            if fits(g, p):
                found.setdefault((p.freq, p.mode), (g, i, p))
        if found:
            return list(found.values())
    return []


class Control:
    """ops: what it works with, from radio_web.py: command(cmd), radio(want, wait), power(on), powered(),
    monitor(on), monitoring(), screen(on), has_screen(), groups(), modes, limits, texts(n), board()."""

    def __init__(self, ops, file):
        self.ops, self.file = ops, file
        self.lock, self.doing = threading.Lock(), threading.Lock()
        try:
            self.last = dict(json.loads(file.read_text()))
        except (OSError, ValueError, TypeError):
            self.last = {}

    def accept(self, ask):
        """"" to go ahead, None for a message already seen, or why not."""
        ts, key = ask.get("ts"), ask["key"]
        with self.lock:
            if not isinstance(ts, int) or ts <= self.last.get(key, 0):
                return None
            off = time.time() - ts
            if abs(off) > FRESH:
                return "Not done: your message's time is off by more than 10 min. Set your node's clock"
            self.last[key] = ts
            self.file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.last))
            os.replace(tmp, self.file)
        return ""

    def answer(self, what, arg):
        with self.doing:                        # one at a time, in order
            try:
                return getattr(self, "_" + what)(arg)
            except OSError:
                return "RADIO is off. Send: radio on" if self.ops.powered() == "off" else "RADIO does not answer"
            except ValueError as e:
                return f"Not done: {e}"

    def _tuned(self, st):
        if st.get("client"):
            return "RADIO: in use by a remote client"
        label = st.get("label") or ""
        return f"RADIO: {label + ' ' if label else ''}{mhz(st['freq'])} {st['mode']}" + (", muted" if st.get("muted") else "")

    def _radio(self, arg):
        if arg:
            on = arg == "on"
            if self.ops.powered() != arg:
                if not self.ops.power(on):
                    return "RADIO is still switching, try again in a moment"
                end = time.monotonic() + RADIO_WAIT
                while self.ops.powered() != arg and time.monotonic() < end:
                    time.sleep(0.5)
            if self.ops.powered() != arg:
                return f"RADIO did not turn {arg}"
            if not on:
                return "RADIO OFF"
            end = time.monotonic() + RADIO_WAIT
            while True:
                try:
                    return self._tuned(self.ops.radio()).replace("RADIO:", "RADIO ON:")
                except OSError:                 # running, not listening yet
                    if time.monotonic() > end:
                        return "RADIO ON, not answering yet"
                    time.sleep(1)
        return "RADIO is off" if self.ops.powered() == "off" else self._tuned(self.ops.radio())

    def _tune(self, arg):
        found, cmd = find(arg, self.ops.groups()), None
        f = FREQ.fullmatch(arg)
        if f and not (len(found) == 1 and plain(found[0][2].name) == plain(arg)):
            mode = {"FM": "NFM"}.get((f.group(2) or "").upper(), (f.group(2) or "").upper())
            freq = round(float(f.group(1)) * 1e6)
            lo, hi = self.ops.limits
            if (not mode or mode in self.ops.modes) and (mode or not found or "." in arg):
                if not lo <= freq <= hi:
                    return f"Not done: {lo / 1e6:g} to {hi / 1e6:g} MHz only"
                cmd = {"cmd": "tune", "mhz": freq / 1e6, **({"mode": mode} if mode else {})}
        if not cmd:
            if not found:
                return f"No channel called {arg}. Send its name, or MHz: tune 146.52"
            if len(found) > 1:
                return f"{len(found)} channels fit: " + ", ".join(f"{p.name} {mhz(p.freq)}" for _, _, p in found[:4])
            g, i, p = found[0]
            freq, cmd = p.freq, {"cmd": "preset", "group": g, "index": i, "freq": p.freq, "name": p.name}
        self.ops.radio()                        # is it there at all?
        self.ops.command(cmd)
        st = self.ops.radio(lambda s: abs(s["freq"] - freq) < 2 and not s.get("scan"), 6)
        if abs(st["freq"] - freq) >= 2 or st.get("scan"):
            return "Not done. " + self._tuned(st)
        return self._tuned(st)

    def _monitor(self, arg):
        if arg:
            self.ops.monitor(arg == "on")
            time.sleep(4)
        c, st = self.ops.monitoring()
        if not c.get("on"):
            return "MONITOR OFF"
        head = f"MONITOR ON: {c.get('name') + ' ' if c.get('name') else ''}{mhz(c['freq'])} {c.get('mode') or ''}".rstrip()
        return head + (f". {st['state']}: {st['msg']}" if st.get("msg") else "")

    def _screen(self, arg):
        if not self.ops.has_screen():
            return "SCREEN: this machine's can't be switched"
        now = self.ops.screen({"on": True, "off": False}.get(arg))
        if now is None:
            return "SCREEN: can't tell"
        return ("" if not arg or now == (arg == "on") else "Not done. ") + f"SCREEN {'ON' if now else 'OFF'}"

    def _cal(self, _):
        data, _at = self.ops.board().reading("calendar")
        if not data:
            return "CAL: no data right now"
        return self._fit("CAL ", [" ".join(x for x in (e.get("date"), "" if e.get("all_day") else e.get("time"), e.get("title")) if x)
                                  for e in data.get("events") or []]) or "CAL: nothing coming up"

    def _dmr(self, _):
        return self._fit("DMR ", [f"{time.strftime('%b %d %H:%M', time.localtime(m['t']))} from {m['src']}: {m['text']}"
                                  for m in self.ops.texts(5)]) or "DMR: no texts"

    @staticmethod
    def _fit(head, items, most=140):
        """As many whole items as fit in one message; the first one always, cut if it must be."""
        out = ""
        for x in items:
            new = out + ("; " if out else head) + x
            if out and len(new.encode()) > most:
                break
            out = new
        return out
