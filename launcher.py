#!/usr/bin/env python3
"""Installs from the public release: what starts at login (a launchd agent on a Mac, a Startup-folder
shortcut on Windows, a systemd --user service on Linux). It runs radio_web.py, which runs the radio and the monitor, and starts it again if it
stops: after an update (radio_web.py exits on its own to load the new code) or a crash.
On a bunker machine its own systemd units do this instead.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import platforms  # noqa: E402


def main():
    os.chdir(HERE)
    env = dict(os.environ, BUNKER_WEB_BIND=os.environ.get("BUNKER_WEB_BIND", "0.0.0.0"), PYTHONUNBUFFERED="1")
    log = platforms.runtime_dir() / "bunker-web.log"
    flags = subprocess.CREATE_NO_WINDOW if platforms.IS_WIN else 0
    while True:
        started = time.monotonic()
        with open(log, "ab") as out:
            code = subprocess.call([sys.executable, "-u", str(HERE / "radio_web.py")], cwd=str(HERE), env=env,
                                   stdout=out, stderr=subprocess.STDOUT, creationflags=flags)
        # a quick crash loop (port taken by another copy, broken update) waits longer
        time.sleep(1 if code == 3 else 3 if time.monotonic() - started > 30 else 15)


if __name__ == "__main__":
    main()
