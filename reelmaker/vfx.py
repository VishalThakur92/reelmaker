"""Visual effects: transitions, film looks, LUTs and compositing helpers.

Everything here returns ffmpeg filter strings or small generated assets. The
pipeline decisions live in edit.py; this module only knows how to express them.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# Head effects are applied to the start of a shot after a hard cut. They cost
# nothing and keep every cut exactly on its beat.
HEAD_EFFECTS = {"cut", "flash", "dip", "whip", "glitch", "shutter"}

# xfade blends two shots over a real duration, so the shots must overlap. The
# cut stays on the beat by centring the blend on it.
XFADE = {
    "dissolve": "dissolve", "fade": "fade", "fadeblack": "fadeblack",
    "fadewhite": "fadewhite", "fadegrays": "fadegrays",
    "radial": "radial", "circleopen": "circleopen", "circleclose": "circleclose",
    "circlecrop": "circlecrop", "rectcrop": "rectcrop", "distance": "distance",
    "pixelize": "pixelize", "hblur": "hblur", "zoomin": "zoomin",
    "wipeleft": "wipeleft", "wiperight": "wiperight", "wipeup": "wipeup",
    "wipedown": "wipedown", "slideleft": "slideleft", "slideright": "slideright",
    "slideup": "slideup", "slidedown": "slidedown",
    "smoothleft": "smoothleft", "smoothright": "smoothright",
    "smoothup": "smoothup", "smoothdown": "smoothdown",
    "squeezeh": "squeezeh", "squeezev": None,   # filled in below: ffmpeg's own crashes
    "hlslice": "hlslice", "hrslice": "hrslice", "vuslice": "vuslice",
    "vdslice": "vdslice", "hlwind": "hlwind", "hrwind": "hrwind",
    "vuwind": "vuwind", "vdwind": "vdwind",
    "coverleft": "coverleft", "coverright": "coverright",
    "coverup": "coverup", "coverdown": "coverdown",
    "revealleft": "revealleft", "revealright": "revealright",
    "revealup": "revealup", "revealdown": "revealdown",
    "diagtl": "diagtl", "diagtr": "diagtr", "diagbl": "diagbl", "diagbr": "diagbr",
    "vertopen": "vertopen", "vertclose": "vertclose",
    "horzopen": "horzopen", "horzclose": "horzclose",
    "fadefast": "fadefast", "fadeslow": "fadeslow",
}

# ffmpeg 8.1's built-in xfade=transition=squeezev segfaults on every input
# (squeezeh is fine). This is the same effect as an xfade custom expression:
# the outgoing shot squeezes across its width into the middle while the
# incoming one shows either side. P runs 1 -> 0 over the blend; at P the
# outgoing picture is P x W wide, measured equal to squeezeh's height curve.
_SQV_X = "floor((0.5+(X/W-0.5)/P)*(W-1)+0.5)"
XFADE["squeezev"] = ("custom:expr='if(between(0.5+(X/W-0.5)/P,0,1),"
                     f"if(eq(PLANE,0),a0({_SQV_X},Y),if(eq(PLANE,1),a1({_SQV_X},Y),"
                     f"if(eq(PLANE,2),a2({_SQV_X},Y),a3({_SQV_X},Y)))),B)'")

ALL_TRANSITIONS = sorted(HEAD_EFFECTS | set(XFADE))


def is_xfade(name: str) -> bool:
    return name in XFADE


def head_filters(name: str, *, fps: int = 30, scale: float = 1.0) -> list[str]:
    """Filters applied to the head of a shot that follows a hard cut.

    `scale` shrinks pixel-measured radii for a lower-resolution draft, so the
    effect covers the same fraction of frame at any output size.
    """
    def px(v: float, lo: int = 1) -> int:
        return max(lo, int(round(v * scale)))
    if name == "flash":
        return ["fade=t=in:st=0:d=0.07:color=white"]
    if name == "dip":
        return ["fade=t=in:st=0:d=0.13:color=black"]
    if name == "whip":
        return [f"boxblur=luma_radius={px(34)}:luma_power=1:"
                f"chroma_radius={px(17)}:chroma_power=1:enable='lt(t,0.08)'"]
    if name == "glitch":
        # RGB split plus digital noise for the first few frames only.
        return [
            f"rgbashift=rh=-{px(14)}:bh={px(14)}:rv={px(4)}:bv=-{px(4)}:"
            f"enable='lt(t,0.09)'",
            "noise=alls=26:allf=t+u:enable='lt(t,0.09)'",
            "fade=t=in:st=0:d=0.04:color=white",
        ]
    if name == "shutter":
        return [f"fade=t=in:st=0:d={2.0 / fps:.3f}:color=black"]
    return []


# --------------------------------------------------------------------------
# HDR
# --------------------------------------------------------------------------

TONEMAP_ALGORITHMS = ("hable", "mobius", "reinhard", "clip", "linear", "none")


def tonemap_filters(method: str = "hable", *, npl: int = 100) -> list[str]:
    """Convert PQ/HLG BT.2020 footage to BT.709 SDR.

    Without this the HDR transfer curve is read as if it were SDR gamma and the
    BT.2020 primaries as if they were BT.709: the picture comes out pale and
    badly desaturated. It has to happen before anything else measures or grades
    the frame, so both the analyser and the renderer apply it first.
    """
    if method in ("", "none"):
        return []
    return [
        f"zscale=t=linear:npl={npl}",
        "format=gbrpf32le",
        "zscale=p=bt709",
        f"tonemap=tonemap={method}:desat=0",
        "zscale=t=bt709:m=bt709:r=tv",
        "format=yuv420p",
    ]


def gamut_filters() -> list[str]:
    """SDR footage in BT.2020 primaries to BT.709: a colour conversion only, no
    tone curve (tone mapping it made it 36% darker; see ffutil.is_wide_sdr)."""
    return ["zscale=pin=bt2020:p=bt709:m=bt709:r=tv", "format=yuv420p"]


# --------------------------------------------------------------------------
# Film looks
# --------------------------------------------------------------------------

def halation(strength: float, *, threshold: float = 0.80, sigma: float = 26.0,
             scale: float = 1.0) -> list[str]:
    """Bloom around highlights - the glow real glass gives a bright sky or sun."""
    if strength <= 0.01:
        return []
    s = min(1.0, strength)
    # In screen mode all_opacity is the amount of the effect (0 = picture
    # untouched, 1 = full screen blend). Only mode=normal weights the first
    # input by it. Measured: 0x40 screen 0xA0 gives 0x40 at 0, 0x5e at 0.25.
    # Must run in RGB. Left in YUV, screen-blending operates on the chroma
    # planes and throws the whole picture magenta.
    return [
        f"format=gbrp,split[hl_a][hl_b];[hl_b]curves=all='0/0 {threshold:.2f}/0 1/1',"
        f"gblur=sigma={max(1.0, sigma * scale):.1f}[hl_blur];"
        f"[hl_a][hl_blur]blend=all_mode=screen:all_opacity={0.45 * s:.3f}"
    ]


def bloom(strength: float, *, scale: float = 1.0) -> list[str]:
    # 0.55 was tuned on footage whose highlights were a small minority. Real
    # outdoor scenes - mist, overcast sky, snow - sit mostly above that, which
    # turns a highlight effect into a full-frame wash.
    return halation(strength, threshold=0.82, sigma=42.0, scale=scale)


def highlight_rolloff(amount: float = 1.0) -> list[str]:
    """Compress the top end so the grade cannot drive detail into clipped white.

    `amount` should rise with how high-key the footage is: a bright overcast sky
    has most of its information in the top stop, and that is exactly the range a
    contrast curve throws away first.
    """
    a = max(0.0, min(1.0, amount))
    if a <= 0.01:
        return []
    top = 1.0 - 0.07 * a
    knee = 0.88 - 0.035 * a
    return [f"curves=all='0/0 0.70/0.70 0.88/{knee:.3f} 1/{top:.3f}'"]


def contrast_damping(highlight_share: float) -> float:
    """How much of a style's contrast boost a high-key scene can take.

    eq=contrast expands linearly around mid grey, so on a bright scene it simply
    pushes the top end into white and the detail there is gone.
    """
    return max(0.35, min(1.0, 1.0 - (highlight_share - 0.15) * 1.5))


def rolloff_amount(highlight_share: float) -> float:
    return max(0.0, min(1.0, (highlight_share - 0.10) * 2.2))


def look_damping(highlight_share: float) -> float:
    """How far to back off glow effects for a scene that is already bright.

    A bloom assumes highlights are a minority of the frame. When most of the
    picture is above the threshold the effect stops being a glow and becomes
    exposure, so it has to scale down with how high-key the scene is.
    """
    return max(0.10, min(1.0, 1.0 - (highlight_share - 0.05) * 2.6))


def grain(amount: float) -> list[str]:
    """Temporal film grain. `amount` is roughly 0..1."""
    if amount <= 0.005:
        return []
    return [f"noise=alls={max(1, int(round(amount * 22))):d}:allf=t+u"]


def chroma_fringe(amount: float, *, scale: float = 1.0) -> list[str]:
    """A whisper of lateral chromatic aberration; reads as 'shot on glass'."""
    if amount <= 0.005:
        return []
    n = max(1, int(round(amount * 3 * scale)))
    return [f"rgbashift=rh=-{n}:bh={n}"]


def lut_filters(lut: Path | None, strength: float = 1.0) -> list[str]:
    """Apply a .cube/.3dl LUT, or a HALD CLUT image, with optional strength."""
    if lut is None:
        return []
    suffix = Path(lut).suffix.lower()
    name = Path(lut).name
    if suffix in (".png", ".tif", ".tiff"):
        apply = f"haldclut"
        raise ValueError("HALD CLUT images need a second input; use a .cube LUT")
    apply = f"lut3d=file='{name}':interp=tetrahedral"
    # 16-bit RGB: an 8-bit pass through a 3D LUT bands smooth skies
    if strength >= 0.999:
        return ["format=gbrp16le", apply]
    # lut3d has no opacity, so blend the graded copy back over the original
    # (normal mode: all_opacity weights the first input, so 1 - strength).
    return ["format=gbrp16le", f"split[lut_a][lut_b];[lut_b]{apply}[lut_g];"
            f"[lut_a][lut_g]blend=all_mode=normal:all_opacity={1.0 - strength:.3f}"]


# --------------------------------------------------------------------------
# Motion
# --------------------------------------------------------------------------

def retime(speed: float, fps: int, *, smooth: bool, motion_blur: bool,
           blur_frames: int | None = None) -> list[str]:
    """Frame-rate handling for a shot whose speed was changed.

    Stretching timestamps alone shows each source frame several times, which
    judders - exactly what you do not want on the slow-motion beat. Optical-flow
    interpolation synthesises the in-between frames instead.
    """
    out: list[str] = []
    if speed < 0.95 and smooth:
        out.append(
            f"minterpolate=fps={fps}:mi_mode=mci:mc_mode=aobmc:"
            f"me_mode=bidir:vsbmc=1:scd=none"
        )
    else:
        out.append(f"fps={fps}")
    if speed > 1.05 and motion_blur and blur_frames != 0:
        # Averaging neighbouring frames gives a sped-up shot the blur it would
        # have had if it were really moving that fast. `blur_frames` overrides
        # the automatic count (a "light" setting asks for 2).
        frames = blur_frames or max(2, min(5, int(round(speed * 2))))
        weights = " ".join(["1"] * frames)
        out.append(f"tmix=frames={frames}:weights='{weights}'")
    return out


# --------------------------------------------------------------------------
# Light leaks
# --------------------------------------------------------------------------

@dataclass
class LightLeak:
    """A drifting warm wash screened over the picture.

    The movement comes from panning a large pre-rendered texture rather than
    evaluating a per-pixel expression, which would be far too slow at 1080x1920.
    """
    strength: float = 0.22
    speed: float = 0.035

    def texture(self, path: Path, width: int, height: int, seed: int = 0) -> Path:
        import numpy as np
        from PIL import Image
        rng = np.random.default_rng(seed)
        w, h = width * 2, height * 2
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        acc = np.zeros((h, w), np.float32)
        for _ in range(7):
            cx, cy = rng.uniform(0, w), rng.uniform(0, h)
            r = rng.uniform(0.18, 0.5) * min(w, h)
            acc += np.exp(-(((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * r * r)))
        acc /= max(acc.max(), 1e-6)
        warm = np.stack([acc * 255, acc * 150, acc * 70], axis=-1)
        Image.fromarray(np.clip(warm, 0, 255).astype(np.uint8)).save(path)
        return path

    def filters(self, width: int, height: int, duration: float) -> str:
        """Crop a moving window out of the texture. Only x/y animate, so the
        output frame size stays fixed and nothing downstream reconfigures."""
        dx = f"(iw-{width})*(0.5+0.5*sin(2*PI*t*{self.speed:.4f}))"
        dy = f"(ih-{height})*(0.5+0.5*cos(2*PI*t*{self.speed * 0.7:.4f}))"
        # ffmpeg 8 evaluates crop's x/y per frame; older builds needed eval=frame,
        # which this build rejects as an unknown option.
        return (f"crop={width}:{height}:x='{dx}':y='{dy}',"
                f"format=gbrp")


def sky_mask_png(path: Path, width: int, height: int, horizon_y: float, *,
                 feather: float = 0.035) -> Path:
    """White above the horizon, black below, with a soft edge between."""
    import numpy as np
    from PIL import Image

    yy = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    f = max(1e-4, feather)
    m = np.clip((horizon_y - yy) / f * 0.5 + 0.5, 0.0, 1.0)
    img = np.repeat((m * 255).astype(np.uint8), width, axis=1)
    Image.fromarray(img, mode="L").save(path)
    return path


# --------------------------------------------------------------------------
# Motion tracking (OpenCV)
# --------------------------------------------------------------------------

def track_point(video: Path, t0: float, t1: float, *, fps: int,
                seed_xy: tuple[float, float] = (0.5, 0.45),
                search_frac: float = 0.22) -> list[tuple[float, float, float]]:
    """Follow a feature through a stretch of video.

    Returns [(t, x, y), ...] with x/y normalised 0..1. Tracking runs on the
    finished reel, so the coordinates are already in output space and need no
    mapping back through the crop and zoom.

    Returns [] when OpenCV is missing or nothing trackable is found.
    """
    try:
        import cv2
    except Exception:
        return []
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        return []
    try:
        cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, t0) * 1000.0)
        ok, frame = cap.read()
        if not ok:
            return []
        h, w = frame.shape[:2]
        prev = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

        # Look for a corner worth tracking near where the subject was.
        cx, cy = int(seed_xy[0] * w), int(seed_xy[1] * h)
        rw, rh = int(w * search_frac), int(h * search_frac)
        x0, y0 = max(0, cx - rw), max(0, cy - rh)
        x1, y1 = min(w, cx + rw), min(h, cy + rh)
        mask = np.zeros((h, w), np.uint8)
        mask[y0:y1, x0:x1] = 255
        pts = cv2.goodFeaturesToTrack(prev, maxCorners=1, qualityLevel=0.08,
                                      minDistance=12, mask=mask, blockSize=9)
        if pts is None:
            pts = np.array([[[float(cx), float(cy)]]], np.float32)
        p = pts.astype(np.float32)

        out: list[tuple[float, float, float]] = [
            (t0, float(p[0, 0, 0] / w), float(p[0, 0, 1] / h))
        ]
        lk = dict(winSize=(31, 31), maxLevel=3,
                  criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 20, 0.03))
        t = t0
        step = 1.0 / fps
        while t + step <= t1:
            ok, frame = cap.read()
            if not ok:
                break
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            nxt, status, _ = cv2.calcOpticalFlowPyrLK(prev, gray, p, None, **lk)
            t += step
            if nxt is None or status is None or not status.flatten()[0]:
                # Lost the feature: hold the last position rather than snapping.
                out.append((t, out[-1][1], out[-1][2]))
            else:
                p = nxt.astype(np.float32)
                out.append((t, float(np.clip(p[0, 0, 0] / w, 0, 1)),
                            float(np.clip(p[0, 0, 1] / h, 0, 1))))
            prev = gray
        return out
    finally:
        cap.release()


def smooth_track(track: list[tuple[float, float, float]],
                 window: int = 7) -> list[tuple[float, float, float]]:
    """Take the tremor out of a track so attached text does not vibrate."""
    if len(track) < 3:
        return track
    ts = np.array([p[0] for p in track])
    xs = np.array([p[1] for p in track])
    ys = np.array([p[2] for p in track])
    k = max(1, min(window, len(track) // 2 * 2 - 1))
    if k > 1:
        ker = np.ones(k) / k
        xs = np.convolve(xs, ker, mode="same")
        ys = np.convolve(ys, ker, mode="same")
        edge = k // 2
        xs[:edge] = track[0][1]; ys[:edge] = track[0][2]
        xs[-edge:] = track[-1][1]; ys[-edge:] = track[-1][2]
    return list(zip(ts, xs, ys))


# --------------------------------------------------------------------------
# Sky replacement
# --------------------------------------------------------------------------

def horizon_in_output(seg, crop_window, out_h: int = 1920) -> float:
    """Where the horizon lands in the finished 9:16 frame, 0..1 down."""
    src_y = seg.horizon_y * seg.height
    frac = (src_y - crop_window.cy) / max(1.0, crop_window.ch)
    zoom = (seg.zoom_from + seg.zoom_to) / 2.0
    return float(np.clip(0.5 + (frac - 0.5) * zoom, 0.0, 1.0))
