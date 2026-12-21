"""Tempo, beat grid and section detection from a music track.

Spectral-flux onset envelope -> autocorrelation tempo (the octave) -> the period
and phase fitted over the whole track (epoch folding, then a least-squares fit
of the onset peaks to a beat lattice) -> one steady grid, or one lattice per
constant-tempo stretch when the song really changes tempo, with a beat tracker's
beats where the tempo moves gradually -> downbeats, per-beat band strengths and
a confidence. Pure numpy/scipy so there is no librosa dependency.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from scipy import ndimage, signal

from .ffutil import pcm_mono

SR = 22050
HOP = 512
NPERSEG = 2048
FPS = SR / HOP  # ~43.07 envelope frames per second
# An STFT frame covers [k*HOP, k*HOP+NPERSEG), so a transient shows up in the flux
# before the frame's nominal start time. Stamp frames at their window centre.
FRAME_OFFSET = (NPERSEG / 2) / SR

# Bump when the grid a song gets changes, so stored grids (the Studio's
# audio/song.json "beats_version") are recomputed by the song step.
# 1: autocorrelation tempo + one phase lock (until 2026-12-21).
# 2: whole-track period/phase fit, tempo segments, per-beat band strengths.
# 3: downbeats by band (kick-led 1+3 and half-time), octave halving below 78 BPM,
#    drum and bass doubling, tempo ramps followed, lanes on a shared scale,
#    confidence (2026-12-22).
BEATS_VERSION = 3


@dataclass
class BeatGrid:
    bpm: float
    beats: np.ndarray        # beat timestamps (s)
    downbeats: np.ndarray    # every 4th beat, phase-aligned to the strongest hits
    onset_env: np.ndarray    # 0..1 onset strength
    env_times: np.ndarray
    sections: np.ndarray     # timestamps where the track's energy changes character
    duration: float
    power: np.ndarray | None = None   # mean signal power per envelope frame (linear)
    # [(start s, bpm)]: one entry per constant-tempo stretch (one for a steady song)
    tempos: list = field(default_factory=list)
    # (n_beats, 3): low / mid / high onset strength at each beat, 0..1 (BAND_NAMES)
    beat_bands: np.ndarray | None = None
    # 0..3 per beat: its place in the bar, 0 = downbeat
    bar_pos: np.ndarray | None = None
    # 0..1: share of the beats with an onset on them (CONFIDENT and up: a real beat)
    confidence: float | None = None

    def level_db(self, a: float, b: float) -> float | None:
        """Loudness of the track between a and b seconds, in dB."""
        if self.power is None or self.env_times.size == 0:
            return None
        m = (self.env_times >= a) & (self.env_times < b)
        if not m.any():
            return None
        return float(10 * np.log10(np.mean(self.power[: self.env_times.size][m]) + 1e-12))

    @property
    def beat_period(self) -> float:
        return 60.0 / self.bpm if self.bpm else 0.5

    def strength_at(self, t: float) -> float:
        if self.env_times.size == 0:
            return 0.0
        return float(np.interp(t, self.env_times, self.onset_env))

    def snap(self, t: float) -> float:
        """Nearest beat to t."""
        if self.beats.size == 0:
            return t
        return float(self.beats[int(np.argmin(np.abs(self.beats - t)))])

    def is_downbeat(self, t: float, tol: float = 0.06) -> bool:
        if self.downbeats.size == 0:
            return False
        return bool(np.min(np.abs(self.downbeats - t)) <= tol)


# Bands for the phase-lock envelope: kick, body, hats. Summed over every bin,
# the flux is dominated by broadband hats, and a hat pattern on the offbeats
# pulled the grid half a beat off the kicks. The same three bands give the
# per-beat strengths (BeatGrid.beat_bands, song.json grid.strength).
PHASE_BANDS = (0.0, 200.0, 2000.0, SR / 2 + 1)
BAND_NAMES = ("low", "mid", "high")


def _clean(flux: np.ndarray) -> np.ndarray:
    flux = ndimage.uniform_filter1d(flux, size=3, mode="nearest")
    # Subtract a moving baseline so quiet passages still yield usable peaks.
    # Keep the window well under one beat: a long window treats the beat itself
    # as baseline and erases the very pulse we are looking for.
    base = ndimage.median_filter(flux, size=int(FPS * 0.25) | 1, mode="nearest")
    env = np.maximum(flux - base, 0.0)
    peak = np.percentile(env, 99) or 1.0
    return np.clip(env / peak, 0.0, 1.0)


def _envelopes(pcm: np.ndarray, power: bool = False):
    """(full-band envelope, frame times, (3, n) per-band envelopes), each 0..1.

    power=True also returns (3, n): each band's rise in linear power per frame,
    on one scale for all bands (for telling a band that is there from one that
    is not: _clean scales every band to its own loudest onsets)."""
    if pcm.size < HOP * 4:
        z = (np.zeros(0), np.zeros(0), np.zeros((len(BAND_NAMES), 0)))
        return z + (np.zeros((len(BAND_NAMES), 0)),) if power else z
    _, _, spec = signal.stft(
        pcm, fs=SR, nperseg=NPERSEG, noverlap=NPERSEG - HOP,
        window="hann", boundary=None, padded=False,
    )
    mag = np.abs(spec)
    pw = mag ** 2 if power else None
    # Log-compress: perceptually closer, and stops one loud bass note dominating.
    mag = np.log1p(mag * 50.0)
    flux = np.maximum(np.diff(mag, axis=1, prepend=mag[:, :1]), 0.0)
    env = _clean(flux.sum(axis=0))
    times = np.arange(env.size) / FPS + FRAME_OFFSET
    freqs = np.fft.rfftfreq(NPERSEG, 1 / SR)
    sel = [(freqs >= lo) & (freqs < hi) for lo, hi in zip(PHASE_BANDS[:-1], PHASE_BANDS[1:])]
    per = np.array([_clean(flux[m].sum(axis=0)) for m in sel])
    if not power:
        return env, times, per
    rise = np.array([np.maximum(np.diff(e, prepend=e[:1]), 0.0) for e in (pw[m].sum(axis=0) for m in sel)])
    return env, times, per, rise


def onset_envelope(pcm: np.ndarray, *, bands: bool = False):
    """Onset strength per frame, 0..1, and the frame times.

    bands=True also returns a band-balanced envelope (each band normalised on
    its own, then averaged) for locking the beat phase.
    """
    env, times, per = _envelopes(pcm)
    if not bands:
        return env, times
    return env, times, (per.mean(axis=0) if per.size else np.zeros(0))


def _estimate_bpm(env: np.ndarray) -> float:
    """Coarse tempo: picks the octave. The exact period comes from _fold_search."""
    if env.size < int(FPS * 4):
        return 120.0
    x = env - env.mean()
    ac = signal.correlate(x, x, mode="full", method="fft")[x.size - 1:]
    ac /= (ac[0] + 1e-9)
    lo = int(FPS * 60.0 / 190.0)   # fastest tempo considered
    hi = int(FPS * 60.0 / 60.0)    # slowest
    hi = min(hi, ac.size - 1)
    if hi <= lo:
        return 120.0
    lags = np.arange(lo, hi)
    # Harmonic reinforcement: a true beat period also correlates at 2x and 3x,
    # which separates the beat from an accent pattern that only repeats per bar.
    window = ac[lo:hi].copy()
    for mult, weight in ((2, 0.5), (3, 0.25)):
        idx = np.clip(lags * mult, 0, ac.size - 1)
        window += weight * ac[idx]
    # Favour the 90-150 BPM band where most reel music actually sits.
    bpms = 60.0 * FPS / lags
    window *= np.exp(-0.5 * ((np.log2(bpms / 118.0)) / 0.55) ** 2)
    best = int(np.argmax(window)) + lo
    k = best - lo
    if 0 < k < window.size - 1:
        y0, y1, y2 = window[k - 1], window[k], window[k + 1]
        denom = y0 - 2 * y1 + y2
        if abs(denom) > 1e-9:
            best = best + float(np.clip(0.5 * (y0 - y2) / denom, -0.5, 0.5))
    bpm = 60.0 * FPS / best
    while bpm < 78:
        bpm *= 2
    while bpm > 182:
        bpm /= 2
    return float(bpm)


# --------------------------------------------------------------------------
# Period and phase over a stretch of the track
#
# Version 1 took the period from the autocorrelation's peak lag. At 43 frames a
# second one lag step is ~6 BPM and the sub-lag interpolation is biased, so a
# 128.000 BPM song came out 128.343: a perfectly even grid whose error grew by
# 31 ms every 12 s and wrapped round (measured -229..+201 ms against the song's
# onsets). Folding the whole track at a trial period piles every beat's onset
# on one phase only when the period is right (a 0.27% error smears 1150 beats
# over 1.4 s), so the fold's peak finds the period to ~0.001 BPM.
# --------------------------------------------------------------------------

_FOLD_BINS = 2.0     # bins per envelope frame in the search fold


def _fold_profiles(f: np.ndarray, w: np.ndarray, periods: np.ndarray, bins: int,
                   interp: bool = True) -> np.ndarray:
    """(len(periods), bins): onset weight folded at each trial period (frames)."""
    ph = np.mod(f[None, :], periods[:, None]) / periods[:, None] * bins
    i0 = ph.astype(np.int64)
    rows = np.arange(periods.size)[:, None] * bins
    if not interp:          # nearest bin: the coarse scan, where speed matters more
        return np.bincount((rows + i0 % bins).ravel(), np.broadcast_to(w, ph.shape).ravel(),
                           periods.size * bins).reshape(periods.size, bins)
    fr = ph - i0
    a = (rows + i0 % bins).ravel()
    b = (rows + (i0 + 1) % bins).ravel()
    ww = np.broadcast_to(w, ph.shape)
    out = np.bincount(a, (ww * (1 - fr)).ravel(), periods.size * bins) \
        + np.bincount(b, (ww * fr).ravel(), periods.size * bins)
    return out.reshape(periods.size, bins)


def _smooth_circ(p: np.ndarray, sigma: float) -> np.ndarray:
    return ndimage.gaussian_filter1d(p, sigma, axis=-1, mode="wrap")


def _fold_search(x: np.ndarray, p0: float, rel: float = 0.015) -> tuple[float, float]:
    """Best period (frames) within p0*(1 +- rel), and its fold contrast."""
    f = np.nonzero(x > 0.02)[0].astype(np.float64)
    if f.size < 16:
        return p0, 0.0
    w = x[f.astype(np.int64)]
    span = float(f[-1] - f[0]) + 1.0
    bins = max(16, int(round(p0 * _FOLD_BINS)))
    sig = _FOLD_BINS * 1.0   # one frame

    def best_of(periods, interp=True, pf=f, pw=w):
        prof = _smooth_circ(_fold_profiles(pf, pw, periods, bins, interp), sig)
        return prof.max(axis=1) / (prof.mean(axis=1) + 1e-9)

    # the coarse scan folds only the envelope's peaks (a fifth of the frames)
    pk, _ = signal.find_peaks(x, height=0.05)
    pf, pw = (pk.astype(np.float64), x[pk]) if pk.size >= 16 else (f, w)

    # Step: the trial periods drift ~1.5 frames apart over the whole stretch.
    n_beats = max(1.0, span / p0)
    step = 1.5 / n_beats
    periods = np.arange(p0 * (1 - rel), p0 * (1 + rel) + step, step)
    if periods.size > 600:
        periods = np.linspace(p0 * (1 - rel), p0 * (1 + rel), 600)
        step = periods[1] - periods[0]
    sc = best_of(periods, False, pf, pw)
    p = float(periods[int(np.argmax(sc))])
    for _ in range(2):          # zoom in twice, 10x finer each time
        step /= 10.0
        periods = p + step * np.arange(-15, 16)
        sc = best_of(periods)
        k = int(np.argmax(sc))
        p = float(periods[k])
    if 0 < k < sc.size - 1:
        y0, y1, y2 = sc[k - 1], sc[k], sc[k + 1]
        d = y0 - 2 * y1 + y2
        if abs(d) > 1e-12:
            p += step * float(np.clip(0.5 * (y0 - y2) / d, -0.5, 0.5))
    return p, float(sc.max())


def _padded(x: np.ndarray) -> np.ndarray:
    # Allow a frame either side: the STFT window delays the flux peak slightly.
    return np.maximum.reduce([np.roll(x, 1), x, np.roll(x, -1)])


def _lattice(phi: float, p: float, lo: float, hi: float) -> np.ndarray:
    """phi + k*p for every k that lands in [lo, hi) (frames)."""
    k0 = int(np.ceil((lo - phi) / p))
    k1 = int(np.floor((hi - 1e-9 - phi) / p))
    return phi + p * np.arange(k0, k1 + 1)


def _pulse_score(xp: np.ndarray, beats: np.ndarray) -> float:
    """Version 1's rule: median pulse strength (+0.3 x mean). A grid that lands
    on a few loud hits with silence between (an offbeat hat pattern) loses to
    the grid that finds something on every pulse."""
    idx = np.round(beats).astype(int)
    idx = idx[(idx >= 0) & (idx < xp.size)]
    if idx.size == 0:
        return -1.0
    hits = xp[idx]
    return float(np.median(hits)) + 0.3 * float(hits.mean())


def _phase(x: np.ndarray, p: float, lo: int, hi: int) -> float:
    """Beat phase (frames, in [0, p)) of period p over x[lo:hi]."""
    seg = x[lo:hi]
    f = np.nonzero(seg > 0.02)[0].astype(np.float64) + lo
    if f.size < 4:
        return 0.0
    bins = max(16, int(round(p * 4)))
    prof = _smooth_circ(_fold_profiles(f, x[f.astype(np.int64)], np.array([p]), bins)[0], 2.0)
    # candidate phases: the fold's peaks within half of the highest (beat, offbeat, 16ths)
    pk, _ = signal.find_peaks(np.r_[prof[-1], prof, prof[0]], height=0.5 * prof.max())
    pk = pk - 1
    if pk.size == 0:
        pk = np.array([int(np.argmax(prof))])
    xp = _padded(x)
    best, phi = -2.0, 0.0
    for k in pk:
        k = int(k) % bins
        y0, y1, y2 = prof[k - 1], prof[k], prof[(k + 1) % bins]
        d = y0 - 2 * y1 + y2
        off = float(np.clip(0.5 * (y0 - y2) / d, -0.5, 0.5)) if abs(d) > 1e-12 else 0.0
        ph = ((k + off) / bins * p) % p
        s = _pulse_score(xp, _lattice(ph, p, lo, hi))
        if s > best + 1e-9:
            best, phi = s, ph
    return phi


def _peaks_near(x: np.ndarray, beats: np.ndarray, half: float):
    """Sub-frame onset peak nearest each beat (within +-half frames) and its height."""
    n = x.size
    pos = np.full(beats.size, np.nan)
    val = np.zeros(beats.size)
    h = max(1, int(np.floor(half)))
    for i, b in enumerate(beats):
        c = int(round(b))
        a, e = max(1, c - h), min(n - 1, c + h + 1)
        if e - a < 2:
            continue
        j = a + int(np.argmax(x[a:e]))
        v = x[j]
        if v <= 0 or j in (a, e - 1) and not (x[j] >= x[j - 1] and x[j] >= x[j + 1]):
            continue
        y0, y1, y2 = x[j - 1], x[j], x[j + 1]
        d = y0 - 2 * y1 + y2
        off = float(np.clip(0.5 * (y0 - y2) / d, -0.5, 0.5)) if abs(d) > 1e-12 else 0.0
        pos[i], val[i] = j + off, v
    return pos, val


MIN_PEAK = 0.12      # an onset peak this strong (0..1) counts as a hit for the fit


def _fit(x: np.ndarray, p: float, phi: float, lo: int, hi: int):
    """Least-squares fit of the onset peaks near each beat to phi + k*p.

    Returns (p, phi, beats, residuals in frames (nan = no hit), weights)."""
    for it in range(3):
        beats = _lattice(phi, p, lo, hi)
        if beats.size < 4:
            return p, phi, beats, np.full(beats.size, np.nan), np.zeros(beats.size)
        pos, val = _peaks_near(x, beats, p / 6.0)
        res = pos - beats
        ok = np.isfinite(res) & (val >= MIN_PEAK)
        if it:
            mad = float(np.median(np.abs(res[ok]))) if ok.any() else 0.0
            ok &= np.abs(np.nan_to_num(res, nan=1e9)) <= max(1.5, 3.0 * 1.4826 * mad)
        if ok.sum() < 8:
            break
        k = np.round((beats - phi) / p)
        wts = val[ok]
        A = np.vstack([np.ones(ok.sum()), k[ok]]).T * np.sqrt(wts)[:, None]
        sol, *_ = np.linalg.lstsq(A, pos[ok] * np.sqrt(wts), rcond=None)
        phi, p = float(sol[0]), float(sol[1])
        phi = phi % p
    beats = _lattice(phi, p, lo, hi)
    pos, val = _peaks_near(x, beats, p / 6.0)
    res = np.where(val >= MIN_PEAK, pos - beats, np.nan)
    return p, phi, beats, res, val


LOCAL_WIN = 12.0     # s: window for local tempo
LOCAL_HOP = 3.0
SEG_TOL = 0.012      # windows within 1.2% of a segment's tempo belong to it
SEG_MIN = 4          # windows in a segment (21 s; a shorter tempo stretch is not trusted)
SEG_GAIN = 0.25     # a stretch's own lattice must hit this many more of its beats


def _hit_rate(x: np.ndarray, p: float, phi: float, lo: int, hi: int) -> float:
    """Share of the lattice's beats in [lo, hi) with an onset peak within 1.5
    frames, counting only beats whose cell (+-half a beat) holds a real onset."""
    beats = _lattice(phi, p, lo, hi)
    if beats.size == 0:
        return 0.0
    pos, val = _peaks_near(x, beats, p / 6.0)
    cell = ndimage.maximum_filter1d(x, size=max(3, int(p) | 1), mode="nearest")
    live = cell[np.clip(np.round(beats).astype(int), 0, x.size - 1)] >= MIN_PEAK
    if not live.any():
        return 0.0
    hit = (val >= MIN_PEAK) & (np.abs(np.nan_to_num(pos - beats, nan=9.0)) <= 1.5)
    return float(hit[live].mean())


def _octave_near(bpm: float, ref: float) -> float:
    return min((bpm / 2, bpm, bpm * 2), key=lambda b: abs(np.log2(b / ref)))


def _local_periods(env: np.ndarray, x: np.ndarray, bpm_ref: float):
    """[(start frame, end frame, period frames)] for windows with a clear pulse."""
    W, H = int(LOCAL_WIN * FPS), int(LOCAL_HOP * FPS)
    out = []
    for a in range(0, max(1, x.size - W + 1), H):
        e = min(x.size, a + W)
        seg = x[a:e]
        if seg.size < W // 2 or np.percentile(seg, 90) < 0.05:
            continue
        b = _octave_near(_estimate_bpm(env[a:e]), bpm_ref)
        p, contrast = _fold_search(seg, 60.0 * FPS / b, rel=0.02)
        if contrast >= 2.5:
            out.append((a, e, p))
    return out


def _segments(wins: list) -> list[list]:
    segs: list[list] = []
    for w in wins:
        if segs and abs(w[2] / np.median([v[2] for v in segs[-1]]) - 1) <= SEG_TOL:
            segs[-1].append(w)
        else:
            segs.append([w])
    segs = [s for s in segs if len(s) >= SEG_MIN]
    merged: list[list] = []
    for s in segs:
        if merged and abs(np.median([v[2] for v in s]) / np.median([v[2] for v in merged[-1]]) - 1) <= SEG_TOL:
            merged[-1] += s
        else:
            merged.append(s)
    return merged


def _stitch(x: np.ndarray, a: np.ndarray, b: np.ndarray, lo: float, hi: float):
    """Join lattice a (before) and b (after) at the switch inside [lo, hi) that
    puts the most onset strength under the beats. Returns (beats, b's first beat)."""
    xp = _padded(x)

    def s(v):
        i = np.clip(np.round(v).astype(int), 0, xp.size - 1)
        return xp[i]

    ina = a[(a >= lo) & (a < hi)]
    inb = b[(b >= lo) & (b < hi)]
    if ina.size == 0 or inb.size == 0:
        cut = (lo + hi) / 2
        return np.r_[a[a < cut], b[b >= cut]], cut
    sa, sb = np.cumsum(s(ina)), s(inb)
    tail_b = np.cumsum(sb[::-1])[::-1]       # strength of b's beats from each one on
    gap = 0.6 * min(np.median(np.diff(a)) if a.size > 1 else 1e9, np.median(np.diff(b)) if b.size > 1 else 1e9)
    best, cut_a = -1.0, lo
    for i in range(-1, ina.size):
        last = ina[i] if i >= 0 else lo - 1e-6
        j = int(np.searchsorted(inb, last + gap))
        score = (sa[i] if i >= 0 else 0.0) + (tail_b[j] if j < inb.size else 0.0)
        if score > best:
            best, cut_a = score, last
    nb = b[b >= cut_a + gap]
    return np.r_[a[a <= cut_a], nb], (float(nb[0]) if nb.size else hi)


def _at(v: np.ndarray, frames: np.ndarray) -> np.ndarray:
    i = np.round(frames).astype(int)
    return v[i[(i >= 0) & (i < v.size)]]


DOUBLE_REL = 0.6     # a doubled pulse needs hits this strong (against the grid's own beats) ...
DOUBLE_CLASSES = 3   # ... on this many of the four places of its bar
HALF_MIN_BPM = 60.0  # the slowest tempo the halving check may give
HALF_REL = 0.25      # every other beat this weak (kick and snare/body) against the rest: half the tempo


def _octave(x: np.ndarray, per: np.ndarray, p: float, phi: float, n: int):
    """(period, phase) after the octave checks, or None when the fitted tempo stands.

    Doubling: the coarse tempo halves fast tracks (the autocorrelation's prior
    favours ~118). Version 2 doubled only when kicks sat half-way between the
    beats; drum and bass (kick on 1 and 3&, snare on 2 and 4 at 172) came out 86
    with the grid on the snares. Now a drum (kick or snare/body band) hit on at
    least three of the four places of the doubled bar doubles it, trying the
    grid's own phase and a quarter period off (a 170 BPM break locked to its
    off-beat kicks at 85).
    Halving: the fold range is 78-182 BPM, so a 72 BPM song came out 144 with
    every other beat empty. Kicks on every other beat only, and neither kick nor
    snare on the beats between, halve it (not when the result is under 60 BPM).
    A kick on 1 with a snare on 3 (half-time) keeps its tempo: its beats 2 and 4
    hold no kick but the snare beat holds no kick either.
    """
    drum = _padded(np.maximum(per[0], per[1]))
    beats = _lattice(phi, p, 0, n)
    if beats.size < 16:
        return None
    ref = float(np.median(_at(drum, beats)))
    if 120.0 * FPS / p <= 182.0 and ref > 0.1:
        for off in (0.0, p / 4):
            b2 = _lattice((phi + off) % (p / 2), p / 2, 0, n)
            q = [float(np.percentile(_at(drum, b2[c::4]), 25)) if b2[c::4].size else 0.0 for c in range(4)]
            if sum(v >= DOUBLE_REL * ref for v in q) >= DOUBLE_CLASSES:
                return p / 2, (phi + off) % (p / 2)
    if 30.0 * FPS / p >= HALF_MIN_BPM:
        low, mid = _padded(per[0]), _padded(per[1])
        lo_c = [float(np.median(_at(low, beats[c::4]))) for c in range(4)]
        md_c = [float(np.median(_at(mid, beats[c::4]))) for c in range(4)]
        for par in (0, 1):
            on, off = [par, par + 2], [1 - par, 3 - par]
            kick = min(lo_c[c] for c in on)
            if kick >= 0.3 and max(max(lo_c[c], md_c[c]) for c in off) <= HALF_REL * kick:
                return 2 * p, float(beats[par]) % (2 * p)
    return None


def _track(env: np.ndarray, x: np.ndarray, per: np.ndarray, bpm0: float):
    """Beat frames and [(start frame, period)] for the whole track."""
    n = x.size
    p, _ = _fold_search(x, 60.0 * FPS / bpm0)
    phi = _phase(x, p, 0, n)
    p, phi, beats, *_ = _fit(x, p, phi, 0, n)
    oc = _octave(x, per, p, phi, n)
    if oc is not None:
        p, phi, beats, *_ = _fit(x, oc[0], oc[1], 0, n)
    # Does the tempo change? Local tempo in 12 s windows, grouped into stretches
    # of one tempo. (A test on the fit's residuals missed a 128 -> 124 change:
    # a lattice off the beat loses its hits rather than showing a residual.)
    wins = _local_periods(env, x, 60.0 * FPS / p)
    segs = _segments(wins)
    # one lattice per stretch of steady tempo, kept only where it finds clearly
    # more of the beats than the whole-track lattice (a 12 s breakdown of the
    # reel song read as ~106 BPM in three windows; the 128 lattice still hits there)
    parts, gain = [], False
    for s in segs if len(segs) >= 2 else []:
        a, e = s[0][0], s[-1][1]
        ps, _ = _fold_search(x[a:e], float(np.median([v[2] for v in s])), rel=0.01)
        ph = _phase(x, ps, a, e)
        ps, ph, *_ = _fit(x, ps, ph, a, e)
        better = _hit_rate(x, ps, ph, a, e) - _hit_rate(x, p, phi, a, e) >= SEG_GAIN
        if not better and abs(ps / p - 1) > SEG_TOL:
            continue        # another tempo that explains no more than the global one
        gain |= better
        core = (s[0][0] + s[0][1]) / 2, (s[-1][0] + s[-1][1]) / 2
        if parts and abs(ps / parts[-1][0] - 1) <= SEG_TOL:
            parts[-1] = (parts[-1][0], parts[-1][1], (parts[-1][2][0], core[1]))
            continue        # same tempo as the stretch before: one lattice is enough
        parts.append((ps, ph, core))
    if not gain or len(parts) < 2:
        out, starts = beats, [(float(beats[0]) if beats.size else 0.0, p)]
    else:
        W2 = LOCAL_WIN * FPS / 2
        out = _lattice(parts[0][1], parts[0][0], 0, n)
        starts = [(float(out[0]) if out.size else 0.0, parts[0][0])]
        for (pa, fa, ca), (pb, fb, cb) in zip(parts, parts[1:]):
            out, cut = _stitch(x, out, _lattice(fb, pb, 0, n), ca[1] - W2, cb[0] + W2)
            starts.append((cut, pb))
    return _repair(x, out, starts, wins)


# --------------------------------------------------------------------------
# Gradual tempo changes (a ritardando, an accelerando, live drift)
#
# Lattices are constant tempos: a 120 -> 90 BPM slow-down over the last 25 s
# came out up to 246 ms off, a whole song easing 128 -> 110 as six stair steps
# (29.5% of beats within 20 ms). Where the grid misses beats in a 12 s window
# that has a clear pulse (or its beats sit off their onsets), a dynamic-
# programming tracker (Ellis 2007) seeded by the local tempos follows the
# onsets; its beats replace the grid only in runs where the two disagree and
# the tracker is clearly better there: an onset on 80% of its beats, and 25
# points more of the beats hit than the grid, or as many hit and its beats
# 17 ms closer to their onsets. (Looser rules took the reel song's steady 128
# for 119 BPM over its 244-262 s breakdown, where a free tracker finds synth
# notes the grid does not, and chased its claps 18 ms off the kicks.) Not when it is the
# same number of beats a steady half beat away (an off-beat stretch, not a
# tempo change; a drift moves away from the grid and back).
# --------------------------------------------------------------------------

FOLLOW_TIGHT = 100.0   # penalty weight on log(interval / local period)^2 (Ellis's tightness)
FOLLOW_GATE = 0.75     # a clear-pulse window where the grid hits fewer of its beats than this ...
FOLLOW_RUN = 4         # ... and runs of at least this many grid beats off the tracker's
FOLLOW_OFF = 0.5       # frames (12 ms): off the tracker's beat, or the onsets, by more than this
FOLLOW_HIT = 0.8       # the tracker must find an onset on this share of its beats in the run ...
FOLLOW_CLOSER = 0.75   # ... and hit 25 points more of them, or sit this many frames (17 ms) closer to them


def _hits(x: np.ndarray, beats: np.ndarray, p: float):
    """(hit, live) per beat: an onset peak >= MIN_PEAK within 1.5 frames; a real onset within +-p/2."""
    if beats.size == 0:
        return np.zeros(0, bool), np.zeros(0, bool)
    pos, val = _peaks_near(x, beats, p / 6.0)
    cell = ndimage.maximum_filter1d(x, size=max(3, int(p) | 1), mode="nearest")
    live = cell[np.clip(np.round(beats).astype(int), 0, x.size - 1)] >= MIN_PEAK
    hit = (val >= MIN_PEAK) & (np.abs(np.nan_to_num(pos - beats, nan=9.0)) <= 1.5)
    return hit, live


def _follow(x: np.ndarray, tp: np.ndarray) -> np.ndarray:
    """Beat frames by dynamic programming: onset strength minus FOLLOW_TIGHT x
    log(interval / tp)^2 per step, tp the local period (frames) at each frame.
    The frames are then moved to the sub-frame onset peak within a sixth of a
    beat, and smoothed by a weighted quadratic over 9 beats."""
    n = x.size
    sc = x.astype(np.float64).copy()
    back = np.full(n, -1, dtype=np.int64)
    for t in range(n):
        P = tp[t]
        lo, hi = max(0, int(t - 2 * P)), int(t - 0.5 * P)
        if hi <= lo:
            continue
        tau = np.arange(lo, hi + 1)
        c = sc[tau] - FOLLOW_TIGHT * np.log((t - tau) / P) ** 2
        j = int(np.argmax(c))
        sc[t] += c[j]
        back[t] = tau[j]
    w = max(1, int(tp[-1]))
    t = n - w + int(np.argmax(sc[n - w:]))
    path = [t]
    while back[t] >= 0:
        t = int(back[t])
        path.append(t)
    d = np.array(path[::-1], dtype=np.float64)
    if d.size < 8:
        return d
    pos, val = _peaks_near(x, d, float(np.median(np.diff(d))) / 6.0)
    ok = np.isfinite(pos) & (val >= MIN_PEAK)
    y = np.where(ok, pos, d)
    wt = np.where(ok, val, 0.02)
    k = np.arange(d.size, dtype=np.float64)
    out = y.copy()
    for i in range(d.size):
        a, e = max(0, i - 4), min(d.size, i + 5)
        if e - a >= 5:
            cf = np.polyfit(k[a:e] - i, y[a:e], 2, w=np.sqrt(wt[a:e]))
            out[i] = cf[-1]
    return out


def _resid(x: np.ndarray, beats: np.ndarray, p: float) -> float:
    """Median distance (frames) from each beat to its onset peak, over the beats that have one."""
    pos, val = _peaks_near(x, beats, p / 6.0)
    r = np.abs(pos - beats)[np.isfinite(pos) & (val >= MIN_PEAK)]
    return float(np.median(r)) if r.size else np.inf


def _repair(x: np.ndarray, g: np.ndarray, starts: list, wins: list):
    """Grid g (frames) with the tracker's beats in the runs where the tempo
    moves and the grid loses the beat. Returns (beats, starts)."""
    if g.size < 16 or not wins:
        return g, starts
    p = float(np.median(np.diff(g)))
    weak = False
    for a, e, _ in wins:
        b = g[(g >= a) & (g < e)]
        hit, live = _hits(x, b, p)
        if live.sum() >= 8 and (hit[live].mean() < FOLLOW_GATE or _resid(x, b, p) > FOLLOW_OFF):
            weak = True
            break
    if not weak:
        return g, starts
    cen = np.array([(a + e) / 2 for a, e, _ in wins])
    tp = np.interp(np.arange(x.size), cen, np.array([w[2] for w in wins]))
    d = _follow(x, tp)
    if d.size < 16:
        return g, starts
    j = np.clip(np.searchsorted(d, g), 1, d.size - 1)
    agree = np.minimum(np.abs(g - d[j - 1]), np.abs(g - d[j])) <= FOLLOW_OFF
    out, new_starts, i = [], [], 0
    while i < g.size:
        if agree[i]:
            out.append(g[i])
            i += 1
            continue
        i1 = i
        while i1 < g.size and not agree[i1]:
            i1 += 1
        run = g[i:i1]
        lo = g[i - 1] if i > 0 else -np.inf
        hi = g[i1] if i1 < g.size else np.inf
        dd = d[(d > lo + 1.5) & (d < hi - 1.5)]
        take = False
        if run.size >= FOLLOW_RUN and dd.size >= FOLLOW_RUN:
            hg, lg = _hits(x, run, p)
            hd, ld = _hits(x, dd, p)
            rg = hg[lg].mean() if lg.any() else 0.0
            rd = hd[ld].mean() if ld.any() else 0.0
            better = hd[ld].sum() >= FOLLOW_RUN and rd >= FOLLOW_HIT and (rd - rg >= SEG_GAIN or (
                run.size >= 2 * FOLLOW_RUN and rd >= rg and _resid(x, dd, p) <= _resid(x, run, p) - FOLLOW_CLOSER))
            # the same number of beats half a beat away is the off-beat, not a tempo change
            k = np.clip(np.searchsorted(run, dd), 1, run.size - 1)
            off = np.minimum(np.abs(dd - run[k - 1]), np.abs(dd - run[k]))
            offbeat = (abs(dd.size - run.size) <= 1 and float(np.median(off)) >= p / 4
                       and float(np.percentile(off, 90) - np.percentile(off, 10)) < p / 8)
            take = better and not offbeat
        if take:
            out.extend(dd.tolist())
            new_starts.append((float(dd[0]), float(np.median(np.diff(dd)))))
            if i1 < g.size:
                new_starts.append((float(g[i1]), p))
        else:
            out.extend(run.tolist())
        i = i1
    if not new_starts:
        return g, starts
    st: list = []
    for t, q in sorted(starts + new_starts, key=lambda v: v[0]):
        if st and abs(q / st[-1][1] - 1) <= SEG_TOL:
            continue        # the same tempo as the entry before
        st.append((t, q))
    return np.array(out), st


# Where the grid sits on a hit. The fold and the fit find the peak of the flux
# envelope, stamped at the STFT window centre; on the synthetic controls that
# stamp came out before the attack starts (measured, see the guide's 5, Music),
# so the grid moves this much later.
ATTACK_SHIFT = 0.010


STEP_DB = 2.0        # loudness step (dB, two beats against two) that counts as a section change


def _bar_phase(beats: np.ndarray, frames: np.ndarray, times: np.ndarray, env: np.ndarray,
               power: np.ndarray, bands: np.ndarray | None = None) -> int:
    """Which beat (0-3) of the grid starts the bars.

    bands: (n_beats, 3) low / mid / high onset strength at each beat (each band
    scaled to its own loud hits).

    Version 1 took the beat with the heaviest hits. On a backbeat (clap or snare
    on 2 and 4, most pop and house) that is beat 2 or 4: the reel song's drop at
    90.03 s landed on the second beat of a bar. Version 2 then took any strong
    pair as the backbeat and left only the weak pair, which put kick-led music
    (kick on 1 and 3 with a soft snare, half-time with the kick on 1 and the
    snare on 3) a beat off on every bar. Now the bands say whose pair it is:
    a pair led by the snare/body band with no more kick than the other pair is
    the backbeat (the bars start on the other pair); a pair with clearly more
    kick is itself where bars start. Among the candidates the bars start where
    the song changes, as sections do (on the reel song every loudness step of
    3 dB or more, at 60, 67.5, 75, 82.5, 90, 210 ... 240 s, fell on one beat of
    the four); with no clear change, the heaviest kick, then the heaviest hit.
    """
    if beats.size < 8:
        return 0
    acc = np.array([float(np.mean(np.interp(beats[k::4], times, env))) for k in range(4)])
    if bands is not None and bands.shape[0] == beats.size:
        low = np.array([float(np.mean(bands[k::4, 0])) for k in range(4)])
        mid = np.array([float(np.mean(bands[k::4, 1])) for k in range(4)])
    else:
        low = mid = acc
    pair = np.array([acc[[0, 2]].mean(), acc[[1, 3]].mean()])
    s = int(np.argmax(pair))
    strong, weak = [(0, 2), (1, 3)][s], [(1, 3), (0, 2)][s]
    cands = [0, 1, 2, 3]
    if min(acc[list(strong)]) > max(acc[list(weak)]) and (pair[s] - pair[1 - s]) / (pair.sum() + 1e-9) >= 0.08:
        lo_s, lo_w = low[list(strong)].mean(), low[list(weak)].mean()
        if lo_s >= 1.25 * lo_w + 0.02:
            cands = list(strong)                 # kick-led: the bar starts on the strong pair
        elif lo_s <= 1.1 * lo_w + 0.02 and mid[list(strong)].mean() > mid[list(weak)].mean():
            cands = list(weak)                   # snare/clap backbeat: the bar starts on a weak beat
    if len(cands) == 4:
        srt = np.sort(acc)
        if srt[3] >= 1.03 * srt[2]:
            return int(np.argmax(acc))           # no pair structure: one beat clearly heaviest
    # loudness (dB) of each beat, and how much it steps over two beats
    c = np.r_[0.0, np.cumsum(power)]
    f = np.clip(np.round(frames).astype(int), 0, power.size)
    f2 = np.r_[f[1:], power.size]
    e = 10 * np.log10((c[f2] - c[f]) / np.maximum(f2 - f, 1) + 1e-12)
    e = np.maximum(e, e.max() - 60.0)
    L = 2
    d = np.zeros(e.size)
    cs = np.r_[0.0, np.cumsum(e)]
    i = np.arange(L, e.size - L)
    d[i] = (cs[i + L] - cs[i]) / L - (cs[i] - cs[i - L]) / L
    d[np.abs(d) < STEP_DB] = 0.0          # a fraction of a dB is a fill or noise, not a section
    loud = np.nonzero(e > e.max() - 30.0)[0]
    if loud.size:
        d[max(0, loud[-1] - 2):] = 0.0      # where the track ends (a tail, a fade) says nothing about bars
    score = np.array([float(np.sum(d[k::4] ** 2)) for k in range(4)])
    sc = sorted(score[cands], reverse=True)
    if len(sc) > 1 and sc[0] > 0 and sc[0] >= 1.3 * sc[1]:
        return int(cands[int(np.argmax(score[cands]))])
    lc = sorted(low[cands], reverse=True)
    if len(lc) > 1 and lc[0] >= 1.03 * lc[1] + 0.01:
        return int(cands[int(np.argmax(low[cands]))])   # one beat with clearly the heaviest kick
    return int(cands[int(np.argmax(acc[cands]))])


PRESENCE_DB = (-40.0, -25.0)   # a band's onsets this far under the loudest band's: absent .. fully there


def _lanes(raw: np.ndarray, rise: np.ndarray, idx: np.ndarray, half: int) -> np.ndarray:
    """(n_beats, 3) per-beat band strengths 0..1 for the beat view (song.json grid.strength).

    raw: each band's onset at each beat, scaled to that band's own loud hits, so a
    band that is nearly silent read as full strength (a kick-only track had hats
    of 0.92 on every beat). Two corrections:
    - presence: each band's rise in power at the beats (95th percentile), in dB
      under the loudest band's; at PRESENCE_DB[0] or less the lane is 0, from
      PRESENCE_DB[1] it is untouched (a kick-only track: hats -58 dB).
    - the mid lane loses the part the kick explains: c x low, c the lower
      quartile of mid/low on beats with a clear kick (a kick's own body reaches
      past 200 Hz: -18 dB on the reviewer's kick, the mid lane read 0.93).
      The high lane keeps its own: hats played with the kick are common.
    """
    if raw.size == 0:
        return np.zeros((0, len(BAND_NAMES)))
    ref = np.percentile(raw, 95, axis=0)
    bb = raw / np.where(ref > 1e-6, ref, 1.0)
    rmx = ndimage.maximum_filter1d(rise, size=2 * half + 1, axis=1, mode="nearest")[:, idx]
    lvl = np.percentile(rmx, 95, axis=1)
    db = 10 * np.log10(np.maximum(lvl, 1e-30) / max(float(lvl.max()), 1e-30))
    pres = np.clip((db - PRESENCE_DB[0]) / (PRESENCE_DB[1] - PRESENCE_DB[0]), 0.0, 1.0)
    l, m = bb[:, 0], bb[:, 1]
    kick = l >= 0.5
    if kick.sum() >= 8:
        # c follows the song (a section 9 dB louder changed it): the lower quartile
        # over the clear kicks among the 32 beats around each beat
        r = np.where(kick, m / np.maximum(l, 1e-6), np.nan)
        c = np.array([np.nanpercentile(w, 25) if np.isfinite(w).sum() >= 4 else np.nan
                      for w in (r[max(0, i - 16):i + 17] for i in range(r.size))])
        c = np.minimum(np.where(np.isfinite(c), c, float(np.nanpercentile(r, 25))), 1.0)
        mr = np.maximum(m - c * l, 0.0)
        bb[:, 1] = mr / max(float(np.percentile(mr, 95)), 0.3 * float(np.percentile(m, 95)), 1e-6)
    return np.clip(bb * pres[None, :], 0.0, 1.0)


CONFIDENT = 0.5   # below this the grid is a guess (song.json grid.confidence; the pages grey it)


def _confidence(x: np.ndarray, frames: np.ndarray) -> float:
    """0..1: does the grid sit on a beat? A track with no beat still gets a grid
    (the fold always has a highest peak): a 40 s pad got 93.9 BPM, silence 99.4.

    hits: share of beats with an onset peak (>= MIN_PEAK) within 1.5 frames;
    contrast: mean onset strength on the beats against a quarter, half and
    three quarters of a beat off them. confidence = min(1, hits / 0.5) x
    clip((contrast - 1.5) / 1.5, 0, 1). Measured: noise and a pad 1.2 contrast
    (0), silence 0 hits; every beat control 3.9 or more, hits 0.49-0.99 (half-
    time: the 2 and 4 carry no drum); the reel song 4.7 and 0.85."""
    if frames.size < 4:
        return 0.0
    p = float(np.median(np.diff(frames)))
    pos, val = _peaks_near(x, frames, p / 6.0)
    hits = float(((val >= MIN_PEAK) & (np.abs(np.nan_to_num(pos - frames, nan=9.0)) <= 1.5)).mean())
    xp = _padded(x)
    on = float(np.mean(_at(xp, frames))) if frames.size else 0.0
    off = float(np.mean([np.mean(_at(xp, frames + o * p)) for o in (0.25, 0.5, 0.75)]))
    contrast = on / off if off > 1e-9 else (0.0 if on <= 1e-9 else 9.0)
    return round(min(1.0, hits / 0.5) * float(np.clip((contrast - 1.5) / 1.5, 0.0, 1.0)), 3)


def analyze_music(path: str | Path, *, verbose: bool = False) -> BeatGrid:
    path = Path(path)
    pcm = pcm_mono(path, sample_rate=SR)
    duration = pcm.size / SR if pcm.size else 0.0
    env, times, per, rise = _envelopes(pcm, power=True)
    if env.size == 0:
        return BeatGrid(120.0, np.zeros(0), np.zeros(0), env, times, np.zeros(0), duration, confidence=0.0)
    phase_env = per.mean(axis=0)

    bpm0 = _estimate_bpm(env)
    # Measured against known grids: on a kick + offbeat-hat track the full-band
    # envelope put the grid 219 ms (half a beat) off the kicks, the band-balanced
    # one 5 ms; on the reel song 240 ms early against 18 ms.
    frames, segs = _track(env, phase_env, per, bpm0)
    # the grid covers the whole track, [0, duration)
    lo_f, hi_f = (0.0 - FRAME_OFFSET - ATTACK_SHIFT) * FPS, (duration - FRAME_OFFSET - ATTACK_SHIFT) * FPS
    if frames.size:
        p_a, p_b = (frames[1] - frames[0], frames[-1] - frames[-2]) if frames.size > 1 else (segs[0][1], segs[-1][1])
        frames = np.r_[_lattice(frames[0] % p_a, p_a, lo_f - 0.025 * FPS, frames[0] - 0.5 * p_a), frames,
                       _lattice(frames[-1] % p_b, p_b, frames[-1] + 0.5 * p_b, hi_f)]
        # a beat a hair before 0 (a song that starts on the beat) is put at 0
        frames = frames[(frames >= lo_f - 0.025 * FPS) & (frames < hi_f)]
        frames[frames < lo_f] = lo_f
    beats = np.maximum(frames / FPS + FRAME_OFFSET + ATTACK_SHIFT, 0.0)
    tempos = [(round(float(f / FPS + FRAME_OFFSET + ATTACK_SHIFT), 4), round(60.0 * FPS / p, 4)) for f, p in segs]
    tempos[0] = (round(float(beats[0]), 4) if beats.size else 0.0, tempos[0][1])
    bpm = 60.0 / float(np.median(np.diff(beats))) if beats.size > 2 else 60.0 * FPS / segs[0][1]
    if len(segs) == 1:
        bpm = 60.0 * FPS / segs[0][1]

    n = min(env.size, pcm.size // HOP)
    power = np.zeros(env.size)
    power[:n] = np.mean(pcm[: n * HOP].astype(np.float64).reshape(n, HOP) ** 2, axis=1)

    # Per-beat strengths per band: the strongest onset within 50 ms (and a
    # quarter beat) of the beat, each band scaled to its own loud hits.
    half = max(1, int(round(min(0.05, 0.25 * 60.0 / bpm) * FPS)))
    mx = ndimage.maximum_filter1d(per, size=2 * half + 1, axis=1, mode="nearest")
    idx = np.clip(np.round(frames).astype(int), 0, env.size - 1)
    raw = mx[:, idx].T if beats.size else np.zeros((0, len(BAND_NAMES)))

    first = _bar_phase(beats, frames, times, env, power, raw)
    downbeats = beats[first::4] if beats.size else beats
    bar_pos = (np.arange(beats.size) - first) % 4
    bb = _lanes(raw, rise, idx, half)
    confidence = _confidence(phase_env, frames)

    # Sections: where the smoothed loudness steps up or down (intro / drop / outro).
    win = max(1, int(FPS * 2.0)) | 1
    loud = ndimage.uniform_filter1d(np.abs(pcm), size=SR // 2, mode="nearest")[::HOP]
    loud = loud[: env.size]
    loud = ndimage.uniform_filter1d(loud, size=win, mode="nearest")
    if loud.size > win * 2:
        d = np.abs(np.gradient(loud))
        thresh = np.percentile(d, 97)
        raw = times[: d.size][d >= thresh]
        secs: list[float] = []
        for t in raw:
            if not secs or t - secs[-1] > 4.0:
                secs.append(float(t))
        sections = np.array(secs)
    else:
        sections = np.zeros(0)

    if verbose:
        tl = "" if len(tempos) == 1 else " (tempo changes: " + ", ".join(f"{b:.1f} from {t:.0f}s" for t, b in tempos) + ")"
        print(f"  music: {path.name} {duration:.1f}s, {bpm:.2f} BPM{tl}, "
              f"{beats.size} beats, {sections.size} section change(s)")

    return BeatGrid(bpm, beats, downbeats, env, times, sections, duration, power,
                    tempos=tempos, beat_bands=bb, bar_pos=bar_pos, confidence=confidence)


def cut_plan(grid: BeatGrid, total: float, *, beats_per_cut: list[int],
             start: float = 0.0) -> list[tuple[float, float]]:
    """Turn the beat grid into a list of (start, end) slots covering `total` seconds.

    beats_per_cut cycles, so [4,4,2,2] gives two long shots then two quick ones.
    """
    period = grid.beat_period
    if grid.beats.size >= 2:
        usable = grid.beats[grid.beats >= start]
        if usable.size >= 2:
            slots: list[tuple[float, float]] = []
            i, k = 0, 0
            while i < usable.size - 1:
                step = beats_per_cut[k % len(beats_per_cut)]
                j = min(i + step, usable.size - 1)
                s, e = float(usable[i]), float(usable[j])
                if s - start >= total:
                    break
                e = min(e, start + total)
                if e - s > 0.12:
                    slots.append((s, e))
                if j == i:
                    break
                i, k = j, k + 1
            if slots:
                return slots
    # No reliable grid (or no music): fall back to an even tempo-ish rhythm.
    slots = []
    t = start
    k = 0
    while t < start + total - 0.12:
        step = beats_per_cut[k % len(beats_per_cut)] * period
        slots.append((t, min(t + step, start + total)))
        t += step
        k += 1
    return slots
