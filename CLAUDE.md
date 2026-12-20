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

- `blend`'s `all_opacity` depends on the mode. In `normal` it weights the
  **first** input, so an overlay at strength S needs `all_opacity = 1 - S`. In
  `screen` (and the other effect modes) it is the amount of the effect: use S.
  Getting this backwards made Glow and light leaks work in reverse.
- `blend` in screen mode must run in RGB (`format=gbrp`). In YUV it blends the
  chroma planes and the picture goes magenta.
- Auto-inserted YUV↔RGB conversions use swscale's fast path, which darkens a
  4:2:0 → gbrp → 4:2:0 round trip by ~3.5 levels on real footage. Every graph starts with
  `sws_flags=accurate_rnd+full_chroma_int;` (render.SWS_PREFIX) — keep it.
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
