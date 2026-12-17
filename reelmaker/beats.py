"""Tempo, beat grid and section detection from a music track.

Spectral-flux onset envelope -> autocorrelation tempo -> phase-locked beat grid.
Pure numpy/scipy so there is no librosa dependency.
"""
from __future__ import annotations

from dataclasses import dataclass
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
# pulled the grid half a beat off the kicks.
PHASE_BANDS = (0.0, 200.0, 2000.0, SR / 2 + 1)


def _clean(flux: np.ndarray) -> np.ndarray:
    flux = ndimage.uniform_filter1d(flux, size=3, mode="nearest")
    # Subtract a moving baseline so quiet passages still yield usable peaks.
    # Keep the window well under one beat: a long window treats the beat itself
    # as baseline and erases the very pulse we are looking for.
    base = ndimage.median_filter(flux, size=int(FPS * 0.25) | 1, mode="nearest")
    env = np.maximum(flux - base, 0.0)
    peak = np.percentile(env, 99) or 1.0
    return np.clip(env / peak, 0.0, 1.0)


def onset_envelope(pcm: np.ndarray, *, bands: bool = False):
    """Onset strength per frame, 0..1, and the frame times.

    bands=True also returns a band-balanced envelope (each band normalised on
    its own, then averaged) for locking the beat phase.
    """
    if pcm.size < HOP * 4:
        return (np.zeros(0), np.zeros(0), np.zeros(0)) if bands else (np.zeros(0), np.zeros(0))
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
    if not bands:
        return env, times
    freqs = np.fft.rfftfreq(NPERSEG, 1 / SR)
    per = [_clean(flux[(freqs >= lo) & (freqs < hi)].sum(axis=0))
           for lo, hi in zip(PHASE_BANDS[:-1], PHASE_BANDS[1:])]
    return env, times, np.mean(per, axis=0)


def _estimate_bpm(env: np.ndarray) -> float:
    if env.size < int(FPS * 4):
        return 120.0
    x = env - env.mean()
    ac = signal.correlate(x, x, mode="full")[x.size - 1:]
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
    # Sub-lag refinement: the lag grid is integer, and at reel tempos one lag step
    # is ~5 BPM. Left unrefined, the error compounds into visible drift by the end.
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


def _lock_phase(env: np.ndarray, period_frames: float) -> float:
    """Find the offset (in frames) that best lines a pulse train up with the onsets.

    Scored on the *median* pulse strength, not the sum: a grid that lands on a few
    very loud hits and silence in between (an offbeat hat pattern, say) would win on
    a sum, but a real beat grid is the one that finds something on every pulse.
    """
    if env.size == 0:
        return 0.0
    # Allow a frame either side: the STFT window delays the flux peak slightly.
    padded = np.maximum.reduce([
        np.roll(env, 1), env, np.roll(env, -1),
    ])
    offsets = np.arange(0.0, period_frames, 0.25)
    scores = np.full(offsets.size, -1.0)
    for i, off in enumerate(offsets):
        idx = np.round(np.arange(off, env.size - 1, period_frames)).astype(int)
        if idx.size == 0:
            continue
        hits = padded[idx]
        scores[i] = float(np.median(hits)) + 0.3 * float(hits.mean())
    if scores.max() <= 0:
        return 0.0
    # The one-frame tolerance makes a plateau of equally good offsets; take its
    # centre rather than its first member, which would bias every cut early.
    best = scores.max()
    plateau = offsets[scores >= best - 1e-9]
    contiguous = plateau[np.abs(plateau - plateau[0]) <= 1.5]
    return float(contiguous.mean())


def analyze_music(path: str | Path, *, verbose: bool = False) -> BeatGrid:
    path = Path(path)
    pcm = pcm_mono(path, sample_rate=SR)
    duration = pcm.size / SR if pcm.size else 0.0
    env, times, phase_env = onset_envelope(pcm, bands=True)
    if env.size == 0:
        return BeatGrid(120.0, np.zeros(0), np.zeros(0), env, times, np.zeros(0), duration)

    bpm = _estimate_bpm(env)
    period = 60.0 / bpm * FPS
    # Measured against known grids: on a kick + offbeat-hat track the full-band
    # envelope put the grid 219 ms (half a beat) off the kicks, the band-balanced
    # one 5 ms; on the reel song 240 ms early against 18 ms.
    offset = _lock_phase(phase_env, period)
    beat_frames = np.arange(offset, env.size - 1, period)
    beats = beat_frames / FPS + FRAME_OFFSET

    # Bar phase: which of the four beats carries the heaviest hits.
    downbeats = beats[::4] if beats.size else beats
    if beats.size >= 8:
        strengths = [
            float(np.mean([np.interp(b, times, env) for b in beats[k::4]]))
            for k in range(4)
        ]
        downbeats = beats[int(np.argmax(strengths))::4]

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
        print(f"  music: {path.name} {duration:.1f}s, {bpm:.1f} BPM, "
              f"{beats.size} beats, {sections.size} section change(s)")

    n = min(env.size, pcm.size // HOP)
    power = np.zeros(env.size)
    power[:n] = np.mean(pcm[: n * HOP].astype(np.float64).reshape(n, HOP) ** 2, axis=1)
    return BeatGrid(bpm, beats, downbeats, env, times, sections, duration, power)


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
