"""Creative look library authored as math, baked to .cube files.

Each look is a small JSON recipe in ``reelmaker/looks/``. This module turns a
recipe into a function on Rec.709 display-referred RGB (the picture *after* the
automatic per-clip base correction) and bakes it into a 3D LUT for ffmpeg's
``lut3d`` (tetrahedral, gbrp16le). The .cube files are a cache: they are
regenerated from the recipes, never committed.

    python -m reelmaker.lookgen bake  [--size 33|65] [--out DIR] [--force]
    python -m reelmaker.lookgen check [--size 33|65] --frames GLOB ... [--controls GLOB ...]
    python -m reelmaker.lookgen preview --frames GLOB ... --previews DIR

`check` prints the acceptance table (neutral tint, skin hue and chroma, tan
skin chroma, warm non-skin saturation, no shadow chroma bump, grey-brown rock,
primaries, sky hue, added clipping (the LUT alone, and as delivered: base
correction, look, shoulder, 8-bit 4:2:0) and crushing, toe, smoothness,
strength and distinctness) and exits non-zero if
any look fails. Strength and distinctness are measured on the real frames
(--frames) only; synthetic controls (--controls) count for clipping and
crushing.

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
4. Subtractive density: saturated colours get darker, as film dyes do, by at
   most ~DENSITY_MAX_DL of L (pure primaries went muddy).
5. Split toning: tint offsets in shadows and highlights that vanish at black,
   at mid-grey and at white, so the neutral axis stays neutral where it matters
   (input black stays untinted under a lifted toe). The shadow tint also fades
   with the input lightness and is capped on low-chroma input, in proportion
   to its chroma where it opposes the input hue, so grey-brown rock does not
   turn teal.
6. Skin protection: a hue/chroma/lightness band around skin (down to deep
   skin at L 0.16, gated on chroma relative to L) damps the hue moves and
   tints (removes the shadow tint on deep skin), keeps bright skin from being
   pushed toward white and locks the hue back (on vectors, also across the
   gamut shoulder). A narrower band of skin-like colour (rosy to golden, not
   sand, tan or orange) is spared the look's desaturation and holds its
   chroma at >= SKIN_C_FLOOR of the input's; tan and golden skin, which sand
   shares, holds >= TAN_C_FLOOR and otherwise follows the look.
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
from dataclasses import dataclass, field, replace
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
GUARD_SOFT = 0.004     # both shrink as room / (room + GUARD_SOFT): within half a
                       # code of white (room ~0.002) a look uses at most a third
                       # as much, so a pixel at 254.5/255 is not lifted into
                       # clipping (at 0.002 the 65^3 LUT's top cell, which
                       # interpolates toward white, still lifted 0.0104 % of
                       # overcast_snow over 0.999 under Clean Pop)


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


DENSITY_MAX_DL = 0.07     # density darkens a colour by at most ~this much OKLab L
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


SKIN_C_FLOOR = 0.8     # skin keeps at least this share of its chroma ...
SKIN_C_HUE = 38.0      # ... but only skin-like colour gets the floor and the
SKIN_C_FLAT = 10.0     # damped saturation: hue 28-52 deg (rosy to golden skin),
SKIN_C_FALL = 24.0     # falling to 0 by 10 and 70 deg (a narrower fall-off
                       # steps the chroma of a desaturating look along a hue
                       # sweep), chroma / L 0.05-0.25, chroma below ~0.10.
                       # Tents and oranges follow the look's saturation.
TAN_C_FLOOR = 0.5      # tan and golden skin (hue 60-76) shares its colour with
TAN_HUE = 68.0         # sand: it gets this lower floor and no damped
TAN_FLAT = 8.0         # saturation, so under a desaturating look it lands
TAN_FALL = 12.0        # between the look and full protection (so does sand)
DEEP_HUE = 40.0        # deep skin (L < 0.2, C / L 0.06-0.11, hue 47-53): the
DEEP_FLAT = 22.0       # skin-like window widens to hue 18-62 (0 by 6 and 74),
DEEP_FALL = 12.0       # at C / L up to 0.11 (0 by 0.14). A 65^3 LUT has a node
                       # every 4 codes, and deep skin (chroma 0.01) shares its
                       # cell with pink (hue 18) and olive (84, 108) nodes:
                       # covering the pink ones brings its LUT chroma ratio
                       # from 0.63 to 0.72 (+-25 deg about 48: 0.63; the old
                       # all-warm-hues window: 0.80, but dark olive, brown and
                       # red kept 2x the chroma they keep at mid-tones).
                       # Higher C / L and other hues follow the look.

TOE_POWER = 2.0        # how late the contrast darkening sets in above black
                       # (see Look.tone); 2 keeps a code near black within
                       # ~0.97 of itself at contrast 0.6
SHADOW_TINT_CAP = 0.018  # shadow tint on low-chroma input (greys, grey-browns);
                         # on input whose hue opposes the tint it is further
                         # held to 0.5 * its chroma + SHADOW_TINT_BASE, so it
                         # can grey grey-brown rock but not turn it teal
SHADOW_TINT_BASE = 0.006


SKY_HUE = 252.0        # blue sky: measured 244-264 deg on sky patches
SKY_FLAT = 18.0
SKY_FALL = 40.0


def skin_weights(L, C, h):
    """Skin weights (0-1) of OKLCh colours: (skin, skin_c, skin_t, skin_tan).

    skin: hue, tint and tone protection. Full weight down to L = 0.145 (deep
    skin at L 0.155-0.2, with margin for the LUT grid). Gated on chroma
    relative to L: deep skin has little absolute chroma (0.010 at L 0.16) but
    the same C/L as lighter skin, while greys have none.
    skin_c: skin-like colour, narrower (see SKIN_C_HUE): gets the full chroma
    floor and is spared the look's desaturation. Warm non-skin colours (sand,
    tents, oranges) are not, or a desaturating look would leave them alone.
    Below L 0.2 it widens to hue 18-62, at deep skin's C / L only (see
    DEEP_HUE).
    skin_t: between the two, for keeping bright skin from being pushed to white.
    skin_tan: tan and golden skin (hue 60-76) outside skin_c, which gets the
    lower floor TAN_C_FLOOR (see skin_floor).
    """
    rel = C / np.maximum(L, 0.05)     # chroma relative to L: constant as a colour darkens
    lgate = smoothstep(0.07, 0.145, L)
    skin = (flat_window(h, SKIN_HUE, SKIN_FLAT, SKIN_FALL)
            * smoothstep(0.025, 0.05, rel)
            * (1.0 - smoothstep(0.115, 0.16, C)) * lgate)
    rgate = smoothstep(0.035, 0.05, rel) * (1.0 - smoothstep(0.22, 0.28, rel)) * lgate
    cgate = rgate * (1.0 - smoothstep(0.09, 0.12, C))
    core = flat_window(h, SKIN_C_HUE, SKIN_C_FLAT, SKIN_C_FALL)
    deep = (flat_window(h, DEEP_HUE, DEEP_FLAT, DEEP_FALL) * (1.0 - smoothstep(0.20, 0.30, L))
            * (1.0 - smoothstep(0.11, 0.14, rel)))
    skin_c = (core + (1.0 - core) * deep) * cgate
    skin_t = (flat_window(h, SKIN_C_HUE, SKIN_C_FLAT, 50.0)
              * smoothstep(0.035, 0.05, rel) * (1.0 - smoothstep(0.08, 0.16, C)) * lgate)
    # tan reaches chroma 0.124 (bright golden skin); saturated oranges (0.149+) do not
    tan = flat_window(h, TAN_HUE, TAN_FLAT, TAN_FALL) * rgate * (1.0 - smoothstep(0.125, 0.15, C))
    return skin, skin_c, skin_t, (1.0 - skin_c) * tan


def skin_floor(C_now, C_in, skin_c, skin_tan, strength: float = 1.0):
    """Chroma raised to the skin floors: by skin_c toward SKIN_C_FLOOR and by
    skin_tan toward TAN_C_FLOOR of the input chroma. Each weight scales the
    shortfall at a fixed share, so the hinge where a floor starts to bind does
    not move along a hue sweep (a floor whose level followed the weight put a
    kink in the fall-off: step 6.1x the median under Documentary)."""
    return (C_now + strength * skin_c * np.maximum(SKIN_C_FLOOR * C_in - C_now, 0.0)
            + strength * skin_tan * np.maximum(TAN_C_FLOOR * C_in - C_now, 0.0))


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

    def split_tint(self, Lt, Lin=None, Cin=None, hin=None, Cnow=None, parts: bool = False):
        """OKLab (a, b) offset added at output lightness Lt (before skin and
        sky damping); with parts=True, the shadow and highlight parts apart.

        The shadow tint also tapers with the input lightness Lin: mid-tones
        that the contrast curve pushes down do not pick up the full shadow
        colour, and input black stays neutral when the toe is lifted (a lifted
        black is a grey, not a tinted one): the tint comes in linearly over
        the first 51 input codes. On low-chroma input (chroma Cin, hue hin)
        it is capped at SHADOW_TINT_CAP, and where the tint opposes
        the input hue at 0.5 * Cnow + SHADOW_TINT_BASE, Cnow being the chroma
        the tint is added to (after the look's saturation; default Cin), so a
        teal shadow tint cannot turn grey-brown rock teal. Lin, Cin default to
        Lt and 0 (a neutral, which has no hue to oppose)."""
        Lin = Lt if Lin is None else Lin
        Cin = 0.0 if Cin is None else Cin
        Cnow = Cin if Cnow is None else Cnow
        # in from black linearly in input code value, over codes 0-51: an
        # OKLab offset is worth roughly the same number of codes at any L, so
        # a tint that came in over a few codes (as it did on L, a cube root)
        # held the channel it lowers to 0.3-0.4 code per input code on a grey
        # ramp; and on output L, a lifted black was tinted
        tv = np.clip(encode(np.clip(Lin, 0.0, 1.0) ** 3) / 0.2, 0.0, 1.0)
        ws = (tv * (1.0 - smoothstep(0.30, MID_L, Lt))
              * (1.0 - smoothstep(0.30, MID_L, Lin)))
        st = self.shadow_tint
        if st:
            cap = SHADOW_TINT_CAP
            if hin is not None:
                # how much the tint opposes the input hue: 0 aligned, 0.5
                # perpendicular, 1 opposite; meaningful only once there is hue
                opp = np.clip(0.5 - np.cos(np.radians(np.asarray(hin) - self.shadow_hue)), 0.0, 1.0)
                opp = opp * smoothstep(0.003, 0.010, Cin)
                cap = cap - (cap - np.minimum(cap, 0.5 * Cnow + SHADOW_TINT_BASE)) * opp
            lo = np.minimum(st, cap)
            st = lo + (st - lo) * smoothstep(0.04, 0.10, Cin)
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
        skin, skin_c, skin_t, skin_tan = skin_weights(L, C, h)
        keep = 1.0 - self.skin_protect * skin              # 1 = full look, 0 = protected
        keep_c = 1.0 - self.skin_protect * skin_c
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
        sat_band = 1.0 + (sat_band - 1.0) * keep_c

        # 2. tone on L; chroma follows the L ratio (contrast on a norm)
        L1 = np.clip(L * (1.0 + dL * keep), 0.0, 1.0)
        Lt = self.tone(L1)
        # bright skin is not pushed further toward white: there it has no room
        # left in the cube and the gamut shoulder would grey it out
        # (skin_t: as wide as skin, bright sand would keep its chroma; as
        # narrow as skin_c, a hard look steps in L along hue)
        Lt = Lt - (self.skin_protect * skin_t * smoothstep(0.6, 0.85, L1)) * np.maximum(Lt - L1, 0.0)
        # chroma follows the contrast part of the curve only, and never more
        # than 1.5x: near black the ratio would amplify noise into colour
        ratio = np.minimum((self.tone(L1, fade=False) + 0.01) / (L1 + 0.01), 1.5)
        C2 = C * ratio ** self.chroma_follow * sat_band

        # 3. saturation by lightness, vibrance
        m = (self.saturation * (1.0 - self.shadow_desat * (1.0 - smoothstep(0.08, 0.50, Lt)))
             * (1.0 - self.highlight_desat * smoothstep(0.70, 1.0, Lt)))
        m = 1.0 + (m - 1.0) * (1.0 - 0.6 * self.skin_protect * skin_c)
        C2 = C2 * m
        if self.vibrance:
            vib = 1.0 + self.vibrance * np.exp(-C2 / 0.07) * (1.0 - 0.6 * self.skin_protect * skin_c)
            C2 = C2 * vib
        C2 = np.maximum(C2, 0.0)

        # 4. subtractive density; not in the deepest shadows, where dark
        # colours (high chroma relative to L) would be pushed into black.
        # The L it takes is capped (softly) at DENSITY_MAX_DL: bright, highly
        # saturated colours (pure primaries, rel ~0.35-0.7) lost 0.15-0.26 of
        # L at density 0.3 and went muddy. Capping the drop, not shaping the
        # density down at high chroma, keeps colour-to-white ramps monotonic:
        # out = max-like(Lt * (1 - d), Lt - cap) of two rising functions.
        if self.density:
            rel2 = C2 / np.maximum(Lt, 0.05)
            drop = Lt * self.density * smoothstep(0.04, 0.5, rel2) * (1.0 - 0.5 * skin) \
                * smoothstep(0.08, 0.30, Lt)
            Lt = Lt - drop / (1.0 + (drop / DENSITY_MAX_DL) ** 4) ** 0.25

        # 5. split toning
        lab = lch_to_lab(Lt, C2, h2)
        # the tint's chroma cap follows the chroma the tint is added to: a
        # desaturating look halves grey-brown rock's chroma first
        (sa, sb), (ha, hb) = self.split_tint(Lt, L, C, h, Cnow=np.minimum(C, C2), parts=True)
        # skies: a warm highlight tint on a pale sky would turn it cyan-green
        # or pink, so the highlight tint is damped there. On skin the tints
        # are damped, and on deep skin (L < 0.2, chroma ~0.01, where a shadow
        # tint of 0.02 would swamp it) removed outright.
        dark = 1.0 - smoothstep(0.20, 0.30, L)
        tk = 1.0 - skin * (0.8 * self.skin_protect + (1.0 - 0.8 * self.skin_protect) * dark)
        hk = (1.0 - 0.8 * self.skin_protect * skin) * (1.0 - self.sky_protect * sky)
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
        # skin, low in chroma to begin with, suffered most); tan skin, which
        # sand shares, gets a lower one
        wf = min(1.0, self.skin_protect / 0.5)
        C4 = np.hypot(lab[..., 1], lab[..., 2])
        Cf = skin_floor(C4, C, skin_c, skin_tan, wf)
        lab[..., 1:] *= (Cf / np.maximum(C4, 1e-9))[..., None]
        lab[..., 0] = np.clip(lab[..., 0], 0.0, 1.0)

        # 6. soft gamut shoulder, then the highlight guard
        # compress toward the grey of the same OKLab L (not of the same Y:
        # a far out-of-gamut target can have Y <= 0 and would go black)
        grey = lab[..., 0] ** 3
        out = gamut_shoulder(oklab_to_linear(lab), self.gamut_knee, grey=grey)
        # compressing toward grey in linear RGB turns oranges and tan toward
        # red in OKLab (up to 5 deg on tan skin under a saturating look), so
        # on skin the hue the shoulder costs is pre-rotated away: one fixed-
        # point step, then the shoulder once more on the corrected colour
        if self.skin_protect:
            ab_o = linear_to_oklab(out)[..., 1:]
            Co = np.hypot(ab_o[..., 0], ab_o[..., 1])
            dh = np.arctan2(lab[..., 1] * ab_o[..., 1] - lab[..., 2] * ab_o[..., 0],
                            lab[..., 1] * ab_o[..., 0] + lab[..., 2] * ab_o[..., 1])
            rot = -dh * self.skin_protect * skin * smoothstep(0.005, 0.015, Co)
            ca, sa_ = np.cos(rot), np.sin(rot)
            lab[..., 1], lab[..., 2] = ca * lab[..., 1] - sa_ * lab[..., 2], sa_ * lab[..., 1] + ca * lab[..., 2]
            out = gamut_shoulder(oklab_to_linear(lab), self.gamut_knee, grey=grey)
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
# then deep skin tones at OKLab L 0.22-0.33 (Monk-scale-like, darkest steps),
# then deepest skin in shadow at L 0.16-0.20, chroma 0.010-0.020.
SKIN_PATCHES = np.array([
    (115, 82, 68), (194, 150, 130), (241, 194, 125), (224, 172, 105), (198, 134, 66),
    (141, 85, 36), (232, 190, 172), (90, 56, 37), (226, 170, 160), (255, 219, 172),
    (170, 120, 95), (60, 38, 28),
    (45, 30, 22), (38, 26, 20), (34, 24, 18), (55, 36, 26), (66, 44, 32), (52, 38, 30),
    (72, 48, 35),
    (18, 12, 9), (19, 12, 8), (19, 14, 11), (22, 13, 8), (22, 16, 13), (25, 15, 10),
    (25, 18, 14), (26, 21, 18), (28, 20, 16)], dtype=np.float64) / 255.0

# warm colours that are not skin: sand / tan (C 0.08 at hue 70), dark olive,
# red and rust at L 0.15-0.3, and saturated oranges. A look must desaturate
# them as it does everything else (sand down to the tan floor, which it shares
# with tan skin).
WARM_NONSKIN_LCH = ((0.65, 0.08, 70.0), (0.75, 0.08, 70.0), (0.55, 0.08, 72.0),
                    (0.15, 0.025, 92.0), (0.20, 0.035, 105.0), (0.28, 0.045, 100.0),
                    (0.18, 0.04, 8.0), (0.25, 0.05, 5.0), (0.20, 0.058, 45.0),
                    (0.27, 0.08, 40.0))
WARM_NONSKIN_RGB = np.array([(255, 140, 0), (240, 110, 20), (230, 150, 40)], dtype=np.float64) / 255.0
WARM_FOLLOW_TOL = 0.12      # output chroma within 12 % of the same look without
                            # skin protection (or of the floor it promises)
BUMP_MAX = 0.15             # along L at fixed hue and C / L, the output / input
                            # chroma ratio may change by at most this much per
                            # 0.02 of L (a protection window that only opens in
                            # the shadows shows up as a bump)
EXPOSURE_MARGIN = 0.1       # stops: the base correction brightens a clip before
                            # the look (up to +0.08 on the test frames); the
                            # delivered-clipping check runs this much brighter
DELIVER_CLIP_MAX = 0.005    # fraction of frame (0.5 %) with an 8-bit code >= 254
                            # added after base, look, shoulder and the 8-bit
                            # 4:2:0 exit, against the same without the look
BROWN_COOL_MAX = 0.05       # share of grey-brown inputs (C 0.012-0.02) that may
                            # come out cool (hue 150-300 deg, chroma >= 0.004)
PRIMARY_DL_MIN = -0.12      # mean OKLab L change on saturated primaries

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
TAN_RATIO_MIN = 0.45        # tan skin: the TAN_C_FLOOR of 0.5, less LUT error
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
    OKLCh hue 20-80 deg, L 0.155-0.9, chroma >= 0.03 (>= 0.018 below L 0.35
    and >= 0.010 below L 0.2, where deep skin has little absolute chroma)."""
    lin = decode(SKIN_PATCHES)
    rgb = np.concatenate([encode(np.clip(lin * k, 0, 1)) for k in (0.6, 1.0, 1.25)])
    L, C, h = lab_to_lch(rgb_to_oklab(rgb))
    cmin = np.where(L < 0.2, 0.010, np.where(L < 0.35, 0.018, 0.03))
    return rgb[(h >= 20) & (h <= 80) & (L >= 0.155) & (L <= 0.9) & (C >= cmin)]


def _skin_like(L, C, h):
    """The part of the skin set that gets (nearly) the full chroma floor,
    skin_c >= 0.9: the rest (tan and yellow tones at hue 60-80, C > 0.09)
    reads as sand too, and follows the look's saturation like sand does."""
    return skin_weights(L, C, h)[1] >= 0.9


def _tan(L, C, h):
    """The rest of the skin set: tan and golden skin (hue 59-76) that gets the
    partial floor TAN_C_FLOOR."""
    return ~_skin_like(L, C, h)


def _warm_nonskin():
    lch = np.array(WARM_NONSKIN_LCH)
    rgb = oklab_to_rgb(lch_to_lab(lch[:, 0], lch[:, 1], lch[:, 2]))
    return np.concatenate([np.clip(rgb, 0, 1), WARM_NONSKIN_RGB])


def _brown_grid():
    """Grey-brown rock and earth in shade: hue 40-100, chroma 0.012-0.02,
    L 0.25-0.55 (the shadow tint's range; above it the highlight tint, which
    a cool look applies on purpose, takes over)."""
    L, C, h = np.meshgrid(np.linspace(0.25, 0.55, 7), np.linspace(0.012, 0.02, 3),
                          np.linspace(40, 100, 7), indexing="ij")
    return np.clip(oklab_to_rgb(lch_to_lab(L.ravel(), C.ravel(), h.ravel())), 0, 1)


def _bump_sweeps():
    """Lightness sweeps at fixed hue and chroma relative to L: hue every 10
    deg, C / L 0.06-0.2, L 0.15-0.61 in steps of 0.02. Returns (rgb, C_in,
    in_gamut), each shaped (n_sweeps, n_L[, 3]). They start where skin
    protection is full (L 0.145): below it, toward black, it fades out on
    purpose, by up to 0.2 of the ratio per step at L 0.12-0.14."""
    Ls = np.arange(0.15, 0.6101, 0.02)
    h, r, L = np.meshgrid(np.arange(0.0, 360.0, 10.0), (0.06, 0.10, 0.15, 0.20), Ls, indexing="ij")
    rgb = oklab_to_rgb(lch_to_lab(L, r * L, h)).reshape(-1, len(Ls), 3)
    ok = (rgb.min(axis=-1) >= 0.0) & (rgb.max(axis=-1) <= 1.0)
    return np.clip(rgb, 0.0, 1.0), (r * L).reshape(-1, len(Ls)), ok


def _bump(out, sweeps) -> float:
    """Largest change of output / input chroma between neighbouring L steps;
    `out` is the graded `sweeps` rgb."""
    _, cin, ok = sweeps
    _, c, _ = lab_to_lch(rgb_to_oklab(out))
    d = np.abs(np.diff(c / cin, axis=1))
    return float(np.where(ok[:, 1:] & ok[:, :-1], d, 0.0).max())


def deliver_8bit(rgb, ev: float = EXPOSURE_MARGIN, table=None) -> np.ndarray:
    """What the render delivers, as 8-bit RGB codes: the base correction at
    `ev` stops, the look (a table, or none), the highlight shoulder, then the
    16-bit block's exit to 8-bit 4:2:0 (zscale, error diffusion) and back.
    The exit is what puts a bright, coloured pixel a few codes under white
    over 254: chroma is shared by 2x2 pixels and quantised to 8 bits."""
    from . import vfx
    rgb = np.asarray(rgb, dtype=np.float64)
    rgb = rgb[:rgb.shape[0] // 2 * 2, :rgb.shape[1] // 2 * 2]
    x = np.linspace(0.0, 1.0, vfx.BASE_SIZE)
    o = np.interp(rgb, x, vfx.gain_curve(x, 2.0 ** ev)) if ev else rgb
    if table is not None:
        o = apply_table(table, o)
    o = vfx.shoulder(o)
    h, w, _ = o.shape
    q = np.clip(np.round(o * 65535.0), 0, 65535).astype("<u2")
    vf = ("setparams=color_primaries=bt709:color_trc=bt709," + vfx.EXIT_16
          + ",zscale=m=gbr:r=full:dither=none,format=gbrp")
    r = subprocess.run(["ffmpeg", "-v", "error", "-threads", "4", "-f", "rawvideo", "-pix_fmt", "gbrp16le",
                        "-s", f"{w}x{h}", "-i", "-", "-vf", vf, "-frames:v", "1",
                        "-f", "rawvideo", "-pix_fmt", "gbrp", "-"],
                       input=np.stack([q[..., 1], q[..., 2], q[..., 0]]).tobytes(),
                       capture_output=True, check=True)
    p = np.frombuffer(r.stdout, np.uint8).reshape(3, h, w)
    return np.stack([p[2], p[0], p[1]], axis=-1)


def _clip254(codes) -> np.ndarray:
    """Share of pixels with a code >= 254, on the whole frame and on its
    centre 9:16 crop (a reel's default framing; on a landscape frame the
    bright sky or snow can be most of it)."""
    h, w, _ = codes.shape
    cw = min(w, int(round(h * 9 / 16 / 2)) * 2)
    x0 = (w - cw) // 4 * 2
    hit = (codes >= 254).any(axis=-1)
    return np.array([hit.mean(), hit[:, x0:x0 + cw].mean()])


def _primaries():
    p = np.array([(1, 0, 0), (0, 1, 0), (0, 0, 1), (0, 1, 1), (1, 0, 1), (1, 1, 0)], dtype=np.float64)
    return np.concatenate([p, 0.8 * p, 0.6 * p])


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


def check(looks: list[Look], tables: dict[str, np.ndarray], frames: dict[str, np.ndarray],
          controls: dict[str, np.ndarray] | None = None) -> bool:
    """`frames` are real footage: strength and distinctness are measured on
    them only (a synthetic chart of saturated ramps and patches exaggerates
    how different two looks are). `controls` (synthetic) join the frames for
    the clipping and crushing checks."""
    controls = controls or {}
    allf = {**frames, **controls}
    grey = np.repeat(np.linspace(0, 1, 1024)[:, None], 3, axis=1)
    grey_in_L = rgb_to_oklab(grey)[:, 0]
    toe_in = np.repeat(np.arange(TOE_CODES[0], TOE_CODES[1] + 1)[:, None] / 255.0, 3, axis=1)
    skin_in = _skin_set()
    sky_in = _sky_set()
    skin_L, skin_c, skin_h = lab_to_lch(rgb_to_oklab(skin_in))
    skin_like = _skin_like(skin_L, skin_c, skin_h)
    skin_tan = _tan(skin_L, skin_c, skin_h)
    warm_in = _warm_nonskin()
    wL, wC, wh = lab_to_lch(rgb_to_oklab(warm_in))
    _, warm_sc, _, warm_tan = skin_weights(wL, wC, wh)
    bump_in = _bump_sweeps()
    deliver_clip = {k: _clip254(deliver_8bit(v)) for k, v in allf.items()}
    brown_in = _brown_grid()
    prim_in = _primaries()
    prim_L = rgb_to_oklab(prim_in)[:, 0]
    sweeps = _hue_sweeps()
    ramps = _ramps()
    frame_lab = {k: rgb_to_oklab(v) for k, v in frames.items()}
    frame_clip = {k: np.mean((v >= CLIP).any(axis=-1)) for k, v in allf.items()}
    frame_crush = {k: np.mean((v <= CRUSH_CODE).all(axis=-1)) for k, v in allf.items()}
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
        skin_ratio = float((sc / skin_c)[skin_like].min())
        tan_ratio = float((sc / skin_c)[skin_tan].min())
        # warm non-skin colours follow the look's own saturation: chroma as
        # with no skin protection at all, or the floor promised to its hue
        # (sand: the tan floor). Split tones are left out of both sides (their
        # damping on warm hues protects hue, not saturation).
        untinted = replace(lk, shadow_tint=0.0, highlight_tint=0.0)
        _, wc, _ = lab_to_lch(rgb_to_oklab(untinted.apply(warm_in)))
        _, wc_ref, _ = lab_to_lch(rgb_to_oklab(replace(untinted, skin_protect=0.0).apply(warm_in)))
        wc_ref = skin_floor(wc_ref, wC, warm_sc, warm_tan, min(1.0, lk.skin_protect / 0.5))
        warm_dev = float(np.abs(wc / np.maximum(wc_ref, 1e-6) - 1.0).max())
        # chroma ratio along L: gated on the transform, where a protection
        # window shows; the LUT adds its own error near black (chroma ~0.01
        # at L 0.15 is a few codes, a cell is 4), printed beside it
        bump = _bump(lk.apply(bump_in[0]), bump_in)
        bump_lut = _bump(apply_table(tab, bump_in[0]), bump_in)
        # grey-brown rock must not turn cool
        _, bc, bh = lab_to_lch(rgb_to_oklab(apply_table(tab, brown_in)))
        brown_cool = float(np.mean((bh >= 150) & (bh <= 300) & (bc >= 0.004)))
        # saturated primaries must not go muddy
        prim_dl = float((rgb_to_oklab(apply_table(tab, prim_in))[:, 0] - prim_L).mean())
        # toe: output code step per input code on the grey ramp (on the
        # channel that moves least), and the L slope at black of contrast + mid
        toe_step = float(np.diff(apply_table(tab, toe_in), axis=0).min() * 255.0)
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
        added, crushed, strength, delivered = [], [], [], []
        outs[lk.name] = {}
        for fk, img in allf.items():
            o = apply_table(tab, img)
            added.append(np.mean((o >= CLIP).any(axis=-1)) - frame_clip[fk])
            delivered.append(float(np.max(_clip254(deliver_8bit(img, table=tab)) - deliver_clip[fk])))
            crushed.append(np.mean((o <= CRUSH_CODE).all(axis=-1)) - frame_crush[fk])
            if fk in frames:
                olab = rgb_to_oklab(o)
                outs[lk.name][fk] = olab
                strength.append(np.linalg.norm(olab - frame_lab[fk], axis=-1).mean())
        checks = {
            "mono": mono >= -1e-5 and ramp_rev >= -1e-4,
            "jump": jump <= JUMP_MAX,
            "hue": hue_rev <= FOLD_DE_MAX,
            "tint": tint_err <= TINT_TOLERANCE and mid_c <= MID_TINT_MAX and ramp_c <= lk.tint_max,
            "skin": skin_drift <= SKIN_MAX_DRIFT and skin_ratio >= SKIN_C_RATIO_MIN and tan_ratio >= TAN_RATIO_MIN,
            "warm": warm_dev <= WARM_FOLLOW_TOL,
            "bump": bump <= BUMP_MAX,
            "brown": brown_cool <= BROWN_COOL_MAX,
            "prim": prim_dl >= PRIMARY_DL_MIN,
            "sky": SKY_HUE_RANGE[0] <= sky_lo and sky_hi <= SKY_HUE_RANGE[1],
            "clip": max(added) <= CLIP_ADDED_MAX and max(delivered) <= DELIVER_CLIP_MAX,
            "crush": max(crushed) <= CRUSH_ADDED_MAX and toe_step >= TOE_STEP_MIN,
            "strength": float(np.mean(strength)) >= DISTINCT_MIN,
        }
        ok = all(checks.values())
        ok_all &= ok
        worst = int(np.argmax(delivered))
        rows.append((lk, mid_c, q, tint_err, skin_drift, skin_ratio, tan_ratio, (sky_lo, sky_hi), max(added),
                     (delivered[worst], list(allf)[worst]), max(crushed),
                     toe_slope, toe_step, mono, ramp_rev, hue_rev, jump, float(np.mean(strength)),
                     warm_dev, (bump, bump_lut), brown_cool, prim_dl, checks, ok))

    print(f"{'look':15s} {'mood':11s} {'mid C':>6s} {'shadow a/b':>13s} {'high a/b':>13s} "
          f"{'tintErr':>7s} {'skin':>5s} {'skinC':>5s} {'tanC':>5s} {'sky hue':>9s} {'+clip%':>7s} "
          f"{'+dlv%':>6s} {'worst':>13s} {'+crush%':>7s} "
          f"{'toeL':>5s} {'toeCd':>5s} {'L-rev':>8s} {'fold dE':>7s} {'jump':>5s} {'warm':>5s} {'bump/LUT':>9s} "
          f"{'brown':>5s} {'primL':>6s} {'dE id':>6s}  result")
    for (lk, mid_c, q, te, sd, sr, tr, sk, add, dlv, cr, tsl, tst, mono, rr, hr, jp, st, wd, bp, bcool, pdl,
         checks, ok) in rows:
        bad = ",".join(k for k, v in checks.items() if not v)
        print(f"{lk.name:15s} {lk.mood:11s} {mid_c:6.4f} {q['sh'][0]:+.3f}/{q['sh'][1]:+.3f} "
              f"{q['hi'][0]:+.3f}/{q['hi'][1]:+.3f} {te:7.4f} {sd:5.2f} {sr:5.2f} {tr:5.2f} "
              f"{sk[0]:4.0f}-{sk[1]:<4.0f} {add * 100:7.3f} {dlv[0] * 100:6.2f} {dlv[1][:13]:>13s} {cr * 100:7.3f} "
              f"{tsl:5.2f} {tst:5.2f} "
              f"{min(mono, rr):8.5f} {hr:7.4f} {jp:5.2f} {wd:5.2f} {bp[0]:4.2f}/{bp[1]:4.2f} {bcool:5.2f} {pdl:+6.3f} {st:6.4f}  "
              f"{'PASS' if ok else 'FAIL ' + bad}")
    print(f"\nskinC: skin-like patches (floor {SKIN_C_FLOOR}); tanC: tan / golden skin, hue 59-76 "
          f"(floor {TAN_C_FLOOR}, min {TAN_RATIO_MIN}; above it, the look's own). +dlv%: 8-bit codes >= 254 "
          f"added after base (+{EXPOSURE_MARGIN} stop), look, shoulder and the 4:2:0 exit "
          f"(max {DELIVER_CLIP_MAX * 100:.1f} %), on the frame named. bump: chroma ratio change per 0.02 "
          f"of L at fixed hue and C / L (max {BUMP_MAX}, on the transform; then the LUT)")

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
        print(f"\nDistinctness: mean OKLab dE between looks on the {len(frames)} real frames")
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
    print(f"Strength (dE vs no look) on real frames: minimum "
          f"{min(r[17] for r in rows):.4f} (floor {DISTINCT_MIN})")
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
            p.add_argument("--frames", nargs="+", help="16-bit RGB stills of real footage (globs)")
        if name == "check":
            p.add_argument("--controls", nargs="+",
                           help="synthetic 16-bit stills (globs): clipping and crushing only")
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
        ctrl = {Path(f).stem.removeprefix("frame_"): load_frame(f) for f in _frame_paths(a.controls)}
        return 0 if check(looks, tables, imgs, ctrl) else 1
    _preview(paths, frames, a.previews)
    return 0


if __name__ == "__main__":
    sys.exit(main())
