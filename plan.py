"""Band plan and preset groups.

Bands are what the BAND button steps through. Groups are named preset lists:
built in (CB, GMRS, MURS, NOAA) plus every CSV file in presets/, then the presets
added and removed from the Stream Deck (presets/edits.json). Frequencies are in
Hz. Below 24 MHz the dongle uses direct sampling and needs an HF antenna.
"""

import csv
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import platforms

kHz = 1_000
MHz = 1_000_000
PRESET_DIR = Path(__file__).with_name("presets")

MODES = ["NFM", "AM", "USB", "LSB", "WFM", "DMR", "NXDN"]
DIGITAL = ("DMR", "NXDN")          # FM-demodulated, voice from dsd-neo (dmr.py)
MODE_BW = {"NFM": 12_500, "AM": 8_000, "USB": 3_000, "LSB": 3_000, "WFM": 180_000, "DMR": 12_500, "NXDN": 12_500}
FM_MODES = ("NFM", "WFM", "DMR", "NXDN")    # energy fills the channel; measured as its average
# Default squelch per mode, dB above the noise floor (FM modes are measured as the
# average across the channel, the others as the strongest point in it)
MODE_SQUELCH = {"NFM": 6.0, "AM": 8.0, "USB": 12.0, "LSB": 12.0, "WFM": 10.0, "DMR": 6.0, "NXDN": 6.0}
DEFAULT_GAIN = 40.2  # measured on this dongle: no clipping away from broadcast FM, UHF needs it


@dataclass
class Preset:
    freq: int
    mode: str
    name: str
    tone: str = ""
    skip: bool = False      # left out of scans (always-on stations: NOAA weather, ATIS; noisy channels)
    dmr: dict = None        # DMR channel settings (check_dmr): color code, slot, talkgroup, encryption


@dataclass
class Band:
    name: str
    mode: str
    lo: int
    hi: int
    step: int
    default: int
    gain: float = DEFAULT_GAIN
    squelch: float = None   # instead of the mode's default squelch


BANDS = [
    # broadcast AM, Americas 10 kHz channels (direct sampling: needs an HF/MW antenna)
    Band("AM RADIO", "AM", 530 * kHz, 1_700 * kHz, 10 * kHz, 740 * kHz),
    Band("160M", "LSB", 1_800 * kHz, 2_000 * kHz, 1 * kHz, 1_900 * kHz),
    Band("80M", "LSB", 3_500 * kHz, 4_000 * kHz, 1 * kHz, 3_900 * kHz),
    Band("40M", "LSB", 7_000 * kHz, 7_300 * kHz, 1 * kHz, 7_200 * kHz),
    Band("30M", "USB", 10_100 * kHz, 10_150 * kHz, 1 * kHz, 10_130 * kHz),
    Band("20M", "USB", 14_000 * kHz, 14_350 * kHz, 1 * kHz, 14_250 * kHz),
    Band("17M", "USB", 18_068 * kHz, 18_168 * kHz, 1 * kHz, 18_130 * kHz),
    Band("15M", "USB", 21_000 * kHz, 21_450 * kHz, 1 * kHz, 21_300 * kHz),
    Band("12M", "USB", 24_890 * kHz, 24_990 * kHz, 1 * kHz, 24_950 * kHz),
    # steady signals ~12 dB over the floor on channels 1, 2 and 12 (2026-10-30) stop the
    # scan at the AM default; at 16 it keeps moving
    Band("CB", "AM", 26_965 * kHz, 27_405 * kHz, 10 * kHz, 27_185 * kHz, squelch=16.0),
    Band("10M", "USB", 28_000 * kHz, 29_700 * kHz, 1 * kHz, 28_400 * kHz),
    # broadcast FM, Americas channels on odd tenths; strong stations overload the dongle
    # above about 20 dB of gain (see README), so this band starts lower
    Band("FM RADIO", "WFM", 87_900 * kHz, 107_900 * kHz, 200 * kHz, 100_100 * kHz, gain=15.7),
    Band("AIR", "AM", 118 * MHz, 137 * MHz, 25 * kHz, 121_500 * kHz),
    Band("2M", "NFM", 144 * MHz, 148 * MHz, 5 * kHz, 146_520 * kHz),
    Band("MARINE", "NFM", 156_025 * kHz, 157_425 * kHz, 25 * kHz, 156_800 * kHz),
    Band("70CM", "NFM", 420 * MHz, 450 * MHz, 5 * kHz, 446 * MHz),
    Band("GMRS", "NFM", 462_550 * kHz, 467_725 * kHz, 12_500, 462_562_500),
]


def band_for(freq):
    for b in BANDS:
        if b.lo <= freq <= b.hi:
            return b
    return None


# kHz, channels 1-40: not evenly spaced, and 23 sits above 24 and 25
CB_CHANNELS = (26_965, 26_975, 26_985, 27_005, 27_015, 27_025, 27_035, 27_055, 27_065, 27_075,
               27_085, 27_105, 27_115, 27_125, 27_135, 27_155, 27_165, 27_175, 27_185, 27_205,
               27_215, 27_225, 27_255, 27_235, 27_245, 27_265, 27_275, 27_285, 27_295, 27_305,
               27_315, 27_325, 27_335, 27_345, 27_355, 27_365, 27_375, 27_385, 27_395, 27_405)


def _builtin_groups():
    gmrs = ([Preset(462_562_500 + i * 25_000, "NFM", f"GMRS {i + 1}") for i in range(7)]
            + [Preset(467_562_500 + i * 25_000, "NFM", f"FRS {i + 8}") for i in range(7)]
            + [Preset(462_550_000 + i * 25_000, "NFM", f"GMRS {i + 15}") for i in range(8)])
    murs = [Preset(int(f * 1e6), "NFM", f"MURS {i + 1}")
            for i, f in enumerate((151.82, 151.88, 151.94, 154.57, 154.60))]
    noaa = [Preset(162_400_000 + i * 25_000, "NFM", f"WX {i + 1}") for i in range(7)]
    cb = [Preset(f * kHz, "AM", f"CB {i + 1}") for i, f in enumerate(CB_CHANNELS)]
    return {"CB": cb, "GMRS": gmrs, "MURS": murs, "NOAA": noaa}


# Accepted CSV headers (lower case), first match wins
_FREQ = ("output", "rx", "rx frequency", "rx freq", "frequency", "freq", "receive")
_NAME = ("name", "callsign", "call", "label", "location", "description", "comment")
_MODE = ("mode",)
_GROUP = ("group", "service")
_TONE = ("squelch", "ctcss", "pl")   # receive squelch: tone in Hz, or D and an octal DCS code
_SKIP = ("skip", "scan skip", "noscan")   # yes/1/x/true: not scanned


def _pick(row, names):
    for n in names:
        v = row.get(n)
        if v and v.strip():
            return v.strip()
    return ""


def _group_for(freq):
    if 144 * MHz <= freq <= 148 * MHz:
        return "2M RPT"
    if 420 * MHz <= freq <= 450 * MHz:
        return "70CM RPT"
    if 462 * MHz <= freq <= 468 * MHz:
        return "GMRS RPT"
    return "OTHER"


def _mode(text):
    text = text.upper()
    if text in MODES:
        return text
    if text in ("FM", "WFM", "BFM", "FMW"):
        return "WFM" if text != "FM" else "NFM"
    if text in ("DIG", "DIGITAL", "MOTOTRBO", "TRBO"):
        return "DMR"
    if text in ("NXDN96", "NXDN48", "NEXEDGE", "IDAS"):
        return "NXDN"
    return "NFM"


def load_csv(path, groups):
    with open(path, newline="", encoding="utf-8-sig") as f:
        for raw in csv.DictReader(f):
            row = {(k or "").strip().lower(): v for k, v in raw.items()}
            try:
                mhz = float(_pick(row, _FREQ).lower().replace("mhz", ""))
            except ValueError:
                continue
            freq = int(round(mhz * MHz))
            name = _pick(row, _NAME) or f"{mhz:.4f}"
            group = _pick(row, _GROUP).upper() or _group_for(freq)
            preset = Preset(freq, _mode(_pick(row, _MODE)), name, _pick(row, _TONE),
                            _pick(row, _SKIP).lower() in ("1", "y", "yes", "x", "true", "skip"))
            groups.setdefault(group, []).append(preset)


EDITS_FILE = PRESET_DIR / "edits.json"     # presets added/removed/edited from the deck and the radio face
EDITS_LOCK = PRESET_DIR / ".edits.lock"    # the radio and the web bridge both write edits.json
NAME_MAX = 24


def _locked():
    return platforms.locked(EDITS_LOCK)      # fcntl on Linux/Mac, msvcrt on Windows


def _load_edits():
    try:
        e = json.loads(EDITS_FILE.read_text())
    except (OSError, ValueError):
        e = {}
    return {"added": e.get("added", []), "removed": e.get("removed", []), "groups": e.get("groups", {}),
            "new": e.get("new", [])}


def _save_edits(e):
    tmp = EDITS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(e, indent=1))
    os.replace(tmp, EDITS_FILE)


def _as_dict(p):
    d = {"freq": int(p.freq), "mode": p.mode, "name": p.name, "tone": p.tone, "skip": bool(p.skip)}
    if p.dmr:
        d["dmr"] = dict(p.dmr)
    return d


# ---- DMR channels ----------------------------------------------------------------
# A DMR preset can carry what a DMR radio's channel has: color code, timeslot, talkgroup
# and an encryption key. The key stays in presets/edits.json on this machine; what the
# bridge sends to browsers and apps has it replaced by "key_set" (public_dmr).

ENCRYPTION = {          # type: (what the key looks like, check)
    "bp": ("Basic Privacy: a number 0-255", lambda k: k.isdigit() and 0 <= int(k) <= 255),
    "arc4": ("ARC4 / RC4: 10 hex digits (40-bit), up to 16", lambda k: _hex(k) and 1 <= len(k) <= 16),
    "aes128": ("AES-128: 32 hex digits", lambda k: _hex(k) and len(k) == 32),
    "aes256": ("AES-256: 64 hex digits", lambda k: _hex(k) and len(k) == 64),
    "pc5": ("Baofeng PC5: 32 or 64 hex digits", lambda k: _hex(k) and len(k) in (32, 64)),
}


def _hex(k):
    return bool(k) and all(c in "0123456789ABCDEF" for c in k)


def check_dmr(d, old=None):
    """Clean DMR channel settings from what the face sent, or PresetError. An empty key with
    the same encryption type as before keeps the saved key (the face never sees it)."""
    d = d or {}
    out = {}
    cc = str(d.get("cc", "")).strip()
    if cc:
        if not (cc.isdigit() and 0 <= int(cc) <= 15):
            raise PresetError("color code is 0-15")
        out["cc"] = int(cc)
    slot = str(d.get("slot", "") or "0").strip()
    if slot not in ("0", "1", "2"):
        raise PresetError("slot is 1, 2 or both")
    if slot != "0":
        out["slot"] = int(slot)
    tg = str(d.get("tg", "")).strip()
    if tg:
        if not (tg.isdigit() and 1 <= int(tg) <= 16_777_215):
            raise PresetError("talkgroup is a number, 1-16777215")
        out["tg"] = int(tg)
    enc = str(d.get("enc", "") or "").strip().lower()
    if enc:
        if enc not in ENCRYPTION:
            raise PresetError("unknown encryption type")
        key = "".join(str(d.get("key", "") or "").split()).upper()
        if not key and old and old.get("enc") == enc:
            key = old.get("key", "")
        if not key:
            raise PresetError("enter the encryption key")
        what, ok = ENCRYPTION[enc]
        if not ok(key):
            raise PresetError("key: " + what)
        out["enc"], out["key"] = enc, key
    return out or None


def public_dmr(dmr):
    """DMR settings as shown to browsers and apps: the key replaced by key_set."""
    if not dmr:
        return None
    pub = {k: v for k, v in dmr.items() if k != "key"}
    if dmr.get("key"):
        pub["key_set"] = True
    return pub


def add_preset(group, freq, mode, name, tone=""):
    """Save a preset into a group (a new group name creates the group)."""
    with _locked():
        e = _load_edits()
        new = {"freq": int(freq), "mode": mode, "name": name, "tone": tone}
        if group in e["groups"]:       # a group rearranged on the radio face keeps its whole list here
            if not any(p["freq"] == int(freq) for p in e["groups"][group]):
                e["groups"][group].append(new)
        else:
            e["removed"] = [r for r in e["removed"] if not (r["group"] == group and r["freq"] == int(freq))]
            if not any(a["group"] == group and a["freq"] == int(freq) for a in e["added"]):
                e["added"].append({"group": group, **new})
        _save_edits(e)


def remove_preset(group, freq, name):
    """Delete a preset added from the deck, or hide a built-in/CSV one (the files are untouched)."""
    with _locked():
        e = _load_edits()
        if group in e["groups"]:
            e["groups"][group] = [p for p in e["groups"][group] if not (p["freq"] == int(freq) and p["name"] == name)]
        else:
            keep = [a for a in e["added"] if not (a["group"] == group and a["freq"] == int(freq) and a["name"] == name)]
            if len(keep) == len(e["added"]):
                e["removed"].append({"group": group, "freq": int(freq), "name": name})
            e["added"] = keep
        _save_edits(e)


# ---- editing from the radio face ------------------------------------------------
# The first edit to a group (rename, retune, reorder, delete) stores that group's
# whole list in edits.json under "groups"; from then on that list is the group, and
# the built-in/CSV entries for it are ignored until the group is reset.

class PresetError(ValueError):
    pass


def check_preset(d, old=None):
    """A clean preset dict from what the face sent, or PresetError. `old` is the preset it
    replaces (its saved DMR key is kept when the face sends none)."""
    try:
        freq = int(round(float(d["freq"])))
    except (KeyError, TypeError, ValueError):
        raise PresetError("bad frequency")
    if not 500_000 <= freq <= 1_766_000_000:
        raise PresetError("frequency out of range (0.5-1766 MHz)")
    mode = str(d.get("mode", "NFM")).upper()
    if mode not in MODES:
        raise PresetError("bad mode")
    name = " ".join(str(d.get("name", "")).split())[:NAME_MAX] or f"{freq / 1e6:.4f}".rstrip("0").rstrip(".")
    tone = str(d.get("tone", "") or "").strip().upper()
    if tone:
        if tone.startswith("D"):
            if not (len(tone) == 4 and all(c in "01234567" for c in tone[1:])):
                raise PresetError("DCS code is D and three octal digits, e.g. D023")
        else:
            try:
                hz = float(tone)
            except ValueError:
                raise PresetError("tone is a CTCSS frequency in Hz or a DCS code")
            if not 60 <= hz <= 260:
                raise PresetError("CTCSS tone out of range (60-260 Hz)")
            tone = f"{hz:g}"
    out = {"freq": freq, "mode": mode, "name": name, "tone": tone, "skip": bool(d.get("skip", False))}
    if mode == "DMR":
        dmr = check_dmr(d.get("dmr"), (old or {}).get("dmr"))
        if dmr:
            out["dmr"] = dmr
    return out


def check_group(name):
    name = " ".join(str(name or "").upper().split())[:NAME_MAX]
    if not name:
        raise PresetError("group needs a name")
    return name


def _edit(fn):
    """Run fn(edits, groups) with the current lists, under the lock, and save."""
    with _locked():
        e = _load_edits()
        groups = _assemble(e)
        fn(e, groups)
        _save_edits(e)


def _own(e, groups, group):
    """The stored list for a group, made from what it shows now if it has none yet."""
    if group not in e["groups"]:
        e["groups"][group] = [_as_dict(p) for p in groups.get(group, [])]
    return e["groups"][group]


def save_preset(group, index, preset, to_group=None, copy_of=None):
    """Replace preset `index` of `group` (None: add a new one), optionally moving it to `to_group`. A new one
    that is an edited copy says which preset of `group` it was (copy_of), whose DMR key it keeps if none is sent."""
    group = check_group(group)
    to_group = check_group(to_group) if to_group else group
    raw = preset

    def fn(e, groups):
        src = _own(e, groups, group)
        was = index if index is not None else copy_of
        old = src[was] if was is not None and 0 <= was < len(src) else None
        if copy_of is not None and not old:
            raise PresetError("that preset is gone; reopen the list")
        preset = check_preset(raw, old)
        if index is not None:
            if not 0 <= index < len(src):
                raise PresetError("that preset is gone; reopen the list")
            if to_group == group:
                src[index] = preset
                return
            del src[index]
        _own(e, groups, to_group).append(preset)
    _edit(fn)


def copy_presets(group, indexes, to_group, freqs=None):
    """Copy presets of `group`, whole (the DMR key too), to the end of `to_group`, which is made if there is
    none. One already there (same frequency, mode and name) is skipped. freqs: what the sender saw at those
    indexes; if one no longer matches, nothing is copied. -> (copied, skipped)"""
    group, to_group = check_group(group), check_group(to_group)
    if to_group == group:
        raise PresetError("pick another group to copy to")
    if not isinstance(indexes, list) or not indexes or any(type(i) is not int for i in indexes):
        raise PresetError("pick the presets to copy")
    if freqs is not None and (not isinstance(freqs, list) or len(freqs) != len(indexes)):
        raise PresetError("one frequency for each preset")
    done = []

    def fn(e, groups):
        src = groups.get(group, [])
        for k, i in enumerate(indexes):
            if not 0 <= i < len(src) or freqs is not None and src[i].freq != freqs[k]:
                raise PresetError("that preset is gone; reopen the list")
        same = lambda p: (p["freq"], p["mode"], p["name"])      # noqa: E731
        there = {same(_as_dict(p)) for p in groups.get(to_group, [])}
        for i in dict.fromkeys(indexes):
            p = _as_dict(src[i])
            if same(p) not in there:
                there.add(same(p))
                done.append(p)
        if done:                                # a group nothing goes into keeps following its CSV
            _own(e, groups, to_group).extend(done)
    _edit(fn)
    return len(done), len(set(indexes)) - len(done)


def delete_preset(group, index):
    group = check_group(group)

    def fn(e, groups):
        src = _own(e, groups, group)
        if not 0 <= index < len(src):
            raise PresetError("that preset is gone; reopen the list")
        del src[index]
    _edit(fn)


def move_preset(group, index, to):
    group = check_group(group)

    def fn(e, groups):
        src = _own(e, groups, group)
        if not 0 <= index < len(src):
            raise PresetError("that preset is gone; reopen the list")
        p = src.pop(index)
        src.insert(max(0, min(len(src), to)), p)
    _edit(fn)


def sort_group(group, key):
    group = check_group(group)

    def fn(e, groups):
        src = _own(e, groups, group)
        src.sort(key=(lambda p: p["freq"]) if key == "freq" else (lambda p: p["name"].lower()))
    _edit(fn)


def rename_group(group, new):
    group, new = check_group(group), check_group(new)

    def fn(e, groups):
        if new in groups and new != group:
            raise PresetError(f"there is already a group {new}")
        lst = list(_own(e, groups, group))
        e["groups"][group] = []          # an empty list hides the old name, CSV rows included
        e["groups"][new] = lst
        e["new"] = [new if n == group else n for n in e["new"]]
    _edit(fn)


def delete_group(group):
    group = check_group(group)

    def fn(e, groups):
        e["groups"][group] = []
        e["new"] = [n for n in e["new"] if n != group]
    _edit(fn)


def new_group(group):
    group = check_group(group)

    def fn(e, groups):
        if groups.get(group):
            raise PresetError(f"there is already a group {group}")
        e["groups"][group] = []
        if group not in e["new"]:
            e["new"].append(group)       # shown on the face while still empty
    _edit(fn)


def reset_group(group):
    """Forget the face's edits to a group: back to the built-in/CSV/deck list."""
    group = check_group(group)
    _edit(lambda e, groups: e["groups"].pop(group, None))


def _assemble(edits):
    groups = _builtin_groups()
    for path in sorted(PRESET_DIR.glob("*.csv")):
        load_csv(path, groups)
    hidden = {(r["group"], r["freq"], r["name"]) for r in edits["removed"]}
    for name in list(groups):
        groups[name] = [p for p in groups[name] if (name, p.freq, p.name) not in hidden]
    for a in edits["added"]:
        groups.setdefault(a["group"], []).append(Preset(a["freq"], a.get("mode", "NFM"), a["name"], a.get("tone", "")))
    for name, lst in edits["groups"].items():
        groups[name] = [Preset(p["freq"], p.get("mode", "NFM"), p["name"], p.get("tone", ""), bool(p.get("skip")),
                               p.get("dmr") or None) for p in lst]
    return groups


def load_groups(keep_empty=False):
    """{group: [Preset]}. Empty groups are left out unless keep_empty (the face shows
    a new, still empty group so presets can be added to it)."""
    edits = _load_edits()
    groups = _assemble(edits)
    return {n: ps for n, ps in groups.items() if ps or keep_empty and n in edits["new"]}


def custom_groups():
    """Groups whose list was edited on the radio face (they can be reset)."""
    return {n for n, lst in _load_edits()["groups"].items() if lst}
