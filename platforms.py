"""What differs between Linux (the bunker machines: systemd, NetworkManager), macOS and Windows.

On Linux each part runs as its own systemd --user service. On a Mac or a Windows PC there is no
systemd: radio_web.py is started at login (a launchd agent, or a Startup-folder shortcut) and runs
the radio and the monitor itself as child processes (Supervisor), restarting them if they die.
Everything that turns a part on or off goes through service_start / service_stop / service_active,
so the rest of the program doesn't care which.

The SDR driver (librtlsdr), rtl_tcp and dsd-neo are looked for where each system's installer puts
them: /usr/local on Linux (deploy/install-dsd-neo.sh, the RTL-SDR build), Homebrew on a Mac, and
the app's own bin folder (bin/) on a Mac or a PC.
"""

import contextlib
import ctypes.util
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
IS_LINUX = not IS_WIN and not IS_MAC
HERE = Path(__file__).resolve().parent
BIN = HERE / "bin"              # the Mac/Windows installers put rtl_tcp, the driver and dsd-neo here
PY = sys.executable

if IS_WIN:
    import msvcrt
else:
    import fcntl


def runtime_dir():
    """Where the parts leave each other small state files (cleared at reboot on Linux)."""
    d = os.environ.get("XDG_RUNTIME_DIR")
    if d:
        return Path(d)
    p = Path(tempfile.gettempdir()) / f"bunker-radio-{os.environ.get('USER') or os.environ.get('USERNAME') or 'user'}"
    p.mkdir(parents=True, exist_ok=True)
    return p


@contextlib.contextmanager
def locked(path):
    """An exclusive lock on a lock file, between processes (fcntl.flock / msvcrt.locking)."""
    with open(path, "a+") as f:
        if IS_WIN:
            f.seek(0)
            while True:
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:         # LK_LOCK gives up after 10 s; keep waiting
                    time.sleep(0.1)
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)


def _first(paths):
    for p in paths:
        if p and Path(p).exists():
            return str(p)
    return None


DSD = BIN / "dsd-neo"    # dsd-neo's portable package, unpacked: it brings its own RTL-SDR driver (and libusb)


def librtlsdr():
    """The RTL-SDR driver library to load with ctypes: dsd-neo's own on a Mac (macOS 26, Apple silicon)
    or a PC, else Homebrew's (brew install librtlsdr) on an older or Intel Mac."""
    if IS_WIN:
        return _first([DSD / "rtlsdr.dll", BIN / "rtlsdr.dll"]) or "rtlsdr.dll"
    if IS_MAC:
        return _first([DSD / "lib" / "librtlsdr.0.dylib", "/opt/homebrew/lib/librtlsdr.dylib",
                       "/usr/local/lib/librtlsdr.dylib"]) or ctypes.util.find_library("rtlsdr") or "librtlsdr.dylib"
    return _first(["/usr/local/lib/librtlsdr.so.0"]) or ctypes.util.find_library("rtlsdr") or "librtlsdr.so.0"


def rtl_tcp():
    exe = "rtl_tcp.exe" if IS_WIN else "rtl_tcp"
    return _first([BIN / exe, "/usr/local/bin/rtl_tcp", "/opt/homebrew/bin/rtl_tcp"]) or exe


def dsd_neo_candidates():
    if IS_WIN:
        return [DSD / "dsd-neo.exe"]
    return [DSD / "dsd-neo.sh", "/usr/local/bin/dsd-neo", Path.home() / ".local/bin/dsd-neo", "/opt/homebrew/bin/dsd-neo"]


# ---------------------------------------------------------------- the parts, on or off

LINUX_UNITS = {"radio": "bunker-radio.service", "monitor": "bunker-monitor.service"}
SCRIPTS = {"radio": "radio.py", "monitor": "monitor.py"}


class Supervisor:
    """Mac/Windows: radio_web.py runs the radio and the monitor as child processes."""

    def __init__(self):
        self.procs = {}
        self.wanted = set()
        self.lock = threading.Lock()
        self.started = False

    def _spawn(self, name):
        if name == "radio":         # what bunker-radio.service's ExecStartPre does on Linux
            try:
                import sdr_roles
                threading.Thread(target=sdr_roles.radio_start, daemon=True).start()
                time.sleep(0.5)
            except Exception as e:
                print("radio_start:", e, flush=True)
        log = open(runtime_dir() / f"bunker-{name}.log", "ab")
        flags = subprocess.CREATE_NO_WINDOW if IS_WIN else 0
        self.procs[name] = subprocess.Popen([PY, "-u", str(HERE / SCRIPTS[name])], cwd=str(HERE),
                                            stdout=log, stderr=subprocess.STDOUT, creationflags=flags)

    def start(self, name):
        with self.lock:
            self.wanted.add(name)
            p = self.procs.get(name)
            if not p or p.poll() is not None:
                self._spawn(name)
        self._watch()

    def stop(self, name):
        with self.lock:
            self.wanted.discard(name)
            p = self.procs.pop(name, None)
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()

    def active(self, name):
        p = self.procs.get(name)
        return bool(p and p.poll() is None)

    def _watch(self):
        if self.started:
            return
        self.started = True

        def run():          # Restart=always, RestartSec=3
            while True:
                time.sleep(3)
                with self.lock:
                    for name in list(self.wanted):
                        p = self.procs.get(name)
                        if not p or p.poll() is not None:
                            self._spawn(name)
        threading.Thread(target=run, daemon=True).start()

    def stop_all(self):
        for name in list(self.procs):
            self.stop(name)


SUPERVISOR = Supervisor()


def _systemctl(*args, timeout=30):
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def service_active(name):
    if IS_LINUX:
        r = _systemctl("is-active", LINUX_UNITS[name], timeout=5)
        return bool(r) and r.stdout.strip() in ("active", "activating")
    return SUPERVISOR.active(name)


def service_start(name):
    if IS_LINUX:
        _systemctl("start", LINUX_UNITS[name])
    else:
        SUPERVISOR.start(name)


def service_stop(name):
    if IS_LINUX:
        _systemctl("stop", LINUX_UNITS[name])
    else:
        SUPERVISOR.stop(name)


def service_restart(name):
    if IS_LINUX:
        _systemctl("restart", LINUX_UNITS[name])
    else:
        SUPERVISOR.stop(name)
        SUPERVISOR.start(name)


# ---------------------------------------------------------------- Bonjour (Mac/Windows; Linux: avahi)

def announce(port):
    """Announce the bridge as _bunkerradio._tcp, as deploy/phone-access.sh does with avahi on Linux,
    so the iPhone and Android apps find it. Needs the zeroconf package; quietly skipped without it."""
    if IS_LINUX:
        return None
    try:
        import socket
        from zeroconf import ServiceInfo, Zeroconf
    except ImportError:
        print("zeroconf not installed: the apps won't find this machine by themselves", flush=True)
        return None
    host = socket.gethostname().split(".")[0]
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        addr = s.getsockname()[0]
        s.close()
    except OSError:
        addr = "127.0.0.1"
    info = ServiceInfo("_bunkerradio._tcp.local.", f"Bunker Radio on {host}._bunkerradio._tcp.local.",
                       addresses=[socket.inet_aton(addr)], port=port, server=f"{host}.local.")
    zc = Zeroconf()
    zc.register_service(info, allow_name_change=True)
    print(f"announced with Bonjour as Bunker Radio on {host} ({addr}:{port})", flush=True)
    return zc
