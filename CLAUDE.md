# reelmaker — working notes

Vertical reel editor. Python orchestrates analysis and decisions; ffmpeg does
all the pixel work. See README.md for features, DEVELOPMENT.md for history.

## Layout

| Module | Responsibility |
|---|---|
| `ffutil.py` | ffmpeg/ffprobe wrappers, media discovery, probe cache |
| `analyze.py` | One streaming decode per clip → per-frame scalars, shots, scene colour |
| `beats.py` | Onset envelope → tempo → phase-locked beat grid, downbeats, sections |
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

- `blend`'s `all_opacity` weights the **first** input. An effect at strength S
  needs `all_opacity = 1 - S`.
- `blend` in screen mode must run in RGB (`format=gbrp`). In YUV it blends the
  chroma planes and the picture goes magenta.
- `xfade=transition=dissolve` is a random per-pixel dither, not a crossfade: at its
  midpoint every pixel is wholly one input or the other. Use `fade` to blend.
- `xfade` refuses inputs with different timebases; `concat` emits its own. Pin
  every shot and join with `settb=1/fps`.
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
