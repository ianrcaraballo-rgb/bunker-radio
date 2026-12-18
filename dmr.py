"""DMR and NXDN voice through dsd-neo.

The radio demodulates the channel as FM and hands the flat discriminator output
(48 kHz, 16-bit mono) to a long-running `dsd-neo -fs -i - -o -` on its stdin.
dsd-neo finds the DMR bursts, decodes both timeslots with the AMBE+2 vocoder
(mbelib-neo) and writes 8 kHz stereo voice to stdout. With one slot in a call its
voice is on both sides; with both, slot 1 is left and slot 2 right. Either way it
becomes mono at 48 kHz for the speaker.

Voice arrives in bursts (a slot carries 60 ms of speech every 60 ms), so it goes
through a small jitter buffer before playing. Who is talking (talkgroup, radio ID,
talker alias) is read from dsd-neo's console and event log.

A DMR preset can carry channel settings (plan.check_dmr): talkgroup, timeslot, color
code and an encryption key. They become dsd-neo options when the channel is tuned
(dmr_args); a setting this dsd-neo build has no option for is left out (its -h is
read once to tell). Text messages dsd-neo decodes go to dmr_inbox.

dsd-neo is found on PATH, in /usr/local/bin or ~/.local/bin, or at $BUNKER_DSD.
deploy/install-dsd-neo.sh builds it.
"""

import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
from scipy import signal

import dmr_inbox
import platforms
from dmr_regrid import Regridder

IN_RATE = 48_000            # discriminator samples we send
VOICE_RATE = 8_000          # decoded voice dsd-neo sends back
UP = IN_RATE // VOICE_RATE
PREBUFFER = 0.12            # seconds of voice gathered before it starts playing
MAX_BUFFER = 0.5            # seconds; beyond this the oldest voice is dropped (it would only add delay)
VOICE_HANG = 0.4            # seconds after the last voice that a call still counts as on
CALL_HANG = 3.0             # seconds the talkgroup/ID stays on the display after a call
SYNC_HANG = 0.5             # seconds after dsd-neo's last frame sync that a DMR/NXDN signal counts as there
RESTART_DELAY = 5.0         # seconds between attempts to restart a dsd-neo that died

# "TGT: 00000100; SRC: 00004321; Slot 1" in the event log, "TGT=100 SRC=4321" style
# on the console; both are accepted
_CALL = re.compile(r"\bTG[T]?[:=]\s*0*(\d+)\D+?SRC[:=]\s*0*(\d+)(?:.*?Slot\s*(\d))?", re.I)
# data messages (GPS, texts, registrations) carry TGT/SRC too, but aren't someone talking
_DATA = re.compile(r"\b(DATA|MNIS|AHOY|Response|LRRP|TMS|CSBK)\b", re.I)
# NXDN: "Group Call - Half Duplex 9600bps/EHR (02) - Src=2473 - Dst/TG=21 - Channel ..."
_NXDN_CALL = re.compile(r"\bSrc=\s*0*(\d+)\s*-\s*Dst/TG=\s*0*(\d+)", re.I)
_ALIAS = re.compile(r"Talker Alias[:=]\s*(.+?)[\s;]*$", re.I)    # newer dsd-neo ends it with ";"
# text messages: a data header ("TMS SRC: 1234; DST: 42; Slot 1;") then its "Text: ..." line
_TEXT_HEAD = re.compile(r"\b(TMS|SMS|UDT|USBD|Short Data|Text Message|DATA)\b", re.I)
_SRC = re.compile(r"\bSRC[:=]\s*0*(\d+)", re.I)
_DST = re.compile(r"\b(?:DST|TGT|TG)[:=]\s*0*(\d+)", re.I)
_SLOT = re.compile(r"\bSlot\s*(\d)", re.I)
_TEXT = re.compile(r"\b(?:Text|SMS)\s*:\s*(.+?)[\s;]*$", re.I)
TEXT_HEAD_S = 5.0           # a text line belongs to a data header seen this recently
_CC = re.compile(r"Color Code=(\d{1,2})\b")
CC_FRESH_S = 3.0            # a color code read this recently belongs to the call or text that follows
HEARD_KEEP_S = 30 * 60      # how long what was last heard on a channel is offered for saving a preset


# dsd-neo's decoder for each mode. NXDN uses auto-detect: on our discriminator output it
# locked NXDN96 far more often than -fn (370 vs 20 frames on a 15 s control-channel
# capture), and it also covers NXDN48 / IDAS.
MODE_FLAGS = {"DMR": ["-fs"], "NXDN": ["-fa"]}


def dmr_args(cfg, caps, group_file, my_id=None):
    """dsd-neo options for a DMR channel's settings ({"tg", "slot", "cc", "enc", "key"}).
    `caps` is the set of options this dsd-neo has; settings it has no option for are skipped.
    Writes the talkgroup allow-list to group_file when there is a talkgroup."""
    cfg = cfg or {}
    args = []
    if cfg.get("tg"):
        rows = [f"{cfg['tg']},A,TG {cfg['tg']}"]
        if my_id:
            rows.append(f"{my_id},A,ME")        # private calls and texts to this station still get through
        group_file.write_text("id,mode,name\n" + "\n".join(rows) + "\n")
        args += ["-G", str(group_file), "-W"]
    slot = cfg.get("slot")
    if slot in (1, 2) and "-V" in caps:
        # only that slot is played. Not --slot-allow: on a simplex (DM mode) channel it drops every
        # burst, voice and the blocks of a text alike (dsd-neo 07103e0f, a DM-32UV on 2026-12-16)
        args += ["-V", str(slot)]
    if cfg.get("cc") is not None and "--dcc-allow" in caps:
        args += ["--dcc-allow", str(cfg["cc"])]
    enc, key = cfg.get("enc"), cfg.get("key")
    if enc and key:
        if enc == "bp":
            args += ["-b", key]
        elif enc == "arc4":
            args += ["-1", key]
        elif enc in ("aes128", "aes256"):
            args += ["-H", key]
        elif enc == "pc5":
            args += ["--dmr-baofeng-pc5", key]
    return args


def probe_caps(binary):
    """The options a dsd-neo build lists in its -h."""
    try:
        r = subprocess.run([binary, "-h"], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    text = (r.stdout + r.stderr).decode("utf-8", "replace")
    return set(re.findall(r"(?<![\w-])(--[a-z][\w-]+|-[A-Za-z0-9])\b", text))


def find_binary():
    for cand in (os.environ.get("BUNKER_DSD"), shutil.which("dsd-neo"), *map(str, platforms.dsd_neo_candidates())):
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


class DmrDecoder:
    def __init__(self, tag="radio"):
        """tag names its files in $XDG_RUNTIME_DIR: "radio" (the radio's), "monitor" (monitor.py's), so
        two decoders can run side by side."""
        self.binary = find_binary()
        runtime = platforms.runtime_dir()
        self.event_log = runtime / f"bunker-{tag}-dmr-events.log"
        self.console_log = runtime / f"bunker-{tag}-dsd-console.log"    # dsd-neo's own output, for diagnosis
        # touch $XDG_RUNTIME_DIR/bunker-radio-dsd-tap to record the discriminator output (48 kHz s16 mono)
        # as it comes from the radio, before the re-gridding (dmr_regrid)
        self.tap_flag = runtime / f"bunker-{tag}-dsd-tap"
        self.tap_file = runtime / f"bunker-{tag}-dsd-tap.s16"
        self.proc = None
        self.mode = "DMR"
        self.lock = threading.Lock()
        self.voice = deque()            # float32 chunks at 48 kHz
        self.buffered = 0
        self.playing = False
        self.last_voice = 0.0
        self.call = None                # (time, talkgroup, source, slot)
        self.alias = ("", 0.0)
        self.last_sync = 0.0            # dsd-neo recognised a DMR/NXDN burst (any kind: voice, idle, data)
        self.started_at = 0.0
        self.caps = None                # dsd-neo's options, read from its -h the first time they matter
        self.group_file = runtime / f"bunker-{tag}-dmr-groups.csv"
        self.extra = []                 # options for the tuned channel's settings (dmr_args)
        self.channel = (None, "", None) # (freq, name, settings) of what is tuned
        self.text_head = None           # (time, src, dst, slot) of the last data header seen
        self.last_cc = (None, 0.0)      # (color code, time) dsd-neo last read cleanly
        # what the last DMR call or text on the tuned channel used, to save it as a preset with:
        # {"freq", "cc", "slot", "tg", "src", "private", "t" (Unix time)}
        self.heard = None
        self.up_taps = (signal.firwin(121, 3600, fs=IN_RATE) * UP).astype(np.float32)
        self.up_zi = np.zeros(len(self.up_taps) - 1, np.float32)
        self.regrid = Regridder()       # direct-mode bursts back on their 60 ms grid (DMR only)
        self.via = None if tag == "radio" else tag      # noted on its texts in the inbox

    @property
    def available(self):
        return self.binary is not None

    # ---- process ----------------------------------------------------------------

    def ensure_running(self):
        """Start dsd-neo if it isn't running. False when it can't be."""
        if not self.binary:
            return False
        if self.proc and self.proc.poll() is None:
            return True
        if time.monotonic() - self.started_at < RESTART_DELAY:
            return False
        self.started_at = time.monotonic()
        self.regrid.reset()
        try:
            self.event_log.write_text("")
            self.proc = subprocess.Popen(
                [self.binary, *MODE_FLAGS[self.mode], "-i", "-", "-s", str(IN_RATE), "-o", "-",
                 "-J", str(self.event_log), "--frontend", "none",
                 *(self.extra if self.mode == "DMR" else [])],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0)
        except OSError as e:
            print("cannot start dsd-neo:", repr(e), flush=True)
            self.proc = None
            return False
        proc = self.proc
        # a block is 1920 bytes (2520 at most when the re-gridder pads a gap), under PIPE_BUF,
        # so a non-blocking write is all or nothing
        os.set_blocking(proc.stdin.fileno(), False)
        threading.Thread(target=self._read_voice, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_console, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_events, args=(proc,), daemon=True).start()
        return True

    def set_mode(self, mode):
        """DMR or NXDN; dsd-neo is restarted with the other decoder when it changes."""
        if mode in MODE_FLAGS and mode != self.mode:
            self.mode = mode
            self.close()
            self.started_at = 0.0       # start again at once, not after RESTART_DELAY

    def configure(self, freq, name, cfg):
        """The channel being tuned and its DMR settings (None: none, hear everything).
        dsd-neo is restarted when the options they make change."""
        self.channel = (freq, name, cfg)
        args = []
        if cfg and self.binary:
            if self.caps is None:
                self.caps = probe_caps(self.binary)
            args = dmr_args(cfg, self.caps, self.group_file, dmr_inbox.my_id())
        if args != self.extra:
            self.extra = args
            if self.mode == "DMR":
                self.close()
                self.started_at = 0.0

    def close(self):
        proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(2)
            except subprocess.TimeoutExpired:
                proc.kill()

    # ---- in ---------------------------------------------------------------------

    def feed(self, audio):
        """Discriminator output, floats at 48 kHz. Never blocks the radio: if dsd-neo
        falls behind, the block is dropped (it resynchronises on the next burst)."""
        proc = self.proc
        if not proc or proc.poll() is not None:
            return
        if self.tap_flag.exists():
            try:
                with open(self.tap_file, "ab") as f:
                    f.write((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
            except OSError:
                pass
        if self.mode == "DMR":
            audio = self.regrid.push(audio)
            if not len(audio):
                return
        data = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
        try:
            proc.stdin.write(data)
        except (BlockingIOError, BrokenPipeError, OSError, ValueError):
            pass

    # ---- out --------------------------------------------------------------------

    def _read_voice(self, proc):
        frame = 4 * 160                 # 20 ms of 8 kHz stereo s16
        while True:
            data = proc.stdout.read(frame)
            if not data:
                return
            n = len(data) // 4 * 4
            pcm = np.frombuffer(data[:n], "<i2").astype(np.float32).reshape(-1, 2) / 32768
            left, right = pcm[:, 0], pcm[:, 1]
            # one slot talking is copied to both sides; both talking, each has its own
            if np.array_equal(left, right) or not np.any(right):
                mono = left
            elif not np.any(left):
                mono = right
            else:
                mono = (left + right) / 2
            if not np.any(mono) and time.monotonic() - self.last_voice > VOICE_HANG:
                # dsd-neo writes silence between calls; don't buffer it. Within a call it is a frame
                # dsd-neo muted (too many bit errors): keep it, or the buffer runs dry and stalls.
                continue
            up = np.zeros(len(mono) * UP, np.float32)
            up[::UP] = mono
            out, self.up_zi = signal.lfilter(self.up_taps, 1.0, up, zi=self.up_zi)
            with self.lock:
                self.voice.append(out.astype(np.float32))
                self.buffered += len(out)
                while self.buffered > MAX_BUFFER * IN_RATE and len(self.voice) > 1:
                    self.buffered -= len(self.voice.popleft())
                if np.any(mono):
                    self.last_voice = time.monotonic()

    def take(self, n):
        """Exactly n samples of voice at 48 kHz, silence when there is none."""
        out = np.zeros(n, np.float32)
        with self.lock:
            if not self.playing and self.buffered >= PREBUFFER * IN_RATE:
                self.playing = True
            if not self.playing:
                return out
            pos = 0
            while pos < n and self.voice:
                chunk = self.voice[0]
                k = min(n - pos, len(chunk))
                out[pos:pos + k] = chunk[:k]
                pos += k
                self.buffered -= k
                if k == len(chunk):
                    self.voice.popleft()
                else:
                    self.voice[0] = chunk[k:]
            if pos < n:
                self.playing = False    # ran dry: gather another PREBUFFER before resuming
        return out

    def flush(self):
        """Forget buffered voice and the last caller (after a retune)."""
        with self.lock:
            self.voice.clear()
            self.buffered = 0
            self.playing = False
            self.call = None
            self.alias = ("", 0.0)
        self.regrid.reset()

    def voice_active(self):
        return self.playing or time.monotonic() - self.last_voice < VOICE_HANG

    def sync_active(self):
        """A DMR/NXDN signal is there, decodable, whatever it carries (voice, idle, terminators).
        Weak 4FSK reads as noise on the FM noise squelch, so this is the better test for it."""
        return time.monotonic() - self.last_sync < SYNC_HANG

    # ---- who's talking ------------------------------------------------------------

    def _note(self, line, console=False):
        if "Sync:" in line and "DMR" in line or "NXDN" in line and "Sync" in line:
            self.last_sync = time.monotonic()
        c = _CC.search(line)
        if c and self.mode == "DMR":
            self.last_cc = (int(c.group(1)), time.monotonic())
        t = _TEXT.search(line)
        if t and not _ALIAS.search(line):
            if console:
                return      # texts are taken from the event log only: the console prints them too, as "--no"
            self._text(t.group(1))
            return
        if _TEXT_HEAD.search(line) and _SRC.search(line):
            src, dst, slot = _SRC.search(line), _DST.search(line), _SLOT.search(line)
            self.text_head = (time.monotonic(), int(src.group(1)), int(dst.group(1)) if dst else None,
                              int(slot.group(1)) if slot else None)
            if dst:
                self._heard(int(dst.group(1)), int(src.group(1)), slot.group(1) if slot else None,
                            private=not re.search(r"\bGroup\b", line, re.I))
        m = _CALL.search(line)
        if m and not _DATA.search(line):
            self.call = (time.monotonic(), int(m.group(1)), int(m.group(2)), m.group(3))
            if self.mode == "DMR":
                slot = m.group(3) or (_SLOT.search(line).group(1) if _SLOT.search(line) else None)
                self._heard(int(m.group(1)), int(m.group(2)), slot,
                            private=bool(re.search(r"\bPrivate\b", line, re.I)))
            return
        m = _NXDN_CALL.search(line)
        if m and not _DATA.search(line):
            self.call = (time.monotonic(), int(m.group(2)), int(m.group(1)), None)
            return
        a = _ALIAS.search(line)
        if a:
            self.alias = (a.group(1)[:15], time.monotonic())

    def _heard(self, tg, src, slot, private=False):
        cc, at = self.last_cc
        prev = self.heard if self.heard and self.heard["freq"] == self.channel[0] else {}
        self.heard = {
            "freq": self.channel[0],
            "cc": cc if cc is not None and time.monotonic() - at < CC_FRESH_S else prev.get("cc"),
            "slot": int(slot) if slot in ("1", "2", 1, 2) else prev.get("slot"),
            "tg": tg, "src": src, "private": private, "t": time.time(),
        }

    def heard_on(self, freq):
        """What the last DMR call or text heard on freq used (see self.heard), or None."""
        h = self.heard
        if h and h["freq"] == freq and time.time() - h["t"] < HEARD_KEEP_S:
            return h
        return None

    def _text(self, text):
        head = self.text_head
        src = dst = slot = None
        if head and time.monotonic() - head[0] < TEXT_HEAD_S:
            _, src, dst, slot = head
        freq, name, _cfg = self.channel
        try:
            if dmr_inbox.add(src, dst, slot, text, freq, name, via=self.via):
                print(f"DMR text from {src} to {dst}: {text}", flush=True)
        except OSError as e:
            print("cannot store DMR text:", repr(e), flush=True)

    def _read_console(self, proc):
        try:
            log = open(self.console_log, "w", encoding="utf-8")
        except OSError:
            log = None
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace")
            self._note(line, console=True)
            if log:
                try:
                    if log.tell() > 4_000_000:      # keep it small: start over
                        log.seek(0)
                        log.truncate()
                    log.write(time.strftime("%H:%M:%S ") + line)
                    log.flush()
                except OSError:
                    pass

    def _read_events(self, proc):
        try:
            f = open(self.event_log, encoding="utf-8", errors="replace")
        except OSError:
            return
        with f:
            while proc.poll() is None:
                line = f.readline()
                if line:
                    self._note(line)
                else:
                    time.sleep(0.2)

    def caller(self):
        """Display text for the call in progress, e.g. "TG91 3112345", or ""."""
        now = time.monotonic()
        if self.call is None:
            return ""
        t, tg, src, _slot = self.call
        if now - max(t, self.last_voice) > CALL_HANG:
            return ""
        alias, at = self.alias
        if alias and now - at < CALL_HANG + 10:
            return alias
        return f"TG{tg} {src}" if src else f"TG{tg}"
