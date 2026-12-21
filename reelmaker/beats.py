"""Tempo, beat grid and section detection from a music track.

Spectral-flux onset envelope -> autocorrelation tempo (the octave) -> the period
and phase fitted over the whole track (epoch folding, then a least-squares fit
of the onset peaks to a beat lattice) -> one steady grid, or one lattice per
constant-tempo stretch when the song really changes tempo.
Pure numpy/scipy so there is no librosa dependency.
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
BEATS_VERSION = 2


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


def _envelopes(pcm: np.ndarray):
    """(full-band envelope, frame times, (3, n) per-band envelopes), each 0..1."""
    if pcm.size < HOP * 4:
        return np.zeros(0), np.zeros(0), np.zeros((len(BAND_NAMES), 0))
    _, _, spec = signal.stft(
        pcm, fs=SR, nperseg=NPERSEG, noverlap=NPERSEG - HOP,
        window="hann", boundary=None, padded=False,
    )
    mag = np.abs(spec)
    # Log-compress: perceptually closer, and stops one loud bass note dominating.
    mag = np.log1p(mag * 50.0)
    flux = np.maximum(np.diff(mag, axis=1, prepend=mag[:, :1]), 0.0)
    env = _clean(flux.sum(axis=0))
    times = np.arange(env.size) / FPS + FRAME_OFFSET
    freqs = np.fft.rfftfreq(NPERSEG, 1 / SR)
    per = np.array([_clean(flux[(freqs >= lo) & (freqs < hi)].sum(axis=0))
                    for lo, hi in zip(PHASE_BANDS[:-1], PHASE_BANDS[1:])])
    return env, times, per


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


def _track(env: np.ndarray, x: np.ndarray, low: np.ndarray, bpm0: float):
    """Beat frames and [(start frame, period)] for the whole track."""
    n = x.size
    p, _ = _fold_search(x, 60.0 * FPS / bpm0)
    phi = _phase(x, p, 0, n)
    p, phi, beats, *_ = _fit(x, p, phi, 0, n)
    # Octave check: the coarse tempo halves a four-to-the-floor track above
    # ~160 BPM (the autocorrelation's prior favours ~118). Kicks just as strong
    # half-way between the beats mean the pulse is twice as fast.
    if 120.0 * FPS / p <= 182.0:
        lp = _padded(low)
        on = _lattice(phi, p, 0, n)
        mid = on + p / 2
        idx_on, idx_mid = np.round(on).astype(int), np.round(mid).astype(int)
        idx_on, idx_mid = idx_on[idx_on < n], idx_mid[idx_mid < n]
        m_on, m_mid = float(np.median(lp[idx_on])), float(np.median(lp[idx_mid]))
        if m_on > 0.1 and m_mid >= 0.6 * m_on:
            p, phi, beats, *_ = _fit(x, p / 2, phi, 0, n)
    # Does the tempo change? Local tempo in 12 s windows, grouped into stretches
    # of one tempo. (A test on the fit's residuals missed a 128 -> 124 change:
    # a lattice off the beat loses its hits rather than showing a residual.)
    segs = _segments(_local_periods(env, x, 60.0 * FPS / p))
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
        return beats, [(float(beats[0]) if beats.size else 0.0, p)]
    W2 = LOCAL_WIN * FPS / 2
    out = _lattice(parts[0][1], parts[0][0], 0, n)
    starts = [(float(out[0]) if out.size else 0.0, parts[0][0])]
    for (pa, fa, ca), (pb, fb, cb) in zip(parts, parts[1:]):
        out, cut = _stitch(x, out, _lattice(fb, pb, 0, n), ca[1] - W2, cb[0] + W2)
        starts.append((cut, pb))
    return out, starts


# Where the grid sits on a hit. The fold and the fit find the peak of the flux
# envelope, stamped at the STFT window centre; on the synthetic controls that
# stamp came out before the attack starts (measured, see the guide's 5, Music),
# so the grid moves this much later.
ATTACK_SHIFT = 0.010


STEP_DB = 2.0        # loudness step (dB, two beats against two) that counts as a section change


def _bar_phase(beats: np.ndarray, frames: np.ndarray, times: np.ndarray, env: np.ndarray,
               power: np.ndarray) -> int:
    """Which beat (0-3) of the grid starts the bars.

    Version 1 took the beat with the heaviest hits. On a backbeat (clap or snare
    on 2 and 4, most pop and house) that is beat 2 or 4: the reel song's drop at
    90.03 s landed on the second beat of a bar. Now: the accents only narrow the
    choice (a backbeat leaves its two weak beats; one clearly heavy beat is
    itself), and among those the bars start where the song changes, as sections
    do (on the reel song every loudness step of 3 dB or more, at 60, 67.5, 75, 82.5,
    90, 210 ... 240 s, fell on one beat of the four).
    """
    if beats.size < 8:
        return 0
    acc = np.array([float(np.mean(np.interp(beats[k::4], times, env))) for k in range(4)])
    pair = np.array([acc[[0, 2]].mean(), acc[[1, 3]].mean()])
    s = int(np.argmax(pair))
    strong, weak = [(0, 2), (1, 3)][s], [(1, 3), (0, 2)][s]
    srt = np.sort(acc)
    if min(acc[list(strong)]) > max(acc[list(weak)]) and (pair[s] - pair[1 - s]) / (pair.sum() + 1e-9) >= 0.08:
        cands = list(weak)                       # backbeat: the bar starts on a weak beat
    elif srt[3] >= 1.03 * srt[2]:
        return int(np.argmax(acc))               # one beat clearly heaviest
    else:
        cands = [0, 1, 2, 3]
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
    return int(cands[int(np.argmax(acc[cands]))])


def analyze_music(path: str | Path, *, verbose: bool = False) -> BeatGrid:
    path = Path(path)
    pcm = pcm_mono(path, sample_rate=SR)
    duration = pcm.size / SR if pcm.size else 0.0
    env, times, per = _envelopes(pcm)
    if env.size == 0:
        return BeatGrid(120.0, np.zeros(0), np.zeros(0), env, times, np.zeros(0), duration)
    phase_env = per.mean(axis=0)

    bpm0 = _estimate_bpm(env)
    # Measured against known grids: on a kick + offbeat-hat track the full-band
    # envelope put the grid 219 ms (half a beat) off the kicks, the band-balanced
    # one 5 ms; on the reel song 240 ms early against 18 ms.
    frames, segs = _track(env, phase_env, per[0], bpm0)
    # the grid covers the whole track, [0, duration)
    lo_f, hi_f = (0.0 - FRAME_OFFSET - ATTACK_SHIFT) * FPS, (duration - FRAME_OFFSET - ATTACK_SHIFT) * FPS
    if frames.size:
        p_a, p_b = segs[0][1], segs[-1][1]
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

    first = _bar_phase(beats, frames, times, env, power)
    downbeats = beats[first::4] if beats.size else beats
    bar_pos = (np.arange(beats.size) - first) % 4

    # Per-beat strengths per band: the strongest onset within 50 ms (and a
    # quarter beat) of the beat, each band scaled to its own loud hits.
    half = max(1, int(round(min(0.05, 0.25 * 60.0 / bpm) * FPS)))
    mx = ndimage.maximum_filter1d(per, size=2 * half + 1, axis=1, mode="nearest")
    idx = np.clip(np.round(frames).astype(int), 0, env.size - 1)
    bb = mx[:, idx].T if beats.size else np.zeros((0, len(BAND_NAMES)))
    if bb.size:
        ref = np.percentile(bb, 95, axis=0)
        bb = np.clip(bb / np.where(ref > 1e-6, ref, 1.0), 0.0, 1.0)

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
                    tempos=tempos, beat_bands=bb, bar_pos=bar_pos)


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
