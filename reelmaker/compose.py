"""Composition: find the horizon, measure camera roll, and place the 9:16 window.

A 16:9 frame cropped to 9:16 keeps its full height, so the horizon lands wherever
the camera put it. Gaining vertical freedom costs resolution, so we take a modest
composition zoom and move the horizon *toward* the nearer third rather than
snapping it there and throwing away a third of the frame.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy import ndimage

TARGET_AR = 9 / 16
THIRDS = (1 / 3, 2 / 3)
MAX_ROLL_DEG = 4.0


@dataclass
class HorizonTrack:
    times: np.ndarray      # detection timestamps, independent of the analysis rate
    y: np.ndarray          # 0..1 down the frame
    roll: np.ndarray       # degrees to rotate by to level the horizon
    conf: np.ndarray       # 0..1

    def at(self, start: float, end: float) -> tuple[float, float, float]:
        mask = (self.times >= start) & (self.times < end)
        if not mask.any() and self.times.size:
            # Window shorter than the detection interval: use the nearest sample.
            mask = np.zeros(self.times.size, dtype=bool)
            mask[int(np.argmin(np.abs(self.times - (start + end) / 2)))] = True
        if not mask.any():
            return 0.5, 0.0, 0.0
        c = self.conf[mask]
        if c.max() <= 0.05:
            return 0.5, 0.0, 0.0
        return (float(np.median(self.y[mask])),
                float(np.median(self.roll[mask])),
                float(c.mean()))


def _row_edge_profile(frame: np.ndarray) -> np.ndarray:
    """Signed vertical-gradient strength per row, rewarding edges that agree across x."""
    gy = ndimage.sobel(frame.astype(np.float32), axis=0, mode="nearest")
    mean = gy.mean(axis=1)
    # Agreement: a horizon is one sign across the whole width; foliage is not.
    agree = np.abs(np.sign(gy).mean(axis=1))
    return np.abs(mean) * (0.3 + 0.7 * agree)


def _horizon_in(frame: np.ndarray) -> tuple[float, float]:
    """(normalised y, confidence) of the strongest horizontal edge in one frame."""
    prof = _row_edge_profile(frame)
    h = prof.size
    if h < 8:
        return 0.5, 0.0
    prof = ndimage.uniform_filter1d(prof, size=3, mode="nearest")
    # Ignore the extreme top and bottom: letterboxing and vignetting live there.
    lo, hi = int(h * 0.12), int(h * 0.88)
    if hi - lo < 4:
        return 0.5, 0.0
    seg = prof[lo:hi]
    i = int(np.argmax(seg))
    peak = float(seg[i])
    base = float(np.median(prof) + 1e-6)
    conf = float(np.clip((peak / base - 1.8) / 4.0, 0.0, 1.0))
    return (lo + i + 0.5) / h, conf


def track_horizon(frames: np.ndarray, times: np.ndarray | None = None,
                  aspect: float | None = None) -> HorizonTrack:
    """frames: (n, h, w) uint8. Horizon position and roll over time.

    aspect: the source's display width/height. Analysis frames are a fixed size,
    so a vertical source arrives squashed; roll is measured in source pixels."""
    n = frames.shape[0]
    if times is None:
        times = np.arange(n, dtype=float)
    if n == 0:
        z = np.zeros(0)
        return HorizonTrack(z, z.copy(), z.copy(), z.copy())
    ys, rolls, confs = [], [], []
    w = frames.shape[2]
    third = max(2, w // 3)
    # Height of one analysis row relative to one analysis column, in source pixels.
    # 1.0 for 16:9 into 384x216; about 3.16 for 9:16 footage.
    row_scale = (w / frames.shape[1]) / aspect if aspect else 1.0
    for i in range(n):
        f = frames[i]
        y, c = _horizon_in(f)
        # Roll from the height difference between the left and right thirds.
        yl, cl = _horizon_in(f[:, :third])
        yr, cr = _horizon_in(f[:, -third:])
        roll = 0.0
        if cl > 0.15 and cr > 0.15:
            dy = (yl - yr) * f.shape[0] * row_scale
            dx = w - third
            roll = float(np.degrees(np.arctan2(dy, dx)))
            if abs(roll) > MAX_ROLL_DEG * 2:
                roll = 0.0
        ys.append(y); rolls.append(roll); confs.append(c)
    y = ndimage.uniform_filter1d(np.array(ys), size=min(9, max(1, n)), mode="nearest")
    roll = ndimage.uniform_filter1d(np.array(rolls), size=min(15, max(1, n)), mode="nearest")
    conf = ndimage.uniform_filter1d(np.array(confs), size=min(9, max(1, n)), mode="nearest")
    return HorizonTrack(np.asarray(times, dtype=float), y,
                        np.clip(roll, -MAX_ROLL_DEG, MAX_ROLL_DEG), conf)


def nearest_third(y: float) -> float:
    return min(THIRDS, key=lambda t: abs(t - y))


@dataclass
class CropWindow:
    cw: int
    ch: int
    cx: int
    cy: int
    roll: float          # degrees to rotate the source by before cropping
    zoom: float          # composition zoom actually applied


def manual_window(width: int, height: int, *, cx: float, cy: float, zoom: float) -> CropWindow:
    """A 9:16 window placed by hand: centred on (cx, cy) as fractions of the frame,
    `zoom` times tighter than the widest 9:16 window that fits, clamped inside the frame.
    No levelling - a hand-placed frame is taken as meant."""
    if width / height > TARGET_AR:
        cw, ch = height * TARGET_AR, float(height)
    else:
        cw, ch = float(width), width / TARGET_AR
    z = max(1.0, zoom)
    cw_i = min(_even(cw / z), width - (width % 2))
    ch_i = min(_even(ch / z), height - (height % 2))
    x = float(np.clip(cx * width - cw_i / 2, 0, width - cw_i))
    y = float(np.clip(cy * height - ch_i / 2, 0, height - ch_i))
    return CropWindow(cw_i, ch_i, int(round(x)), int(round(y)), 0.0, z)


def _even(x: float) -> int:
    return max(2, int(round(x / 2.0)) * 2)


def crop_window(width: int, height: int, *, subject_x: float, subject_y: float,
                horizon_y: float, horizon_conf: float, roll: float,
                face_conf: float, face_x: float = 0.5, face_y: float = 0.5,
                mode: str = "thirds",
                comp_zoom: float = 1.25, level: bool = True) -> CropWindow:
    """Decide the 9:16 source window for one shot.

    mode:
      thirds  - composition first: level the horizon and pull it toward a third
      subject - put the subject (face if found, else saliency) in the middle
      auto    - subject when a face is present, composition otherwise
    """
    src_ar = width / height
    use_composition = (
        mode == "thirds"
        or (mode == "auto" and face_conf < 0.35 and horizon_conf > 0.25)
    )

    roll_deg = roll if (level and use_composition and horizon_conf > 0.3) else 0.0
    roll_deg = float(np.clip(roll_deg, -MAX_ROLL_DEG, MAX_ROLL_DEG))

    # Rotating leaves empty corners; inset the window enough to stay inside the image.
    roll_zoom = 1.0 + 2.2 * abs(np.sin(np.radians(roll_deg)))

    # The composition zoom buys vertical freedom when a wide frame is being cut
    # down to 9:16. Footage already shot vertical has none to buy: zooming would
    # only throw away a third of a frame that is already the right shape.
    native_vertical = abs(src_ar - TARGET_AR) / TARGET_AR < 0.08

    zoom = 1.0
    if use_composition and horizon_conf > 0.25 and not native_vertical:
        zoom = max(zoom, comp_zoom)
    zoom = max(zoom, roll_zoom)

    # Base 9:16 window, then the zoom.
    if src_ar > TARGET_AR:
        cw, ch = height * TARGET_AR, float(height)
    else:
        cw, ch = float(width), width / TARGET_AR
    cw, ch = min(cw, width) / zoom, min(ch, height) / zoom
    cw_i, ch_i = _even(cw), _even(ch)
    cw_i = min(cw_i, width - (width % 2))
    ch_i = min(ch_i, height - (height % 2))

    free_x = max(0, width - cw_i)
    free_y = max(0, height - ch_i)

    # --- horizontal ---------------------------------------------------------
    # In a subject-framing mode a confident face is the anchor, not a blend of the
    # face and whatever else in frame happens to be busy.
    anchor_x = subject_x
    if not use_composition and face_conf > 0.3:
        anchor_x = face_x
    x = anchor_x * width - cw_i / 2

    # --- vertical -----------------------------------------------------------
    if use_composition and horizon_conf > 0.25 and free_y > 2:
        target = nearest_third(horizon_y)
        # Where the window must sit for the horizon to land on `target`.
        want_top = horizon_y * height - target * ch_i
        y = want_top
    elif face_conf > 0.3:
        y = face_y * height - ch_i * 0.42
    else:
        y = subject_y * height - ch_i / 2
        y = y * 0.6 + free_y * 0.5 * 0.4   # drift toward centre when unsure

    # Rotating leaves black wedges at the frame corners; keep the window off them.
    inset = int(abs(np.sin(np.radians(roll_deg))) * max(width, height) * 0.5) if roll_deg else 0
    ix = min(inset, free_x // 2)
    iy = min(inset, free_y // 2)
    x = float(np.clip(x, ix, max(ix, free_x - ix)))
    y = float(np.clip(y, iy, max(iy, free_y - iy)))
    return CropWindow(cw_i, ch_i, int(round(x)), int(round(y)), roll_deg, zoom)
