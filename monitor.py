#!/usr/bin/env python3
"""Dual-band monitor: the second RTL-SDR watches one channel while the radio (radio.py) uses the first.

It tunes the channel in monitor.json and keeps a log of activity on it. On a DMR or NXDN channel it
runs its own dsd-neo, so texts sent there land in the same inbox as the radio's (dmr_inbox, marked
"via": "monitor"). With AUDIO on, what it hears also plays through the desktop's output, mixed
with the radio's.

ADS-B comes first: the second dongle is also the radar's local receiver. While ADS-B runs, or wants
the dongle (sdr_roles.MONITOR_YIELD, written by radio_web.adsb_receiver before it starts readsb),
the monitor lets go and waits; it picks the channel up again once ADS-B is stopped. With only one
dongle plugged in there is nothing to monitor with, and it says so.

    monitor.json   {"on": bool, "freq": Hz, "mode": "NFM"|..., "name": preset name, "audio": bool,
                    "volume": 0-1, "squelch": dB or null (the mode's default)}   written by radio_web
    $XDG_RUNTIME_DIR/bunker-monitor.json   its state, rewritten twice a second (see Monitor.status)

Runs as bunker-monitor.service (systemd --user), always on: turning the monitor off in monitor.json
only closes the dongle.
"""

import json
import os
import subprocess
import time
from pathlib import Path

import numpy as np

import dsp
import sdr_roles
from dmr import DmrDecoder
from plan import DIGITAL, MODE_SQUELCH, MODES, band_for, load_groups
from radio import (AUDIO_DEVICE, BLOCK, DEFAULT_GAIN, LISTEN_OFFSET, NOISE_SQUELCH, AudioOut, Radio,
                   SdrLost, bin_range, channel_level)

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "monitor.json"
SETTINGS_FILE = HERE / "settings.json"
STATUS_FILE = sdr_roles.MONITOR_STATUS
ADSB_SERVICE = "bunker-adsb.service"
HANG = 2.0              # seconds after the signal drops that one burst of activity counts as over
LOG_KEEP = 30           # activity entries kept in the status
CHECK_S = 1.0           # how often the config and ADS-B are looked at
RETRY_S = 3.0           # after the dongle failed to open or went away
STATUS_S = 0.5


def load_config():
    try:
        c = json.loads(CONFIG_FILE.read_text())
    except (OSError, ValueError):
        c = {}
    if not isinstance(c, dict):
        c = {}
    mode = c.get("mode") if c.get("mode") in MODES else "NFM"
    try:
        freq = int(c.get("freq") or 0)
    except (TypeError, ValueError):
        freq = 0
    sq = c.get("squelch")
    return {"on": bool(c.get("on")) and freq > 0, "freq": freq, "mode": mode, "name": str(c.get("name") or "")[:24],
            "audio": bool(c.get("audio")), "volume": min(1.0, max(0.0, float(c.get("volume", 0.8) or 0))),
            "squelch": float(sq) if isinstance(sq, (int, float)) else None}


def save_config(cfg):
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=1))
    tmp.replace(CONFIG_FILE)


def dmr_settings(freq, name, mode):
    """(name, settings) as radio.Core.dmr_channel finds them: the preset of that name on that frequency,
    else the one DMR preset there if only one has any."""
    if mode != "DMR":
        return name, None
    try:
        groups = load_groups()
    except Exception:
        return name, None
    on_freq = [p for ps in groups.values() for p in ps if p.freq == freq and p.dmr]
    named = [p for p in on_freq if p.name == name]
    if named:
        return name, named[0].dmr
    if not name and len({repr(sorted(p.dmr.items())) for p in on_freq}) == 1:
        return on_freq[0].name, on_freq[0].dmr
    return name, None


def gain_for(freq):
    """The radio's gain for that band (settings.json), so the monitor hears it as the radio does."""
    band = band_for(freq)
    try:
        gains = json.loads(SETTINGS_FILE.read_text()).get("gain", {})
    except (OSError, ValueError):
        gains = {}
    return float(gains.get(band.name if band else "VFO", band.gain if band else DEFAULT_GAIN))


def adsb_running():
    try:
        r = subprocess.run(["systemctl", "is-active", ADSB_SERVICE], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.stdout.strip() in ("active", "activating")


class Monitor:
    def __init__(self):
        self.radio = None
        self.serial = ""
        self.tuned = None           # (freq, mode, name) the receiver is set up for
        self.demod = None
        self.decoder = None
        self.audio = None
        self.cfg = load_config()
        self.cfg_mtime = None
        self.state, self.msg = "OFF", ""
        self.level = 0.0
        self.open = False
        self.last_active = None     # epoch of the last moment the channel was open
        self.burst = None           # [start epoch, last open epoch, caller] of the activity going on
        self.log = []               # newest first: {"t", "dur", "caller"}
        self.retry_at = 0.0
        self.checked = 0.0
        self.adsb = False
        self.status_at = 0.0

    # ---- what it should be doing -------------------------------------------------

    def check(self):
        now = time.monotonic()
        if now - self.checked < CHECK_S:
            return
        self.checked = now
        try:
            m = CONFIG_FILE.stat().st_mtime
        except OSError:
            m = None
        if m != self.cfg_mtime:
            self.cfg_mtime = m
            self.cfg = load_config()
        self.adsb = sdr_roles.MONITOR_YIELD.exists() or adsb_running()

    def blocked(self):
        """Why the dongle must stay closed now, as (state, message); None: go ahead."""
        if not self.cfg["on"]:
            return "OFF", ""
        if self.adsb:
            return "ADSB", "the second SDR is the ADS-B receiver now; stop ADS-B to resume"
        return None

    # ---- the dongle ---------------------------------------------------------------

    def release(self):
        if self.decoder:
            self.decoder.close()
        if self.radio:
            try:
                self.radio.close()
            except Exception:
                pass
            print("monitor: dongle released", flush=True)
        self.radio, self.tuned = None, None
        self.end_burst(force=True)
        self.open, self.level = False, 0.0

    def acquire(self):
        if time.monotonic() < self.retry_at:
            return False
        found = sdr_roles.serials()
        index = sdr_roles.monitor_index(found)
        if index is None:
            self.state, self.msg = "NO SDR", ("plug in a second SDR to monitor with" if len(found) < 2
                                              else "both SDRs are taken by the radio")
            self.retry_at = time.monotonic() + RETRY_S
            return False
        try:
            self.radio = Radio(gain_for(self.cfg["freq"]), index=index)
        except SdrLost:
            self.state, self.msg = "NO SDR", "the second SDR is busy or unplugged"
            self.radio = None
            self.retry_at = time.monotonic() + RETRY_S
            return False
        self.serial = found[index]
        print(f"monitor: opened dongle {index} (SN {self.serial})", flush=True)
        return True

    def tune(self):
        freq, mode, name = self.cfg["freq"], self.cfg["mode"], self.cfg["name"]
        fc = freq - LISTEN_OFFSET
        self.radio.set_gain(gain_for(freq))
        self.radio.tune(fc)
        self.demod = dsp.Demodulator(mode, LISTEN_OFFSET)
        self.bins = bin_range(freq, mode, fc)
        if mode in DIGITAL:
            if not self.decoder:
                self.decoder = DmrDecoder(tag="monitor")
            self.decoder.set_mode(mode)
            self.decoder.configure(freq, *dmr_settings(freq, name, mode))
            self.decoder.flush()
            self.decoder.ensure_running()
        elif self.decoder:
            self.decoder.close()
        if self.tuned and self.tuned[:2] != (freq, mode):
            self.end_burst(force=True)
            self.log.clear()
            self.last_active = None
        self.tuned = (freq, mode, name)
        self.blocks = 0
        print(f"monitor: {name or 'channel'} {freq / 1e6:.4f} MHz {mode}", flush=True)

    # ---- receiving ----------------------------------------------------------------

    def squelch(self):
        sq = self.cfg["squelch"]
        if sq is not None:
            return sq
        band = band_for(self.cfg["freq"])
        return band.squelch if band and band.squelch is not None else MODE_SQUELCH[self.cfg["mode"]]

    def step(self):
        mode = self.tuned[1]
        iq = self.radio.read(BLOCK)
        if self.blocks % 5 == 0:
            spec = dsp.power_spectrum(iq, 8)
            rel = dsp.above_floor(spec)
            lo, hi = self.bins
            self.level = float(channel_level(rel, lo, hi, mode, spec))
        self.blocks += 1
        audio = self.demod.process(iq)
        dec = self.decoder if mode in DIGITAL else None
        if dec:
            dec.ensure_running()
            dec.feed(audio)
            audio = dec.take(len(audio))
        sq = self.squelch()
        open_ = sq <= 0 or self.level >= sq - 3
        if mode in ("NFM", *DIGITAL) and sq > 0:
            open_ = open_ and self.demod.noise < NOISE_SQUELCH
        if dec and (dec.voice_active() or dec.sync_active()):
            open_ = True
        self.open = open_
        now = time.time()
        if open_:
            self.last_active = now
            caller = dec.caller() if dec else ""
            if self.burst and now - self.burst[1] <= HANG:
                self.burst[1] = now
                self.burst[2] = caller or self.burst[2]
            else:
                self.end_burst(force=True)
                self.burst = [now, now, caller]
        else:
            self.end_burst()
        if self.cfg["audio"]:
            if not self.audio:
                self.audio = AudioOut(AUDIO_DEVICE)
            self.audio.write((audio if open_ else np.zeros_like(audio)) * self.cfg["volume"])

    def end_burst(self, force=False):
        b = self.burst
        if b and (force or time.time() - b[1] > HANG):
            self.log.insert(0, {"t": round(b[0], 1), "dur": round(b[1] - b[0], 1), "caller": b[2]})
            del self.log[LOG_KEEP:]
            self.burst = None

    # ---- state for radio_web --------------------------------------------------------

    def status(self, force=False):
        now = time.monotonic()
        if not force and now - self.status_at < STATUS_S:
            return
        self.status_at = now
        c = self.cfg
        dec = self.decoder if self.tuned and self.tuned[1] in DIGITAL else None
        st = {"t": round(time.time(), 1), "state": self.state, "msg": self.msg,
              "freq": c["freq"], "mode": c["mode"], "name": c["name"], "audio": c["audio"], "volume": c["volume"],
              "squelch": self.squelch() if c["freq"] else None, "level": round(self.level, 1),
              "open": self.open, "last_active": self.last_active, "dongle": self.serial if self.radio else "",
              "caller": dec.caller() if dec else "",
              "decoder": (dec.available and bool(dec.proc and dec.proc.poll() is None)) if dec else None,
              "log": ([{"t": round(self.burst[0], 1), "dur": round(self.burst[1] - self.burst[0], 1),
                        "caller": self.burst[2], "now": True}] if self.burst else []) + self.log}
        try:
            tmp = STATUS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(st))
            tmp.replace(STATUS_FILE)
        except OSError:
            pass

    def run(self):
        print("monitor: started", flush=True)
        while True:
            self.check()
            why = self.blocked()
            if why:
                if self.radio:
                    self.release()
                self.state, self.msg = why
                self.status()
                time.sleep(0.5)
                continue
            if not self.radio and not self.acquire():
                self.status()
                time.sleep(0.5)
                continue
            if self.tuned != (self.cfg["freq"], self.cfg["mode"], self.cfg["name"]):
                self.tune()
            try:
                self.step()
            except SdrLost:
                print("monitor: dongle lost", flush=True)
                self.release()
                self.state, self.msg = "NO SDR", "the second SDR stopped answering"
                self.retry_at = time.monotonic() + RETRY_S
                continue
            self.state = "ACTIVE" if self.open else "WATCH"
            self.msg = ""
            self.status()


def main():
    mon = Monitor()
    try:
        mon.run()
    finally:
        mon.release()
        mon.state, mon.msg = "OFF", "monitor service stopped"
        mon.status(force=True)


if __name__ == "__main__":
    main()
