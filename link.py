"""Serial link to the Arduino Yun TFT display.

Line protocol, Pi -> Yun ('|'-separated, newline-terminated):
  B|<name>|<lo kHz>|<hi kHz>|<marker col or -1>       scope header
  F|<freq Hz>|<mode>|<state>|<level dB>|<sq dB>|<label>|<info>   status
  S|<chars>        scope, one char per column: '0' + dB above floor (0-40)
  E|<text>         keypad entry shown on screen (empty clears it)
  C                run touch calibration
  P|<0 or 1>       backlight off/on (follows the dashboard screen; touch is ignored while off)
Yun -> Pi:
  R                display (re)started, resend header
  K|<button>       touch button: band, mode, scan, sq-, sq+

Writes happen on a background thread so a slow display never stalls the radio;
only the newest status and scope lines are kept while the display catches up.
"""

import glob
import threading
import time

import serial

SCOPE_COLS = 120
BAUD = 115200


def find_port():
    ports = glob.glob("/dev/serial/by-id/*Arduino_Yun*")
    return ports[0] if ports else None


class DisplayLink:
    def __init__(self, port=None):
        self.port_name = port
        self.ser = None
        self.header = None
        self.entry_line = None
        self.power_line = None      # last backlight command, resent if the Yun restarts
        self.span = None            # (name, lo Hz, hi Hz, marker col) of the scope, for the deck
        self.scope_chars = ""       # newest scope line, for the deck's touch strip
        self.pending = {}           # kind -> newest line not yet sent
        self.cond = threading.Condition()
        self.last_status = 0.0
        self.last_scope = 0.0
        self.rx = b""
        self.buttons = []           # touch buttons pressed, oldest first
        threading.Thread(target=self._run, daemon=True).start()

    @property
    def connected(self):
        return self.ser is not None

    def scope_header(self, name, lo_hz, hi_hz, marker=-1):
        self.header = f"B|{name}|{int(lo_hz) // 1000}|{int(hi_hz) // 1000}|{marker}"
        self.span = (name, int(lo_hz), int(hi_hz), int(marker))
        self.scope_chars = ""
        with self.cond:
            self.pending.pop("S", None)   # the old scope data is stale
            self._queue("B", self.header)

    def status(self, freq, mode, state, level, squelch, label="", info="", force=False):
        """Returns True if this one goes to the screen (updates are rate limited)."""
        now = time.monotonic()
        if not force and now - self.last_status < 0.15:
            return False
        self.last_status = now
        self._queue("F", f"F|{int(freq)}|{mode}|{state}|{level:.0f}|{squelch:.0f}|{label}|{info}")
        return True

    def scope(self, levels, force=False):
        chars = "".join(chr(48 + max(0, min(40, int(v)))) for v in levels)
        self.scope_chars = chars    # the deck gets every frame, the Yun a rate-limited few
        now = time.monotonic()
        if not force and now - self.last_scope < 0.3:
            return
        self.last_scope = now
        self._queue("S", "S|" + chars)

    def entry(self, text):
        self.entry_line = f"E|{text}"
        self._queue("E", self.entry_line)

    def backlight(self, on):
        self.power_line = f"P|{1 if on else 0}"
        self._queue("P", self.power_line)

    def calibrate(self):
        self._queue("C", "C")

    def take_buttons(self):
        with self.cond:
            pressed, self.buttons = self.buttons, []
        return pressed

    def _queue(self, kind, line):
        with self.cond:
            self.pending[kind] = line
            self.cond.notify()

    def _run(self):
        while True:
            if not self.ser and not self._open():
                time.sleep(3)
                continue
            with self.cond:
                self.cond.wait(timeout=0.05)   # also the touch button latency
                lines = [self.pending.pop(k) for k in ("C", "P", "B", "E", "F", "S") if k in self.pending]
            try:
                self.rx += self.ser.read(256)
                *done, self.rx = self.rx.split(b"\n")
                for msg in done:
                    msg = msg.strip().decode("ascii", "replace")
                    if msg == "R":
                        lines[:0] = [l for l in (self.power_line, self.header) if l]
                    elif msg.startswith("K|"):
                        with self.cond:
                            self.buttons.append(msg[2:])
                for line in lines:
                    self.ser.write((line + "\n").encode("ascii", "replace"))
            except serial.SerialTimeoutException:
                pass  # display busy; newer lines will follow
            except (serial.SerialException, OSError):
                self.ser.close()
                self.ser = None

    def _open(self):
        name = self.port_name or find_port()
        if not name:
            return False
        try:
            self.ser = serial.Serial(name, BAUD, timeout=0, write_timeout=1)
            self.ser.dtr = True
        except (serial.SerialException, OSError):
            self.ser = None
            return False
        if self.header:
            self._queue("B", self.header)
        if self.power_line:
            self._queue("P", self.power_line)
        return True
