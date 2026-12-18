"""Put direct-mode DMR bursts back on their 60 ms grid before dsd-neo reads them.

A radio talking simplex (DMR direct mode) keys up for one 30 ms burst every 60 ms. A
Baofeng DM-32UV sends the first block of a text message about 9.4 symbols ahead of the
grid its data header set (seen on every typed text, 2026-12-16). dsd-neo skips a fixed
stretch after each data burst before it hunts for the next sync and keeps its symbol
timing, so it misses that block, finds the next one a whole frame later and drops the
packet ("Data block not the next burst of its packet on its slot"): the text is lost.

The jump falls in the 30 ms between two bursts, where the radio isn't transmitting. So
this finds each burst's sync (MS data or MS voice) by correlation and, when one lands a
few symbols off the grid of the one before, pads or trims the empty gap in front of it.
Everything behind it keeps the radio's new timing, so one fix re-grids the rest. The
stream is held back HOLD samples (50 ms) so the gap can still be edited when the sync
is seen.
"""

import numpy as np

SPS = 10                        # samples per symbol: 48 kHz / 4800 baud
FRAME = 288 * SPS               # a direct-mode transmitter's burst period (two 144-symbol slots)
SYNC_LEN = 24 * SPS
SYNC_OFFSET = 66 * SPS          # where the sync starts in its burst
GAP_MIDDLE = 72 * SPS           # half of the 144-symbol gap before the burst
MAX_JUMP = 30 * SPS             # larger "jumps" are another transmission, not a slip
MIN_JUMP = 3                    # a sample or two is timing jitter dsd-neo follows on its own
THRESHOLD = 0.85                # normalised correlation of a clean sync is ~0.95
HOLD = 2400                     # samples held back: gap middle + sync offset + sync + margin
PEAK_SPAN = 1000                # one sync per this many samples

_LEVELS = {"01": 3, "00": 1, "10": -1, "11": -3}


def _template(hexs):
    bits = bin(int(hexs, 16))[2:].zfill(48)
    sym = np.array([_LEVELS[bits[i:i + 2]] for i in range(0, 48, 2)], float)
    t = np.repeat(sym, SPS)
    t -= t.mean()
    return (t / np.linalg.norm(t)).astype(np.float32)


# mobile-station syncs: what a radio sends, simplex or into a repeater
TEMPLATES = [_template("D5D7F77FD757"), _template("7F7D5DD57DFD")]     # MS data, MS voice


class Regridder:
    def __init__(self):
        self.reset()

    def reset(self):
        self.buf = np.zeros(0, np.float32)
        self.base = 0               # absolute (output) index of buf[0]
        self.scanned = 0            # absolute index up to which sync starts have been checked
        self.prev = None            # absolute index of the last sync
        self.peak = None            # (index, score) of a sync candidate still rising
        self.fixes = 0

    def push(self, x):
        """Feed samples; returns the samples ready to go on (HOLD behind the input)."""
        self.buf = np.concatenate([self.buf, np.asarray(x, np.float32)])
        self._scan()
        ready = len(self.buf) - HOLD
        if ready <= 0:
            return np.zeros(0, np.float32)
        out, self.buf = self.buf[:ready], self.buf[ready:]
        self.base += ready
        return out

    def _scan(self):
        lo = max(self.scanned - self.base, 0)
        hi = len(self.buf) - SYNC_LEN + 1          # sync starts whose whole sync is in the buffer
        if hi - lo <= 0:
            return
        seg = self.buf[lo:hi + SYNC_LEN - 1].astype(np.float64)
        csum = np.concatenate([[0.0], np.cumsum(seg)])
        csq = np.concatenate([[0.0], np.cumsum(seg * seg)])
        s1 = csum[SYNC_LEN:] - csum[:-SYNC_LEN]
        s2 = csq[SYNC_LEN:] - csq[:-SYNC_LEN]
        energy = np.sqrt(np.maximum(s2 - s1 * s1 / SYNC_LEN, 0)) + 1e-9
        score = np.max([np.correlate(seg, t, "valid") for t in TEMPLATES], axis=0) / energy
        for i in np.nonzero(score > THRESHOLD)[0]:
            k = self.base + lo + int(i)
            if self.peak and k - self.peak[0] < PEAK_SPAN:
                if score[i] > self.peak[1]:
                    self.peak = (k, float(score[i]))
                continue
            fixes = self.fixes
            self._settle()
            if self.fixes != fixes:     # the buffer moved under the scores: look again from the fixed sync
                self.scanned = self.prev + 1
                return self._scan()
            self.peak = (k, float(score[i]))
        self.scanned = self.base + hi
        if self.peak and self.scanned - self.peak[0] >= PEAK_SPAN // 4:
            self._settle()

    def _settle(self):
        """The candidate peak is final: check it against the grid and fix the gap before it."""
        if not self.peak:
            return
        k, self.peak = self.peak[0], None
        if self.prev is not None and k - self.prev < 4 * FRAME:
            d = k - self.prev
            e = d - FRAME * round(d / FRAME)
            cut = k - SYNC_OFFSET - GAP_MIDDLE - self.base      # in the buffer
            if MIN_JUMP <= abs(e) <= MAX_JUMP and cut - abs(e) >= 0:
                if e < 0:       # early: pad with the gap's own noise
                    self.buf = np.concatenate([self.buf[:cut], self.buf[cut + e:cut], self.buf[cut:]])
                else:           # late: drop part of the gap
                    self.buf = np.concatenate([self.buf[:cut], self.buf[cut + e:]])
                k -= e
                self.scanned -= e
                self.fixes += 1
        self.prev = k
