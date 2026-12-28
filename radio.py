#!/usr/bin/env python3
"""Bunker radio: RTL-SDR receiver for the dashboard Pi.

Owns the dongle, plays audio on the Pi's headphone jack, drives the Yun TFT and
takes commands from its touch buttons and from the Stream Deck (deck.py, via a
JSON socket on 127.0.0.1:8091).

Port 1234 stays the rtl_tcp address for the uConsole and iPad: when a client
connects, the radio mutes, hands the dongle to a private rtl_tcp and relays the
connection to it; when the client leaves, the radio resumes where it was.
"""

import argparse
import ctypes
import json
import os
import queue
import signal
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

import dsp
import platforms
import sdr_roles
from dmr import DmrDecoder
from link import SCOPE_COLS, DisplayLink
from plan import (BANDS, DEFAULT_GAIN, DIGITAL, FM_MODES, MODE_BW, MODE_SQUELCH, MODES, Preset, add_preset, band_for, load_groups,
                  remove_preset)

SETTINGS_FILE = Path(__file__).with_name("settings.json")
# ALSA device for aplay on Linux (elsewhere the default output). A bunker with a desktop sets BUNKER_AUDIO=default,
# the desktop's output, which is what an install from the public release uses.
AUDIO_DEVICE = os.environ.get("BUNKER_AUDIO") or ("default" if platforms.SUPERVISED else "plughw:CARD=Headphones,DEV=0")
RTL_TCP = platforms.rtl_tcp()
LIBRTLSDR = platforms.librtlsdr()   # the driver rtl_tcp uses
RTL_TCP_PORT = 1234         # what clients connect to
RTL_TCP_PRIVATE = 12340     # where our private rtl_tcp listens
CONTROL_PORT = 8091
AUDIO_TAP_PORT = 8093       # the received audio as raw PCM, for radio_web.py's /audio (phone and iPad app)

SPAN = 750_000          # usable half-span of each tuned window (Hz)
DC_GUARD = 20_000       # ignore this close to the tuned center (DC spike)
LISTEN_OFFSET = 200_000 # channel offset from center while listening
SCAN_AVERAGES = 6       # FFT frames per scan window
HANG_TIME = 2.0         # seconds to stay after the signal drops
SKIP_TIME = 30.0        # seconds a skipped frequency is ignored
STOP_GRACE = 3.0        # seconds after a signal ends that stopping the scan stays on it
BLOCK = 38_400          # samples per audio block (20 ms)
HF_LIMIT = 24_000_000   # below this the dongle uses direct sampling
SDR_TIMEOUT = 3.0       # seconds without samples before the dongle counts as lost
# Which receiver the radio uses (per machine, written by the settings page):
#   {"source": "local"}                                     the USB dongle on this machine
#   {"source": "network", "host": "192.168.1.50", "port": 1234}
#                                                           any rtl_tcp server on the network, or
#                                                           another bunker radio's port 1234
SDR_FILE = Path(__file__).with_name("sdr.json")


def sdr_source():
    try:
        d = json.loads(SDR_FILE.read_text())
    except (OSError, ValueError):
        return {"source": "local"}
    if d.get("source") == "network" and d.get("host"):
        return {"source": "network", "host": str(d["host"]), "port": int(d.get("port") or RTL_TCP_PORT)}
    return {"source": "local"}
MIN_FREQ, MAX_FREQ = 500_000, 1_766_000_000
# Channel filter widths the face's BW key steps through (total width, Hz). WFM and
# DMR are fixed: broadcast FM needs its full width, and the DMR decoder its own.
FILTER_WIDTHS = {"NFM": [6_000, 8_000, 10_000, 12_000, 14_000, 16_000, 20_000],
                 "AM": [3_000, 4_000, 5_000, 6_000, 8_000, 10_000],
                 "USB": [1_800, 2_100, 2_400, 2_700, 3_000, 3_600],
                 "LSB": [1_800, 2_100, 2_400, 2_700, 3_000, 3_600]}
FILTER_DEFAULT = {"NFM": 14_000, "AM": 6_000, "USB": 2_400, "LSB": 2_400}
STEPS = [10, 100, 500, 1_000, 5_000, 6_250, 10_000, 12_500, 25_000, 100_000, 1_000_000, 10_000_000]
FAST_FACTOR = 10        # a held TUNE key speeds up to this many steps at a time...
FAST_MAX = 10_000_000   # ...but never more than this
TUNE_SETTLE = 2.0       # seconds on a frequency before tuning counts as a band's last setting
GAINS = [0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4,
         28.0, 29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6]   # R820T
FINE_TUNE_RANGE = 150_000   # move this far from the listening center without retuning
TONE_TOLERANCE = 1.7        # Hz, closer than neighbouring CTCSS tones
TONE_HANG = 0.6             # seconds a detected tone stays valid (voice can mask it)
TONE_SKIP_TIME = 5.0        # seconds to skip a shared channel carrying someone else's tone
# The dongle makes its own steady carriers ("birdies"). Averaged over a few
# seconds such a carrier is a single sharp spike while voice and data spread
# across the channel. An idle repeater looks just the same, so spikes are only
# learned during band sweeps and never near a preset; in a preset scan they are
# just skipped for a while.
BIRDIE_TIME = 5.0       # seconds of averaging
BIRDIE_WIDTH = 5        # max FFT bins (~470 Hz each) within 6 dB of the peak
BIRDIE_PROMINENCE = 6.0 # min dB of the peak above the rest of the channel
BIRDIE_GUARD = 15_000   # birdies drift as the dongle warms; skip this far around them
BIRDIE_SIGHTINGS = 3    # times a sweep must see a spike before it is ignored for good
# FM noise squelch (see dsp.Demodulator.noise): below this a real FM signal is
# present (about 4-5 dB SNR); pure noise measures ~0.3
NOISE_SQUELCH = 0.08
FALSE_STOP_TIME = 1.0   # seconds an NFM stop gets to open the noise squelch
DIGITAL_STOP_TIME = 2.5  # ...and a DMR/NXDN stop to show a frame sync (dsd-neo needs a moment)
FALSE_STOP_LOCK = 3     # false stops in a row before a frequency is locked out
# AM has no noise squelch, and one reading of plain noise peaks past the squelch
# about one time in five, so a hold never ended. An AM carrier survives averaging
# and noise does not (measured on CB and the air band, 2026-10-30).
AM_CONFIRM = 24         # FFT frames that must still show a carrier before a scan stops on it
AM_SMOOTH = 0.25        # share of each new reading in the averaged spectrum
AM_READINGS = 3         # readings before the averaged spectrum can open the squelch
# Averaged over seconds a real AM carrier is a spike too, but its audio comes and goes
# while a birdie's is steady noise. Loudest tenth of 20 ms blocks over the quietest
# tenth, measured: 1.3-1.6 for birdies and empty channels, 2.8-5.5 for real AM.
AM_BIRDIE_SPREAD = 2.0
# Steady audio (a compressed broadcast) can still look flat for a few seconds, but its
# sidebands lift the whole channel above the noise floor. Channel median over floor,
# measured: 2.3 dB at most for birdies, 14-36 dB for strong real AM.
AM_SIDEBANDS = 6.0


class SdrLost(Exception):
    pass


def sdr_index(lib=None):
    """Which dongle is the radio's (sdr_roles.py: settings.json "sdr_serial", else the first that
    isn't the ADS-B one). None: not fitted."""
    return sdr_roles.radio_index(sdr_roles.serials(lib))


_ASYNC_CB = ctypes.CFUNCTYPE(None, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint32, ctypes.c_void_p)


class Radio:
    """The dongle, through the same librtlsdr that rtl_tcp uses. A reader thread
    keeps the samples flowing while the main loop does DSP.

    It reads with rtlsdr_read_async, which keeps BUFS USB transfers queued. A loop of
    rtlsdr_read_sync has one: whenever its thread waited a millisecond for the main
    loop (Python's lock), the dongle had nowhere to put samples and they were lost.
    FM voice never showed it, but DMR lost its symbol timing every 0.7 s (all slips
    one way, 40-600 samples at 48 kHz; 2026-12-16)."""

    CHUNK = 32_768          # bytes per USB transfer, ~8.5 ms
    BUFS = 16               # transfers queued: ~136 ms of slack
    QUEUE = 64

    def __init__(self, gain, index=None):
        """index: which dongle; by default the radio's own (sdr_index). monitor.py passes the second one."""
        lib = ctypes.CDLL(LIBRTLSDR)
        for name in ("open", "close", "set_sample_rate", "set_center_freq", "set_tuner_gain_mode",
                     "set_tuner_gain", "set_direct_sampling", "reset_buffer", "read_async", "cancel_async"):
            getattr(lib, "rtlsdr_" + name).restype = ctypes.c_int
        lib.rtlsdr_read_async.argtypes = [ctypes.c_void_p, _ASYNC_CB, ctypes.c_void_p, ctypes.c_uint32,
                                          ctypes.c_uint32]
        lib.rtlsdr_cancel_async.argtypes = [ctypes.c_void_p]
        self.lib = lib
        self.dev = ctypes.c_void_p()
        own = index is None
        if own:
            index = sdr_index(lib)
        if index is None or lib.rtlsdr_open(ctypes.byref(self.dev), index) != 0:
            raise SdrLost()
        self.held = own
        if own:     # so ADS-B and the monitor know which dongle not to take (sdr_roles.radio_held)
            found = sdr_roles.serials(lib)
            sdr_roles.note_radio_held(found[index] if index < len(found) else "")
        lib.rtlsdr_set_sample_rate(self.dev, ctypes.c_uint32(dsp.SAMPLE_RATE))
        lib.rtlsdr_set_tuner_gain_mode(self.dev, 1)
        self.gain = None
        self.set_gain(gain)
        self.hf = None
        self.q = queue.Queue(maxsize=self.QUEUE)
        self.leftover = np.empty(0, np.complex64)
        self.failed = False
        self.bias = False       # this radio has the bias-T on
        self._start_reader()

    def _start_reader(self):
        self.stop = threading.Event()
        self.lib.rtlsdr_reset_buffer(self.dev)
        self.reader = threading.Thread(target=self._read_loop, args=(self.stop,), daemon=True)
        self.reader.start()

    def _read_loop(self, stop):
        def on_samples(buf, length, _ctx):
            if stop.is_set():
                return
            data = ctypes.string_at(buf, length)
            try:
                self.q.put_nowait(data)
            except queue.Full:      # the main loop fell behind: drop the oldest
                try:
                    self.q.get_nowait()
                    self.q.put_nowait(data)
                except (queue.Empty, queue.Full):
                    pass

        cb = _ASYNC_CB(on_samples)  # kept alive here until read_async returns
        self.lib.rtlsdr_read_async(self.dev, cb, None, self.BUFS, self.CHUNK)
        if not stop.is_set():       # it returned without being cancelled: the dongle is gone
            self.failed = True

    def _stop_reader(self):
        self.stop.set()
        # a cancel before read_async is running is ignored, so keep asking until the thread ends
        for _ in range(40):
            self.lib.rtlsdr_cancel_async(self.dev)
            self.reader.join(0.05)
            if not self.reader.is_alive():
                break

    def set_gain(self, gain):
        if gain != self.gain:
            self.lib.rtlsdr_set_tuner_gain(self.dev, int(round(gain * 10)))  # tenths of a dB
            self.gain = gain

    def set_bias(self, on):
        """Power up the antenna cable for a preamp (bias-T). The dongle keeps it on after it is closed,
        so close() switches it off."""
        try:
            if self.lib.rtlsdr_set_bias_tee(self.dev, 1 if on else 0) != 0:
                print("bias-T: the dongle did not accept it", flush=True)
        except AttributeError:
            print("bias-T: this RTL-SDR driver does not have it", flush=True)
        self.bias = on

    def tune(self, freq):
        hf = freq < HF_LIMIT
        if hf != self.hf:
            self._stop_reader()
            self.lib.rtlsdr_set_direct_sampling(self.dev, 2 if hf else 0)
            self.hf = hf
            self.lib.rtlsdr_set_center_freq(self.dev, ctypes.c_uint32(int(freq)))
            self._start_reader()
        else:
            self.lib.rtlsdr_set_center_freq(self.dev, ctypes.c_uint32(int(freq)))
        # drop samples captured before the retune, then let the tuner settle
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                break
        self.leftover = np.empty(0, np.complex64)
        self.read(16384)

    def read(self, n):
        parts = [self.leftover]
        have = len(self.leftover)
        while have < n:
            if self.failed:
                raise SdrLost()
            try:
                raw = self.q.get(timeout=SDR_TIMEOUT)
            except queue.Empty:
                raise SdrLost()
            x = (np.frombuffer(raw, np.uint8).astype(np.float32) - 127.4) / 127.6
            iq = (x[0::2] + 1j * x[1::2]).astype(np.complex64)
            parts.append(iq)
            have += len(iq)
        out = np.concatenate(parts)
        self.leftover = out[n:]
        return out[:n]

    def close(self):
        self._stop_reader()
        if self.bias:
            self.set_bias(False)
        self.lib.rtlsdr_close(self.dev)
        self.dev = None
        if self.held:
            sdr_roles.note_radio_held("")


class TcpRadio:
    """A dongle on another machine, through the rtl_tcp protocol: a 12-byte "RTL0" header,
    then raw 8-bit IQ; commands are 5 bytes (code, big-endian value). Same interface as
    Radio. A bunker radio's port 1234 answers the same way (it hands its dongle over)."""

    QUEUE = 128
    TUNERS = {1: "E4000", 2: "FC0012", 3: "FC0013", 4: "FC2580", 5: "R820T", 6: "R828D"}

    def __init__(self, host, port, gain):
        try:
            self.sock = socket.create_connection((host, port), timeout=5)
            hdr = self._exact(12)
        except OSError:
            raise SdrLost() from None
        if hdr[:4] != b"RTL0":
            self.sock.close()
            raise SdrLost()
        self.tuner = self.TUNERS.get(struct.unpack(">I", hdr[4:8])[0], "unknown")
        self.sock.settimeout(None)
        self._cmd(0x02, dsp.SAMPLE_RATE)
        self._cmd(0x03, 1)                  # manual gain
        self._cmd(0x08, 0)                  # RTL AGC off
        self.gain = None
        self.set_gain(gain)
        self.hf = None
        self.q = queue.Queue(maxsize=self.QUEUE)
        self.leftover = np.empty(0, np.complex64)
        self.odd = b""                      # TCP can split an I/Q byte pair
        self.failed = False
        self.stop = threading.Event()
        threading.Thread(target=self._read_loop, daemon=True).start()

    def _exact(self, n):
        out = b""
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise OSError("closed")
            out += chunk
        return out

    def _cmd(self, code, value):
        try:
            self.sock.sendall(struct.pack(">BI", code, int(value) & 0xFFFFFFFF))
        except OSError:
            self.failed = True

    def _read_loop(self):
        while not self.stop.is_set():
            try:
                data = self.sock.recv(65536)
            except OSError:
                data = b""
            if not data:
                self.failed = True
                return
            try:
                self.q.put_nowait(data)
            except queue.Full:      # falling behind: drop the oldest
                try:
                    self.q.get_nowait()
                    self.q.put_nowait(data)
                except (queue.Empty, queue.Full):
                    pass

    def set_gain(self, gain):
        if gain != self.gain:
            self._cmd(0x04, int(round(gain * 10)))
            self.gain = gain

    def set_bias(self, on):
        """Power up the antenna cable for a preamp (bias-T), at the server's end."""
        self._cmd(0x0E, 1 if on else 0)

    def tune(self, freq):
        hf = freq < HF_LIMIT
        if hf != self.hf:
            self._cmd(0x09, 2 if hf else 0)
            self.hf = hf
        self._cmd(0x01, int(freq))
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                break
        self.leftover = np.empty(0, np.complex64)
        self.odd = b""
        self.read(96_000)       # samples already on the wire were from the old frequency

    def read(self, n):
        parts = [self.leftover]
        have = len(self.leftover)
        while have < n:
            if self.failed:
                raise SdrLost()
            try:
                raw = self.odd + self.q.get(timeout=SDR_TIMEOUT)
            except queue.Empty:
                raise SdrLost()
            even = len(raw) & ~1
            raw, self.odd = raw[:even], raw[even:]
            x = (np.frombuffer(raw, np.uint8).astype(np.float32) - 127.4) / 127.6
            iq = (x[0::2] + 1j * x[1::2]).astype(np.complex64)
            parts.append(iq)
            have += len(iq)
        out = np.concatenate(parts)
        self.leftover = out[n:]
        return out[:n]

    def close(self):
        self.stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


class SimRadio:
    """Test signals instead of the dongle, 5 s on / 5 s off in turn: an FM tone on
    SIM_FREQ, then the same on SIM_TONE_FREQ with a CTCSS tone."""

    SIM_FREQ = 462_562_500
    SIM_TONE_FREQ = 462_550_000
    SIM_TONE = 192.8

    def __init__(self, gain):
        self.fc = 0
        self.sample = 0
        self.rng = np.random.default_rng()
        self.phase = 0.0
        self.gain = gain
        self.tunes = 0

    def set_gain(self, gain):
        self.gain = gain

    def tune(self, freq):
        self.fc = freq
        self.tunes += 1

    def read(self, n):
        time.sleep(n / dsp.SAMPLE_RATE)
        x = (self.rng.normal(size=n) + 1j * self.rng.normal(size=n)) * 0.01
        toned = int(time.monotonic() / 5) % 4 == 2
        on = int(time.monotonic() / 5) % 2 == 0
        off = (self.SIM_TONE_FREQ if toned else self.SIM_FREQ) - self.fc
        if abs(off) < dsp.SAMPLE_RATE / 2 and on:
            t = (self.sample + np.arange(n)) / dsp.SAMPLE_RATE
            dev = 3000 * np.cos(2 * np.pi * 1000 * t)
            if toned:
                dev = dev + 500 * np.sin(2 * np.pi * self.SIM_TONE * t)
            ph = self.phase + np.cumsum(2 * np.pi * (dev + off) / dsp.SAMPLE_RATE)
            self.phase = float(ph[-1])
            x = x + 0.2 * np.exp(1j * ph)
        self.sample += n
        return x.astype(np.complex64)

    def close(self):
        pass


def AudioOut(device):
    """The speaker: aplay on Linux, PortAudio (the sounddevice package) on a Mac or a PC."""
    return AplayOut(device) if platforms.IS_LINUX else PortAudioOut()


class PortAudioOut:
    """The system's default output through PortAudio, fed from a small buffer so the radio never waits."""

    MAX = dsp.AUDIO_RATE // 2           # half a second; more only adds delay

    def __init__(self):
        self.buf = np.zeros(0, np.float32)
        self.lock = threading.Lock()
        self.stream = None
        threading.Thread(target=self._open, daemon=True).start()

    def _open(self):
        while self.stream is None:
            try:
                import sounddevice as sd
                self.stream = sd.OutputStream(samplerate=dsp.AUDIO_RATE, channels=1, dtype="float32",
                                              blocksize=960, latency="low", callback=self._play)
                self.stream.start()
            except Exception as e:      # no output device yet (unplugged headphones...): try again
                print("audio:", repr(e), flush=True)
                self.stream = None
                time.sleep(5)

    def _play(self, out, frames, _time, _status):
        with self.lock:
            n = min(frames, len(self.buf))
            out[:n, 0] = self.buf[:n]
            out[n:, 0] = 0
            self.buf = self.buf[n:]

    def write(self, audio):
        with self.lock:
            self.buf = np.concatenate([self.buf, np.asarray(audio, np.float32)])[-self.MAX:]


class AplayOut:
    """aplay on the headphone jack, fed from a thread so it can't stall the radio."""

    def __init__(self, device):
        self.device = device
        self.q = queue.Queue(maxsize=25)
        self.proc = None
        threading.Thread(target=self._run, daemon=True).start()

    def write(self, audio):
        try:
            self.q.put_nowait((audio * 32767).astype(np.int16).tobytes())
        except queue.Full:
            pass

    def _run(self):
        while True:
            data = self.q.get()
            try:
                if not self.proc or self.proc.poll() is not None:
                    self.proc = subprocess.Popen(
                        ["aplay", "-q", "-D", self.device, "-t", "raw", "-f", "S16_LE",
                         "-r", str(dsp.AUDIO_RATE), "-c", "1", "-B", "150000"],
                        stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                self.proc = None


class AudioTap:
    """The received audio (squelched, before the speaker's volume and mute) as raw PCM,
    S16_LE mono at dsp.AUDIO_RATE, to anyone connecting to 127.0.0.1:AUDIO_TAP_PORT.

    radio_web.py relays it to the companion app over Wi-Fi as GET /audio, so a phone
    can listen with its own volume while the bunker speaker is muted. Each listener has
    its own queue and thread: a slow one loses audio, never stalls the radio."""

    def __init__(self):
        self.listeners = []
        self.lock = threading.Lock()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind(("127.0.0.1", AUDIO_TAP_PORT))
        except OSError:
            return          # another radio running here; the tap is a nicety, not worth a crash
        srv.listen(4)
        while True:
            conn, _ = srv.accept()
            q = queue.Queue(maxsize=50)         # 1 s of 20 ms blocks
            with self.lock:
                self.listeners.append(q)
            threading.Thread(target=self._feed, args=(conn, q), daemon=True).start()

    def _feed(self, conn, q):
        try:
            while True:
                conn.sendall(q.get())
        except OSError:
            pass
        finally:
            with self.lock:
                if q in self.listeners:
                    self.listeners.remove(q)
            conn.close()

    def write(self, audio):
        if not self.listeners:
            return
        data = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
        with self.lock:
            for q in self.listeners:
                try:
                    q.put_nowait(data)
                except queue.Full:
                    pass


class Remote:
    """Port 1234: hands the dongle to a private rtl_tcp while a client is connected."""

    def __init__(self):
        self.client = None
        self.bias = False                   # start its rtl_tcp with the bias-T on, as the radio had it
        self.request = threading.Event()    # a client wants the dongle
        self.released = threading.Event()   # the radio has let go of it
        self.finished = threading.Event()   # the client has gone
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        while True:
            try:
                srv.bind(("0.0.0.0", RTL_TCP_PORT))
                break
            except OSError:
                time.sleep(5)   # the old rtl_tcp service may still hold the port
        srv.listen(2)
        while True:
            conn, addr = srv.accept()
            if self.client:
                conn.close()    # only one client can use the dongle
                continue
            self.client = addr[0]
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _session(self, conn):
        self.released.clear()
        self.finished.clear()
        self.request.set()
        proc = None
        try:
            if self.released.wait(10):
                index = sdr_index()
                proc = subprocess.Popen(
                    [RTL_TCP, "-a", "127.0.0.1", "-p", str(RTL_TCP_PRIVATE), "-d", str(index or 0)]
                    + (["-T"] if self.bias else []),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._relay(conn, self._connect())
        except OSError:
            pass
        finally:
            conn.close()
            if proc:
                proc.terminate()
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            self.client = None
            self.request.clear()
            self.finished.set()

    @staticmethod
    def _connect():
        deadline = time.monotonic() + 8
        while True:
            try:
                return socket.create_connection(("127.0.0.1", RTL_TCP_PRIVATE), timeout=2)
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)

    @staticmethod
    def _relay(a, b):
        def pump(src, dst):
            try:
                src.settimeout(None)
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        for s in (a, b):
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        t = threading.Thread(target=pump, args=(b, a), daemon=True)
        t.start()
        pump(a, b)
        t.join(5)
        b.close()


class Control:
    """JSON lines on localhost: commands in, state out (used by deck.py)."""

    def __init__(self, commands):
        self.commands = commands
        self.clients = []
        self.lock = threading.Lock()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", CONTROL_PORT))
        srv.listen(4)
        while True:
            conn, _ = srv.accept()
            with self.lock:
                self.clients.append(conn)
            threading.Thread(target=self._reader, args=(conn,), daemon=True).start()

    def _reader(self, conn):
        try:
            for line in conn.makefile("r"):
                try:
                    self.commands.put(json.loads(line))
                except ValueError:
                    pass
        except OSError:
            pass
        with self.lock:
            if conn in self.clients:
                self.clients.remove(conn)
        conn.close()

    def broadcast(self, state):
        data = (json.dumps(state) + "\n").encode()
        with self.lock:
            for c in list(self.clients):
                try:
                    c.send(data, socket.MSG_DONTWAIT)   # a stuck client must not stall the radio
                except OSError:
                    pass


class Window:
    """One tuned position of a sweep and the channels it covers."""

    def __init__(self, fc, channels):
        self.fc = fc
        self.channels = channels    # [(index, Preset), ...]
        self.bins = [bin_range(p.freq, p.mode, fc) for _, p in channels]


class Seek:
    """SEEK: one pass through the band from the tuned channel, up or down (wrapping at the
    band edge), that stops on the first channel with a signal. Windows are swept in the order
    their channels come up in that direction; a find is only taken once no window still to
    sweep can hold a nearer one."""

    def __init__(self, scan, start, mode, direction):
        self.list, self.start, self.dir = scan, start, direction
        self.width = max(scan.hi - scan.lo, 1) + 1
        self.guard = MODE_BW.get(mode, 12_500)   # clear of the signal being left
        self.found = []                             # (distance ahead, Preset)
        self.order = sorted(scan.windows, key=self.nearest)
        self.pos = 0

    def ahead(self, freq):
        """How far `freq` is past the start in the seek direction, wrapping at the band edge."""
        return ((freq - self.start) * self.dir) % self.width

    def nearest(self, w):
        return min((self.ahead(p.freq) for _, p in w.channels if self.ahead(p.freq) > self.guard),
                   default=self.width)


class ScanList:
    """What SCAN sweeps: a group of presets or the channels of a band."""

    def __init__(self, name, presets, by_frequency):
        self.name = name
        presets = sorted(presets, key=lambda p: p.freq)
        self.lo = presets[0].freq
        self.hi = presets[-1].freq
        n = len(presets)
        if by_frequency:
            width = max(self.hi - self.lo, 1)
            cols = [min(SCOPE_COLS - 1, (p.freq - self.lo) * SCOPE_COLS // width) for p in presets]
        else:   # one equal slice per preset
            cols = [i * SCOPE_COLS // n for i in range(n)]
        self.cols = np.array(cols)
        self.presets = presets
        self.by_frequency = by_frequency
        self.windows = self._plan(list(enumerate(presets)))
        self.activity = np.zeros(SCOPE_COLS)
        self.shown = 0          # which channel of the window the display shows next
        self.last_freq = None   # the channel held last: the next stop starts after it
        self.last = -1

    @staticmethod
    def _plan(chans):
        """Cover every channel, keeping channels out of the DC guard zone."""
        windows = []
        while chans:
            fc = chans[0][1].freq + SPAN - 50_000
            covered, rest = [], []
            for ch in chans:
                off = ch[1].freq - fc
                (rest if off > SPAN or abs(off) < DC_GUARD else covered).append(ch)
            windows.append(Window(fc, covered))
            chans = rest
        return windows


def measure_range(freq, mode):
    """Frequency span that holds a signal tuned to `freq` in this mode."""
    if mode == "USB":
        return freq + 300, freq + 2800
    if mode == "LSB":
        return freq - 2800, freq - 300
    half = MODE_BW[mode] / 2
    return freq - half, freq + half


def channel_level(spec, a, b, mode, raw=None):
    """Signal level in spectrum bins [a, b): the channel average for FM, whose
    energy fills the channel, else the strongest point (AM carrier, SSB voice).
    `spec` is relative to the local floor. A broadcast FM station is wider than the
    window that floor is taken over, so WFM is measured on the raw spectrum against
    the median of the whole view instead (mostly the gaps between stations)."""
    if mode == "WFM" and raw is not None:
        return 10 * np.log10(np.mean(10 ** (raw[a:b] / 10))) - float(np.median(raw))
    if mode in FM_MODES:
        return 10 * np.log10(np.mean(10 ** (spec[a:b] / 10)))
    return spec[a:b].max()


def bin_range(freq, mode, fc):
    """Spectrum bins [start, end) covering the channel when tuned to `fc`."""
    a, b = measure_range(freq, mode)
    offs = dsp.bin_offsets()
    start = int(np.searchsorted(offs, a - fc))
    end = int(np.searchsorted(offs, b - fc, side="right"))
    return start, max(end, start + 1)


def audio_spread(rms):
    """How much the audio level of a channel varies: rms of each block, loud over quiet."""
    low, high = np.percentile(rms, [10, 90])
    return high / max(low, 1e-9)


def is_birdie(chan_power, count, am_audio=None, am_floor=None):
    """chan_power: summed linear power of the channel's bins over `count` spectra.
    For an AM channel, am_audio: rms of each audio block while measuring, and
    am_floor: the noise floor under the channel in dB."""
    if count < 10 or (am_audio is not None and audio_spread(am_audio) >= AM_BIRDIE_SPREAD):
        return False
    avg = 10 * np.log10(chan_power / count)
    if am_floor is not None and np.median(avg) - am_floor >= AM_SIDEBANDS:
        return False
    width = np.count_nonzero(avg > avg.max() - 6)
    return width <= BIRDIE_WIDTH and avg.max() - np.median(avg) >= BIRDIE_PROMINENCE


class Core:
    def __init__(self, link, audio, sim=False):
        self.link, self.audio, self.sim = link, audio, sim
        self.tap = AudioTap()
        self.commands = queue.Queue()
        self.control = Control(self.commands)
        self.source = sdr_source()
        # the port-1234 handover is for this machine's own dongle
        self.remote = Remote() if not sim and self.source["source"] == "local" else None
        self.dmr = DmrDecoder()      # dsd-neo, started the first time DMR is tuned
        self.groups = load_groups()
        self.radio = None
        self.quit = False
        self.groups_rev = 0         # bumped when presets are added/removed from the deck
        self.cfg = {"squelch": {}, "lockouts": [], "birdies": [], "volume": 0.7, "muted": False, "gain": {}, "bands": {},
                    "noise_filter": True, "filter_bw": {}, "bias_t": {},
                    "freq": 146_520_000, "mode": "NFM", "step": 12_500, "group": None,
                    "scan": False, "scan_name": None}
        if SETTINGS_FILE.exists():
            self.cfg.update(json.loads(SETTINGS_FILE.read_text()))
        self.freq, self.mode = self.cfg["freq"], self.cfg["mode"]
        self.step = self.cfg["step"]
        self.group = self.cfg["group"] if self.cfg["group"] in self.groups else None
        self.label = ""
        self.level = 0.0
        self.state = "RX"
        self.hearing = False        # the squelch is open: somebody is on
        self.entry = ""
        self.need_tune = True
        self.skipped = {}
        self.false_stops = {}
        self.spikes_seen = {}
        self.scan = None
        self.scan_lists = {}
        self.seek = None        # a SEEK in progress (Seek)
        self.action = None      # skip/lockout pressed while holding
        self.tones = []         # (squelch, Preset) the squelch opens for; empty means none
        self.scan_at = None     # the channel the scan display is showing
        self.heard = None       # (time, freq, mode, label, tones) of the last signal the scan stopped on
        self.opened = False     # the squelch opened during the last hold
        self.settle_at = None   # when to save after tuning
        self.last_broadcast = 0.0
        if self.cfg["scan"] and self.cfg["scan_name"]:
            self._start_scan(self.cfg["scan_name"])

    # ---- settings helpers --------------------------------------------------

    def save(self):
        self.cfg.update(freq=self.freq, mode=self.mode, step=self.step, group=self.group,
                        scan=self.scan is not None, scan_name=self.scan.name if self.scan else None)
        SETTINGS_FILE.write_text(json.dumps(self.cfg, indent=1))

    def sq_key(self):
        if self.scan:
            return self.scan.name
        if self.group:
            return self.group
        band = band_for(self.freq)
        return band.name if band else "VFO"

    def squelch(self):
        key = self.sq_key()
        band = next((b for b in BANDS if b.name == key), None)
        default = band.squelch if band and band.squelch is not None else MODE_SQUELCH[self.mode]
        return self.cfg["squelch"].get(key, default)

    def bias_key(self):
        """The receiver the bias-T setting belongs to: "local" for this machine's own dongle, else host:port.
        Kept per receiver: power that one antenna's preamp needs can harm another antenna."""
        if self.sim:
            return None
        if self.source["source"] != "network":
            return "local"
        return f"{self.source['host']}:{self.source['port']}"

    def gain_key(self, freq):
        band = band_for(freq)
        return band.name if band else "VFO"

    def gain_for(self, freq):
        band = band_for(freq)
        return self.cfg["gain"].get(self.gain_key(freq), band.gain if band else DEFAULT_GAIN)

    def gain_freq(self):
        """The frequency the gain controls apply to right now."""
        return self.scan.lo if self.scan else self.freq

    def shown_gain(self):
        """None below 24 MHz: direct sampling bypasses the tuner and its gain."""
        freq = self.gain_freq()
        return None if freq < HF_LIMIT else self.gain_for(freq)

    @staticmethod
    def tone_list(presets):
        """[(squelch, Preset)]: a float for a CTCSS tone in Hz, a string for a DCS code."""
        tones = []
        for p in presets:
            if p.tone.startswith("D"):
                tones.append((p.tone[1:], p))
            elif p.tone:
                tones.append((float(p.tone), p))
        return tones

    def scope_name(self):
        band = band_for(self.freq)
        return self.group or (band.name if band else "VFO")

    # ---- commands -----------------------------------------------------------

    def _start_scan(self, name):
        if name not in self.scan_lists:
            if name in self.groups:
                scanned = [p for p in self.groups[name] if not p.skip]   # SKIP IN SCAN presets left out
                if not scanned:
                    self.label = "ALL SKIPPED"
                    return
                self.scan_lists[name] = ScanList(name, scanned, by_frequency=False)
            else:
                band = next((b for b in BANDS if b.name == name), None)
                if not band:
                    return
                self.band_list(band)
        self.scan = self.scan_lists[name]
        self.scan_pos = 0
        s = self.scan
        self.link.scope_header(name, s.lo, s.hi)

    def band_list(self, band):
        """Every channel of the band, as SCAN sweeps it (built once, then kept)."""
        if band.name not in self.scan_lists:
            n = (band.hi - band.lo) // band.step + 1
            presets = [Preset(band.lo + i * band.step, band.mode, "") for i in range(n)]
            self.scan_lists[band.name] = ScanList(band.name, presets, by_frequency=True)
        return self.scan_lists[band.name]

    def start_seek(self, direction):
        """direction 1 up, -1 down; 0 only stops a seek (done in apply)."""
        if not direction:
            return
        band = band_for(self.freq)
        if not band:
            self.label = "NO BAND TO SEEK"
            return
        s = self.band_list(band)
        self.scan = None
        self.group = None
        self.seek = Seek(s, self.freq, self.mode, 1 if direction > 0 else -1)
        self.need_tune = True
        self.link.scope_header(s.name, s.lo, s.hi)

    def stop_scan(self):
        """Stay on what the display shows: the channel being held, the one just
        heard, or the one the sweep had reached."""
        self.scan = None
        self.need_tune = True
        if self.state == "HOLD":
            return
        if self.heard and time.monotonic() - self.heard[0] <= STOP_GRACE:
            _, self.freq, self.mode, self.label, self.tones = self.heard
        elif self.scan_at:
            p = self.scan_at
            self.freq, self.mode, self.label = p.freq, p.mode, p.name
            self.tones = self.tone_list([p])
        elif self.label.startswith("SCAN "):
            self.label = ""

    def remember_band(self):
        """Note the current settings as the ones to come back to on this band."""
        band = band_for(self.freq)
        if band and not self.scan:
            self.cfg["bands"][band.name] = {"freq": self.freq, "mode": self.mode, "step": self.step,
                                            "label": self.label, "group": self.group}

    def recall_band(self, band):
        m = self.cfg["bands"].get(band.name)
        if not m:
            self.tune_to(band.default, band.mode)
            if band.step in STEPS:
                self.step = band.step
            return
        self.tune_to(m["freq"], m["mode"], m["label"], m["group"] if m["group"] in self.groups else None)
        self.step = m["step"]
        self.tones = self.tone_list([p for p in self.groups.get(self.group, [])
                                     if p.freq == self.freq and p.name == self.label])

    def filter_bw(self, mode=None):
        """Channel filter width in Hz for the mode, or None where it is fixed (WFM, DMR)."""
        mode = mode or self.mode
        if mode not in FILTER_WIDTHS:
            return None
        return self.cfg["filter_bw"].get(mode, FILTER_DEFAULT[mode])

    def scope_tune(self, frac):
        """A click on the face's spectrum, 0..1 across it: on a scan, the channel
        under that column; otherwise that frequency, moved onto the nearby peak and
        rounded to the step."""
        frac = min(1.0, max(0.0, frac))
        col = min(SCOPE_COLS - 1, int(frac * SCOPE_COLS))
        if self.scan:
            s = self.scan
            k = int(np.argmin(np.abs(s.cols - col)))
            p = s.presets[k]
            group = s.name if s.name in self.groups else None
            self.scan = None
            self.tune_to(p.freq, p.mode, p.name if group else "", group)
            if group:
                self.tones = self.tone_list([p])
            return
        span = self.link.span
        if not span or span[2] <= span[1]:
            return
        lo, hi = span[1], span[2]
        chars = self.link.scope_chars
        if len(chars) == SCOPE_COLS:
            # a signal a column or two off the click: take its strongest column
            near = range(max(0, col - 2), min(SCOPE_COLS, col + 3))
            best = max(near, key=lambda j: ord(chars[j]))
            if ord(chars[best]) - ord(chars[col]) >= 3 and ord(chars[best]) - 48 >= 6:
                col, frac = best, (best + 0.5) / SCOPE_COLS
        freq = lo + frac * (hi - lo)
        band = band_for(int(freq))
        step = max(self.step, 1_000 if self.mode in ("USB", "LSB", "AM") else 5_000)
        base = band.lo if band and band.step == step else 0
        freq = base + round((freq - base) / step) * step
        if MIN_FREQ <= freq <= MAX_FREQ:
            self.tune_to(freq, self.mode)
            self.settle_at = time.monotonic() + TUNE_SETTLE

    def channel_name(self, freq):
        """The name of a fixed channel (CB 19, GMRS 15) on the band's own group."""
        band = band_for(freq)
        return next((p.name for p in self.groups.get(band.name, []) if p.freq == freq), "") if band else ""

    def tune_to(self, freq, mode=None, label="", group=None):
        self.scan = None
        self.freq = int(freq)
        band = band_for(self.freq)
        self.mode = mode or (band.mode if band else self.mode)
        self.label = label or self.channel_name(self.freq)
        self.group = group
        self.tones = []
        self.need_tune = True

    def apply(self, c):
        cmd = c.get("cmd")
        if self.seek and cmd not in ("sq", "gain", "volume", "mute", "noise_filter", "filter_bw", "bias_t", "entry"):
            self.seek = None        # anything that moves the radio ends a SEEK where it started
            self.need_tune = True
        if cmd == "seek":
            self.start_seek(c.get("dir", 1))
        elif cmd == "band":
            self.remember_band()
            band = band_for(self.gain_freq())
            if "name" in c:
                target = next((b for b in BANDS if b.name == c["name"]), None)
            else:
                i = BANDS.index(band) if band else -1
                target = BANDS[(i + c.get("dir", 1)) % len(BANDS)]
            if target:
                was_scanning = self.scan is not None
                self.scan = None
                self.recall_band(target)
                if was_scanning:
                    self._start_scan(self.group or target.name)
        elif cmd == "mode":
            self.mode = c["mode"] if c.get("mode") in MODES else MODES[(MODES.index(self.mode) + 1) % len(MODES)]
            self.need_tune = True
        elif cmd == "scan":
            if self.scan:
                self.stop_scan()
            else:
                band = band_for(self.freq)
                name = self.group or (band.name if band else None)
                if name:
                    self._start_scan(name)
        elif cmd == "sq":
            sq = self.squelch() + c.get("delta", 0)
            self.cfg["squelch"][self.sq_key()] = max(0.0, min(40.0, sq))
        elif cmd == "tune":
            freq = float(c.get("mhz", 0)) * 1e6
            if MIN_FREQ <= freq <= MAX_FREQ:
                self.tune_to(freq, c.get("mode"))
        elif cmd == "step":
            step = min(self.step * FAST_FACTOR, FAST_MAX) if c.get("fast") else self.step
            self.tune_to(max(MIN_FREQ, min(MAX_FREQ, self.freq + c.get("dir", 1) * step)), self.mode)
            # a held key passes through other bands and repeats several times a
            # second: only where it comes to rest is remembered and written to disk
            self.settle_at = time.monotonic() + TUNE_SETTLE
            return
        elif cmd == "step_size":
            self.step = STEPS[(STEPS.index(self.step) + 1) % len(STEPS)] if self.step in STEPS else STEPS[0]
        elif cmd == "gain":
            freq = self.gain_freq()
            if freq >= HF_LIMIT:
                i = min(range(len(GAINS)), key=lambda j: abs(GAINS[j] - self.gain_for(freq)))
                i = max(0, min(len(GAINS) - 1, i + c.get("dir", 1)))
                self.cfg["gain"][self.gain_key(freq)] = GAINS[i]
        elif cmd == "volume":
            self.cfg["volume"] = round(max(0.0, min(1.0, self.cfg["volume"] + c.get("delta", 0))), 2)
        elif cmd == "mute":
            self.cfg["muted"] = not self.cfg["muted"]
        elif cmd == "noise_filter":
            self.cfg["noise_filter"] = not self.cfg["noise_filter"]
            self.need_tune = True
        elif cmd == "bias_t":       # "on" picks; without it, toggles (never set here: on)
            key = self.bias_key()
            if key:
                on = bool(c.get("on", not self.cfg["bias_t"].get(key, False)))
                self.cfg["bias_t"][key] = on
                if self.radio:
                    self.radio.set_bias(on)
        elif cmd == "filter_bw":
            widths = FILTER_WIDTHS.get(self.mode)
            if widths:
                now = self.filter_bw()
                if "hz" in c:
                    new = min(widths, key=lambda w: abs(w - float(c["hz"])))
                else:
                    i = min(range(len(widths)), key=lambda j: abs(widths[j] - now))
                    new = widths[max(0, min(len(widths) - 1, i + (1 if c.get("dir", 1) > 0 else -1)))]
                self.cfg["filter_bw"][self.mode] = new
                self.need_tune = True
        elif cmd == "scope_tune":
            self.scope_tune(float(c.get("frac", 0.5)))
        elif cmd == "preset":
            presets = self.groups.get(c.get("group"), [])
            i = c.get("index", -1)
            if "freq" in c and not (0 <= i < len(presets) and presets[i].freq == int(c["freq"])):
                # the list changed under the sender (edited on the face): find it by frequency and name
                i = next((j for j, p in enumerate(presets) if p.freq == int(c["freq"]) and p.name == c.get("name")),
                         next((j for j, p in enumerate(presets) if p.freq == int(c["freq"])), -1))
            if 0 <= i < len(presets):
                p = presets[i]
                self.tune_to(p.freq, p.mode, p.name, c["group"])
                self.tones = self.tone_list([p])
        elif cmd == "scan_group":
            if c.get("group") in self.groups:
                self.group = c["group"]
                self._start_scan(c["group"])
        elif cmd == "skip":
            self.action = "skip"
        elif cmd == "lockout":
            self.action = "lockout"
        elif cmd == "entry":
            self.entry = c.get("text", "")
            self.link.entry(self.entry)
        elif cmd == "calibrate":
            self.link.calibrate()
        elif cmd == "display":
            self.link.backlight(bool(c.get("on", True)))   # TFT follows the dashboard screen
            return
        elif cmd == "reload":       # presets edited on the radio face (written by radio_web.py)
            self.groups = load_groups()
            self.scan_lists = {}
            if self.group not in self.groups:
                self.group = None
            if self.scan and self.scan.name not in self.groups and not any(b.name == self.scan.name for b in BANDS):
                self.stop_scan()
            elif self.scan:
                name, self.scan = self.scan.name, None
                self._start_scan(name)          # with the group's new list (or not at all: every preset skipped)
                self.need_tune = self.scan is None
            elif self.mode == "DMR":
                self.need_tune = True           # the tuned DMR channel's settings may have changed: apply them
            self.groups_rev += 1
        elif cmd in ("preset_add", "preset_remove"):
            if cmd == "preset_add":
                name = self.label or f"{self.freq / 1e6:.4f}".rstrip("0").rstrip(".")
                add_preset(c.get("group") or "FAVORITES", self.freq, self.mode, name)
            else:
                remove_preset(c.get("group"), int(c.get("freq", 0)), c.get("name", ""))
            self.groups = load_groups()
            self.scan_lists = {}
            self.groups_rev += 1       # tells the deck to reload its preset list
        self.remember_band()
        self.save()

    def process_commands(self):
        button = {"band": {"cmd": "band", "dir": 1}, "mode": {"cmd": "mode"}, "scan": {"cmd": "scan"},
                  "sq-": {"cmd": "sq", "delta": -1}, "sq+": {"cmd": "sq", "delta": 1}}
        for b in self.link.take_buttons():
            if b in button:
                self.commands.put(button[b])
        while True:
            try:
                self.apply(self.commands.get_nowait())
            except queue.Empty:
                break
        if self.settle_at and time.monotonic() >= self.settle_at:
            self.settle_at = None
            self.remember_band()
            self.save()

    # ---- state output ---------------------------------------------------------

    def publish(self, freq=None, force=False):
        freq = freq if freq is not None else self.freq
        gain = self.shown_gain()
        info = "G--" if gain is None else f"G{gain:.0f}"
        info += " OFF" if self.cfg["muted"] else f" V{int(self.cfg['volume'] * 100)}"
        label = self.shown_label()
        sent = self.link.status(freq, self.mode, self.state, self.level, self.squelch(),
                                label, info, force=force)
        now = time.monotonic()
        if force or now - self.last_broadcast > 0.2:
            self.last_broadcast = now
            band = band_for(self.freq)
            self.control.broadcast({
                "state": self.state, "open": self.hearing and self.state in ("RX", "HOLD"), "freq": int(freq), "mode": self.mode, "level": round(float(self.level), 1),
                "squelch": self.squelch(), "label": label, "group": self.group,
                "band": band.name if band else "VFO", "step": self.step, "scan": self.scan is not None, "gain": self.shown_gain(),
                "muted": self.cfg["muted"], "volume": self.cfg["volume"], "noise_filter": self.cfg["noise_filter"],
                "filter_bw": self.filter_bw(), "filter_widths": FILTER_WIDTHS.get(self.mode, []),
                # bias-T power at the receiver: true/false once set here, "server" while it was never
                # touched here (a network receiver then has its own setting); null with --sim
                "bias_t": self.cfg["bias_t"].get(self.bias_key(), "server") if self.bias_key() else None,
                "client": self.remote.client if self.remote else None,
                # for the Stream Deck + touch strip: scope chars ('0' + dB above floor) and its span
                "scope": self.link.scope_chars, "span": self.link.span, "groups_rev": self.groups_rev,
                # what the last DMR call or text here used (color code, slot, talkgroup), to save a preset with
                "dmr_heard": self.dmr.heard_on(int(freq)) if self.mode == "DMR" else None})
        return sent

    def shown_label(self):
        """The label, or on DMR/NXDN while a call is on, who is talking (talkgroup and
        radio ID, or the talker alias)."""
        if self.mode in DIGITAL and self.state in ("RX", "HOLD"):
            if not self.dmr.available:
                return "NO DSD-NEO"
            return self.dmr.caller() or self.label
        return self.label

    # ---- main loop ------------------------------------------------------------

    def run(self):
        while not self.quit:
            self.process_commands()
            if self.remote and self.remote.request.is_set():
                self.do_remote()
                continue
            if not self.radio and not self.open_radio():
                continue
            try:
                if self.seek:
                    self.seek_step()
                elif self.scan:
                    self.scan_step()
                else:
                    self.listen()
            except SdrLost:
                self.close_radio()

    def open_radio(self):
        try:
            gain = self.gain_for(self.freq)
            if self.sim:
                self.radio = SimRadio(gain)
            elif self.source["source"] == "network":
                self.radio = TcpRadio(self.source["host"], self.source["port"], gain)
            else:
                self.radio = Radio(gain)
            bias = self.cfg["bias_t"].get(self.bias_key())
            if bias is not None:    # never chosen here: leave the receiver's own setting alone
                self.radio.set_bias(bias)
            self.need_tune = True
            if self.label in ("CHECK USB", "CHECK NETWORK SDR"):
                self.label = ""
            return True
        except Exception as e:
            print("cannot open the dongle:", repr(e), flush=True)
            self.radio = None
            net = self.source["source"] == "network"
            self.state, self.level, self.label = "NO SDR", 0.0, "CHECK NETWORK SDR" if net else "CHECK USB"
            self.publish(force=True)
            time.sleep(2)
            return False

    def close_radio(self):
        if self.radio:
            try:
                self.radio.close()
            except Exception:
                pass
            self.radio = None

    def do_remote(self):
        self.remote.bias = self.cfg["bias_t"].get(self.bias_key()) is True
        self.close_radio()
        self.remote.released.set()
        saved_label = self.label
        self.state, self.level = "REMOTE", 0.0
        self.link.scope_header("REMOTE", 0, 0)
        self.link.scope(np.zeros(SCOPE_COLS), force=True)
        while self.remote.request.is_set() and not self.quit:
            self.label = f"{self.remote.client or ''}"
            self.publish(force=True)
            time.sleep(0.5)
            # local controls can't tune while a client owns the dongle
            self.link.take_buttons()
            while not self.commands.empty():
                self.commands.get_nowait()
        self.remote.finished.wait(10)
        time.sleep(0.5)     # let USB settle before reopening
        self.label = saved_label
        self.need_tune = True
        if self.scan:
            self.link.scope_header(self.scan.name, self.scan.lo, self.scan.hi)

    def scan_step(self):
        s = self.scan
        win = s.windows[self.scan_pos % len(s.windows)]
        self.scan_pos += 1
        self.radio.set_gain(self.gain_for(win.channels[0][1].freq))
        self.radio.tune(win.fc)
        spec = dsp.power_spectrum(self.radio.read(SCAN_AVERAGES * dsp.FFT_SIZE), SCAN_AVERAGES)
        rel = dsp.above_floor(spec)
        levels = np.array([channel_level(rel, a, b, p.mode, spec)
                           for (_, p), (a, b) in zip(win.channels, win.bins)])
        idx = np.array([i for i, _ in win.channels])
        cols = s.cols[idx]
        s.activity[np.unique(cols)] = 0
        np.maximum.at(s.activity, cols, levels)
        self.link.scope(s.activity)
        # A small group fits in one window, so every step looks at every channel at once. Show them in
        # turn, so the display moves through the list instead of sitting on its first channel.
        shown = win.channels[s.shown % len(win.channels)][1]
        self.state, self.level = "SCAN", 0.0
        self.mode = shown.mode
        self.label = f"SCAN {s.name}"
        if self.publish(shown.freq):
            self.scan_at = shown    # the sweep outruns the screen; stop on what was really shown
            s.shown += 1

        now = time.monotonic()
        sq = self.squelch()
        locked = np.array(self.cfg["lockouts"], dtype=np.int64)
        birdies = np.array(self.cfg["birdies"], dtype=np.int64)
        # Active channels in list order, starting after the one held last (its own frequency last of all):
        # two busy channels take turns, and a busy one can't keep the others from ever being heard.
        n = len(s.presets)
        active = [k for k in range(len(levels)) if levels[k] >= max(sq, 3)]
        active.sort(key=lambda k: (win.channels[k][1].freq == s.last_freq, (win.channels[k][0] - s.last - 1) % n))
        for k in active:
            p = win.channels[k][1]
            guard = 2_000 if p.mode in ("USB", "LSB") else MODE_BW[p.mode] // 2
            if (locked.size and np.min(np.abs(locked - p.freq)) < guard) or \
                    (s.by_frequency and birdies.size and np.min(np.abs(birdies - p.freq)) < guard + BIRDIE_GUARD) or \
                    any(abs(p.freq - f) < guard for f, t in self.skipped.items() if t > now):
                continue
            if p.mode == "AM":
                a, b = win.bins[k]
                again = dsp.power_spectrum(self.radio.read(AM_CONFIRM * dsp.FFT_SIZE), AM_CONFIRM)
                if channel_level(dsp.above_floor(again), a, b, p.mode, again) < max(sq, 3):
                    continue
            s.last, s.last_freq = win.channels[k][0], p.freq
            self.hold(p)
            return

    def seek_step(self):
        """Sweep the next window of a SEEK; stop on the nearest signal ahead."""
        sk = self.seek
        s = sk.list
        if sk.pos >= len(sk.order):
            self.seek = None
            self.need_tune = True
            self.label = "SEEK: NOTHING HEARD"
            return
        win = sk.order[sk.pos]
        sk.pos += 1
        self.radio.set_gain(self.gain_for(win.channels[0][1].freq))
        self.radio.tune(win.fc)
        spec = dsp.power_spectrum(self.radio.read(SCAN_AVERAGES * dsp.FFT_SIZE), SCAN_AVERAGES)
        rel = dsp.above_floor(spec)
        levels = np.array([channel_level(rel, a, b, p.mode, spec)
                           for (_, p), (a, b) in zip(win.channels, win.bins)])
        cols = s.cols[np.array([i for i, _ in win.channels])]
        s.activity[np.unique(cols)] = 0
        np.maximum.at(s.activity, cols, levels)
        self.link.scope(s.activity)
        shown = min((p for _, p in win.channels), key=lambda p: sk.ahead(p.freq))
        self.state, self.level = "SEEK", 0.0
        self.label = f"SEEK {'UP' if sk.dir > 0 else 'DOWN'} {s.name}"
        self.publish(shown.freq)

        sq = self.squelch()
        locked = np.array(self.cfg["lockouts"], dtype=np.int64)
        birdies = np.array(self.cfg["birdies"], dtype=np.int64)
        for k in np.argsort(-levels):
            if levels[k] < max(sq, 3):
                break
            p = win.channels[k][1]
            if sk.ahead(p.freq) <= sk.guard:
                continue
            guard = 2_000 if p.mode in ("USB", "LSB") else MODE_BW[p.mode] // 2
            if (locked.size and np.min(np.abs(locked - p.freq)) < guard) or \
                    (birdies.size and np.min(np.abs(birdies - p.freq)) < guard + BIRDIE_GUARD):
                continue
            if p.mode == "AM":
                a, b = win.bins[k]
                again = dsp.power_spectrum(self.radio.read(AM_CONFIRM * dsp.FFT_SIZE), AM_CONFIRM)
                if channel_level(dsp.above_floor(again), a, b, p.mode, again) < max(sq, 3):
                    continue
            sk.found.append((sk.ahead(p.freq), p))
        if sk.found:
            dist, p = min(sk.found, key=lambda f: f[0])
            if sk.pos >= len(sk.order) or dist <= sk.nearest(sk.order[sk.pos]):
                self.seek = None
                self.tune_to(p.freq, p.mode)
                self.settle_at = time.monotonic() + TUNE_SETTLE

    def may_learn(self, scan, freq):
        """Automatic lockouts are for band sweeps only, and never touch a preset."""
        return scan.by_frequency and not any(
            abs(p.freq - freq) <= MODE_BW["NFM"] for ps in self.groups.values() for p in ps)

    def hold(self, p):
        """Stop the scan on a channel until it goes quiet."""
        scan = self.scan
        self.freq, self.mode, self.label = p.freq, p.mode, p.name
        self.need_tune = True
        self.action = None
        self.opened = False
        # everything in the list on this frequency, so the tone can tell them apart
        self.tones = self.tone_list([q for q in scan.presets if q.freq == p.freq])
        if len(self.tones) > 1:
            self.label = "TONE?"     # named once the tone says which one this is
        self.listen(holding=True)
        if self.opened:
            self.heard = (time.monotonic(), self.freq, self.mode, self.label, self.tones)
        if self.scan is scan:
            self.link.scope_header(scan.name, scan.lo, scan.hi)

    def dmr_channel(self, freq, label, mode):
        """(name, DMR settings) of the preset tuned, by frequency and name; (label, None) when it has none
        or the mode isn't DMR. With no name (tuned by hand, or just restarted) the one DMR preset on that
        frequency, if only one has any: its settings, and its name for the texts' inbox."""
        if mode != "DMR":
            return label, None
        on_freq = [p for ps in self.groups.values() for p in ps if p.freq == freq and p.dmr]
        named = [p for p in on_freq if p.name == label]
        if named:
            return label, named[0].dmr
        if not label and len({repr(sorted(p.dmr.items())) for p in on_freq}) == 1:
            return on_freq[0].name, on_freq[0].dmr
        return label, None

    def listen(self, holding=False):
        """Receive the tuned channel. Returns when something needs a retune, or
        when holding, when the signal is gone."""
        radio, freq, mode = self.radio, self.freq, self.mode
        fc = freq - LISTEN_OFFSET
        radio.set_gain(self.gain_for(freq))
        radio.tune(fc)
        self.need_tune = False
        demod = dsp.Demodulator(mode, LISTEN_OFFSET, noise_filter=self.cfg["noise_filter"], bw=self.filter_bw(mode))
        decoder = self.dmr if mode in DIGITAL else None
        if decoder:
            decoder.set_mode(mode)
            decoder.configure(freq, *self.dmr_channel(freq, self.label, mode))
            decoder.flush()
            decoder.ensure_running()
        lo_bin, hi_bin = bin_range(freq, mode, fc)
        offs = dsp.bin_offsets()
        keep = np.nonzero(np.abs(offs) <= SPAN)[0]
        cols = (offs[keep] + SPAN) * SCOPE_COLS / (2 * SPAN)
        cols = np.clip(cols.astype(int), 0, SCOPE_COLS - 1)
        def show_scope_header():
            marker = int(np.clip((freq - fc + SPAN) * SCOPE_COLS / (2 * SPAN), 0, SCOPE_COLS - 1))
            self.link.scope_header(self.scope_name(), fc - SPAN, fc + SPAN, marker)
        if not holding:
            show_scope_header()
        tones = self.tones
        ctcss = [(hz, p) for hz, p in tones if isinstance(hz, float)]
        dcs = {code: p for code, p in tones if isinstance(code, str)}
        detector = dsp.ToneDetector() if ctcss else None
        dcs_detector = dsp.DcsDetector(dcs) if dcs else None
        squelched = bool(tones)
        tone_at = 0.0
        self.state, self.hearing = "HOLD" if holding else "RX", False
        start = last_active = check_start = time.monotonic()
        checking_birdie = holding and not tones    # a matched tone or code proves a real station
        am_audio, floor_sum = [], 0.0
        chan_power, spectra = np.zeros(hi_bin - lo_bin), 0
        ever_open, level, blocks = False, 0.0, 0
        carrier, averaged, readings = 0.0, None, 0
        scan = self.scan
        self.publish(force=True)

        while not self.quit:
            iq = radio.read(BLOCK)
            if blocks % 5 == 0:
                spec = dsp.power_spectrum(iq, 8)
                rel = dsp.above_floor(spec)
                level = float(channel_level(rel, lo_bin, hi_bin, mode, spec))
                self.level = level
                carrier = level
                if mode == "AM":
                    power = 10 ** (spec / 10)
                    averaged = power if averaged is None else averaged + AM_SMOOTH * (power - averaged)
                    readings += 1
                    carrier = 0.0
                    if readings >= AM_READINGS:     # min: the squelch closes as soon as the carrier stops
                        steady = dsp.above_floor(10 * np.log10(averaged))
                        carrier = min(level, float(channel_level(steady, lo_bin, hi_bin, mode)))
                if not holding:
                    scope = np.zeros(SCOPE_COLS)
                    np.maximum.at(scope, cols, rel[keep])
                    self.link.scope(scope)
                if checking_birdie and time.monotonic() - start > 0.5:  # skip tuner settling
                    chan_power += 10 ** (spec[lo_bin:hi_bin] / 10)
                    floor_sum += float(np.mean(spec[lo_bin:hi_bin] - rel[lo_bin:hi_bin]))
                    spectra += 1
            blocks += 1
            now = time.monotonic()
            audio = demod.process(iq)
            if decoder:
                decoder.ensure_running()        # restarts it if it died (rate limited)
                decoder.feed(audio)
                audio = decoder.take(len(audio))
            if checking_birdie and mode == "AM" and now - start > 0.5:
                am_audio.append(float(np.std(demod.raw)))
            if squelched:
                if detector:
                    detector.feed(demod.raw)
                if dcs_detector:
                    dcs_detector.feed(demod.raw)
                if blocks % 5 == 1:
                    match = None
                    if dcs_detector:
                        match = dcs.get(dcs_detector.code())
                    if not match and detector:
                        found = detector.tone()
                        match = None if found is None else next(
                            (p for hz, p in ctcss if abs(hz - found) <= TONE_TOLERANCE), None)
                    if match:
                        tone_at = now
                        self.label = match.name
            sq = self.squelch()
            open_ = sq <= 0 or carrier >= sq - 3
            if mode in ("NFM", *DIGITAL) and sq > 0:
                open_ = open_ and demod.noise < NOISE_SQUELCH
            if squelched and sq > 0 and not decoder:      # DMR/NXDN carry no CTCSS/DCS
                open_ = open_ and now - tone_at <= TONE_HANG
            if decoder and (decoder.voice_active() or decoder.sync_active()):
                open_ = True        # dsd-neo recognises the signal: a real call, however weak it reads
            self.hearing = open_
            if open_:
                last_active = now
                ever_open = True
                self.opened = True
            if not open_:
                audio = np.zeros_like(audio)
            self.tap.write(audio)       # the app has its own volume, and listens with the speaker muted
            if self.cfg["muted"]:
                audio = np.zeros_like(audio)
            self.audio.write(audio * self.cfg["volume"])
            self.publish()

            self.process_commands()
            radio.set_gain(self.gain_for(freq))
            if self.remote and self.remote.request.is_set():
                return
            if self.scan is not scan or self.seek:
                return
            if self.need_tune:
                # a small move within the same mode needs no retune, so audio keeps playing
                if holding or self.mode != mode or abs(self.freq - fc - LISTEN_OFFSET) > FINE_TUNE_RANGE \
                        or self.tones or tones or self.cfg["noise_filter"] != demod.noise_filter \
                        or self.filter_bw(mode) != demod.bw:
                    return
                self.need_tune = False
                freq = self.freq
                demod.set_offset(freq - fc)
                if decoder:
                    # another preset on (nearly) the same frequency: its DMR settings, not the last one's
                    decoder.configure(freq, *self.dmr_channel(freq, self.label, mode))
                    decoder.flush()
                lo_bin, hi_bin = bin_range(freq, mode, fc)
                show_scope_header()
                self.publish(force=True)
                continue
            if not holding:
                continue
            if checking_birdie and now - check_start > BIRDIE_TIME:
                checking_birdie = mode == "AM"  # a burst of noise can hide a spike in one look
                check_start = now
                am = (am_audio, floor_sum / max(spectra, 1)) if mode == "AM" else ()
                if is_birdie(chan_power, spectra, *am):
                    self.spikes_seen[freq] = self.spikes_seen.get(freq, 0) + 1
                    if self.spikes_seen[freq] >= BIRDIE_SIGHTINGS and self.may_learn(scan, freq):
                        self.cfg["birdies"].append(int(fc + offs[lo_bin + int(np.argmax(chan_power))]))
                        self.save()
                    else:
                        self.skipped[freq] = now + SKIP_TIME
                    return
                chan_power, spectra, am_audio, floor_sum = np.zeros(hi_bin - lo_bin), 0, [], 0.0
            if squelched and not ever_open and now - start > FALSE_STOP_TIME:
                self.skipped[freq] = now + TONE_SKIP_TIME   # another user on a shared channel
                return
            if not ever_open and now - start > FALSE_STOP_TIME and mode == "AM":
                self.skipped[freq] = now + TONE_SKIP_TIME   # a noise peak, no carrier
                return
            if not ever_open and mode in DIGITAL and now - start > DIGITAL_STOP_TIME:
                self.skipped[freq] = now + SKIP_TIME    # no frame sync: skip for now, never lock out
                return
            if not ever_open and now - start > FALSE_STOP_TIME and mode == "NFM":
                n = self.false_stops.get(freq, 0) + 1   # raised noise, not a real FM signal
                self.false_stops[freq] = n
                if n >= FALSE_STOP_LOCK and self.may_learn(scan, freq):
                    self.cfg["lockouts"].append(freq)
                    self.save()
                else:
                    self.skipped[freq] = now + SKIP_TIME
                return
            if ever_open:
                self.false_stops.pop(freq, None)
            if self.action == "skip":
                self.skipped[freq] = now + SKIP_TIME
                self.action = None
                return
            if self.action == "lockout":
                self.cfg["lockouts"].append(freq)
                self.action = None
                self.save()
                return
            if now - last_active > HANG_TIME:
                return


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", help="serial port of the Yun display (default: auto-detect)")
    ap.add_argument("--sim", action="store_true", help="simulated signals instead of the dongle")
    args = ap.parse_args()
    core = Core(DisplayLink(args.port), AudioOut(AUDIO_DEVICE), sim=args.sim)

    def bye(signum, _frame):
        # stopped (systemctl, the RADIO key): don't leave the antenna powered
        if isinstance(core.radio, Radio) and core.radio.bias:
            core.radio.set_bias(False)
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    signal.signal(signal.SIGTERM, bye)
    core.run()


if __name__ == "__main__":
    main()
