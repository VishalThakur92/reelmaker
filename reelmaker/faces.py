"""Face detection, used to place the vertical crop on people when they are present.

OpenCV's Haar cascades are bundled with the wheel, so there is no model to download.
If OpenCV is missing the whole module degrades to "no faces found" and the rest of
reelmaker falls back to saliency and composition.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy import ndimage

_CASCADES = None
_UNAVAILABLE = False


def available() -> bool:
    return _load() is not None


def _load():
    global _CASCADES, _UNAVAILABLE
    if _CASCADES is not None or _UNAVAILABLE:
        return _CASCADES
    try:
        import cv2
        import os
        d = cv2.data.haarcascades
        # default has the best recall, alt2 is stricter and catches what it misses,
        # profile picks up heads turned away from camera.
        names = ("haarcascade_frontalface_default.xml",
                 "haarcascade_frontalface_alt2.xml",
                 "haarcascade_profileface.xml")
        loaded = []
        for n in names:
            p = os.path.join(d, n)
            if os.path.exists(p):
                c = cv2.CascadeClassifier(p)
                if not c.empty():
                    loaded.append(c)
        if not loaded:
            _UNAVAILABLE = True
            return None
        _CASCADES = (cv2, loaded)
        return _CASCADES
    except Exception:
        _UNAVAILABLE = True
        return None


@dataclass
class FaceTrack:
    """Per-sample face position, normalised 0..1 in the source frame."""
    times: np.ndarray
    x: np.ndarray
    y: np.ndarray
    size: np.ndarray      # face height as a fraction of frame height
    conf: np.ndarray      # 0..1, 0 means nothing found

    @property
    def coverage(self) -> float:
        return float((self.conf > 0.2).mean()) if self.conf.size else 0.0

    def at(self, start: float, end: float) -> tuple[float, float, float]:
        mask = (self.times >= start) & (self.times < end)
        if not mask.any() or self.conf[mask].max() <= 0:
            return 0.5, 0.5, 0.0
        w = self.conf[mask]
        return (float(np.average(self.x[mask], weights=w)),
                float(np.average(self.y[mask], weights=w)),
                float(w.mean()))


DETECT_MIN_H = 480   # a Haar cascade needs roughly this much vertical resolution


def detect(frames: np.ndarray, times: np.ndarray, *, min_size_frac: float = 0.05) -> FaceTrack:
    """Run the cascades over a stack of uint8 grayscale frames.

    frames: (n, h, w) uint8. Returns a track aligned to `times`.

    The analysis frames are small, so a person occupying a quarter of the frame
    height is only ~25px tall - under what a Haar cascade can resolve. Upscaling
    first adds no information, but it lifts the face above the cascade's working
    size, which is what actually limits recall here.
    """
    n = frames.shape[0]
    empty = np.zeros(n)
    loaded = _load()
    if loaded is None or n == 0:
        return FaceTrack(times, np.full(n, 0.5), np.full(n, 0.5), empty, empty.copy())

    cv2, cascades = loaded
    h, w = frames.shape[1], frames.shape[2]
    upscale = max(1.0, DETECT_MIN_H / max(1, h))
    if upscale > 1.0:
        h, w = int(round(h * upscale)), int(round(w * upscale))
    min_px = max(20, int(h * min_size_frac))
    xs, ys, sizes, confs = [], [], [], []

    for i in range(n):
        img = frames[i]
        if upscale > 1.0:
            img = cv2.resize(img, (w, h), interpolation=cv2.INTER_CUBIC)
        img = cv2.equalizeHist(img)
        best = None
        for cas in cascades:
            found = cas.detectMultiScale(
                img, scaleFactor=1.1, minNeighbors=5,
                minSize=(min_px, min_px), flags=0,
            )
            for (fx, fy, fw, fh) in found:
                area = fw * fh
                if best is None or area > best[4]:
                    best = (fx, fy, fw, fh, area)
        if best is None:
            xs.append(np.nan); ys.append(np.nan); sizes.append(0.0); confs.append(0.0)
        else:
            fx, fy, fw, fh, _ = best
            xs.append((fx + fw / 2) / w)
            # Aim a little above the face centre: eyeline framing, not chin framing.
            ys.append((fy + fh * 0.42) / h)
            sizes.append(fh / h)
            confs.append(float(min(1.0, 0.45 + fh / h * 2.0)))

    x = np.array(xs, dtype=float)
    y = np.array(ys, dtype=float)
    conf = np.array(confs, dtype=float)
    size = np.array(sizes, dtype=float)

    # Bridge short gaps so a blink or a turned head does not drop the track.
    if np.isfinite(x).any():
        idx = np.arange(n)
        good = np.isfinite(x)
        x = np.interp(idx, idx[good], x[good])
        y = np.interp(idx, idx[good], y[good])
        # Smooth: a crop that chases every detection jitter looks unstable.
        # Edge-preserving, and always n long: np.convolve(mode="same") returned
        # the kernel's length on 1-2 samples and pulled the ends toward 0.
        k = min(5, max(1, n // 4))
        if k > 1:
            x = ndimage.uniform_filter1d(x, size=k, mode="nearest")
            y = ndimage.uniform_filter1d(y, size=k, mode="nearest")
        conf = ndimage.uniform_filter1d(conf, size=min(3, n), mode="nearest")
    else:
        x = np.full(n, 0.5)
        y = np.full(n, 0.5)

    return FaceTrack(times, x, y, size, conf)
