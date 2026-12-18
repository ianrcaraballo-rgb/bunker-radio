"""DMR text messages heard by the radio, and this station's own DMR ID.

The radio (dmr.py) appends each text dsd-neo decodes to dmr-messages.json; the web
bridge reads it for the radio face, the status board and the apps. Both files are
per machine and stay out of git.

    dmr-messages.json  [{"t": epoch s, "src": id, "dst": id, "slot": 1|2|None,
                         "freq": Hz, "channel": name, "text": str,
                         "via": "monitor" (heard by the second SDR, monitor.py; absent: the radio)}, ...] oldest first
    dmr.json           {"my_id": 3112345}: texts and private calls to this ID are flagged
"""

import json
import os
import time
from pathlib import Path

import platforms

HERE = Path(__file__).parent
MESSAGES_FILE = HERE / "dmr-messages.json"
SETTINGS_FILE = HERE / "dmr.json"
LOCK_FILE = HERE / ".dmr.lock"
KEEP = 500              # messages kept
DUPLICATE_S = 30        # the same text from the same radio within this is one message (sent twice, or seen
                        # in both dsd-neo's console and its event log)
TEXT_MAX = 500


def _locked():
    return platforms.locked(LOCK_FILE)      # fcntl on Linux/Mac, msvcrt on Windows


def _read(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def my_id():
    v = _read(SETTINGS_FILE, {}).get("my_id")
    return v if isinstance(v, int) and v > 0 else None


def set_my_id(value):
    """Save this station's DMR ID (1-16777215), or clear it with an empty value."""
    text = str(value if value is not None else "").strip()
    if text and not (text.isdigit() and 1 <= int(text) <= 16_777_215):
        raise ValueError("DMR ID is a number, 1-16777215")
    with _locked():
        s = _read(SETTINGS_FILE, {})
        if text:
            s["my_id"] = int(text)
        else:
            s.pop("my_id", None)
        _write(SETTINGS_FILE, s)


def add(src, dst, slot, text, freq=None, channel="", via=None):
    """Store a decoded text. False when it repeats one just stored."""
    text = " ".join(str(text).split())[:TEXT_MAX]
    if not text:
        return False
    now = time.time()
    with _locked():
        msgs = _read(MESSAGES_FILE, [])
        for m in reversed(msgs):
            if now - m.get("t", 0) > DUPLICATE_S:
                break
            if m.get("text") == text and m.get("src") == src:
                return False
        msg = {"t": round(now, 1), "src": src, "dst": dst, "slot": slot,
               "freq": freq, "channel": channel, "text": text}
        if via:
            msg["via"] = via
        msgs.append(msg)
        _write(MESSAGES_FILE, msgs[-KEEP:])
    return True


def messages(limit=100):
    """Newest first, each with "to_me" when it was sent to this station's ID."""
    me = my_id()
    msgs = _read(MESSAGES_FILE, [])[-limit:]
    return [{**m, "to_me": bool(me and m.get("dst") == me)} for m in reversed(msgs)]


def clear():
    with _locked():
        _write(MESSAGES_FILE, [])
