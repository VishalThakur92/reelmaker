"""Per-clip analysis from a single streaming decode.

ffmpeg writes small RGB frames to a pipe; we consume them one at a time and keep
only per-frame scalars and 1-D profiles, so memory stays flat no matter how long
the clip is. From that one pass we get focus, exposure, motion, shot boundaries,
subject position, faces, horizon/roll and scene colour.
"""
from __future__ import annotations

import math
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np
from scipy import ndimage

from . import compose, decode as decode_mod, faces as faces_mod, vfx
from .ffutil import FFMPEG, MediaInfo, pcm_mono, probe

ANALYSIS_FPS = 8.0
ANALYSIS_W = 384
ANALYSIS_H = 216
DETECT_EVERY = 4          # run face/horizon detection at 2 fps
LUMA = np.array([0.299, 0.587, 0.114], dtype=np.float32)
# For exposure: BT.709 luma weights on linear light, and 8-bit code -> linear.
LUMA_709 = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
TO_LINEAR = vfx.rec709_to_linear(np.arange(256) / 255.0).astype(np.float32)
EXPO_BINS = 2048           # linear-luma histogram for the clip's P99.5


def _norm(x: np.ndarray) -> np.ndarray:
    if x.size == 0:
        return x
    lo, hi = np.percentile(x, 5), np.percentile(x, 95)
    if hi - lo < 1e-9:
        return np.full_like(x, 0.5)
    return np.clip((x - lo) / (hi - lo), 0.0, 1.0)


def _bell(x: np.ndarray, centre: float, width: float) -> np.ndarray:
    return np.exp(-(((x - centre) / max(width, 1e-6)) ** 2))


def _read_exact(stream, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


@dataclass
class SceneColour:
    """Lighting character of a shot, used for per-scene grading."""
    warmth: float      # log2(R/B); >0 warm, <0 cool
    brightness: float  # 0..1
    saturation: float  # 0..1
    label: str         # golden | blue | overcast | daylight | night
    highlight_share: float = 0.0   # fraction of frame above 0.6 luma
    # exposure in linear light, over the whole clip (base correction)
    log_avg: float = 0.0           # log-average luma, clipped and near-black pixels left out
    p995: float = 0.0              # 99.5th percentile luma
    base_ev: float = 0.0           # automatic exposure correction, stops (vfx.auto_exposure)

    @property
    def is_golden(self) -> bool:
        return self.label == "golden"


def classify_scene(warmth: float, brightness: float, saturation: float) -> str:
    # Blue hour and night are both dark; what separates them is colour. A blue-hour
    # sky is deeply saturated, true night is mostly black with a few point lights.
    if brightness < 0.12 and saturation < 0.35:
        return "night"
    if warmth < -0.16 and brightness < 0.45:
        return "blue"
    if warmth > 0.22 and brightness < 0.62:
        return "golden"
    if saturation < 0.17 and brightness > 0.3:
        return "overcast"
    return "daylight"


@dataclass
class ClipAnalysis:
    info: MediaInfo
    times: np.ndarray
    sharpness: np.ndarray
    motion: np.ndarray
    exposure: np.ndarray
    stability: np.ndarray
    audio_energy: np.ndarray
    quality: np.ndarray
    cuts: np.ndarray
    subject_x: np.ndarray
    subject_y: np.ndarray
    face: faces_mod.FaceTrack
    horizon: compose.HorizonTrack
    colour: SceneColour
    shots: list[tuple[float, float]] = field(default_factory=list)
    is_still: bool = False
    capture_time: float = 0.0      # epoch seconds; 0 when unknown
    place: str = ""
    source_path: Path | None = None   # original file, when info.path is a conversion
    gamut_709: bool = True         # wide-gamut SDR measured after its BT.2020 -> BT.709 conversion
    # Orientation the clip was analysed in (shot list turn=/flip=): everything
    # above - info.width/height, subject, faces, horizon - is of the turned picture.
    turn: int = 0
    flip: bool = False

    @property
    def label(self) -> str:
        return (self.source_path or self.info.path).name

    @property
    def path(self) -> Path:
        return self.info.path

    def subject_at(self, start: float, end: float) -> tuple[float, float]:
        mask = (self.times >= start) & (self.times < end)
        if not mask.any():
            return 0.5, 0.5
        return float(np.median(self.subject_x[mask])), float(np.median(self.subject_y[mask]))

    def cuts_inside(self, start: float, end: float, margin: float = 0.12) -> int:
        return int(((self.cuts > start + margin) & (self.cuts < end - margin)).sum())


class _ExposureAcc:
    """Accumulates linear-light luma over a clip's analysed frames."""

    def __init__(self) -> None:
        self.log_sum = 0.0
        self.n = 0
        self.hist = np.zeros(EXPO_BINS, dtype=np.int64)

    def add(self, rgb: np.ndarray) -> None:
        lin = TO_LINEAR[rgb]
        y = lin @ LUMA_709
        self.hist += np.bincount(np.minimum((y * EXPO_BINS).astype(np.int64), EXPO_BINS - 1).ravel(),
                                 minlength=EXPO_BINS)
        ok = (rgb < 250).all(axis=-1) & (y > 0.004)
        if ok.any():
            self.log_sum += float(np.log2(y[ok]).sum())
            self.n += int(ok.sum())

    def result(self) -> tuple[float, float]:
        log_avg = 2.0 ** (self.log_sum / self.n) if self.n else 0.0
        c = np.cumsum(self.hist)
        p995 = float((np.searchsorted(c, 0.995 * c[-1]) + 0.5) / EXPO_BINS) if c[-1] else 0.0
        return float(log_avg), p995


def _audio_envelope(path: Path, times: np.ndarray, duration: float) -> np.ndarray:
    pcm = pcm_mono(path, sample_rate=16000)
    if pcm.size == 0 or duration <= 0:
        return np.zeros_like(times)
    hop = max(1, int(16000 / ANALYSIS_FPS))
    usable = (pcm.size // hop) * hop
    if usable == 0:
        return np.zeros_like(times)
    frames = pcm[:usable].reshape(-1, hop)
    rms = np.sqrt((frames.astype(np.float64) ** 2).mean(axis=1) + 1e-12)
    env = _norm(np.clip(20.0 * np.log10(rms + 1e-9), -60.0, 0.0))
    src_t = np.arange(env.size) / ANALYSIS_FPS
    if env.size < 2:
        return np.full_like(times, float(env[0]) if env.size else 0.0)
    return np.interp(times, src_t, env)


def _turned(info: MediaInfo, turn: int) -> MediaInfo:
    """`info` with the geometry of the picture turned `turn` degrees (a copy:
    probe() results are memoised and shared)."""
    if turn % 180 == 0:
        return info
    return replace(info, width=info.height, height=info.width)


def _stream_frames(path: Path, *, fps: float | None, width: int, height: int,
                   max_seconds: float | None = None,
                   tonemap: list[str] | None = None,
                   turn: int = 0, flip: bool = False):
    """Yield (index, rgb_uint8 HxWx3) straight off an ffmpeg pipe.

    turn/flip: the shot list's orientation fix (vfx.orient_filters), so the
    frames are of the picture the renderer crops. A quarter turn scales to the
    transposed size first, so the frames still come out width x height."""
    args = [FFMPEG, "-v", "error", "-i", str(path), "-an", "-sn", "-dn"]
    if max_seconds:
        args += ["-t", f"{max_seconds:.3f}"]
    # fps=None for a single image: the fps filter resamples a lone frame away.
    sw, sh = (height, width) if turn % 180 else (width, height)
    chain = (f"fps={fps}," if fps else "") + f"scale={sw}:{sh}:flags=bilinear"
    orient = vfx.orient_filters(turn, flip)
    if orient:
        chain += "," + ",".join(orient)
    if tonemap:
        # After the downscale: the conversion is per-pixel, and tone mapping a
        # 4K frame 8 times a second is far more work than the statistics need.
        chain += "," + ",".join(tonemap)
    args += ["-vf", chain, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            bufsize=width * height * 3 * 4)
    nbytes = width * height * 3
    i = 0
    try:
        while True:
            raw = _read_exact(proc.stdout, nbytes)
            if len(raw) < nbytes:
                break
            yield i, np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3)
            i += 1
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
        proc.wait()


def analyze_clip(path: str | Path, *, verbose: bool = False, detect_faces: bool = True,
                 max_seconds: float = 600.0,
                 cut_sensitivity: float = 6.0,
                 tonemap: str = "auto",
                 source_path: "Path | None" = None,
                 turn: int = 0, flip: bool = False) -> ClipAnalysis | None:
    path = Path(path)
    info = probe(path)
    if info.duration <= 0.35 or info.width == 0:
        return None
    raw_info = info
    info = _turned(info, turn)

    # HDR has to be converted before anything measures the frame, or exposure,
    # scene classification and highlight share are all read off the wrong curve.
    # The same conversion the renderer uses, so the base correction is measured
    # on the signal it is applied to.
    tm = vfx.tonemap_filters(tonemap) if (info.is_hdr and tonemap != "none") else []
    if not info.is_hdr and info.is_wide_sdr:
        # SDR in BT.2020 primaries: the renderer converts its gamut, so measure
        # it converted too (read raw, the control clip classified as overcast,
        # not daylight, and the grade differed from the BT.709 original)
        tm = vfx.gamut_filters(raw_info)

    sharp_l: list[float] = []
    lum_l: list[float] = []
    blown_l: list[float] = []
    hi_l: list[float] = []
    crushed_l: list[float] = []
    contrast_l: list[float] = []
    motion_l: list[float] = []
    col_l: list[np.ndarray] = []
    row_l: list[np.ndarray] = []
    rgb_sum = np.zeros(3, dtype=np.float64)
    sat_sum = 0.0
    det_frames: list[np.ndarray] = []
    det_idx: list[int] = []
    expo = _ExposureAcc()

    prev_gray: np.ndarray | None = None
    for i, rgb in _stream_frames(path, fps=ANALYSIS_FPS, width=ANALYSIS_W,
                                 height=ANALYSIS_H, max_seconds=max_seconds,
                                 tonemap=tm, turn=turn, flip=flip):
        f = rgb.astype(np.float32)
        gray = (f @ LUMA) / 255.0
        expo.add(rgb)

        lap = np.abs(ndimage.laplace(gray, mode="nearest"))
        sharp_l.append(float(lap.var() + lap.mean()))
        lum_l.append(float(gray.mean()))
        blown_l.append(float((gray > 0.97).mean()))
        hi_l.append(float((gray > 0.60).mean()))
        crushed_l.append(float((gray < 0.03).mean()))
        contrast_l.append(float(gray.std()))

        if prev_gray is None:
            diff = np.zeros_like(gray)
            motion_l.append(0.0)
        else:
            diff = np.abs(gray - prev_gray)
            motion_l.append(float(diff.mean()))
        prev_gray = gray

        interest = ndimage.uniform_filter(lap + diff * 3.0, size=5, mode="nearest")
        col_l.append(interest.sum(axis=0))
        row_l.append(interest.sum(axis=1))

        mx = f.max(axis=2); mn = f.min(axis=2)
        sat_sum += float(((mx - mn) / (mx + 1e-6)).mean())
        rgb_sum += f.reshape(-1, 3).mean(axis=0)

        if i % DETECT_EVERY == 0:
            det_frames.append((gray * 255).astype(np.uint8))
            det_idx.append(i)

    n = len(sharp_l)
    if n < 2:
        if n == 0:
            import sys
            print(f"  warning: {path.name}: no frames could be decoded; left out", file=sys.stderr)
        return None
    times = np.arange(n) / ANALYSIS_FPS

    sharpness = _norm(np.array(sharp_l))
    mean_lum = np.array(lum_l)
    contrast = np.array(contrast_l)
    exposure = np.clip(
        _bell(mean_lum, 0.48, 0.30)
        * (1.0 - np.clip(np.array(blown_l) * 2.5, 0, 0.8))
        * (1.0 - np.clip(np.array(crushed_l) * 2.0, 0, 0.8))
        * (0.55 + 0.9 * _norm(contrast)),
        0.0, 1.0,
    )

    motion_raw = np.array(motion_l)
    motion = _norm(motion_raw)
    baseline = ndimage.median_filter(motion_raw, size=9, mode="nearest")
    spread = np.median(np.abs(motion_raw - baseline)) + 1e-5
    spike = (motion_raw - baseline) / spread
    # Shot boundaries from diff spikes measured against a local baseline.
    # A hard whip pan can still trip this; `cut_sensitivity` is the lever for
    # footage with a lot of fast camera movement (higher = fewer cuts found).
    cuts: list[float] = []
    for i in np.where(spike > cut_sensitivity)[0]:
        t = float(times[i])
        if not cuts or t - cuts[-1] > 0.4:
            cuts.append(t)
    cuts_arr = np.array(cuts, dtype=np.float64)

    jerk = np.abs(np.concatenate([[0.0], np.diff(motion_raw)]))
    stability = 1.0 - _norm(ndimage.uniform_filter1d(jerk, size=5, mode="nearest"))

    audio_energy = _audio_envelope(path, times, info.duration)

    col = np.stack(col_l)
    row = np.stack(row_l)
    col_w = col / (col.sum(axis=1, keepdims=True) + 1e-9)
    row_w = row / (row.sum(axis=1, keepdims=True) + 1e-9)
    xs = (col_w * (np.arange(ANALYSIS_W) + 0.5) / ANALYSIS_W).sum(axis=1)
    ys = (row_w * (np.arange(ANALYSIS_H) + 0.5) / ANALYSIS_H).sum(axis=1)
    xs = 0.75 * xs + 0.25 * 0.5
    ys = 0.75 * ys + 0.25 * 0.45
    subject_x = ndimage.uniform_filter1d(xs, size=9, mode="nearest")
    subject_y = ndimage.uniform_filter1d(ys, size=9, mode="nearest")

    # --- detection passes ---------------------------------------------------
    det_times = np.array(det_idx, dtype=float) / ANALYSIS_FPS
    det_stack = np.stack(det_frames) if det_frames else np.zeros((0, ANALYSIS_H, ANALYSIS_W), np.uint8)
    face = (faces_mod.detect(det_stack, det_times) if detect_faces
            else faces_mod.FaceTrack(det_times, np.full(det_times.size, 0.5),
                                     np.full(det_times.size, 0.5),
                                     np.zeros(det_times.size), np.zeros(det_times.size)))
    horizon = compose.track_horizon(det_stack, det_times, aspect=info.aspect)

    # Where a face is confidently found, it beats saliency for framing.
    if face.conf.size and face.conf.max() > 0.2:
        fx = np.interp(times, det_times, face.x)
        fy = np.interp(times, det_times, face.y)
        fc = np.interp(times, det_times, face.conf)
        w = np.clip(fc, 0.0, 1.0)[:, None].ravel()
        subject_x = subject_x * (1 - w) + fx * w
        subject_y = subject_y * (1 - w) + fy * w

    rgb_mean = rgb_sum / max(1, n)
    warmth = float(np.log2((rgb_mean[0] + 4.0) / (rgb_mean[2] + 4.0)))
    brightness = float(mean_lum.mean())
    saturation = float(sat_sum / max(1, n))
    highlight_share = float(np.mean(hi_l)) if hi_l else 0.0
    label = classify_scene(warmth, brightness, saturation)
    log_avg, p995 = expo.result()
    colour = SceneColour(warmth, brightness, saturation, label, highlight_share,
                         log_avg, p995, vfx.auto_exposure(log_avg, p995, highlight_share, label))

    motion_interest = _bell(motion, 0.42, 0.40)
    face_bonus = np.zeros(n)
    if face.conf.size:
        face_bonus = np.interp(times, det_times, face.conf)
    quality = np.clip(
        0.32 * sharpness
        + 0.20 * motion_interest
        + 0.19 * exposure
        + 0.13 * stability
        + 0.09 * audio_energy
        + 0.07 * face_bonus,
        0.0, 1.0,
    )
    quality = ndimage.uniform_filter1d(quality, size=5, mode="nearest")

    shots: list[tuple[float, float]] = []
    edges = [0.0, *cuts, float(min(info.duration, max_seconds))]
    for a, b in zip(edges, edges[1:]):
        if b - a >= 0.5:
            shots.append((a, b))
    if not shots:
        shots = [(0.0, float(info.duration))]

    if verbose:
        fc = face.coverage
        hz = float(horizon.conf.mean()) if horizon.conf.size else 0.0
        shown = Path(source_path).name if source_path else path.name
        print(f"  {shown}{' (stabilised)' if source_path else ''}: "
              f"{info.duration:.1f}s {info.width}x{info.height}, "
              f"{len(shots)} shot(s), q={quality.mean():.2f}, {colour.label}"
              + (" HDR>SDR" if tm and info.is_hdr else " BT.2020>709" if tm else "")
              + (f", exposure {colour.base_ev:+.2f}" if abs(colour.base_ev) >= 0.01 else "")
              + (f", faces {fc*100:.0f}%" if fc > 0.05 else "")
              + (f", horizon {hz:.2f}" if hz > 0.2 else ""))

    return ClipAnalysis(
        info=info, times=times, sharpness=sharpness, motion=motion, exposure=exposure,
        stability=stability, audio_energy=audio_energy, quality=quality, cuts=cuts_arr,
        subject_x=subject_x, subject_y=subject_y, face=face, horizon=horizon,
        colour=colour, shots=shots,
        source_path=Path(source_path) if source_path else None,
        turn=turn % 360, flip=flip,
    )


@dataclass
class Candidate:
    clip: ClipAnalysis
    start: float
    end: float
    score: float
    motion: float
    audio: float
    subject_x: float
    subject_y: float
    shot_start: float = 0.0
    shot_end: float = 0.0
    bias: float = 0.0

    @property
    def duration(self) -> float:
        return self.end - self.start

    def window(self, length: float) -> tuple[float, float]:
        lo, hi = self.shot_start, self.shot_end
        if hi - lo <= length:
            return lo, min(hi, lo + length)
        s = min(max(self.start, lo), hi - length)
        return s, s + length


def candidates(clip: ClipAnalysis, *, min_len: float, max_len: float,
               stride: float = 0.25) -> list[Candidate]:
    out: list[Candidate] = []
    handle = 0.10
    for shot_start, shot_end in clip.shots:
        a = shot_start + (handle if shot_start > 0 else 0.0)
        b = shot_end - handle
        if b - a < min_len:
            continue
        length = min(max_len, b - a)
        t = a
        while t + min_len <= b:
            win_len = min(length, b - t)
            if win_len < min_len:
                break
            s, e = t, t + win_len
            mask = (clip.times >= s) & (clip.times < e)
            if not mask.any():
                t += stride
                continue
            q = float(clip.quality[mask].mean())
            mo = float(clip.motion[mask].mean())
            au = float(clip.audio_energy[mask].mean())
            qv = clip.quality[mask]
            arc = 0.0
            if qv.size >= 4:
                half = qv.size // 2
                arc = float(qv[half:].mean() - qv[:half].mean())
            penalty = 0.25 * clip.cuts_inside(s, e)
            sx, sy = clip.subject_at(s, e)
            edge_pen = 0.12 * max(0.0, abs(sx - 0.5) - 0.28) / 0.22
            score = q + 0.08 * math.tanh(arc * 6.0) - penalty - edge_pen
            out.append(Candidate(clip, s, e, score, mo, au, sx, sy, a, b))
            t += stride
    return out


STILL_DURATION = 10.0   # how much synthetic "footage" a photo offers the editor


def analyze_still(path: str | Path, *, verbose: bool = False,
                  detect_faces: bool = True,
                  raw_opts: "decode_mod.RawOptions | None" = None,
                  turn: int = 0, flip: bool = False) -> ClipAnalysis | None:
    """Treat a photo as a clip with no motion, so the rest of the pipeline is unchanged."""
    source = Path(path)
    # HEIC and RAW are decoded in Python first; everything downstream sees a JPEG.
    path = decode_mod.ensure_renderable(source, opts=raw_opts, verbose=verbose)
    frames = list(_stream_frames(path, fps=None, width=ANALYSIS_W, height=ANALYSIS_H,
                                 turn=turn, flip=flip))
    if not frames:
        return None
    rgb = frames[0][1]

    probe_info = _turned(probe(path), turn)
    info = MediaInfo(path, STILL_DURATION, probe_info.width, probe_info.height,
                     30.0, False, probe_info.rotation)

    f = rgb.astype(np.float32)
    gray = (f @ LUMA) / 255.0
    lap = np.abs(ndimage.laplace(gray, mode="nearest"))

    sharp = float(lap.var() + lap.mean())
    lum = float(gray.mean())
    blown = float((gray > 0.97).mean())
    crushed = float((gray < 0.03).mean())
    contrast = float(gray.std())
    exposure = float(np.clip(
        math.exp(-((lum - 0.48) / 0.30) ** 2)
        * (1 - min(0.8, blown * 2.5)) * (1 - min(0.8, crushed * 2.0))
        * (0.55 + 0.9 * min(1.0, contrast / 0.3)),
        0.0, 1.0))

    n = max(2, int(STILL_DURATION * ANALYSIS_FPS))
    times = np.arange(n) / ANALYSIS_FPS
    ones = np.ones(n)

    interest = ndimage.uniform_filter(lap, size=5, mode="nearest")
    col = interest.sum(axis=0); row = interest.sum(axis=1)
    sx = float((col / (col.sum() + 1e-9) * (np.arange(ANALYSIS_W) + 0.5) / ANALYSIS_W).sum())
    sy = float((row / (row.sum() + 1e-9) * (np.arange(ANALYSIS_H) + 0.5) / ANALYSIS_H).sum())
    sx = 0.75 * sx + 0.25 * 0.5
    sy = 0.75 * sy + 0.25 * 0.45

    stack = (gray * 255).astype(np.uint8)[None, ...]
    det_times = np.zeros(1)
    face = (faces_mod.detect(stack, det_times) if detect_faces
            else faces_mod.FaceTrack(det_times, np.array([0.5]), np.array([0.5]),
                                     np.zeros(1), np.zeros(1)))
    horizon = compose.track_horizon(stack, det_times, aspect=info.aspect)
    if float(face.conf[0]) > 0.2:
        sx, sy = float(face.x[0]), float(face.y[0])

    mx = f.max(axis=2); mn = f.min(axis=2)
    saturation = float(((mx - mn) / (mx + 1e-6)).mean())
    rgb_mean = f.reshape(-1, 3).mean(axis=0)
    warmth = float(np.log2((rgb_mean[0] + 4.0) / (rgb_mean[2] + 4.0)))
    label = classify_scene(warmth, lum, saturation)
    expo = _ExposureAcc()
    expo.add(rgb)
    log_avg, p995 = expo.result()
    share = float((gray > 0.60).mean())
    colour = SceneColour(warmth, lum, saturation, label, share,
                         log_avg, p995, vfx.auto_exposure(log_avg, p995, share, label))

    # A photo is as good as its focus, exposure and framing - there is no motion
    # or audio to judge, so those weights are redistributed rather than scored 0.
    q = float(np.clip(0.46 * min(1.0, sharp / 0.06) + 0.34 * exposure
                      + 0.12 * min(1.0, contrast / 0.28)
                      + 0.08 * float(face.conf[0]), 0.0, 1.0))

    face_full = faces_mod.FaceTrack(times, np.full(n, float(face.x[0])),
                                    np.full(n, float(face.y[0])),
                                    np.full(n, float(face.size[0])),
                                    np.full(n, float(face.conf[0])))
    hz_full = compose.HorizonTrack(times, np.full(n, float(horizon.y[0])),
                                   np.full(n, float(horizon.roll[0])),
                                   np.full(n, float(horizon.conf[0])))

    if verbose:
        print(f"  {source.name}: photo {info.width}x{info.height}, q={q:.2f}, {colour.label}"
              + (f", face" if float(face.conf[0]) > 0.2 else "")
              + (f", horizon {float(horizon.conf[0]):.2f}" if float(horizon.conf[0]) > 0.2 else ""))

    return ClipAnalysis(
        info=info, times=times, sharpness=ones * min(1.0, sharp / 0.06),
        motion=np.zeros(n), exposure=ones * exposure, stability=ones,
        audio_energy=np.zeros(n), quality=ones * q, cuts=np.zeros(0),
        subject_x=ones * sx, subject_y=ones * sy, face=face_full, horizon=hz_full,
        colour=colour, shots=[(0.0, STILL_DURATION)], is_still=True,
        source_path=source, turn=turn % 360, flip=flip,
    )


def analyze_media(path: str | Path, *, raw_opts=None, cut_sensitivity: float = 6.0,
                  tonemap: str = "auto", source_path=None, **kw) -> ClipAnalysis | None:
    from .ffutil import is_image
    if is_image(path):
        return analyze_still(path, raw_opts=raw_opts, **kw)
    return analyze_clip(path, cut_sensitivity=cut_sensitivity,
                        tonemap=tonemap, source_path=source_path, **kw)
