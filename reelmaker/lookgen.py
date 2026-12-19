"""Creative look library authored as math, baked to .cube files.

Each look is a small JSON recipe in ``reelmaker/looks/``. This module turns a
recipe into a function on Rec.709 display-referred RGB (the picture *after* the
automatic per-clip base correction) and bakes it into a 3D LUT for ffmpeg's
``lut3d`` (tetrahedral, gbrp16le). The .cube files are a cache: they are
regenerated from the recipes, never committed.

    python -m reelmaker.lookgen bake  [--size 33|65] [--out DIR] [--force]
    python -m reelmaker.lookgen check [--size 33|65] --frames GLOB ...
    python -m reelmaker.lookgen preview --frames GLOB ... --previews DIR

`check` prints the acceptance table (neutral tint, skin hue and chroma, sky
hue, added clipping and crushing, toe, smoothness, strength and distinctness)
and exits non-zero if any look fails.

How a look is built (all in OKLab / OKLCh, hue in degrees):

1. Hue-selective moves on the input hue: raised-cosine hue bands rotate hue,
   scale chroma and nudge lightness (greens toward teal or olive, yellows and
   reds toward orange, deeper skies). Gated by chroma so neutrals never move.
2. Tone on OKLab L, i.e. on a norm, not per channel: an S-curve about mid-grey
   (L = cbrt(0.18)) whose shadow half eases in from slope 1 at black, a
   mid-grey move that fades out toward black and white, a toe lift and a
   highlight pull-down. Chroma follows the contrast part of the curve,
   as scaling RGB would (capped, so lifted blacks do not amplify noise).
3. Saturation that depends on lightness (less in deep shadows and near white),
   vibrance (more for muted colours than for already-rich ones).
4. Subtractive density: saturated colours get darker, as film dyes do.
5. Split toning: tint offsets in shadows and highlights that vanish at black,
   at mid-grey and at white, so the neutral axis stays neutral where it matters.
   The shadow tint also fades with the input lightness and is capped on
   low-chroma input, so grey-brown rock does not turn teal.
6. Skin protection: a hue/chroma/lightness band around skin (down to deep
   skin tones) damps the hue moves, tints and extra saturation, keeps bright
   skin from being pushed toward white, locks the hue back (on vectors) and
   holds skin chroma at >= SKIN_C_FLOOR of the input's.
   Sky protection: the highlight tint is damped on blue skies, so a warm tint
   cannot turn a pale sky cyan-green or pink.
7. A soft gamut shoulder: colours are compressed toward the grey of the same
   L inside the Rec.709 cube, smoothly, never reaching the edge; then a
   highlight guard stops the look from using up more than part of a pixel's
   headroom to white. The look itself does not create clipping. A shadow
   guard likewise keeps the darkest colours from going to black.

Colour math: OKLab by Bjorn Ottosson (https://bottosson.github.io/posts/oklab/,
public domain / MIT). The idea of a soft, hue-preserving highlight shoulder is
from the Khronos PBR Neutral tone mapper as implemented in Google Filament
(Apache-2.0); no code is copied. Recipes and this generator: MIT, see LICENSE.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

RECIPE_DIR = Path(__file__).resolve().parent / "looks"
CACHE_DIR = Path.home() / ".cache" / "reelmaker" / "looks"
MOODS = ("teal-orange", "moody", "vivid")

# ---------------------------------------------------------------------------
# Colour math
# ---------------------------------------------------------------------------

# Linear Rec.709/sRGB primaries -> LMS -> OKLab (Ottosson).
_M1 = np.array([[0.4122214708, 0.5363325363, 0.0514459929],
                [0.2119034982, 0.6806995451, 0.1073969566],
                [0.0883024619, 0.2817188376, 0.6299787005]])
_M2 = np.array([[0.2104542553, 0.7936177850, -0.0040720468],
                [1.9779984951, -2.4285922050, 0.4505937099],
                [0.0259040371, 0.7827717662, -0.8086757660]])
_M1_INV = np.linalg.inv(_M1)
_M2_INV = np.linalg.inv(_M2)

MID_L = 0.18 ** (1.0 / 3.0)      # OKLab L of 18% grey (0.5646)


def decode(v):
    """Display code value -> linear light. The sRGB piecewise curve is used as
    the working transfer for Rec.709 display footage; since we decode and
    re-encode with the same curve, an identity recipe is an identity LUT."""
    v = np.asarray(v, dtype=np.float64)
    a = np.abs(v)
    out = np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)
    return np.sign(v) * out


def encode(v):
    v = np.asarray(v, dtype=np.float64)
    a = np.abs(v)
    out = np.where(a <= 0.0031308, a * 12.92, 1.055 * a ** (1 / 2.4) - 0.055)
    return np.sign(v) * out


def linear_to_oklab(rgb):
    lms = np.cbrt(rgb @ _M1.T)
    return lms @ _M2.T


def oklab_to_linear(lab):
    lms = lab @ _M2_INV.T
    return (lms ** 3) @ _M1_INV.T


def rgb_to_oklab(rgb):
    """Display-encoded RGB -> OKLab."""
    return linear_to_oklab(decode(rgb))


def oklab_to_rgb(lab):
    """OKLab -> display-encoded RGB (not clipped)."""
    return encode(oklab_to_linear(lab))


def lab_to_lch(lab):
    L, a, b = lab[..., 0], lab[..., 1], lab[..., 2]
    return L, np.hypot(a, b), np.degrees(np.arctan2(b, a)) % 360.0


def lch_to_lab(L, C, h):
    hr = np.radians(h)
    return np.stack([L, C * np.cos(hr), C * np.sin(hr)], axis=-1)


def smoothstep(e0, e1, x):
    t = np.clip((np.asarray(x, dtype=np.float64) - e0) / (e1 - e0), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def hue_diff(h, centre):
    return (np.asarray(h) - centre + 180.0) % 360.0 - 180.0


def hue_window(h, centre, width):
    """Raised cosine: 1 at `centre`, 0 at +-`width` degrees and beyond."""
    d = np.abs(hue_diff(h, centre))
    return np.where(d < width, 0.5 * (1.0 + np.cos(np.pi * d / width)), 0.0)


_Y = np.array([0.2126, 0.7152, 0.0722])


def gamut_shoulder(lin, knee: float = 0.8, grey=None):
    """Soft-compress linear RGB toward a grey (default: of equal luminance).

    d is how far a colour reaches toward the edge of the [0, 1] cube along the
    straight line from its grey (d = 1 on the edge, > 1 outside). Colours with
    d < knee are untouched; above it d rolls off smoothly and never reaches 1,
    so a look cannot drive a channel into clipping. Near white the room left
    is small, so bright colours desaturate toward white: a hue-preserving
    highlight shoulder. The cube is convex, so d has a closed form (no search).
    """
    Y = np.clip(lin @ _Y if grey is None else grey, 0.0, 1.0)[..., None]
    dev = lin - Y
    with np.errstate(divide="ignore", invalid="ignore"):
        up = np.where(dev > 1e-12, dev / np.maximum(1.0 - Y, 1e-12), 0.0)
        dn = np.where(dev < -1e-12, -dev / np.maximum(Y, 1e-12), 0.0)
    d = np.maximum(up, dn).max(axis=-1, keepdims=True)
    t = np.maximum(d - knee, 0.0) / (1.0 - knee)
    f = np.where(d < knee, d, knee + (1.0 - knee) * t / (1.0 + t))
    scale = np.where(d > 1e-12, f / np.maximum(d, 1e-12), 1.0)
    return Y + dev * scale


GUARD_KNEE = 0.45      # share of the input's headroom a look may use freely
GUARD_LIMIT = 0.65     # share it can never exceed
GUARD_SOFT = 0.002     # both shrink as room / (room + GUARD_SOFT): within a code
                       # of white (room ~0.002) a look uses at most half as much,
                       # so a pixel at 254.5/255 is not lifted into clipping


def highlight_guard(rgb_in, rgb_out):
    """Keep the look from eating all the headroom above a pixel.

    u is the share of the input's distance to white (on the largest channel)
    that the look has used. Above GUARD_KNEE it rolls off toward GUARD_LIMIT,
    so a pixel that was not clipped does not become clipped, while white stays
    white. The pixel is scaled as a whole, which keeps its hue.
    """
    m_in = rgb_in.max(axis=-1, keepdims=True)
    m_out = rgb_out.max(axis=-1, keepdims=True)
    room = np.maximum(1.0 - m_in, 1e-9)
    u = np.maximum(m_out - m_in, 0.0) / room
    soft = room / (room + GUARD_SOFT)
    a, b = GUARD_KNEE * soft, GUARD_LIMIT * soft
    t = np.maximum(u - a, 0.0) / (b - a)
    u2 = np.where(u < a, u, a + (b - a) * t / (1.0 + t))
    target = np.where(m_out > m_in, m_in + u2 * room, m_out)
    scale = np.where(m_out > 1e-9, target / np.maximum(m_out, 1e-9), 1.0)
    return rgb_out * scale


SHADOW_KEEP = 0.9      # near black, the brightest channel keeps this share
SHADOW_KNEE = 0.02     # ... up to here (5 codes), then a floor rising as sqrt


def shadow_guard(rgb_in, rgb_out):
    """Keep the look from pushing the darkest separations into black.

    Desaturating a dark colour moves it to the grey of the same lightness,
    whose channels are all below the colour's brightest one, and the density
    and contrast moves darken it further: dark blues and greens a few codes
    above black went to black. The output's brightest channel is held at or
    above a floor: SHADOW_KEEP of the input's up to SHADOW_KNEE, then rising
    only as the square root, so it stops mattering a few tens of codes up.
    The floor rises monotonically with the input, so ramps stay monotonic;
    the pixel is scaled as a whole, which keeps the look's hue."""
    m_in = rgb_in.max(axis=-1, keepdims=True)
    m_out = rgb_out.max(axis=-1, keepdims=True)
    floor = SHADOW_KEEP * np.minimum(m_in, np.sqrt(SHADOW_KNEE * m_in))
    scale = np.where(m_out > 1e-6, np.maximum(m_out, floor) / np.maximum(m_out, 1e-6), 1.0)
    return rgb_out * scale


def flat_window(h, centre, flat, fall):
    d = np.abs(hue_diff(h, centre))
    t = np.clip((d - flat) / fall, 0.0, 1.0)
    return 0.5 * (1.0 + np.cos(np.pi * t))


# ---------------------------------------------------------------------------
# Looks
# ---------------------------------------------------------------------------

SKIN_HUE = 50.0        # OKLCh hue at the centre of the skin band; skin patches
SKIN_FLAT = 20.0       # measure 30-76 deg. Full weight within +-SKIN_FLAT,
SKIN_FALL = 60.0       # raised-cosine fall-off over a further SKIN_FALL.


SKIN_C_FLOOR = 0.8     # skin keeps at least this share of its chroma

TOE_POWER = 2.0        # how late the contrast darkening sets in above black
                       # (see Look.tone); 2 keeps a code near black within
                       # ~0.97 of itself at contrast 0.6
SHADOW_TINT_CAP = 0.018  # shadow tint on low-chroma input (greys, grey-browns)


SKY_HUE = 252.0        # blue sky: measured 244-264 deg on sky patches
SKY_FLAT = 18.0
SKY_FALL = 40.0


@dataclass
class HueBand:
    hue: float
    width: float
    shift: float = 0.0      # degrees of rotation at the band centre
    sat: float = 1.0        # chroma multiplier at the band centre
    light: float = 0.0      # OKLab L change at the band centre for a rich colour at
                            # mid-grey; applied as a ratio, so dark colours stay dark


@dataclass
class Look:
    name: str
    title: str
    mood: str
    description: str = ""
    # tone
    contrast: float = 0.0   # 0 = none; S-curve blend amount about mid-grey
    mid: float = 0.0        # move mid-grey L by this much
    lift: float = 0.0       # toe lift (matte blacks), 0..0.3
    dim: float = 0.0        # highlight pull-down, 0..0.3
    chroma_follow: float = 1.0
    # saturation
    saturation: float = 1.0
    vibrance: float = 0.0
    shadow_desat: float = 0.0   # 0..1, less chroma in deep shadows
    highlight_desat: float = 0.0  # 0..1, less chroma near white
    density: float = 0.0    # subtractive density: darken rich colours
    # split toning (OKLab chroma of the tint at full weight)
    shadow_hue: float = 220.0
    shadow_tint: float = 0.0
    highlight_hue: float = 60.0
    highlight_tint: float = 0.0
    bands: list[HueBand] = field(default_factory=list)
    skin_protect: float = 0.8
    sky_protect: float = 0.85
    gamut_knee: float = 0.8
    # acceptance: largest OKLab chroma allowed on the neutral ramp
    tint_max: float = 0.04
    sha: str = ""

    # -- the transform ------------------------------------------------------

    def tone(self, L, fade: bool = True):
        """Tone curve on OKLab L. fade=False leaves out the lift and dim, which
        fade the picture and should not add chroma.

        Contrast is an S about mid-grey p. Below p it darkens by
        c * x * t**TOE_POWER * (1 - t), t = x / p: slope 1 at black, easing
        into the S (slope 1 + c at p, as the upper half). The earlier
        x + c * (x**2 / p - x) had slope 1 - c at black, and since linear
        light goes as L**3 there, contrast 0.6 put input codes 0-16 into about
        two output codes. The mid move likewise fades in from black and out
        toward white, so it moves the mid-tones and not the deepest codes."""
        x = np.clip(L, 0.0, 1.0)
        p, c = MID_L, self.contrast
        y = x
        if c:
            t = np.clip(x / p, 0.0, 1.0)
            lo = x - c * x * t ** TOE_POWER * (1.0 - t)
            hi = 1.0 - (1.0 - p) * (np.maximum(1.0 - x, 0.0) / (1.0 - p)) ** 2
            y = np.where(x < p, lo, x + c * (hi - x))
        if self.mid:
            r = 1.0 + self.mid / p                  # L scale at mid-grey
            w = np.where(y < p, smoothstep(0.0, p, y), 1.0 - smoothstep(p, 1.0, y))
            y = y * (1.0 + (r - 1.0) * w)
        if not fade:
            return y
        y = y + self.lift * (1.0 - y) ** 3
        y = y - self.dim * y ** 3
        return y

    def split_tint(self, Lt, Lin=None, Cin=None, parts: bool = False):
        """OKLab (a, b) offset added at output lightness Lt (before skin and
        sky damping); with parts=True, the shadow and highlight parts apart.

        The shadow tint also tapers with the input lightness Lin, so mid-tones
        that the contrast curve pushes down do not pick up the full shadow
        colour, and on low-chroma input (chroma Cin) it is capped at
        SHADOW_TINT_CAP: a strong teal on a grey-brown hillside turned it blue.
        Lin and Cin default to Lt and 0 (a neutral)."""
        Lin = Lt if Lin is None else Lin
        Cin = 0.0 if Cin is None else Cin
        ws = (smoothstep(0.06, 0.30, Lt) * (1.0 - smoothstep(0.30, MID_L, Lt))
              * (1.0 - smoothstep(0.30, MID_L, Lin)))
        st = self.shadow_tint
        if st > SHADOW_TINT_CAP:
            st = SHADOW_TINT_CAP + (st - SHADOW_TINT_CAP) * smoothstep(0.04, 0.10, Cin)
        wh = smoothstep(MID_L, 0.80, Lt) * (1.0 - smoothstep(0.84, 0.98, Lt))
        sr, hr = math.radians(self.shadow_hue), math.radians(self.highlight_hue)
        shadow = (ws * st * math.cos(sr), ws * st * math.sin(sr))
        high = (wh * self.highlight_tint * math.cos(hr), wh * self.highlight_tint * math.sin(hr))
        if parts:
            return shadow, high
        return shadow[0] + high[0], shadow[1] + high[1]

    def apply(self, rgb):
        """Display-encoded Rec.709 RGB (..., 3) in [0, 1] -> graded, same encoding."""
        rgb = np.clip(np.asarray(rgb, dtype=np.float64), 0.0, 1.0)
        L, C, h = lab_to_lch(rgb_to_oklab(rgb))
        gate = smoothstep(0.012, 0.05, C)                 # hue is meaningless near grey
        rel = C / np.maximum(L, 0.05)     # chroma relative to L: constant as a colour darkens
        # skin: full weight down to L = 0.16 (deep skin tones, with margin for
        # the LUT grid); dark skin has little absolute chroma, so the chroma
        # gate scales with 1/L below 0.35
        skin = (flat_window(h, SKIN_HUE, SKIN_FLAT, SKIN_FALL)
                * smoothstep(0.012, 0.035, C * np.maximum(1.0, 0.35 / np.maximum(L, 0.05)))
                * (1.0 - smoothstep(0.13, 0.20, C)) * smoothstep(0.08, 0.16, L))
        keep = 1.0 - self.skin_protect * skin              # 1 = full look, 0 = protected
        sky = flat_window(h, SKY_HUE, SKY_FLAT, SKY_FALL) * smoothstep(0.012, 0.035, C)

        # 1. hue-selective moves (on the input hue)
        dh = np.zeros_like(h)
        sat_band = np.ones_like(h)
        dL = np.zeros_like(h)
        for band in self.bands:
            w = hue_window(h, band.hue, band.width) * gate
            dh += band.shift * w
            sat_band *= 1.0 + (band.sat - 1.0) * w
            dL += band.light / MID_L * w * smoothstep(0.03, 0.25, rel)
        h2 = (h + dh * keep) % 360.0
        sat_band = 1.0 + (sat_band - 1.0) * keep

        # 2. tone on L; chroma follows the L ratio (contrast on a norm)
        L1 = np.clip(L * (1.0 + dL * keep), 0.0, 1.0)
        Lt = self.tone(L1)
        # bright skin is not pushed further toward white: there it has no room
        # left in the cube and the gamut shoulder would grey it out
        Lt = Lt - (self.skin_protect * skin * smoothstep(0.6, 0.85, L1)) * np.maximum(Lt - L1, 0.0)
        # chroma follows the contrast part of the curve only, and never more
        # than 1.5x: near black the ratio would amplify noise into colour
        ratio = np.minimum((self.tone(L1, fade=False) + 0.01) / (L1 + 0.01), 1.5)
        C2 = C * ratio ** self.chroma_follow * sat_band

        # 3. saturation by lightness, vibrance
        m = (self.saturation * (1.0 - self.shadow_desat * (1.0 - smoothstep(0.08, 0.50, Lt)))
             * (1.0 - self.highlight_desat * smoothstep(0.70, 1.0, Lt)))
        m = 1.0 + (m - 1.0) * (1.0 - 0.6 * self.skin_protect * skin)
        C2 = C2 * m
        if self.vibrance:
            vib = 1.0 + self.vibrance * np.exp(-C2 / 0.07) * (1.0 - 0.6 * self.skin_protect * skin)
            C2 = C2 * vib
        C2 = np.maximum(C2, 0.0)

        # 4. subtractive density; not in the deepest shadows, where dark
        # colours (high chroma relative to L) would be pushed into black
        if self.density:
            rel2 = C2 / np.maximum(Lt, 0.05)
            Lt = Lt * (1.0 - self.density * smoothstep(0.04, 0.5, rel2) * (1.0 - 0.5 * skin)
                       * smoothstep(0.08, 0.30, Lt))

        # 5. split toning
        lab = lch_to_lab(Lt, C2, h2)
        (sa, sb), (ha, hb) = self.split_tint(Lt, L, C, parts=True)
        # skies: a warm highlight tint on a pale sky would turn it cyan-green
        # or pink, so the highlight tint is damped there
        tk = 1.0 - 0.8 * self.skin_protect * skin
        hk = tk * (1.0 - self.sky_protect * sky)
        lab[..., 1] += sa * tk + ha * hk
        lab[..., 2] += sb * tk + hb * hk

        # skin hue lock: blend the final (a, b) toward the same chroma at the
        # input hue. Done on vectors, not angles: an angle blend jumps where
        # the drift crosses 180 degrees.
        w = (self.skin_protect * skin)[..., None]
        C3 = np.hypot(lab[..., 1], lab[..., 2])
        hr = np.radians(h)
        locked = np.stack([C3 * np.cos(hr), C3 * np.sin(hr)], axis=-1)
        lab[..., 1:] = (1.0 - w) * lab[..., 1:] + w * locked
        # skin chroma floor: a desaturated look must not grey skin out (dark
        # skin, low in chroma to begin with, suffered most)
        wf = skin * min(1.0, self.skin_protect / 0.5)
        C4 = np.hypot(lab[..., 1], lab[..., 2])
        Cf = C4 + wf * np.maximum(SKIN_C_FLOOR * C - C4, 0.0)
        lab[..., 1:] *= (Cf / np.maximum(C4, 1e-9))[..., None]
        lab[..., 0] = np.clip(lab[..., 0], 0.0, 1.0)

        # 6. soft gamut shoulder, then the highlight guard
        # compress toward the grey of the same OKLab L (not of the same Y:
        # a far out-of-gamut target can have Y <= 0 and would go black)
        out = gamut_shoulder(oklab_to_linear(lab), self.gamut_knee, grey=lab[..., 0] ** 3)
        out = np.clip(encode(out), 0.0, 1.0)
        return shadow_guard(rgb, highlight_guard(rgb, out))

    def apply_chunked(self, rgb, chunk: int = 1 << 17):
        flat = rgb.reshape(-1, 3)
        out = np.empty_like(flat, dtype=np.float64)
        for i in range(0, len(flat), chunk):
            out[i:i + chunk] = self.apply(flat[i:i + chunk])
        return out.reshape(rgb.shape)


_CODE_SHA = hashlib.sha1(Path(__file__).read_bytes()).hexdigest()
_LOOK_FIELDS = {f for f in Look.__dataclass_fields__ if f not in ("bands", "sha")}


def load_recipe(path: Path) -> Look:
    raw = path.read_bytes()
    data = json.loads(raw)
    bands = [HueBand(**b) for b in data.pop("bands", [])]
    unknown = set(data) - _LOOK_FIELDS
    if unknown:
        raise ValueError(f"{path.name}: unknown keys {sorted(unknown)}")
    if data.get("mood") not in MOODS:
        raise ValueError(f"{path.name}: mood must be one of {MOODS}")
    # the cache key covers the recipe and this generator's own source, so
    # any change to the math re-bakes every look
    sha = hashlib.sha1(raw + _CODE_SHA.encode()).hexdigest()[:12]
    return Look(bands=bands, sha=sha, **data)


def load_all(names: list[str] | None = None) -> list[Look]:
    looks = [load_recipe(p) for p in sorted(RECIPE_DIR.glob("*.json"))]
    order = {m: i for i, m in enumerate(MOODS)}
    looks.sort(key=lambda lk: (order[lk.mood], lk.name))
    if names:
        missing = set(names) - {lk.name for lk in looks}
        if missing:
            raise SystemExit(f"unknown look(s): {', '.join(sorted(missing))}")
        looks = [lk for lk in looks if lk.name in names]
    return looks


# ---------------------------------------------------------------------------
# Baking and reading .cube
# ---------------------------------------------------------------------------

def lattice(size: int):
    """Grid in .cube order (red fastest), shape (size**3, 3)."""
    v = np.linspace(0.0, 1.0, size)
    b, g, r = np.meshgrid(v, v, v, indexing="ij")
    return np.stack([r.ravel(), g.ravel(), b.ravel()], axis=-1)


def bake_table(look: Look, size: int) -> np.ndarray:
    """(size, size, size, 3) table indexed [r, g, b]."""
    out = look.apply_chunked(lattice(size))
    return out.reshape(size, size, size, 3).transpose(2, 1, 0, 3)


def write_cube(look: Look, size: int, path: Path) -> None:
    table = bake_table(look, size)
    rows = table.transpose(2, 1, 0, 3).reshape(-1, 3)      # back to red-fastest
    head = (f'TITLE "{look.title}"\n'
            f"# reelmaker look: {look.name} ({look.mood})\n"
            f"# recipe-sha1 {look.sha} size {size}\n"
            f"# input/output: Rec.709 display-referred RGB, full range\n"
            f"LUT_3D_SIZE {size}\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="\n") as f:
        f.write(head)
        np.savetxt(f, rows, fmt="%.6f")
    tmp.replace(path)


def cube_is_current(look: Look, size: int, path: Path) -> bool:
    try:
        with open(path) as f:
            head = "".join(f.readline() for _ in range(4))
    except OSError:
        return False
    return f"recipe-sha1 {look.sha} size {size}" in head


def read_cube(path: Path) -> np.ndarray:
    size = None
    rows = []
    with open(path) as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("TITLE") or s.startswith("DOMAIN") \
                    or s.startswith("LUT_3D_DOMAIN"):
                continue
            if s.startswith("LUT_3D_SIZE"):
                size = int(s.split()[1])
                continue
            rows.append(s)
    data = np.loadtxt(rows, dtype=np.float64)
    return data.reshape(size, size, size, 3).transpose(2, 1, 0, 3)


def cube_path(name: str, size: int = 65, cache: Path | None = None) -> Path:
    """Path to the baked .cube for look `name`, baking it first if needed."""
    look = load_all([name])[0]
    path = (cache or CACHE_DIR / str(size)) / f"{name}.cube"
    if not cube_is_current(look, size, path):
        write_cube(look, size, path)
    return path


def apply_table(table: np.ndarray, rgb: np.ndarray) -> np.ndarray:
    """Tetrahedral interpolation, as ffmpeg lut3d interp=tetrahedral."""
    n = table.shape[0]
    x = np.clip(rgb, 0.0, 1.0) * (n - 1)
    i = np.minimum(np.floor(x).astype(np.int64), n - 2)
    f = x - i
    r0, g0, b0 = i[..., 0], i[..., 1], i[..., 2]
    r1, g1, b1 = r0 + 1, g0 + 1, b0 + 1
    fr, fg, fb = f[..., 0:1], f[..., 1:2], f[..., 2:3]
    c000, c111 = table[r0, g0, b0], table[r1, g1, b1]
    c100, c010, c001 = table[r1, g0, b0], table[r0, g1, b0], table[r0, g0, b1]
    c110, c101, c011 = table[r1, g1, b0], table[r1, g0, b1], table[r0, g1, b1]
    out = np.where(
        fr > fg,
        np.where(fg > fb,
                 (1 - fr) * c000 + (fr - fg) * c100 + (fg - fb) * c110 + fb * c111,
                 np.where(fr > fb,
                          (1 - fr) * c000 + (fr - fb) * c100 + (fb - fg) * c101 + fg * c111,
                          (1 - fb) * c000 + (fb - fr) * c001 + (fr - fg) * c101 + fg * c111)),
        np.where(fb > fg,
                 (1 - fb) * c000 + (fb - fg) * c001 + (fg - fr) * c011 + fr * c111,
                 np.where(fb > fr,
                          (1 - fg) * c000 + (fg - fb) * c010 + (fb - fr) * c011 + fr * c111,
                          (1 - fg) * c000 + (fg - fr) * c010 + (fr - fb) * c110 + fb * c111)))
    return out


# ---------------------------------------------------------------------------
# Acceptance checks
# ---------------------------------------------------------------------------

# sRGB skin patches, light to dark (Macbeth dark/light skin plus common tones),
# then deep skin tones at OKLab L 0.22-0.33 (Monk-scale-like, darkest steps).
SKIN_PATCHES = np.array([
    (115, 82, 68), (194, 150, 130), (241, 194, 125), (224, 172, 105), (198, 134, 66),
    (141, 85, 36), (232, 190, 172), (90, 56, 37), (226, 170, 160), (255, 219, 172),
    (170, 120, 95), (60, 38, 28),
    (45, 30, 22), (38, 26, 20), (34, 24, 18), (55, 36, 26), (66, 44, 32), (52, 38, 30),
    (72, 48, 35)], dtype=np.float64) / 255.0

# sRGB blue-sky patches, pale to deep
SKY_PATCHES = np.array([
    (98, 140, 200), (40, 90, 180), (170, 200, 235), (120, 160, 215), (70, 120, 190),
    (150, 185, 230), (60, 100, 160), (190, 210, 235), (110, 150, 190)], dtype=np.float64) / 255.0
SKY_HUE_RANGE = (228.0, 290.0)   # out of this the sky reads cyan-green or purple

CLIP = 0.999
SKIN_MAX_DRIFT = 5.0        # degrees of OKLCh hue
MID_TINT_MAX = 0.006        # OKLab chroma allowed at mid-grey
TINT_TOLERANCE = 0.02       # realised vs intended neutral tint (OKLab a/b; ~2 dE)
CLIP_ADDED_MAX = 0.0001     # fraction of frame (0.01 %)
DISTINCT_MIN = 0.03         # mean OKLab dE between any two looks, and between
                            # each look and no look: 1.5-3 just-noticeable
                            # differences on average over the whole frame
SKIN_C_RATIO_MIN = 0.7      # skin output chroma / input chroma
CRUSH_CODE = 2.0 / 255.0    # a pixel with every channel <= this is crushed black
CRUSH_ADDED_MAX = 0.0005    # fraction of frame (0.05 %)
TOE_CODES = (4, 32)         # grey ramp 8-bit codes where every input code must
TOE_STEP_MIN = 0.5          # move the output by at least this many codes
FOLD_DE_MAX = 0.002         # a hue reversal along a sweep is measured as the
                            # OKLab distance it runs backwards (hue in radians
                            # x chroma, summed over the run); 0.002 is a tenth
                            # of a just-noticeable difference
HUE_VISIBLE_C = 0.02        # hue reversals only count where the output has
                            # visible chroma: a split tone as strong as a pale
                            # colour's chroma greys it out, which is not a fold
JUMP_MAX = 6.0              # along a ramp or sweep, the look's step relative to
                            # the input's step: largest / median. A kink or
                            # discontinuity shows up as a spike.


def _jump(out_lab, in_lab, closed=False):
    if closed:
        so = np.linalg.norm(out_lab - np.roll(out_lab, -1, axis=0), axis=-1)
        si = np.linalg.norm(in_lab - np.roll(in_lab, -1, axis=0), axis=-1)
    else:
        so = np.linalg.norm(np.diff(out_lab, axis=0), axis=-1)
        si = np.linalg.norm(np.diff(in_lab, axis=0), axis=-1)
    keep = si > 1e-6
    r = so[keep] / si[keep]
    return float(r.max() / max(np.median(r), 1e-9))


def _skin_set():
    """Skin patches at three exposures, kept where they still read as skin:
    OKLCh hue 20-80 deg, L 0.2-0.9, chroma >= 0.03 (>= 0.018 below L 0.35,
    where deep skin has little absolute chroma)."""
    lin = decode(SKIN_PATCHES)
    rgb = np.concatenate([encode(np.clip(lin * k, 0, 1)) for k in (0.6, 1.0, 1.25)])
    L, C, h = lab_to_lch(rgb_to_oklab(rgb))
    cmin = np.where(L < 0.35, 0.018, 0.03)
    return rgb[(h >= 20) & (h <= 80) & (L >= 0.2) & (L <= 0.9) & (C >= cmin)]


def _sky_set():
    lin = decode(SKY_PATCHES)
    return np.concatenate([encode(np.clip(lin * k, 0, 1)) for k in (0.7, 1.0, 1.3)])


def _hue_sweeps():
    sweeps = []
    hues = np.linspace(0, 360, 721)[:-1]
    for L in (0.45, 0.62, 0.78):
        for C in (0.05, 0.09):
            lab = lch_to_lab(np.full_like(hues, L), np.full_like(hues, C), hues)
            rgb = oklab_to_rgb(lab)
            if (rgb.min() >= 0) and (rgb.max() <= 1):
                sweeps.append(((L, C), rgb))
    return sweeps


def _ramps(n: int = 256):
    t = np.linspace(0, 1, n)[:, None]
    # 24 fully saturated colours around the edge of the RGB cube (HSV S=V=1),
    # plus 12 at half saturation
    tips = []
    for s in (1.0, 0.5):
        for k in range(24 if s == 1.0 else 12):
            hh = 6.0 * k / (24 if s == 1.0 else 12)
            c = np.clip(np.abs((hh + np.array([0.0, 4.0, 2.0])) % 6.0 - 3.0) - 1.0, 0, 1)
            tips.append(1.0 - s + s * c)
    ramps = []
    for tip in tips:
        ramps.append(encode(decode(tip)[None, :] * t))            # black -> colour
        ramps.append(tip[None, :] * (1 - t) + t)                  # colour -> white
    return ramps


def load_frame(path: str, step: int = 2) -> np.ndarray:
    """16-bit RGB still -> float array, decimated (not averaged) by `step`."""
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height", "-of", "csv=p=0", path],
                           capture_output=True, text=True, check=True).stdout.strip()
    w, h = (int(v) for v in probe.split(",")[:2])
    raw = subprocess.run(["ffmpeg", "-v", "error", "-threads", "4", "-i", path, "-frames:v", "1",
                          "-f", "rawvideo", "-pix_fmt", "rgb48le", "-"],
                         capture_output=True, check=True).stdout
    img = np.frombuffer(raw, dtype="<u2").reshape(h, w, 3).astype(np.float64) / 65535.0
    return img[::step, ::step]


def check(looks: list[Look], tables: dict[str, np.ndarray], frames: dict[str, np.ndarray]) -> bool:
    grey = np.repeat(np.linspace(0, 1, 1024)[:, None], 3, axis=1)
    grey_in_L = rgb_to_oklab(grey)[:, 0]
    toe_in = np.repeat(np.arange(TOE_CODES[0], TOE_CODES[1] + 1)[:, None] / 255.0, 3, axis=1)
    skin_in = _skin_set()
    sky_in = _sky_set()
    _, skin_c, skin_h = lab_to_lch(rgb_to_oklab(skin_in))
    sweeps = _hue_sweeps()
    ramps = _ramps()
    frame_lab = {k: rgb_to_oklab(v) for k, v in frames.items()}
    frame_clip = {k: np.mean((v >= CLIP).any(axis=-1)) for k, v in frames.items()}
    frame_crush = {k: np.mean((v <= CRUSH_CODE).all(axis=-1)) for k, v in frames.items()}
    outs = {}
    rows = []
    ok_all = True
    for lk in looks:
        tab = tables[lk.name]
        # neutral ramp
        g = rgb_to_oklab(apply_table(tab, grey))
        mono = np.diff(g[:, 0]).min()
        ia, ib = lk.split_tint(g[:, 0], grey_in_L)
        tint_err = np.hypot(g[:, 1] - ia, g[:, 2] - ib).max()
        midi = np.argmin(np.abs(g[:, 0] - MID_L))
        mid_c = math.hypot(g[midi, 1], g[midi, 2])
        ramp_c = np.hypot(g[:, 1], g[:, 2]).max()
        q = {}
        for name, Lq in (("sh", 0.30), ("hi", 0.85)):
            j = np.argmin(np.abs(g[:, 0] - Lq))
            q[name] = (g[j, 1], g[j, 2])
        # skin
        _, sc, sh = lab_to_lch(rgb_to_oklab(apply_table(tab, skin_in)))
        skin_drift = np.abs(hue_diff(sh, skin_h)).max()
        skin_ratio = float((sc / skin_c).min())
        # toe: output code step per input code on the grey ramp, and the
        # L slope at black of contrast + mid
        toe_step = float(np.diff(apply_table(tab, toe_in)[:, 1]).min() * 255.0)
        toe_slope = float(lk.tone(np.array(1e-4), fade=False) / 1e-4)
        _, _, kh = lab_to_lch(rgb_to_oklab(apply_table(tab, sky_in)))
        sky_lo, sky_hi = kh.min(), kh.max()
        # smoothness: L along colour ramps, hue along sweeps
        ramp_rev, jump = 0.0, 0.0
        for r in ramps:
            rl = rgb_to_oklab(apply_table(tab, r))
            ramp_rev = min(ramp_rev, np.diff(rl[:, 0]).min())
            jump = max(jump, _jump(rl, rgb_to_oklab(r)))
        hue_rev = 0.0
        for _, rgb in sweeps:
            sl = rgb_to_oklab(apply_table(tab, rgb))
            _, cc, hh = lab_to_lch(sl)
            d = hue_diff(np.roll(hh, -1), hh)
            vis = (cc >= HUE_VISIBLE_C) & (np.roll(cc, -1) >= HUE_VISIBLE_C)
            back = np.where(vis & (d < 0), -np.radians(d) * 0.5 * (cc + np.roll(cc, -1)), 0.0)
            run = 0.0
            for v in np.concatenate([back, back]):        # closed loop: wrap once
                run = run + v if v > 0 else 0.0
                hue_rev = max(hue_rev, run)
            jump = max(jump, _jump(sl, rgb_to_oklab(rgb), closed=True))
        # frames
        added, crushed, strength = [], [], []
        outs[lk.name] = {}
        for fk, img in frames.items():
            o = apply_table(tab, img)
            added.append(np.mean((o >= CLIP).any(axis=-1)) - frame_clip[fk])
            crushed.append(np.mean((o <= CRUSH_CODE).all(axis=-1)) - frame_crush[fk])
            olab = rgb_to_oklab(o)
            outs[lk.name][fk] = olab
            strength.append(np.linalg.norm(olab - frame_lab[fk], axis=-1).mean())
        checks = {
            "mono": mono >= -1e-5 and ramp_rev >= -1e-4,
            "jump": jump <= JUMP_MAX,
            "hue": hue_rev <= FOLD_DE_MAX,
            "tint": tint_err <= TINT_TOLERANCE and mid_c <= MID_TINT_MAX and ramp_c <= lk.tint_max,
            "skin": skin_drift <= SKIN_MAX_DRIFT and skin_ratio >= SKIN_C_RATIO_MIN,
            "sky": SKY_HUE_RANGE[0] <= sky_lo and sky_hi <= SKY_HUE_RANGE[1],
            "clip": max(added) <= CLIP_ADDED_MAX,
            "crush": max(crushed) <= CRUSH_ADDED_MAX and toe_step >= TOE_STEP_MIN,
            "strength": float(np.mean(strength)) >= DISTINCT_MIN,
        }
        ok = all(checks.values())
        ok_all &= ok
        rows.append((lk, mid_c, q, tint_err, skin_drift, skin_ratio, (sky_lo, sky_hi), max(added), max(crushed),
                     toe_slope, toe_step, mono, ramp_rev, hue_rev, jump, float(np.mean(strength)), checks, ok))

    print(f"{'look':15s} {'mood':11s} {'mid C':>6s} {'shadow a/b':>13s} {'high a/b':>13s} "
          f"{'tintErr':>7s} {'skin':>5s} {'skinC':>5s} {'sky hue':>9s} {'+clip%':>7s} {'+crush%':>7s} "
          f"{'toeL':>5s} {'toeCd':>5s} {'L-rev':>8s} {'fold dE':>7s} {'jump':>5s} {'dE id':>6s}  result")
    for (lk, mid_c, q, te, sd, sr, sk, add, cr, tsl, tst, mono, rr, hr, jp, st, checks, ok) in rows:
        bad = ",".join(k for k, v in checks.items() if not v)
        print(f"{lk.name:15s} {lk.mood:11s} {mid_c:6.4f} {q['sh'][0]:+.3f}/{q['sh'][1]:+.3f} "
              f"{q['hi'][0]:+.3f}/{q['hi'][1]:+.3f} {te:7.4f} {sd:5.2f} {sr:5.2f} {sk[0]:4.0f}-{sk[1]:<4.0f} "
              f"{add * 100:7.3f} {cr * 100:7.3f} {tsl:5.2f} {tst:5.2f} "
              f"{min(mono, rr):8.5f} {hr:7.4f} {jp:5.2f} {st:6.4f}  {'PASS' if ok else 'FAIL ' + bad}")

    # distinctness
    names = [lk.name for lk in looks]
    n = len(names)
    if n > 1:
        dmat = np.zeros((n, n))
        for i in range(n):
            for j in range(i + 1, n):
                d = np.mean([np.linalg.norm(outs[names[i]][fk] - outs[names[j]][fk], axis=-1).mean()
                             for fk in frames])
                dmat[i, j] = dmat[j, i] = d
        print("\nDistinctness: mean OKLab dE between looks on the test frames")
        print(" " * 18 + "".join(f"{k[:6]:>7s}" for k in names))
        for i, k in enumerate(names):
            print(f"{k:18s}" + "".join("      -" if i == j else f"{dmat[i, j]:7.3f}" for j in range(n)))
        iu = np.triu_indices(n, 1)
        order = np.argsort(dmat[iu])
        print("\nClosest pairs:")
        for idx in order[:5]:
            i, j = iu[0][idx], iu[1][idx]
            flag = "  NEAR-DUPLICATE" if dmat[i, j] < DISTINCT_MIN else ""
            print(f"  {names[i]} / {names[j]}: {dmat[i, j]:.4f}{flag}")
        print(f"  minimum pairwise distance {dmat[iu].min():.4f} (floor {DISTINCT_MIN})")
        if dmat[iu].min() < DISTINCT_MIN:
            ok_all = False
    print(f"\nIdentity clipping on frames (% any channel >= {CLIP}): "
          + ", ".join(f"{k} {v * 100:.3f}" for k, v in frame_clip.items()))
    print(f"Identity crushed black on frames (% all channels <= 2/255): "
          + ", ".join(f"{k} {v * 100:.3f}" for k, v in frame_crush.items()))
    print("ALL PASS" if ok_all else "SOME CHECKS FAILED")
    return ok_all


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _bake(looks, size, out: Path, force: bool) -> dict[str, Path]:
    paths = {}
    for lk in looks:
        p = out / f"{lk.name}.cube"
        if force or not cube_is_current(lk, size, p):
            write_cube(lk, size, p)
            print(f"baked {p}")
        paths[lk.name] = p
    return paths


def _frame_paths(patterns) -> list[str]:
    files = []
    for pat in patterns or []:
        files.extend(sorted(glob.glob(pat)))
    return files


def _preview(paths: dict[str, Path], frames: list[str], out: Path, width: int = 960) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for fr in frames:
        stem = Path(fr).stem.removeprefix("frame_")
        jobs = [("identity", None)] + list(paths.items())
        for name, cube in jobs:
            dst = out / f"{name}__{stem}.jpg"
            vf = "format=gbrp16le"
            cwd = None
            if cube is not None:
                vf += f",lut3d=file={cube.name}:interp=tetrahedral"
                cwd = str(cube.parent)
            vf += f",scale={width}:-2:flags=lanczos"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-threads", "4", "-i", str(Path(fr).resolve()),
                            "-vf", vf, "-frames:v", "1", "-q:v", "3", str(dst.resolve())],
                           check=True, cwd=cwd)
        print(f"previews for {stem} -> {out}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m reelmaker.lookgen", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("bake", "check", "preview"):
        p = sub.add_parser(name)
        p.add_argument("--size", type=int, default=65, choices=(17, 33, 65))
        p.add_argument("--out", type=Path, default=None,
                       help="where .cube files go (default: ~/.cache/reelmaker/looks/<size>)")
        p.add_argument("--look", action="append", help="only this look (repeatable)")
        p.add_argument("--force", action="store_true", help="re-bake even if current")
        if name != "bake":
            p.add_argument("--frames", nargs="+", help="16-bit RGB stills (globs)")
        if name == "preview":
            p.add_argument("--previews", type=Path, required=True, help="where preview JPEGs go")
    a = ap.parse_args(argv)
    looks = load_all(a.look)
    out = a.out or CACHE_DIR / str(a.size)
    paths = _bake(looks, a.size, out, a.force)
    if a.cmd == "bake":
        print(f"{len(paths)} looks at {a.size}^3 in {out}")
        return 0
    frames = _frame_paths(a.frames)
    if a.cmd == "check":
        tables = {k: read_cube(p) for k, p in paths.items()}
        imgs = {Path(f).stem.removeprefix("frame_"): load_frame(f) for f in frames}
        return 0 if check(looks, tables, imgs) else 1
    _preview(paths, frames, a.previews)
    return 0


if __name__ == "__main__":
    sys.exit(main())
