# Generated creative looks

Each `.json` file here is one look, written as numbers, not pixels.
`reelmaker/lookgen.py` turns a recipe into a colour transform in OKLab/OKLCh
and bakes it into a `.cube` 3D LUT for ffmpeg's `lut3d` (tetrahedral, applied
in `gbrp16le`). The `.cube` files are a cache and are **not** committed: a
65-point cube is about 7 MB of text.

```
python -m reelmaker.lookgen bake [--size 33|65] [--out DIR] [--force]
python -m reelmaker.lookgen check --size 65 --frames "path/frame_*.png" --controls "path/synthetic_*.png"
python -m reelmaker.lookgen preview --size 65 --frames "path/frame_*.png" --previews DIR
```

`bake` writes to `~/.cache/reelmaker/looks/<size>/` by default and skips a look
whose cube is current. The cube header carries a hash of the recipe **and** of
`lookgen.py`, so any change to either re-bakes. From code, use
`lookgen.cube_path(name, size)`, which bakes on first use.

Input and output are Rec.709 display-referred RGB, full range. The looks
assume the picture has already been through the automatic per-clip base
correction (exposure, white balance); a LUT cannot adapt per clip.

## The looks

| Recipe | Title | Mood | What it does |
|---|---|---|---|
| `blockbuster` | Blockbuster | teal-orange | Dense: deep teal shadows, warm highlights, greens to teal, warm tones to orange, skies kept blue |
| `commercial` | Clean Commercial | teal-orange | Bright ad look: airy mids, gentle teal-peach split, clean skies, flattering skin |
| `sunset_teal` | Sunset Teal | teal-orange | Warm sunset glow over teal shadows; yellows and reds pulled to orange |
| `warm_earth` | Warm Earth | teal-orange | Amber highlights over cool slate shadows, soft contrast; olive greens, rich browns and rock |
| `bleach_lite` | Bleach Bypass Lite | moody | Silvery: hard contrast, low saturation, slightly cool shadows |
| `documentary` | Himalayan Documentary | moody | Earthy: muted, slightly warm, olive greens, restrained blues |
| `faded_matte` | Faded Matte | moody | Faded print: low contrast, milky lifted blacks, blue-cast shadows, creamy highlights |
| `nordic` | Nordic Muted | moody | Cool and quiet: low saturation, cool shadows, matte blacks |
| `overcast_steel` | Overcast Steel | moody | Dark steel blue-grey: muted warms, cool highlights and shadows |
| `clean_pop` | Clean Pop | vivid | Punchy and neutral: strong contrast, rich colour, no tint |
| `glacier` | Glacier Blue | vivid | Deep blue skies and glacier turquoise, crisp and cool, warms kept |
| `slide_rich` | Rich Slide | vivid | Dense slide-film colour: deep reds and greens, firm blacks |
| `travel_vivid` | Travel Vivid | vivid | Bright and airy in golden light: lively yellow-greens and skies, warm highlights (absorbed Golden Vivid, which sat 0.021 dE from it) |

## Recipe fields

All optional except `name`, `title`, `mood` (`teal-orange`, `moody`, `vivid`).
OKLab units: L runs 0-1, chroma of a rich colour is about 0.1-0.2, a just
noticeable difference is about 0.01-0.02.

| Field | Meaning |
|---|---|
| `contrast` | S-curve about mid-grey on OKLab L (0 = none); slope 1 at black, so it never crushes the lowest codes |
| `mid` | moves mid-grey L (negative = darker, moodier); fades out toward black and white |
| `lift`, `dim` | matte toe lift and highlight pull-down (fade) |
| `saturation`, `vibrance` | global chroma; extra chroma for muted colours only |
| `shadow_desat`, `highlight_desat` | less chroma in deep shadows / near white |
| `density` | subtractive density: rich colours get darker (by at most ~0.07 L) |
| `shadow_hue`/`shadow_tint`, `highlight_hue`/`highlight_tint` | split toning (OKLCh hue in degrees, OKLab chroma); zero at black (also under a lifted toe), mid-grey and white. The shadow tint comes in over input codes 0-51, fades with input lightness, is capped at 0.018 on low-chroma input and, where it opposes the input hue, at 0.5 x that chroma + 0.006 (grey-brown rock greys, it does not turn teal) |
| `bands` | hue-selective moves: `hue`, `width` (half-width, degrees), `shift` (degrees), `sat` (multiplier), `light` (L change for a rich colour) |
| `skin_protect`, `sky_protect` | 0-1, how strongly skin and blue sky are protected. Hue, tints and tone are protected over all skin hues (about 0-110 deg); saturation only on skin-like colour (rosy to golden, hue 28-52 deg, C/L 0.05-0.25, chroma < 0.10; below L 0.2 also hue 18-62 at deep skin's C/L 0.05-0.11), which keeps >= 0.8 of its chroma. Tan and golden skin (hue 60-76), and sand with it, keeps >= 0.5 and otherwise follows the look; tents, oranges and dark olive, brown and red follow the look |
| `tint_max` | acceptance: largest neutral-ramp chroma this look intends |

Keep `abs(shift) < 0.6 * width` or the band folds hues over; `check` catches it.

## Acceptance checks (`check`)

Measured on the baked LUT (numpy tetrahedral interpolation, which matches
ffmpeg `lut3d` to 0.004 of an 8-bit code on a 1920x1080 frame), on the test
frames and on synthetic controls. `--frames` are real footage; `--controls`
are synthetic charts, used for clipping and crushing only.

- **Neutral ramp**: mid-grey chroma <= 0.006; realised tint within 0.02 of the
  intended split tone; never more than `tint_max`.
- **Skin**: 28 skin tones, including deep skin down to OKLab L 0.16 (chroma
  0.010-0.02), at 3 exposures (the patches that still read as skin, L >=
  0.155): hue drift <= 5 deg on all; output chroma >= 0.7 of the input's on
  the skin-like ones (58 of 70). The other 12, tan and golden tones at hue
  59-76, share their colour with sand: they get a floor of 0.5 and follow the
  look above it; their lowest ratio is printed per look (`tanC`) and must be
  >= 0.45.
- **Warm non-skin**: sand (chroma 0.08 at hue 70-72), dark olive, red and rust
  at L 0.15-0.3 and three saturated oranges keep the chroma the look gives them
  without skin protection (sand: or the tan floor), within 12 %: a
  desaturating look desaturates them too.
- **No shadow bump**: along L 0.15-0.61 at fixed hue (every 10 deg) and C/L
  (0.06-0.2), the output/input chroma ratio changes by at most 0.15 per 0.02
  of L (on the transform; the LUT's own figure, which adds its error near
  black, is printed beside it). A protection window that only opens in the
  shadows showed as 0.34-0.42 under the desaturating looks.
- **Grey-brown rock**: at most 5 % of a grid of grey-browns (hue 40-100,
  chroma 0.012-0.02, L 0.25-0.55) come out cool (hue 150-300, chroma >= 0.004).
- **Primaries**: mean OKLab L change on the six saturated primaries at three
  levels >= -0.12 (Rich Slide took -0.16).
- **Sky**: 9 blue-sky tones at 3 exposures stay within OKLCh hue 228-290 (not
  cyan-green, not purple).
- **Clipping**: share of pixels with any channel >= 0.999 rises by at most
  0.01 % of any frame or control over the ungraded one (the LUT alone). And as
  delivered: after the base correction at +0.1 stop (the test clips get up to
  +0.08), the look, the highlight shoulder and the 8-bit 4:2:0 exit, pixels
  with a code >= 254 rise by at most 0.5 % of the frame or of its centre 9:16
  crop. The exit shares chroma between 2x2 pixels and quantises it, so a
  bright, coloured pixel a few codes under white comes back at 254-255: Sunset
  Teal, Travel Vivid and Clean Pop added 0.6-1.2 % that way while passing the
  LUT-only check.
- **Crushing**: share of pixels with every channel <= 2/255 rises by at most
  0.05 % of any frame or control; on a grey ramp every input code from 4 to 32
  moves **every** channel of the output by at least 0.5 of a code.
- **Smoothness**: OKLab L never falls along 72 black-to-colour and
  colour-to-white ramps or the grey ramp; along hue sweeps the hue never runs
  backwards by more than 0.002 OKLab (counted where the output has visible
  chroma); no step along a ramp or sweep is more than 6x the median step.
- **Strength and distinctness**: mean OKLab dE on the real frames >= 0.03
  between every pair of looks and between each look and no look. Synthetic
  frames are left out: averaged in, they carried Faded Matte (0.028 on real
  frames) and five pairs (down to 0.027) over the floor.

Deliberately broken control recipes (a folding hue band, no skin protection,
no sky protection, an over-tinted neutral, a 3-degree spike band, no gamut
shoulder or guard) each fail the check meant to catch them.

## Licence and credits

Recipes and generator: MIT, same as the rest of reelmaker (see `LICENSE`).
No third-party LUT data is used or copied.

- OKLab colour space: Bjorn Ottosson, https://bottosson.github.io/posts/oklab/
  (public domain / MIT). The matrices in `lookgen.py` are his.
- The idea of a soft, hue-preserving highlight shoulder comes from the Khronos
  PBR Neutral tone mapper as implemented in Google Filament
  (`filament/src/ToneMapper.cpp`, Apache-2.0). Our shoulder is a different
  formula; no code was copied.
