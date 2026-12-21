# reelmaker — working notes

Vertical reel editor. Python orchestrates analysis and decisions; ffmpeg does
all the pixel work. See README.md for features, DEVELOPMENT.md for history.

**Read DEVELOPER_GUIDE.md before changing anything.** It is the complete
reference: architecture, file formats, the render/colour pipeline, the Studio,
step-by-step recipes for extending the tool, the user's working rules, history
and open issues. Every change must update the relevant section of the guide and
its history log in the same commit. `.githooks/pre-push` refuses pushes that
change the tool without the guide; if `git config core.hooksPath` is not
`.githooks` in this clone, set it before pushing. Never use `--no-verify`.

## Layout

| Module | Responsibility |
|---|---|
| `ffutil.py` | ffmpeg/ffprobe wrappers, media discovery, probe cache |
| `analyze.py` | One streaming decode per clip → per-frame scalars, shots, scene colour |
| `beats.py` | Onset envelope → tempo octave → period/phase fitted over the whole track, downbeats, per-beat band strengths, sections |
| `compose.py` | Horizon, camera roll, 9:16 crop placement |
| `faces.py` | Haar face detection (optional; OpenCV 4.x) |
| `meta.py` | EXIF/GPS/capture time, location grouping |
| `decode.py` | HEIC and RAW → cached JPEG intermediates |
| `edit.py` | Shot selection, ordering, transitions — the actual editing decisions |
| `styles.py` | Named presets (rhythm, transitions, grade, film look) |
| `vfx.py` | Transition catalogue and filter-string builders |
| `render.py` | Builds and runs the ffmpeg filter graph |
| `captions.py` | ASS subtitle generation |
| `cli.py` | Argument parsing and orchestration |

## The rule that matters

**Measure, don't assert.** Every performance or quality claim in the README was
verified against footage with known properties. When a heuristic cannot be shown
to beat what it replaces on a control, it does not ship — two cut-detection
attempts were reverted on exactly that basis (see DEVELOPMENT.md).

Useful checks:
- `--dry-run` prints the full edit decision list without rendering
- Compare output statistics to the source at matched timestamps, not by eye —
  the overbright grade looked plausible and was clipping 39% of a frame
- Keep a synthetic control alongside real footage; they fail differently

## ffmpeg gotchas already paid for

- `blend`'s `all_opacity` depends on the mode. In `normal` it weights the
  **first** input, so an overlay at strength S needs `all_opacity = 1 - S`. In
  `screen` (and the other effect modes) it is the amount of the effect: use S.
  Getting this backwards made Glow and light leaks work in reverse.
- `blend` in screen mode must run in RGB (`format=gbrp`). In YUV it blends the
  chroma planes and the picture goes magenta.
- Auto-inserted YUV↔RGB conversions use swscale's fast path, which darkens a
  4:2:0 → gbrp → 4:2:0 round trip by ~3.5 levels on real footage. Every graph starts with
  `sws_flags=accurate_rnd+full_chroma_int;` (render.SWS_PREFIX) — keep it.
- `blend` in screen mode on **gbrp16le** with `all_opacity` < 1 lifts black: black
  screened on black came out 77/255 at 0.3 (gbrp and gbrpf32le are correct; normal mode
  is correct in 16-bit). Pre-scale the layer (colorchannelmixer) and blend at opacity 1.
- `colorlevels` in gbrpf32le does not clamp: `rimin=0.8` maps black to −4.0.
- swscale converts 8-bit to 16-bit as ×256 (white = 65280), zimg expects 65535: swscale
  in + zscale out leaves white at Y 234. The grade uses zscale at both ends
  (vfx.ENTRY_16 / EXIT_16); keep the two ends matched.
- `lut` / `lutrgb` at 16 bits take `maxval` as 65280 and clamp anything above it — even
  `lutrgb=r=val` turns white 65535 into 65280 (Y 234 again). Use lut1d, lut3d or curves,
  which keep 65535.
- zoompan and minterpolate only work in 8 bits (auto-inserted conversion to yuv420p).
  An HDR shot skips them through libplacebo's per-frame crop (`n` counts frames).
- libplacebo `apply_dolbyvision=1` on iPhone Dolby Vision 8.4 clips shifted colour
  (golden dusk cooler, blue hour turned warm); the plain HLG reading is used.
- `xfade=transition=dissolve` is a random per-pixel dither, not a crossfade: at its
  midpoint every pixel is wholly one input or the other. Use `fade` to blend.
- `xfade` refuses inputs with different timebases; `concat` emits its own. Pin
  every shot and join with `settb=1/fps`.
- `eq` and `vignette` only take 8 bits: anything 10-bit that reaches them is cut
  to 8. `eq`'s fixed-point path (gamma 1) also takes 1 code off luma and off both
  chroma planes per call; three calls leave greys ~6 codes green. The grade is a
  generated 3D LUT inside the 16-bit block instead (vfx.grade_filters); it keeps
  eq's luma rounding (vfx.EQ_LUMA_ROUNDING) so brightness did not move, but scales
  chroma exactly, so greys stay neutral (cube v2, vfx.GRADE_VERSION).
- `lut3d` tetrahedral's x86 SIMD path misreads frames whose rows are tightly
  packed (rawvideo from a pipe) when the width is not a multiple of 8: the first
  8 - w%8 pixels of every row come out up to 24 codes wrong. Frames from any
  filter are padded, so renders are fine — but a test that pipes raw frames
  straight into lut3d must put a filter (e.g. `hflip,hflip`) in front.
- `crop` in ffmpeg 8 has no `eval` option — x/y expressions are per-frame already.
- `zoompan` needs `d=1` plus a matching `fps` to pass frames through 1:1.
- Composition zoom is for converting landscape to 9:16. On native vertical
  footage it only throws pixels away.

## Conventions

- Tonal effects scale to each shot's own brightness, applied **per segment**, not
  after the concat — one setting cannot serve a dark and a bright shot.
- Optional dependencies degrade gracefully: missing decoder → skip that file with
  an install hint, never a crash.
- Filter graphs go through `-filter_complex_script` (Windows command length).
- Never commit media. `.gitignore` covers it.
