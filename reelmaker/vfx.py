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

TONEMAP_ALGORITHMS = ("auto", "hable", "mobius", "reinhard", "clip", "linear", "none")

# HDR -> SDR on the GPU (libplacebo), chosen by measurement on three iPhone HLG
# clips (Dolby Vision 8.4) - daylight sky, golden dusk, night:
# - spline: bt.2390 clipped 13.5% of the daylight frame; spline 0.07%.
# - apply_dolbyvision=0: the RPU cooled the golden dusk (log2 R/B +0.245 -> +0.193)
#   and turned the blue-hour clip warm (-0.158 -> +0.235). Ignoring it agrees in
#   colour with the plain HLG reading every other player (and the CPU fallback) uses.
# - peak_detect=0: a fixed curve. Dynamic peaks did not breathe over 3 s, but
#   darkened each scene by a different amount (0.48 -> 0.45 mean luma).
# - contrast_recovery=0: 0.3 overshot at edges on 0.4-1.9% of pixels (ringing)
#   for a small gain in fine contrast.
LIBPLACEBO_TONEMAP = ("apply_dolbyvision=0:tonemapping=spline:peak_detect=0:contrast_recovery=0:"
                      "gamut_mode=perceptual:colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv")
# CPU fallback when no Vulkan device works. zimg linearises HLG as nits/npl with a
# 1000-nit display peak, so tonemap's peak must be 1000/npl (left unset it assumes
# 10.0 and over-compresses). hable at npl 140 sits within ~0.2 stop of the GPU
# curve on the test clips; mobius at npl 203 was 0.3 stop brighter and clipped more.
FALLBACK_NPL = 140


def orient_filters(turn: int = 0, flip: bool = False) -> list[str]:
    """A shot's orientation fix (shot list turn=/flip=), applied after ffmpeg's
    own autorotation and before anything that crops or measures the picture.

    turn: clockwise quarter turns in degrees (0, 90, 180, 270); flip: mirror
    left-right, after the turn. transpose/hflip/vflip move whole pixels in any
    planar format, so a 10-bit HDR frame stays 10-bit (no conversion is
    inserted: checked with -v verbose on yuv420p10le and gbrp16le).
    Empty for no fix, so an unturned shot's chain is unchanged.
    """
    turn %= 360
    out = {0: [], 90: ["transpose=clock"], 180: ["hflip", "vflip"],
           270: ["transpose=cclock"]}.get(turn)
    if out is None:
        raise ValueError(f"turn must be 0, 90, 180 or 270, not {turn}")
    if flip:
        # 180 + mirror is a plain vertical flip
        out = ["vflip"] if turn == 180 else out + ["hflip"]
    return out


def tonemap_filters(method: str = "auto", *, out: str = "yuv420p10le",
                    npl: int = FALLBACK_NPL) -> list[str]:
    """Convert PQ/HLG BT.2020 footage to BT.709 SDR, at 10 bits by default.

    Without this the HDR transfer curve is read as if it were SDR gamma and the
    BT.2020 primaries as if they were BT.709: the picture comes out pale and
    badly desaturated. It has to happen before anything else measures or grades
    the frame, so both the analyser and the renderer apply it first.

    "auto" uses libplacebo when a Vulkan device works, else zscale + hable.
    The output stays at 10 bits (`out`) so the 16-bit grade has real precision
    to work with; callers that need 8 bits convert afterwards.
    """
    if method in ("", "none"):
        return []
    if method == "auto":
        if libplacebo_ok():
            return [f"libplacebo={LIBPLACEBO_TONEMAP}:format={out}"]
        method = "hable"
    return [
        f"zscale=t=linear:npl={npl}",
        "format=gbrpf32le",
        "zscale=p=bt709",
        f"tonemap=tonemap={method}:desat=0:peak={1000.0 / npl:.4f}",
        "zscale=t=bt709:m=bt709:r=tv",
        f"format={out}",
    ]


_UNTAGGED = ("", "unknown", "unspecified", "reserved")
_GAMUT_WARNED: set[str] = set()


def gamut_filters(info=None, *, out: str = "yuv420p10le") -> list[str]:
    """SDR footage in BT.2020 primaries to BT.709: a colour conversion only, no
    tone curve (tone mapping it made it 36% darker; see ffutil.is_wide_sdr).
    Out at 10 bits by default, like tonemap_filters, so the matrix and gamut
    rounding does not land on 8-bit codes before the 16-bit grade.

    `info` is the clip's ffutil.MediaInfo. zscale has no path from an untagged
    transfer or matrix, so such a clip failed outright (analysis read no frames
    and dropped it without a word); an untagged transfer is taken as BT.709 and
    an untagged matrix as BT.2020 non-constant luminance, what SDR cameras that
    shoot in BT.2020 write, with a warning. The output transfer is set too: left
    out, zscale copies the input's, and an unknown one has no path either."""
    fall = []
    if info is not None:
        if info.color_transfer in _UNTAGGED:
            fall.append("tin=709")
        if getattr(info, "color_space", "") in _UNTAGGED:
            fall.append("min=2020_ncl")
        if fall and str(info.path) not in _GAMUT_WARNED:
            import sys
            _GAMUT_WARNED.add(str(info.path))
            what = [(w, a) for w, f, a in (("transfer", "tin=709", "BT.709"),
                                            ("matrix", "min=2020_ncl", "BT.2020 non-constant"))
                    if f in fall]
            print(f"  warning: {Path(info.path).name}: BT.2020 primaries but no "
                  f"{' or '.join(w for w, _ in what)} tag; assuming "
                  f"{' and '.join(f'{a} {w}' for w, a in what)}", file=sys.stderr)
    return ["zscale=" + "".join(f + ":" for f in fall) + "pin=bt2020:p=bt709:t=709:m=bt709:r=tv",
            f"format={out}"]


_LIBPLACEBO: bool | None = None


def libplacebo_ok() -> bool:
    """Whether ffmpeg's libplacebo filter runs here (it needs a Vulkan device).
    Checked once per process; REELMAKER_NO_LIBPLACEBO=1 forces the CPU fallback."""
    global _LIBPLACEBO
    if _LIBPLACEBO is None:
        import os
        import subprocess
        from .ffutil import FFMPEG
        if os.environ.get("REELMAKER_NO_LIBPLACEBO"):
            _LIBPLACEBO = False
        else:
            try:
                r = subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                                    "testsrc2=s=64x64:d=0.1,format=yuv420p10le",
                                    "-vf", f"libplacebo={LIBPLACEBO_TONEMAP}:format=yuv420p10le",
                                    "-f", "null", "-"], capture_output=True, timeout=60)
                _LIBPLACEBO = r.returncode == 0
            except (OSError, subprocess.SubprocessError):
                _LIBPLACEBO = False
    return _LIBPLACEBO


def libplacebo_frame(w: int, h: int, *, crop_w: str, crop_h: str, crop_x: str, crop_y: str,
                     tonemap: bool = True, out: str = "yuv420p10le") -> str:
    """Zoom, pan and scale (and tone map) in one GPU pass at 10 bits or more.

    zoompan and minterpolate only work in 8 bits, so an HDR shot that went
    through them was cut to 8 bits before it was graded. libplacebo evaluates
    its crop per frame (`n` counts output frames), which is all zoompan does here.
    """
    tm = LIBPLACEBO_TONEMAP + ":" if tonemap else ""
    # lanczos as on the zoompan path; libplacebo's default (mitchell) measured
    # softer (Laplacian 9.6 vs 11.0 on the same frame)
    return (f"libplacebo={tm}w={w}:h={h}:downscaler=lanczos:upscaler=lanczos:"
            f"crop_w='{crop_w}':crop_h='{crop_h}':"
            f"crop_x='{crop_x}':crop_y='{crop_y}':format={out}")


# --------------------------------------------------------------------------
# The 16-bit finishing block
# --------------------------------------------------------------------------
# Each shot is graded in gbrp16le between one entry and one exit, both zscale.
# Measured on a ramp/sky control and a real sky, against the exact 16-bit result
# (after a film LUT): swscale at both ends left low-frequency error (banding) of
# 0.07 codes; zscale with error diffusion 0.005 and no bias. swscale in + zscale
# out put white at 234 (swscale scales 8-bit to 16-bit as x256, zimg expects 65535).
# setparams makes the tags right for zscale and leaves bt709 tags on the output.
ENTRY_16 = ("setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv,"
            "zscale=m=gbr:r=full,format=gbrp16le")
EXIT_16 = ("setparams=colorspace=gbr:range=pc,zscale=m=709:r=limited:dither=error_diffusion,"
           "format=yuv420p")


# BT.709 OETF with the exact constants (the rounded 1.099/0.018 pair is not
# continuous at the toe, which made the curve step backwards by 3e-4 there).
_A, _B = 1.0992968268094429, 0.018053968510807807


def rec709_to_linear(v):
    v = np.asarray(v, dtype=np.float64)
    return np.where(v < 4.5 * _B, v / 4.5, ((np.maximum(v, 4.5 * _B) + _A - 1) / _A) ** (1 / 0.45))


def linear_to_rec709(l):
    l = np.asarray(l, dtype=np.float64)
    return np.where(l < _B, l * 4.5, _A * np.maximum(l, _B) ** 0.45 - (_A - 1))


KNEE_LIN = 0.75   # linear level above which a gain eases off so white stays white


def gain_curve(x, g: float):
    """One channel of the base correction: a linear-light gain with white anchored.

    x is BT.709-encoded (0..1). Below the knee it is a plain multiply in linear
    light. Above it a monotone cubic (Hermite) eases into white, so a brightening
    gain does not clip and a darkening one does not turn clipped white grey.
    """
    x = np.asarray(x, dtype=np.float64)
    L = rec709_to_linear(x)
    k = KNEE_LIN
    if g >= 1.0:
        l0, y0, m1 = k / g, k, 0.3
    else:
        l0, y0 = k, k * g
        m1 = (1.0 - y0) / (1.0 - l0)
    span = 1.0 - l0
    t = (L - l0) / span
    h = ((2 * t**3 - 3 * t**2 + 1) * y0 + (t**3 - 2 * t**2 + t) * span * g
         + (-2 * t**3 + 3 * t**2) + (t**3 - t**2) * span * m1)
    y = np.clip(np.where(L < l0, L * g, h), 0, 1)
    return linear_to_rec709(y)


BASE_SIZE = 4096


def base_cube(ev: float, warmth: float = 0.0, size: int = BASE_SIZE) -> str:
    """The base correction as a 1D .cube: exposure (stops) as one linear-light gain,
    plus a warmth nudge (log2 of the R/B ratio, split evenly between R and B).

    A 1D LUT, not lutrgb: in 16-bit, lut/lutrgb take maxval as 65280 and clamp
    everything above it, so white left at Y 234. lut1d keeps 65535 (measured)."""
    g = 2.0 ** ev
    x = np.linspace(0.0, 1.0, size)
    cols = [gain_curve(x, g * 2.0 ** (warmth / 2)), gain_curve(x, g), gain_curve(x, g * 2.0 ** (-warmth / 2))]
    lines = [f"# reelmaker base correction ev={ev:+.3f} warmth={warmth:+.3f}", f"LUT_1D_SIZE {size}"]
    lines += [f"{r:.7f} {gg:.7f} {b:.7f}" for r, gg, b in zip(*cols)]
    return "\n".join(lines) + "\n"


def base_filters(ev: float = 0.0, warmth: float = 0.0) -> tuple[list[str], dict[str, str]]:
    """(filters, generated files) for the per-clip base correction; nothing when
    both are ~0. Runs in 16-bit RGB before the look, so every clip meets the
    look from the same base."""
    if abs(ev) < 0.01 and abs(warmth) < 0.005:
        return [], {}
    import hashlib
    text = base_cube(ev, warmth)
    name = f"reelmaker_base_{hashlib.sha1(text.encode('ascii')).hexdigest()[:16]}.cube"
    return [f"lut1d=file={name}:interp=linear"], {name: text}


def write_generated(folder: Path, name: str, text: str) -> Path:
    """Put a generated LUT where ffmpeg runs (it opens LUTs by bare name)."""
    import os
    p = Path(folder) / name
    data = text.encode("ascii")
    if not (p.exists() and p.stat().st_size == len(data)):
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)
    else:
        try:
            os.utime(p)        # in use now: the shot cache prunes by age
        except OSError:
            pass
    return p


# The per-shot grade (scene contrast, saturation and gamma, warmth, the look's
# saturation, warmth, contrast and brightness), as one 3D LUT inside the 16-bit
# block. These used to be eq and colorbalance filters ahead of it, and eq only
# takes 8 bits: every HDR shot was cut to 8 bits before the grade even when
# libplacebo had kept 10. The cube reproduces what those filters do (colorbalance
# to 0.004 codes, eq including its luma rounding: see eq_codes).
# An op is ("eq", contrast, brightness, gamma, saturation) or ("cb", {colorbalance
# options}), applied in order as the filters were.
# 65^3, not 33^3: through lut3d (tetrahedral) against grade_apply on the two
# controls and 7 real frames, 33^3 was off by up to 2.4-3.8 codes (p99.9 2-3),
# 65^3 by 1.1-1.8 (p99.9 0.3-1.5).
GRADE_SIZE = 65
_KR, _KB = 0.2126, 0.0722
_KG = 1.0 - _KR - _KB


def _rgb_to_codes(rgb):
    """Full-range R'G'B' (0..1) -> 8-bit-scale limited-range Y, Cb, Cr (floats)."""
    y = rgb @ np.array([_KR, _KG, _KB])
    cb = (rgb[..., 2] - y) / (2 * (1 - _KB))
    cr = (rgb[..., 0] - y) / (2 * (1 - _KR))
    return 16 + 219 * y, 128 + 224 * cb, 128 + 224 * cr


def _codes_to_rgb(Y, Cb, Cr):
    y = (Y - 16) / 219
    pb, pr = (Cb - 128) / 224, (Cr - 128) / 224
    r = y + 2 * (1 - _KR) * pr
    b = y + 2 * (1 - _KB) * pb
    g = (y - _KR * r - _KB * b) / _KG
    return np.clip(np.stack([r, g, b], axis=-1), 0.0, 1.0)


# eq's own luma rounding, reproduced so moving the grade into the block did not
# move brightness: its fixed-point path (gamma 1) truncates and pivots one code
# low, and its gamma path scales by 256 and truncates. Averaged over a continuous
# input these are the offsets below (bit-exact against ffmpeg 8.1 on every 8-bit
# code with the integer model; brightness aside).
# Chroma is exact: eq rounds Cb and Cr the same way, which takes a code off both
# per call and left greys ~6 codes green after three calls (v1 of the cube kept
# that; v2 drops it, so neutral stays neutral).
EQ_LUMA_ROUNDING = True
GRADE_VERSION = 2


def eq_codes(Y, C1, C2, contrast=1.0, brightness=0.0, gamma=1.0, saturation=1.0,
             rounding: bool | None = None):
    """ffmpeg's eq on 8-bit-scale codes: luma v = contrast*(Y/255 - 0.5) + 0.5 +
    brightness, clipped, then v**(1/gamma); chroma scaled by saturation about 128
    (exactly, without eq's rounding)."""
    rounding = EQ_LUMA_ROUNDING if rounding is None else rounding

    def fixed(x, c, b):
        if not rounding:
            return np.clip(c * (x - 128.0) + 128.0 + 255.0 * b, 0.0, 255.0)
        cfp = int(c * 256 * 16)
        # (eq quantises brightness to 0.01 with float truncation, off by up to
        # 3 codes either way; that part is not reproduced)
        off = 127 - cfp // 32 + 255.0 * b
        return np.clip(x * cfp / 4096.0 - 0.5 + off, 0.0, 255.0)

    if contrast == 1.0 and brightness == 0.0 and gamma == 1.0:
        Yo = Y
    elif gamma == 1.0 and abs(contrast) < 7.9:
        Yo = fixed(Y, contrast, brightness)
    else:
        v = np.clip(contrast * (Y / 255.0 - 0.5) + 0.5 + brightness, 0.0, 1.0) ** (1.0 / gamma)
        Yo = np.clip(256.0 * v - 0.5, 0.0, 255.0) if rounding else 255.0 * v
    if saturation == 1.0:
        return Yo, C1, C2

    def chroma(x):
        return np.clip(saturation * (x - 128.0) + 128.0, 0.0, 255.0)
    return Yo, chroma(C1), chroma(C2)


def colorbalance_rgb(rgb, rs=0.0, gs=0.0, bs=0.0, rm=0.0, gm=0.0, bm=0.0,
                     rh=0.0, gh=0.0, bh=0.0):
    """ffmpeg's colorbalance (without preserve-lightness), measured identical to
    0.004 codes on a 33^3 lattice in gbrp16le."""
    a, b, sc = 4.0, 0.333, 0.7
    l = rgb.max(axis=-1) + rgb.min(axis=-1)
    ws = np.clip((b - l) * a + 0.5, 0, 1) * sc
    wm = np.clip((l - b) * a + 0.5, 0, 1) * np.clip((1.0 - l - b) * a + 0.5, 0, 1) * sc
    wh = np.clip((l + b - 1) * a + 0.5, 0, 1) * sc
    out = np.empty_like(rgb)
    for i, (s, m, h) in enumerate(((rs, rm, rh), (gs, gm, gh), (bs, bm, bh))):
        out[..., i] = np.clip(rgb[..., i] + s * ws + m * wm + h * wh, 0.0, 1.0)
    return out


def grade_apply(rgb, ops) -> np.ndarray:
    """Apply grade ops to full-range R'G'B'. Consecutive eq ops stay in YUV (as
    the filters did, so only colorbalance and the end clip to RGB)."""
    rgb = np.asarray(rgb, dtype=np.float64)
    yuv = None
    for op in ops:
        if op[0] == "eq":
            if yuv is None:
                yuv = _rgb_to_codes(rgb)
            yuv = eq_codes(*yuv, *op[1:])
        elif op[0] == "cb":
            if yuv is not None:
                rgb, yuv = _codes_to_rgb(*yuv), None
            rgb = colorbalance_rgb(rgb, **op[1])
        else:
            raise ValueError(f"unknown grade op {op[0]!r}")
    return _codes_to_rgb(*yuv) if yuv is not None else np.clip(rgb, 0.0, 1.0)


def grade_cube(ops, size: int = GRADE_SIZE) -> str:
    g = np.linspace(0.0, 1.0, size)
    b, gg, r = np.meshgrid(g, g, g, indexing="ij")
    out = grade_apply(np.stack([r, gg, b], axis=-1).reshape(-1, 3), ops)
    lines = [f"# reelmaker grade v{GRADE_VERSION} {ops!r}", f"LUT_3D_SIZE {size}"]
    # 5 decimals is 0.003 codes, below 16-bit rounding; 6.6 MB instead of 7.7
    lines += [f"{v[0]:.5f} {v[1]:.5f} {v[2]:.5f}" for v in out]
    return "\n".join(lines) + "\n"


_GRADE_CACHE: dict[str, tuple[str, str]] = {}
GRADE_PREFIX = "reelmaker_grade_"


def _round_op(op, nd: int = 3):
    # Contrast follows each shot's highlight share continuously, so unrounded
    # nearly every shot had a cube of its own (7 MB each). 3 decimals moves a
    # pixel by <= 0.3 codes (every parameter off by 0.0005, 300k random colours)
    # and lets shots share cubes.
    if op[0] == "cb":
        return ("cb", {k: round(float(v), nd) for k, v in sorted(op[1].items())})
    return (op[0], *(round(float(x), nd) for x in op[1:]))


def grade_filters(ops) -> tuple[list[str], dict[str, str]]:
    """(filters, generated files) for the per-shot grade in the 16-bit block."""
    ops = [_round_op(op) for op in ops]
    ops = [op for op in ops if op[0] != "eq" or any(abs(x - d) > 1e-6 for x, d in zip(op[1:], (1, 0, 1, 1)))]
    ops = [op for op in ops if op[0] != "cb" or any(abs(v) > 1e-6 for v in op[1].values())]
    if not ops:
        return [], {}
    key = repr(ops)
    if key not in _GRADE_CACHE:
        import hashlib
        text = grade_cube(ops)
        _GRADE_CACHE[key] = (f"{GRADE_PREFIX}{hashlib.sha1(text.encode('ascii')).hexdigest()[:16]}.cube", text)
    name, text = _GRADE_CACHE[key]
    return [f"lut3d=file={name}:interp=tetrahedral"], {name: text}


# Exposure: one constant gain per clip, from the log-average linear luma of the
# whole clip (clipped and near-black pixels left out). The target is what well
# exposed daylight iPhone footage measured (log-average 0.22-0.29); a high-key
# scene (snow, bright overcast) is allowed to sit brighter.
EXPOSURE_TARGET = 0.25
EXPOSURE_DEADBAND = 0.10   # stops: smaller differences are left alone
EXPOSURE_LIMIT = 0.5       # stops either way
EXPOSURE_P995_CAP = 0.95   # brightening never pushes the clip's P99.5 luma past this


def auto_exposure(log_avg: float, p995: float, highlight_share: float, scene: str) -> float:
    """The clip's automatic exposure correction, in stops."""
    if log_avg <= 0:
        return 0.0
    target = EXPOSURE_TARGET * 2.0 ** min(0.3, max(0.0, (highlight_share - 0.35) * 2.0))
    ev = math.log2(target / log_avg)
    ev = math.copysign(max(0.0, abs(ev) - EXPOSURE_DEADBAND), ev)
    if scene in ("night", "blue"):
        ev = min(ev, 0.0)          # dark on purpose: never lift blue hour or night
    elif scene == "golden":
        ev = max(-0.25, min(0.25, ev))
    ev = max(-EXPOSURE_LIMIT, min(EXPOSURE_LIMIT, ev))
    if ev > 0 and p995 > 0:
        ev = min(ev, max(0.0, math.log2(EXPOSURE_P995_CAP / p995)))
    return round(ev, 3)


# Highlight shoulder, after the look: as a pixel's brightest channel (max RGB)
# nears white, its chroma eases off (OKLab a, b scaled by 1 - s at constant L,
# s = SHOULDER_DESAT * t**3 over the top 12.5%), then one gain on linear RGB puts
# back the pixel's own display luminance (BT.1886, gamma 2.4). So hue holds,
# luminance holds, and a clipped channel comes back below 255: a sky runs into
# white instead of hitting a flat one-channel clip. White stays 1.0 and
# nothing below the knee changes.
# Measured on saturated ramps (R G B C M Y, 0.5 -> 1.0) and 4000 random rays
# (exposure k*c, and c -> white): output luminance never falls as input rises
# (min slope +0.03; display-linear luminance exact at 2.4, within +0.5..+21%
# read at 2.2), OKLab hue drift <= 0.16 deg. The version before it mixed
# toward the encoded luma in encoded R'G'B': on a red, blue or magenta ramp the
# output got darker as the input got brighter (luminance -64..-77% at full
# level) and 38% of random rays went backwards; a grey mix in linear light
# held luminance but turned blue 9-13 deg toward purple.
# The knee sits on a lattice point of the 65^3 cube (56/64), so every cell below
# it is exact identity: at 0.88 the cells straddling it moved saturated colours
# with a near-zero channel up to 6 codes below the knee (now 16-bit rounding,
# 0.004). The cube of t: that near-zero channel is lifted as s**(1/2.4) once
# encoded, so with t**2 its slope at the knee was unbounded (~23 codes per code
# just above it; t**3: <= 3) and the first cell above the knee was off by more
# than a code for 5.5% of colours (0.9% now).
SHOULDER_KNEE = 56 / 64
SHOULDER_DESAT = 0.5
SHOULDER_POWER = 3.0
SHOULDER_GAMMA = 2.4   # display EOTF the luminance is held in (BT.1886)
SHOULDER_SIZE = 65

_OK_M1 = np.array([[0.4122214708, 0.5363325363, 0.0514459929],
                   [0.2119034982, 0.6806995451, 0.1073969566],
                   [0.0883024619, 0.2817188376, 0.6299787005]])
_OK_M2 = np.array([[0.2104542553, 0.7936177850, -0.0040720468],
                   [1.9779984951, -2.4285922050, 0.4505937099],
                   [0.0259040371, 0.7827717662, -0.8086757660]])
_OK_M1I, _OK_M2I = np.linalg.inv(_OK_M1), np.linalg.inv(_OK_M2)
_LUMA709 = np.array([0.2126, 0.7152, 0.0722])


def shoulder(rgb, knee: float = SHOULDER_KNEE, desat: float = SHOULDER_DESAT,
             power: float = SHOULDER_POWER, gamma: float = SHOULDER_GAMMA):
    rgb = np.clip(np.asarray(rgb, dtype=np.float64), 0.0, 1.0)
    m = rgb.max(axis=-1, keepdims=True)
    s = desat * np.clip((m - knee) / (1.0 - knee), 0.0, 1.0) ** power
    lin = rgb ** gamma
    lab = np.cbrt(lin @ _OK_M1.T) @ _OK_M2.T
    lab[..., 1:] *= 1.0 - s
    out = np.maximum((lab @ _OK_M2I.T) ** 3 @ _OK_M1I.T, 0.0)
    yi, yo = lin @ _LUMA709, out @ _LUMA709
    out *= np.where(yo > 1e-12, yi / np.maximum(yo, 1e-12), 1.0)[..., None]
    return np.where(s > 0, np.clip(out, 0.0, 1.0) ** (1.0 / gamma), rgb)


def shoulder_cube(size: int = SHOULDER_SIZE, **kw) -> str:
    """The shoulder as a .cube 3D LUT (red varies fastest)."""
    g = np.linspace(0.0, 1.0, size)
    b, gg, r = np.meshgrid(g, g, g, indexing="ij")
    out = shoulder(np.stack([r, gg, b], axis=-1).reshape(-1, 3), **kw)
    lines = ["# reelmaker highlight shoulder (generated)", f"LUT_3D_SIZE {size}"]
    lines += [f"{v[0]:.6f} {v[1]:.6f} {v[2]:.6f}" for v in out]
    return "\n".join(lines) + "\n"


SHOULDER_FILE = "reelmaker_shoulder_v4.cube"


_SHOULDER_TEXT: str | None = None


def shoulder_filters() -> tuple[list[str], dict[str, str]]:
    global _SHOULDER_TEXT
    if _SHOULDER_TEXT is None:
        _SHOULDER_TEXT = shoulder_cube()          # ~0.3 s; once per process
    return [f"lut3d=file={SHOULDER_FILE}:interp=tetrahedral"], {SHOULDER_FILE: _SHOULDER_TEXT}


def halation_bloom(halation: float, bloom: float, *, w: int, h: int, tag: str = "hb") -> list[str]:
    """Film halation and lens bloom, in 16-bit RGB at the output size.

    Halation is two tinted halos around the brightest areas: a tight orange one
    and a wider red one (light reaches the green layer only near the source, red
    farther out), weighted toward dark surroundings, where film shows it. Bloom
    is untinted and wider. Blurs run at half size; sigmas are shares of the frame
    height. `halation` and `bloom` are final strengths (any damping for a bright
    scene is applied by the caller).

    In gbrp16le, blend=screen with all_opacity < 1 lifts black (black+black came
    out 77/255 at 0.3), so every layer is pre-scaled and blended at opacity 1.
    """
    a_h = max(0.0, min(1.5, halation))
    a_b = max(0.0, min(1.5, bloom))
    use_h, use_b = a_h >= 0.01, a_b >= 0.01
    if not (use_h or use_b):
        return []
    hw, hh = max(2, w // 4 * 2), max(2, h // 4 * 2)

    def thr(t: float) -> str:
        # curves, not lutrgb (16-bit lutrgb clamps at 65280); pchip cannot overshoot
        return f"curves=interp=pchip:all='0/0 {t:.2f}/0 1/1'"

    def blur(frac: float) -> str:
        return f"gblur=sigma={max(0.5, frac * hh):.2f}"

    p = tag
    outs = ([f"[{p}_h]", f"[{p}_lum]"] if use_h else []) + ([f"[{p}_b]"] if use_b else [])
    g = [f"split=2[{p}_base][{p}_src];[{p}_src]scale={hw}:{hh}:flags=area"
         + (f",split={len(outs)}" if len(outs) > 1 else "") + "".join(outs)]
    layers: list[str] = []
    if use_h:
        g.append(f"[{p}_h]{thr(0.80)},split=2[{p}_t][{p}_w]")
        g.append(f"[{p}_t]{blur(0.006)},colorchannelmixer=rr={0.55 * a_h:.4f}:gg={0.22 * a_h:.4f}:"
                 f"bb={0.05 * a_h:.4f}[{p}_ht]")
        g.append(f"[{p}_w]{blur(0.018)},colorchannelmixer=rr={0.45 * a_h:.4f}:gg={0.054 * a_h:.4f}:"
                 f"bb={0.01 * a_h:.4f}[{p}_hw]")
        lum = "rr=0.2126:rg=0.7152:rb=0.0722:gr=0.2126:gg=0.7152:gb=0.0722:br=0.2126:bg=0.7152:bb=0.0722"
        g.append(f"[{p}_lum]colorchannelmixer={lum},negate[{p}_dark]")
        g.append(f"[{p}_ht][{p}_hw]blend=all_mode=screen[{p}_hal]")
        g.append(f"[{p}_hal][{p}_dark]blend=all_mode=multiply[{p}_halw]")
        layers.append(f"{p}_halw")
    if use_b:
        g.append(f"[{p}_b]{thr(0.70)},{blur(0.035)},colorchannelmixer=rr={0.30 * a_b:.4f}:"
                 f"gg={0.30 * a_b:.4f}:bb={0.30 * a_b:.4f}[{p}_bl]")
        layers.append(f"{p}_bl")
    glow = layers[0]
    if len(layers) == 2:
        g.append(f"[{layers[0]}][{layers[1]}]blend=all_mode=screen[{p}_glow]")
        glow = f"{p}_glow"
    g.append(f"[{glow}]scale={w}:{h}:flags=bilinear[{p}_up]")
    g.append(f"[{p}_base][{p}_up]blend=all_mode=screen")
    return [";".join(g)]


def contrast_damping(highlight_share: float) -> float:
    """How much of a style's contrast boost a high-key scene can take.

    eq=contrast expands linearly around mid grey, so on a bright scene it simply
    pushes the top end into white and the detail there is gone.
    """
    return max(0.35, min(1.0, 1.0 - (highlight_share - 0.15) * 1.5))


def look_damping(highlight_share: float) -> float:
    """How far to back off glow effects for a scene that is already bright.

    A bloom assumes highlights are a minority of the frame. When most of the
    picture is above the threshold the effect stops being a glow and becomes
    exposure, so it has to scale down with how high-key the scene is.
    """
    return max(0.10, min(1.0, 1.0 - (highlight_share - 0.05) * 2.6))


def glow_damping(highlight_share: float) -> float:
    """How far halation and bloom back off for one clip, by its highlight share.

    The glow's own threshold and its weighting toward dark surroundings already
    keep bright scenes in check: undamped at 0.5, halation added 0.02-0.06 codes
    and bloom 0.3-0.5 codes of mean luma on snow and bright overcast clips, with
    local contrast down 0.1-0.7%. look_damping (made for the old full-frame glow)
    floors at 0.1 for every outdoor clip here (highlight share 0.42-0.48), which
    turned the controls off; this only backs off for genuinely high-key frames."""
    return max(0.4, min(1.0, 1.0 - max(0.0, highlight_share - 0.35) * 2.5))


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


# Film emulations that roll off their own highlights can turn the shoulder off
# with a sidecar beside the LUT (same name, .json) holding "shoulder": false.
# Measured after two spektrafilm LUTs (portra400/endura, velvia100/slide) on
# three snow frames and the control: nothing was clipped with the shoulder off
# (0.00%, also at strength 0.5 and 0.7), and the shoulder did not add
# highlight separation (distinct 16-bit luma levels above 0.85 within +-0.1%,
# std -0.0..-2%, local detail +-0.5%); it only took 15-40% more chroma out of
# the film's own highlight colour. Not a blanket rule: the bundled portra_400
# clips 15% of an HDR frame and the shoulder brings that to 0%.
SHOULDER_BYPASS_MIN = 0.5   # below this strength the ungraded picture dominates: keep the shoulder

_LUT_META: dict[tuple, dict] = {}


def lut_meta(lut: Path | str | None) -> dict:
    """The LUT's sidecar (<name>.json beside it) as a dict; {} when there is none
    or it does not parse."""
    if lut is None:
        return {}
    side = Path(lut).with_suffix(".json")
    try:
        st = side.stat()
    except OSError:
        return {}
    key = (str(side), st.st_size, st.st_mtime_ns)
    if key not in _LUT_META:
        import json
        try:
            meta = json.loads(side.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        _LUT_META[key] = meta if isinstance(meta, dict) else {}
    return _LUT_META[key]


def lut_wants_shoulder(lut: Path | str | None) -> bool:
    return lut_meta(lut).get("shoulder", True) is not False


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
