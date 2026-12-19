# Generated creative looks

Each `.json` file here is one look, written as numbers, not pixels.
`reelmaker/lookgen.py` turns a recipe into a colour transform in OKLab/OKLCh
and bakes it into a `.cube` 3D LUT for ffmpeg's `lut3d` (tetrahedral, applied
in `gbrp16le`). The `.cube` files are a cache and are **not** committed: a
65-point cube is about 7 MB of text.

```
python -m reelmaker.lookgen bake [--size 33|65] [--out DIR] [--force]
python -m reelmaker.lookgen check --size 65 --frames "path/frame_*.png"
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
| `warm_earth` | Warm Earth | teal-orange | Amber highlights over cool slate shadows; olive greens, rich browns and rock |
| `bleach_lite` | Bleach Bypass Lite | moody | Silvery: hard contrast, low saturation, slightly cool shadows |
| `documentary` | Himalayan Documentary | moody | Earthy: muted, slightly warm, olive greens, restrained blues |
| `faded_matte` | Faded Matte | moody | Faded print: milky lifted blacks with a blue cast, creamy highlights |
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
| `density` | subtractive density: rich colours get darker |
| `shadow_hue`/`shadow_tint`, `highlight_hue`/`highlight_tint` | split toning (OKLCh hue in degrees, OKLab chroma); zero at black, mid-grey and white. The shadow tint also fades with input lightness and is capped at 0.018 on low-chroma input (greys, grey-brown rock) |
| `bands` | hue-selective moves: `hue`, `width` (half-width, degrees), `shift` (degrees), `sat` (multiplier), `light` (L change for a rich colour) |
| `skin_protect`, `sky_protect` | 0-1, how strongly skin and blue sky are protected |
| `tint_max` | acceptance: largest neutral-ramp chroma this look intends |

Keep `abs(shift) < 0.6 * width` or the band folds hues over; `check` catches it.

## Acceptance checks (`check`)

Measured on the baked LUT (numpy tetrahedral interpolation, which matches
ffmpeg `lut3d` to 0.004 of an 8-bit code on a 1920x1080 frame) and on
synthetic controls:

- **Neutral ramp**: mid-grey chroma <= 0.006; realised tint within 0.02 of the
  intended split tone; never more than `tint_max`.
- **Skin**: 19 skin tones, including deep skin at OKLab L 0.2-0.33, at 3
  exposures (the patches that still read as skin, L >= 0.2): hue drift
  <= 5 deg and output chroma >= 0.7 of the input's.
- **Sky**: 9 blue-sky tones at 3 exposures stay within OKLCh hue 228-290 (not
  cyan-green, not purple).
- **Clipping**: share of pixels with any channel >= 0.999 on the test frames
  rises by at most 0.01 % of the frame over the ungraded frame.
- **Crushing**: share of pixels with every channel <= 2/255 rises by at most
  0.05 % of any test frame; on a grey ramp every input code from 4 to 32 moves
  the output by at least 0.5 of a code.
- **Smoothness**: OKLab L never falls along 72 black-to-colour and
  colour-to-white ramps or the grey ramp; along hue sweeps the hue never runs
  backwards by more than 0.002 OKLab (counted where the output has visible
  chroma); no step along a ramp or sweep is more than 6x the median step.
- **Distinctness**: mean OKLab dE on the test frames >= 0.03 between every
  pair of looks and between each look and no look (0.02 let pairs through
  that users called "the same", and Faded Matte measured 0.017 from no look).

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
