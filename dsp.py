"""Signal processing: spectrum measurement and NFM/AM/SSB/WFM demodulation, plus the
FM discriminator output that the DMR decoder (dmr.py) turns into voice."""

import numpy as np
from scipy import ndimage, signal

SAMPLE_RATE = 1_920_000
AUDIO_RATE = 48_000
FFT_SIZE = 4096
DIGITAL_DC_TAU = 0.5            # s: how fast DMR/NXDN learn the carrier offset
DIGITAL_CARRIER_NOISE = 0.08    # noise-squelch reading under which a carrier is there (radio.NOISE_SQUELCH)
_WINDOW = np.hanning(FFT_SIZE).astype(np.float32)


def power_spectrum(iq, averages):
    """Averaged power spectrum in dB, DC in the middle."""
    frames = iq[: averages * FFT_SIZE].reshape(averages, FFT_SIZE) * _WINDOW
    p = np.mean(np.abs(np.fft.fft(frames, axis=1)) ** 2, axis=0)
    return 10 * np.log10(np.fft.fftshift(p) + 1e-20)


def above_floor(spec):
    """Spectrum in dB above the local noise floor. The dongle's passband isn't
    flat (edges ~4 dB down), so the floor is a sliding median ~100 kHz wide,
    taken over 32-bin block medians to keep it fast."""
    blocks = np.median(spec.reshape(-1, 32), axis=1)
    floor = ndimage.median_filter(blocks, size=7, mode="nearest")
    centres = np.arange(len(blocks)) * 32 + 15.5
    return spec - np.interp(np.arange(len(spec)), centres, floor)


def bin_offsets():
    """Frequency offset of each spectrum bin from the tuned center."""
    return np.fft.fftshift(np.fft.fftfreq(FFT_SIZE, 1 / SAMPLE_RATE))


class _Fir:
    """Stateful FIR filter with integer decimation. Only the kept output samples
    are computed. Every input block must be a multiple of `decim` samples long."""

    def __init__(self, taps, decim):
        self.taps, self.decim = taps, decim
        self.skip = int(np.ceil((len(taps) - 1) / decim))   # outputs that need older input
        self.tail = np.zeros(self.skip * decim, dtype=np.complex64)

    def __call__(self, x):
        buf = np.concatenate((self.tail, x))
        self.tail = buf[-len(self.tail):] if len(self.tail) else buf[:0]
        y = signal.upfirdn(self.taps, buf, 1, self.decim)
        return y[self.skip:self.skip + len(x) // self.decim].astype(np.complex64)


class ToneDetector:
    """Finds a CTCSS tone in the FM discriminator output: the strongest sub-audible
    peak over the last 0.4 s, which is enough to separate neighbouring tones."""

    DECIM = 64
    RATE = AUDIO_RATE / DECIM
    SIZE = int(0.4 * RATE)
    PAD = 8
    MIN_PROMINENCE = 25.0    # peak power over the median of the tone band
    AGREE = 1.0             # Hz between successive readings
    PEAK_WIDTH = 5.0        # Hz either side of the peak
    MIN_SHARE = 0.65        # of the band's power: a tone is one peak, a DCS word is many lines

    def __init__(self):
        self.lp = signal.butter(4, 300, fs=AUDIO_RATE, output="sos")
        self.zi = signal.sosfilt_zi(self.lp) * 0
        self.buf = np.zeros(self.SIZE)
        self.filled = 0
        self.last = None
        self.window = np.hanning(self.SIZE)
        freqs = np.fft.rfftfreq(self.SIZE * self.PAD, 1 / self.RATE)
        self.band = np.nonzero((freqs >= 60) & (freqs <= 260))[0]
        self.freqs = freqs[self.band]

    def feed(self, raw):
        y, self.zi = signal.sosfilt(self.lp, raw, zi=self.zi)
        y = y[::self.DECIM]
        self.buf = np.concatenate((self.buf, y))[-self.SIZE:]
        self.filled = min(self.SIZE, self.filled + len(y))

    def tone(self):
        """Frequency of the tone present, or None."""
        if self.filled < self.SIZE:
            return None
        x = (self.buf - np.mean(self.buf)) * self.window
        p = np.abs(np.fft.rfft(x, self.SIZE * self.PAD))[self.band] ** 2
        k = int(np.argmax(p))
        near = np.abs(self.freqs - self.freqs[k]) <= self.PEAK_WIDTH
        self.share = float(np.sum(p[near]) / np.sum(p))
        if p[k] < self.MIN_PROMINENCE * np.median(p) or self.share < self.MIN_SHARE:
            self.last = None
            return None
        peak = float(self.freqs[k])
        steady = self.last is not None and abs(peak - self.last) <= self.AGREE
        self.last = peak
        return peak if steady else None     # noise peaks jump around, a real tone doesn't


def dcs_word(code):
    """23-bit DCS word for an octal code like "445": 9 code bits, the fixed bits
    100, then 11 Golay parity bits. Bit 0 is sent first."""
    data = int(code, 8) | 0x800
    w = data
    for _ in range(12):
        w <<= 1
        if w & 0x1000:
            w ^= 0x08EA
    return data | ((w & 0x0FFE) << 11)


class DcsDetector:
    """Finds DCS codes in the FM discriminator output by correlating the last three
    word lengths against each wanted code, at every alignment since there's no start
    marker. Either polarity counts: receivers can see a code inverted depending on
    their injection side. Rotations of a word are on-air aliases (023 = 340 = 766)."""

    BAUD = 134.4
    DECIM = 64
    RATE = AUDIO_RATE / DECIM
    SIZE = int(3 * 23 / BAUD * RATE) + 1
    THRESHOLD = 0.6     # normalised correlation; different codes stay well below this

    def __init__(self, codes):
        self.lp = signal.butter(4, 300, fs=AUDIO_RATE, output="sos")
        self.zi = signal.sosfilt_zi(self.lp) * 0
        self.buf = np.zeros(self.SIZE)
        self.filled = 0
        self.templates = {}
        length = self.SIZE + int(np.ceil(23 / self.BAUD * self.RATE))
        positions = (np.arange(length) / self.RATE * self.BAUD).astype(int) % 23
        for code in codes:
            word = dcs_word(code)
            bits = np.array([1.0 if (word >> i) & 1 else -1.0 for i in range(23)])
            self.templates[code] = bits[positions]

    def feed(self, raw):
        y, self.zi = signal.sosfilt(self.lp, raw, zi=self.zi)
        y = y[::self.DECIM]
        self.buf = np.concatenate((self.buf, y))[-self.SIZE:]
        self.filled = min(self.SIZE, self.filled + len(y))

    def scores(self):
        """Best normalised correlation for each code, 0 to 1."""
        x = self.buf - np.mean(self.buf)
        norm = np.linalg.norm(x) * np.sqrt(self.SIZE)
        if self.filled < self.SIZE or norm == 0:
            return {c: 0.0 for c in self.templates}
        return {c: float(np.max(np.abs(np.correlate(t, x, "valid"))) / norm)
                for c, t in self.templates.items()}

    def code(self):
        """The wanted code present, or None."""
        s = self.scores()
        if not s:
            return None
        best = max(s, key=s.get)
        return best if s[best] >= self.THRESHOLD else None


class NoiseReducer:
    """Turns down what stays the same from moment to moment: mains buzz, hiss, steady
    whistles. Voice comes and goes, so each frequency's noise level is taken from its
    quietest moments, and the gain follows how far the audio rises above that
    (decision-directed Wiener filter, which leaves little "musical" residue)."""

    SIZE = 1024         # samples per frame, about 21 ms
    HOP = SIZE // 2
    SMOOTH = 0.9        # of the power estimate, per frame
    RISE = 1.003        # the noise estimate may climb this much per frame, about 1.2 dB/s
    BIAS = 1.5          # the quietest moments read lower than the average noise
    MEMORY = 0.96       # of the previous frame's estimate of the voice
    FLOOR = 0.18        # strongest cut, about 15 dB; going lower sounds unnatural

    def __init__(self):
        self.window = np.sqrt(np.hanning(self.SIZE + 1)[:-1]).astype(np.float32)
        self.input = np.zeros(0, np.float32)
        self.output = np.zeros(self.SIZE, np.float32)    # also the latency
        self.overlap = np.zeros(self.SIZE, np.float32)
        self.power = self.noise = None
        self.voice = 1.0

    def __call__(self, audio):
        self.input = np.concatenate((self.input, audio))
        parts = [self.output]
        while len(self.input) >= self.SIZE:
            parts.append(self._frame(self.input[:self.SIZE]))
            self.input = self.input[self.HOP:]
        joined = np.concatenate(parts)
        self.output = joined[len(audio):]
        return joined[:len(audio)]

    def _frame(self, x):
        spec = np.fft.rfft(x * self.window)
        p = np.abs(spec) ** 2 + 1e-12
        if self.power is None:
            self.power, self.noise = p.copy(), p.copy()
        self.power = self.SMOOTH * self.power + (1 - self.SMOOTH) * p
        self.noise = np.minimum(self.noise * self.RISE, self.power)
        snr = p / (self.noise * self.BIAS)
        xi = self.MEMORY * self.voice + (1 - self.MEMORY) * np.maximum(snr - 1, 0)
        gain = np.maximum(xi / (1 + xi), self.FLOOR)
        self.voice = gain ** 2 * snr
        y = np.fft.irfft(spec * gain, self.SIZE).astype(np.float32) * self.window
        self.overlap += y
        done = self.overlap[:self.HOP].copy()
        self.overlap = np.concatenate((self.overlap[self.HOP:], np.zeros(self.HOP, np.float32)))
        return done


class Demodulator:
    """Turns IQ at SAMPLE_RATE into audio at AUDIO_RATE for one channel.

    The channel sits at `offset` Hz from the tuned center, which keeps it
    away from the dongle's DC spike.
    """

    AM_WIDE, AM_NARROW = 4.5e3, 3e3     # Hz of audio; the narrow one drops harsh hiss
    # what pure noise reads on the FM noise squelch at each NFM filter width (measured
    # 2026-11-19); readings are scaled to the 14 kHz one, so the radio's threshold
    # means the same at every width
    NOISE_REF_BW = (6e3, 8e3, 10e3, 12e3, 14e3, 16e3, 20e3)
    NOISE_REF = (0.059, 0.116, 0.175, 0.248, 0.325, 0.414, 0.633)

    def __init__(self, mode, offset, noise_filter=False, bw=None):
        """bw: channel filter width in Hz (NFM, AM, USB, LSB); None for the mode's usual one."""
        self.mode = mode
        self.offset = offset
        self.noise_filter = noise_filter
        self.bw = bw
        self.reducer = NoiseReducer() if noise_filter and mode not in ("NFM", "DMR", "NXDN") else None
        self.nco_phase = 0.0
        self.nco_table = None
        # 1.92 MHz -> 240 kHz -> 48 kHz
        self.stage1 = _Fir(signal.firwin(64, 90e3, fs=SAMPLE_RATE).astype(np.float32), 8)
        self.stage2 = _Fir(signal.firwin(64, 20e3, fs=240e3).astype(np.float32), 5)
        if mode in ("DMR", "NXDN"):
            # +-5.5 kHz: the 4FSK signal (+-4.6 kHz) plus room for a carrier ~900 Hz off. At +-7 kHz
            # the extra noise pushed weak signals over the FM threshold: on a recorded call with
            # noise added, 8 dB decoded 52% of the voice at 7 kHz and 100% at 5.5 kHz (4 dB: 0 / 100%).
            ch = signal.firwin(97, 5.5e3, fs=AUDIO_RATE)
        elif mode == "NFM":
            ch = signal.firwin(129, (bw or 14e3) / 2, fs=AUDIO_RATE)
        elif mode == "AM":
            half = bw / 2 if bw else (self.AM_NARROW if noise_filter else self.AM_WIDE)
            ch = signal.firwin(129, half, fs=AUDIO_RATE)
        else:  # SSB: low-pass shifted up (USB) or down (LSB) to a passband starting at 300 Hz
            width = bw or 2_500
            lp = signal.firwin(193, width / 2, fs=AUDIO_RATE)
            shift = (300 + width / 2) if mode == "USB" else -(300 + width / 2)
            n = np.arange(len(lp))
            ch = lp * np.exp(2j * np.pi * shift * n / AUDIO_RATE)
        self.chan = _Fir(np.asarray(ch, dtype=np.complex64), 1)
        if mode == "WFM":
            # broadcast FM is demodulated at 240 kHz (stage 1 passes +-90 kHz), then the
            # audio is cut at 15 kHz and taken down to 48 kHz; mono, no stereo decoding
            self.wfm_audio = _Fir(signal.firwin(101, 15e3, fs=240e3).astype(np.complex64), 5)
        self.prev = np.complex64(1)
        # NFM voice de-emphasis; broadcast FM uses 75 us (Americas)
        self.deemph = signal.butter(1, 1 / (2 * np.pi * 75e-6) if mode == "WFM" else 3000,
                                    fs=AUDIO_RATE, output="sos")
        self.deemph_zi = signal.sosfilt_zi(self.deemph) * 0
        self.hpf = signal.butter(2, 300, "highpass", fs=AUDIO_RATE, output="sos")
        self.hpf_zi = signal.sosfilt_zi(self.hpf) * 0
        # FM noise squelch: discriminator output above the voice band is loud for
        # noise and goes quiet when a real FM signal is present
        self.noise_hp = signal.butter(4, 5000, "highpass", fs=AUDIO_RATE, output="sos")
        self.noise_zi = signal.sosfilt_zi(self.noise_hp) * 0
        self.noise = 1.0
        self.noise_scale = 1.0
        if mode == "NFM" and bw:
            self.noise_scale = 0.325 / float(np.interp(bw, self.NOISE_REF_BW, self.NOISE_REF))
        self.gain = 1.0
        self.dc = 0.0       # DMR/NXDN: the carrier's offset from the channel, in discriminator units

    def process(self, iq, invert=False):
        if invert:
            iq = np.conj(iq)
        iq = iq * self._nco(len(iq))
        if self.mode == "WFM":
            return self._wfm(self.stage1(iq))
        x = self.chan(self.stage2(self.stage1(iq)))

        if self.mode in ("NFM", "DMR", "NXDN"):
            prev = np.concatenate(([self.prev], x[:-1]))
            self.prev = x[-1]
            raw = np.angle(x * np.conj(prev))
            self.raw = raw
            hf, self.noise_zi = signal.sosfilt(self.noise_hp, raw, zi=self.noise_zi)
            self.noise = float(np.mean(hf ** 2)) * self.noise_scale
            if self.mode in ("DMR", "NXDN"):
                # A transmitter or dongle a few hundred Hz off frequency shifts all four
                # 4FSK levels; dsd-neo then misreads symbols and loses sync mid-call (a
                # steady -400 Hz on 460.575 MHz NXDN failed 9 frames in 10). Its average is
                # learnt while a carrier is present and taken off: 5.4 -> 44.5 s of voice
                # decoded from the same 3 minutes.
                if self.noise < DIGITAL_CARRIER_NOISE:
                    k = min(1.0, len(raw) / AUDIO_RATE / DIGITAL_DC_TAU)
                    self.dc += k * (float(np.mean(raw)) - self.dc)
                raw = raw - self.dc
                # the 4FSK symbols for the DMR/NXDN decoder: flat, no de-emphasis or high-pass.
                # Full scale is +-12 kHz: at +-5 kHz a real capture clipped 15% of samples
                # and lost a quarter of its syncs; from 8 kHz up decoding is the same, and
                # the extra room covers a dongle that is off frequency
                return np.clip(raw * (AUDIO_RATE / (2 * np.pi * 12_000)), -1, 1)
            audio = raw * (AUDIO_RATE / (2 * np.pi * 5000))
            audio, self.deemph_zi = signal.sosfilt(self.deemph, audio, zi=self.deemph_zi)
            audio *= 0.5
        else:
            if self.mode == "AM":
                env = np.abs(x)
                audio = env - np.mean(env)  # strip the carrier
                self.raw = audio            # before the AGC evens out how loud it is
            else:
                audio = x.real
            levelled = self._agc(audio)
            # the AGC moves the noise around, so the reducer goes first; the AGC still
            # sets its gain from the unreduced audio, or it would turn the quiet back up
            audio = self.reducer(audio.astype(np.float32)) * self.gain if self.reducer else levelled
        audio, self.hpf_zi = signal.sosfilt(self.hpf, audio, zi=self.hpf_zi)
        return np.clip(audio, -1, 1)

    def _wfm(self, x):
        prev = np.concatenate(([self.prev], x[:-1]))
        self.prev = x[-1]
        raw = np.angle(x * np.conj(prev))          # at 240 kHz; 75 kHz deviation ~ 1.96 rad
        self.raw = raw
        self.noise = 0.0
        audio = self.wfm_audio(raw.astype(np.complex64)).real * (240e3 / (2 * np.pi * 75e3))
        audio, self.deemph_zi = signal.sosfilt(self.deemph, audio, zi=self.deemph_zi)
        return np.clip(audio * 0.8, -1, 1)          # no 300 Hz high-pass: keep the bass

    def set_offset(self, offset):
        """Move the channel without retuning the dongle, so the audio doesn't gap."""
        self.offset = offset
        self.nco_table = None
        self.dc = 0.0

    def _nco(self, n):
        """Mixer for one block; reused while blocks stay in phase (the usual case)."""
        cycles = self.offset * n / SAMPLE_RATE
        if self.nco_table is None or len(self.nco_table) != n or cycles != int(cycles):
            step = -2 * np.pi * self.offset / SAMPLE_RATE
            self.nco_table = np.exp(1j * (self.nco_phase + step * np.arange(n))).astype(np.complex64)
            self.nco_phase = (self.nco_phase + step * n) % (2 * np.pi)
        return self.nco_table

    def _agc(self, audio):
        peak = np.max(np.abs(audio)) + 1e-9
        target = 0.6 / peak
        # fast attack, slow release
        self.gain = target if target < self.gain else self.gain + (target - self.gain) * 0.05
        return audio * self.gain
