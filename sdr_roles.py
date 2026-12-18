"""Which RTL-SDR dongle does what, when more than one is plugged in. No numpy: radio_web.py and
the radio's systemd hooks use it as well as radio.py.

  radio   settings.json "sdr_serial" if set; else the first dongle that isn't the ADS-B one
          (adsb.json "serial"). rtl_tcp, with no -d, takes index 0, which is the same one.
  ADS-B   adsb.json "serial" if set; else, with two or more fitted, the last one that isn't the
          radio's, so the scope runs beside the radio. With one, the dongle is shared: ADS-B
          borrows it while the radio is off (radio_web.adsb_receiver).
  monitor the ADS-B dongle when it isn't the radio's (a second one), while ADS-B isn't running:
          monitor.py watches one channel on it. It lets go of the dongle when ADS-B wants it
          (MONITOR_YIELD, written by radio_web.adsb_receiver) or is running.

    python3 sdr_roles.py               list the dongles and their roles
    python3 sdr_roles.py radio-start   (ExecStartPre of the radio) stop ADS-B if it holds the radio's dongle
"""

import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import platforms

LIBRTLSDR = platforms.librtlsdr()     # the driver rtl_tcp uses
HERE = Path(__file__).resolve().parent
SETTINGS_FILE = HERE / "settings.json"
ADSB_FILE = HERE / "adsb.json"
ADSB_ENV = HERE / "adsb-device.env"              # read by bunker-adsb.service: ADSB_DEVICE=<index>
_RUNTIME = platforms.runtime_dir()
MONITOR_YIELD = _RUNTIME / "bunker-monitor-yield"     # present: ADS-B wants the second dongle
MONITOR_STATUS = _RUNTIME / "bunker-monitor.json"     # monitor.py's state, for radio_web
RADIO_HELD = _RUNTIME / "bunker-radio-dongle"         # serial of the dongle radio.py has open now


def radio_held():
    """The serial of the dongle the radio has open, or "". The order dongles are listed in can change
    when one is plugged in while the radio runs, so the index radio_index works out may no longer be
    the one it holds."""
    try:
        return RADIO_HELD.read_text().strip()
    except OSError:
        return ""


def note_radio_held(serial):
    try:
        if serial:
            RADIO_HELD.write_text(serial + "\n")
        else:
            RADIO_HELD.unlink()
    except OSError:
        pass


def _lib():
    return ctypes.CDLL(LIBRTLSDR)


def serials(lib=None):
    """The serial of each dongle, by index. Reading them doesn't need the dongle free."""
    try:
        lib = lib or _lib()
    except OSError:
        return []
    lib.rtlsdr_get_device_count.restype = ctypes.c_uint32
    lib.rtlsdr_get_device_usb_strings.restype = ctypes.c_int
    out = []
    for i in range(lib.rtlsdr_get_device_count()):
        m, p, s = (ctypes.create_string_buffer(256) for _ in range(3))
        lib.rtlsdr_get_device_usb_strings(ctypes.c_uint32(i), m, p, s)
        out.append(s.value.decode(errors="replace"))
    return out


def dongles(lib=None):
    """[{"index", "serial", "product"}] for the settings page and the scope."""
    try:
        lib = lib or _lib()
    except OSError:
        return []
    lib.rtlsdr_get_device_count.restype = ctypes.c_uint32
    out = []
    for i in range(lib.rtlsdr_get_device_count()):
        m, p, s = (ctypes.create_string_buffer(256) for _ in range(3))
        lib.rtlsdr_get_device_usb_strings(ctypes.c_uint32(i), m, p, s)
        out.append({"index": i, "serial": s.value.decode(errors="replace"),
                    "product": " ".join(x.value.decode(errors="replace") for x in (m, p)).strip()})
    return out


def _setting(path, key):
    try:
        return str(json.loads(path.read_text()).get(key) or "")
    except (OSError, ValueError, AttributeError):
        return ""


def radio_index(found=None):
    """The radio's dongle by index, or None: not fitted (or its named one isn't)."""
    found = serials() if found is None else found
    if not found:
        return None
    want = os.environ.get("BUNKER_SDR_SERIAL") or _setting(SETTINGS_FILE, "sdr_serial")
    if want:
        return found.index(want) if want in found else None
    adsb = _setting(ADSB_FILE, "serial")
    free = [i for i, s in enumerate(found) if not adsb or s != adsb]
    mon = monitor_held()
    if len(free) > 1 and mon in found:
        free = [i for i in free if found[i] != mon] or free    # leave the monitor its dongle
    return free[0] if free else None


def monitor_held():
    """The serial of the dongle monitor.py has open now, or "" (from its state file, if fresh)."""
    try:
        st = json.loads(MONITOR_STATUS.read_text())
        return str(st.get("dongle") or "") if time.time() - float(st.get("t", 0)) < 5 else ""
    except (OSError, ValueError, TypeError, AttributeError):
        return ""


def adsb_index(found=None):
    """(index, shared) of the dongle ADS-B should use; (None, False) with none plugged in.
    shared: it is the radio's own, so the radio must be off."""
    found = serials() if found is None else found
    if not found:
        return None, False
    named = _setting(ADSB_FILE, "serial")
    radio = radio_index(found)
    held = radio_held()
    if held in found and found.count(held) == 1:
        radio = found.index(held)       # what it really has open beats what it would pick now
    if named and named in found and found.count(named) == 1:
        i = found.index(named)
        return i, i == radio
    others = [i for i in range(len(found)) if i != radio]
    if others:
        return others[-1], False
    return 0, True


def monitor_index(found=None):
    """The dongle monitor.py may use: the second one (ADS-B's when that isn't the radio's), or None."""
    index, shared = adsb_index(found)
    return None if shared else index


def write_adsb_env(index):
    tmp = ADSB_ENV.with_suffix(".tmp")
    tmp.write_text(f"ADSB_DEVICE={int(index)}\n")
    tmp.replace(ADSB_ENV)


def _sudo_systemctl(*args):
    if not platforms.IS_LINUX:      # no readsb service on a Mac or a PC
        return
    try:
        subprocess.run(["sudo", "-n", "/usr/bin/systemctl", *args], timeout=20,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        pass


def radio_start():
    """Before the radio opens its dongle: ADS-B lets go of it if it is on that same one, and so does
    the monitor (restarted, it takes the other dongle)."""
    found = serials()
    r = radio_index(found)
    if r is not None and monitor_held() == found[r]:
        platforms.service_restart("monitor")
    try:
        running = int(_setting_env("ADSB_DEVICE"))
    except ValueError:
        running = 0
    if radio_index(found) in (None, running) or len(found) < 2:
        _sudo_systemctl("stop", "bunker-adsb.service")


def _setting_env(key):
    try:
        for line in ADSB_ENV.read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() == key:
                return v.strip()
    except OSError:
        pass
    return ""


if __name__ == "__main__":
    if sys.argv[1:] == ["radio-start"]:
        radio_start()
    else:
        found = serials()
        r, (a, shared) = radio_index(found), adsb_index(found)
        for d in dongles():
            roles = [n for n, i in (("RADIO", r), ("ADS-B" + (" (shared)" if shared else ""), a)) if i == d["index"]]
            print(f'{d["index"]}: {d["product"]}  SN {d["serial"]}  {" + ".join(roles) or "-"}')
