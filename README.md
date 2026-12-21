# reelmaker

Turn a folder of clips and photos into an edited 1080×1920 Instagram reel: beat-matched
cuts, composition-aware vertical reframing, horizon levelling, Ken Burns on stills,
per-scene colour grading and burned-in captions.

Built for travel and photography reels. No cloud services, no API keys, nothing leaves
the machine — your GPS coordinates included.

```powershell
python -m reelmaker ./trip -m track.mp3 -o reel.mp4
```

```powershell
python -m reelmaker ./trip -m track.mp3 --order chronological --style cinematic --hook "3 days in Japan"
```

## What it actually does

**1. Analyses every clip and photo** in one streaming decode. ffmpeg writes small RGB
frames to a pipe and only per-frame scalars are kept, so memory stays flat however long
the footage is. From that single pass it derives:

- *focus* (Laplacian energy) — soft or out-of-focus footage scores low
- *exposure* — mean luma, blown highlights, crushed blacks, contrast
- *motion* on a bell curve — dead-still is boring, violent movement is unusable
- *stability* — penalises shaky handheld
- *shot boundaries* — diff spikes against a local baseline, so a fast pan is not
  mistaken for a cut
- *subject position* — detail and movement energy collapsed to column/row profiles
- *faces* — Haar cascades, used to anchor framing when someone is in shot
- *horizon and camera roll* — the strongest horizontal edge, measured separately in the
  left and right thirds to get the tilt angle
- *scene light* — warm/cool balance, brightness and saturation, classified as golden
  hour, blue hour, overcast, daylight or night

**2. Analyses the music** — spectral-flux onset envelope, the tempo's octave by autocorrelation,
then the exact period and phase fitted over the whole track (one grid, one per stretch when the
song changes tempo, a beat tracker where it speeds up or slows down), bar downbeats from which band
leads the accents and from section changes, per-beat kick/snare/hat strengths and how sure the grid is.

**3. Builds an edit decision list** — slots along the beat grid per the style's rhythm,
the strongest window placed first as the hook, slow motion on the heaviest beats, and
variety constraints so no two adjacent shots come from one file.

**4. Renders** one ffmpeg filter graph: level the horizon → composition-aware 9:16 crop →
supersample → `zoompan` punch-in → per-scene grade → transition → concat → style grade →
captions → H.264/AAC, loudness-normalised toward −14 LUFS.

## Travel features

| Feature | How it works |
|---|---|
| Chronological story order | `--order chronological` orders the reel as a journey. Locations get slots in visit order, proportional to how much footage each has, and a slot may only ever fall *forward* to a later location — never back |
| Location grouping | From your subfolder names (`01_tokyo/` → "Tokyo"), else GPS clusters from EXIF, else time gaps (`--place-gap-hours`). Override with `--places "Tokyo,Kyoto,Osaka"` |
| Location title cards | A card that slides up as each new location starts. On by default when there is more than one location; `--no-place-cards` to suppress |
| Whip-pan on location change | Directional blur on the first shot of a new location, hard cuts within a location — so the structure reads at a glance |
| Per-scene colour grading | Each shot is graded for the light it was shot in — golden hour warmed, blue hour deepened, overcast given contrast and saturation — under the style's own grade. `--no-scene-grade` to disable |
| Photos as first-class input | JPEG/PNG/WebP/TIFF **and HEIC/HEIF/AVIF and camera RAW** are edited alongside video with Ken Burns moves (zoom plus directional drift) timed to the beat, ordered by EXIF capture time |

## Stabilisation

Off by default, and chosen per clip — stabilising crops in to hide the edges it
shifts away, so it always costs some frame, and a deliberate pan or a locked-off
shot is only made worse by it.

```powershell
python -m reelmaker ./clips -m track.mp3 --stabilise IMG_4508
python -m reelmaker ./clips -m track.mp3 --stabilise "IMG_45*.MOV,DJI_*"
python -m reelmaker ./clips -m track.mp3 --stabilise all
```

Patterns match the file name, as a glob if they look like one, otherwise as a
case-insensitive substring. A pattern that matches nothing warns rather than
failing silently.

Uses libvidstab's two passes — `vidstabdetect` measures the camera path,
`vidstabtransform` applies a smoothed one — writing a stabilised intermediate
that is cached by path and settings. Stabilisation runs *before* analysis, so
the analyser sees the same picture the renderer will. Bit depth and colour tags
are preserved, so HDR still reaches the tone mapper.

Measured on footage with synthetic shake of known amplitude: **52% of the added
motion removed**. Tuning knobs: `--stabilise-shakiness` (1–10, default 8),
`--stabilise-smoothing` (default 30; past ~30 it stopped helping in testing) and
`--stabilise-zoom` if edges still show.

Two things it is not: it has no idea which of your clips need it — that is your
call — and it is not a gimbal. It smooths a hand-held path, it does not invent
one.

## HDR footage

Phones shoot HLG by default, and a lot of recent footage is 10-bit BT.2020.

Left unconverted, the HDR transfer curve is read as if it were SDR gamma and the
BT.2020 primaries as if they were BT.709. The result is pale and badly
desaturated — on real footage here, measured saturation was **0.19 against a
correct 0.31**, and a blue sky rendered as flat white.

PQ and HLG inputs are now detected from their stream metadata and tone mapped to
BT.709 SDR before anything measures or grades them, so the analyser and the
renderer agree on what the picture looks like. Output is tagged `bt709` properly
(the `-color_*` flags alone do not reach the H.264 VUI, so x264 is told directly).

- `--tonemap auto` (default) — libplacebo on the GPU: `spline` curve, fixed peak,
  Dolby Vision metadata ignored. Where no Vulkan device works it falls back by itself
  to zscale + `hable` (HLG linearised at 140 nits reference white, tonemap peak set to
  1000/140 to match).
- `--tonemap hable` / `mobius` / `reinhard` — force the CPU path with that curve
- `--tonemap none` — disable

How `auto` was chosen, on three iPhone HLG clips (Dolby Vision 8.4: daylight, golden
dusk, night): `bt.2390` clipped 13.5% of the daylight frame, `spline` 0.07%. Applying the
Dolby Vision metadata cooled the golden dusk (log2 R/B +0.245 → +0.193) and turned the
blue-hour clip warm (−0.158 → +0.235), so it is ignored, as every other player does.
Dynamic peak detection darkened each scene by a different amount; contrast recovery
ringed at edges (0.4–1.9% of pixels overshot). The fallback's `hable` lands within about
0.2 stop of the GPU curve; `mobius` was 0.3 stop brighter and clipped more.

An HDR clip now stays at 10 bits until it is graded. zoompan and minterpolate only work in
8 bits, so where libplacebo works it does the tone map, zoom, pan and scale in one pass
(measured: the Y plane entering the grade has 10-bit steps, 401 levels in a test sky
against 108 before; framing matches the zoompan path to a pixel, scale exactly). Two
cases still pass through 8 bits: optical-flow slow motion (minterpolate), and the CPU
fallback (zoompan).

SDR footage is left completely alone.

## HEIC and RAW

iPhone HEIC and camera RAW are read directly — no converting your library first.

ffmpeg cannot decode either, so they are decoded in Python (`pillow-heif` / `rawpy`,
i.e. libraw) and written out as a high-quality JPEG intermediate that the rest of the
pipeline treats as an ordinary photo. Conversions are cached on disk by path + size +
mtime, so the first run pays the cost and later runs are instant.

- 27 RAW extensions: `.dng .cr2 .cr3 .nef .arw .raf .orf .rw2 .pef .srw` and the rest
- HEIF family: `.heic .heif .hif .avif`
- **Metadata is always read from the original file**, never the converted copy, so EXIF
  capture time and GPS survive — which is what `--order chronological` and GPS-based
  location grouping run on
- iPhone orientation tags are honoured
- RAW is developed with the camera's own white balance and **the exposure as shot**
  (`no_auto_bright`). That is deliberate: auto-brightening flattens every scene to the
  same mid-grey and would make the golden/blue/night classifier meaningless.
  `--raw-auto-bright` and `--raw-auto-wb` if you want libraw's automatic behaviour
- `--raw-max-edge` (default 4096) caps the converted size; plenty for a 1080×1920 crop
  and far faster than developing at full sensor resolution

Both decoders are optional. Without them those files are skipped with a one-line install
hint and everything else still works.

## Draft previews

Auditioning a style or a LUT shouldn't cost a full render.

```powershell
python -m reelmaker ./trip -m track.mp3 --style cinematic --lut mylook.cube --preview
```

Writes `reel_preview.mp4` at 540x960 — **never overwriting a finished render**. Use
`--preview-height 640` for a faster, rougher pass.

What a draft keeps, because it is what you are judging:

- the grade, LUT, film look, light leaks and sky replacement — **measured within
  0.4/255 of the full render**
- every edit decision: shot choice, cut timing, transitions, zooms, captions
- the exact running time

What it gives up:

- sharpness and encode quality (no supersampling, bilinear scaling, `ultrafast`, CRF 30)
- **smooth slow motion** — optical-flow interpolation is off, so slow-motion shots judder
  in a draft and not in the final

Effects measured in pixels (blur radii, shake, channel shifts) are scaled by the output
height, so a half-size draft shows the same *proportions* of blur and glow, not half of them.

| | 10s reel, analysis cached |
|---|---|
| full 1080x1920 | 23.4s |
| draft 540x960 | 9.2s (2.5x faster) |
| draft 360x640 | 6.3s (3.7x faster) |

The first run on a folder also pays for clip analysis, which a draft cannot speed up —
it is the same work either way. That result is cached, so iterating on looks is as fast
as the table above. `--dry-run` is still the quickest way to judge the *edit* alone.

## Effects

### Transitions

54 blended transitions (ffmpeg `xfade`) plus 6 head effects. `--list-transitions` prints them.

Each style draws from its own pool: `cinematic` dissolves and fades to black, `punchy`
punches in with `zoomin`/`pixelize`, `hype` slices and glitches. A blend needs the two
shots to overlap, so each lends half the transition's length from its own spare frames —
**the cut itself stays exactly on its beat**, and shot selection now prefers shots with
frames to spare. Where neither shot has any, the transition shortens, and falls back to a
hard cut rather than drifting off the beat.

- `cut` · `flash` (white) · `dip` (black) · `whip` (directional blur) · `glitch`
  (RGB split + digital noise) · `shutter`
- `--no-transitions` for hard cuts only

### Motion

- **Optical-flow slow motion** (`minterpolate`) — stretching timestamps alone shows each
  frame several times, which judders on exactly the beat you most want to land. Measured:
  **0 duplicate frames in 431**. It is slow to render; `--no-smooth-slowmo` to skip it.
- **Motion blur** on sped-up shots (`tmix`), so a 1.5× shot blurs like it really moved
  that fast. `--no-motion-blur` to disable.
- **Speed ramps** — speed changes *within* a shot: fast into a beat, slow motion from
  the hit. The shot keeps its exact length and cut points; only how much source it
  uses changes. Three shapes: `smash` (fast, then slow from the hit), `bounce` (fast,
  slow on the hit, fast out of it) and `rush` (real time, then accelerate into the
  cut). `--ramps N` places N automatically: shots of 1.4 s or more, with movement,
  hit on the strongest beat inside them, a drop first. `hype` uses 3 and `punchy` 1;
  the others none. In a shot list, `ramp=bounce@0.9` puts one exactly. Measured on a
  control whose every frame shows its own frame number: every output frame within
  one source frame of the planned curve, and the reel's length unchanged.
- **Beat punch-ins** — a zoom pulse that lands on the beat and eases out in about
  0.3 s: small on downbeats, large with a brief flash on a drop. `--punch
  off|light|on|heavy` (`hype` heavy, `punchy` on, the others off). They ride on each
  shot's supersampled zoom, so they stay sharp. Measured on a grid control: every
  pulse peaks on the first frame at or after its beat, back to rest within 0.3 s.

Drops are found as a loudness rise of at least 4 dB over the bar before and 3 dB over
the four bars before, with a harder attack. Both are needed: a breakdown breathes
with one-bar gaps, and the bar after each gap passes the first test alone. On two
tracks with known structure it found exactly the real drop on each, and none of the
breakdown gaps or quiet onset blips.

### Colour pipeline

Each shot is graded in 16-bit RGB between one zscale conversion in and one out
(error-diffusion dither on the way out), in this order:

0. **Grade** — the shot's automatic grade and the look's saturation, warmth, contrast and
   brightness, as one generated 3D LUT that reproduces the `eq` and `colorbalance` filters
   they used to be (eq only takes 8 bits, so every HDR shot was cut to 8 bits before its
   grade: the sky of an HDR shot entered the block with 114 levels, one per 8-bit step, and
   now enters with ~3.6x as many). Sharpening runs just before the block (it keeps 10 bits),
   the vignette just after it (8 bits only). Old vs new on three clips and the control:
   mean RGB within 0.7 codes, luma percentiles within 0.8. The LUT keeps eq's luma
   rounding but not its chroma rounding, which took a code off Cb and Cr per call and left
   greys green: on the control's grey ramp G − (R+B)/2 went from +6.8 to 0.0 codes, on
   overcast snow from +9.9 to +1.6, with luma p1/p50/p99 unchanged (within 0.34).
1. **Base correction** — exposure, as one linear-light gain per clip, so clips meet the
   look from a matched base. Measured once per clip in the analysis: the log-average
   luma (clipped and near-black pixels left out) against a target taken from well exposed
   daylight iPhone footage (0.25 linear), raised up to 0.3 stop for high-key scenes
   (snow), with a 0.1-stop dead band, ±0.5 stop at most, and never brightening past a
   P99.5 luma of 0.95. Blue hour and night are never lifted; golden hour moves at most
   ±0.25 stop. White stays white (the gain eases off above 0.75 linear), so it cannot clip.
   On the test reel the spread of daylight clips fell from 0.123 to 0.090 stop and an HDR
   clip's gap to the SDR ones from −0.32 to −0.23 stop; known shifts of −0.6..+0.3 stop
   were brought back to a mean error of 0.13–0.24 stop (0.30 uncorrected).
   Off for the reel with `--look '{"base": false}'`, per shot with `base=off`; hand nudges
   per shot: `exposure=+0.3` (stops) and `warmth=+0.1` (log2 of the red/blue ratio).
   **Automatic white balance is not done**: every estimator tried (Shades-of-Grey p=5,
   Grey-Edge, bright pixels, grey pixels) read 8–14% casts into correctly balanced iPhone
   clips — skies and water — which is more than the 10% test cast it was meant to remove.
2. **Film look** — the LUT, at its strength.
3. **Highlight shoulder** — as a pixel's brightest channel passes 0.875, its chroma eases off
   (OKLab, at constant lightness) and one gain puts back its display luminance, so skies run
   into white instead of hitting a one-channel clip. Hue and luminance are kept, white stays
   1.0 and nothing below the knee changes. On saturated ramps (R, G, B, C, M, Y, 0.5 → 1.0)
   the output never gets darker as the input gets brighter and hue drifts ≤ 0.16°; on real
   frames the clipped pixels go and the worst pixel's luminance moves 0.1%. The version
   before it mixed toward the encoded luma: a bright red, blue or magenta lost 63–77% of its
   luminance at full level and darkened as it brightened. Off with
   `--look '{"highlights": false}'`, or per LUT (see Colour LUTs).
4. **Halation and bloom** — see below.

A 16-bit deband before the look was tried and left out: it cut banding on a synthetic
gradient by 63%, but on real skies (checked against the HDR clips' own 10-bit signal) it
made the 8-bit result further from the truth (0.07 → 0.29 codes), because camera noise
already dithers them and deband smooths real cloud gradients.

### Film look

Per style, scaled by `--film-look` (0 = off):

- **halation** — film's red glow around the brightest areas: a tight orange halo and a
  wider red one, mostly where the surroundings are dark (16-bit, at the output size)
- **bloom** — the untinted, wider glow of glass, on `cinematic`
- **grain** — temporal film grain
- **chromatic fringing** — a whisper of lateral aberration

Halation and bloom have their own strengths in `--look`, which apply with the other filters
off too (this is how the Studio sets them): `{"halation": {"on": true, "value": 0.5},
"bloom": {"on": true, "value": 0.3}}`, 0–1.5. Both back off on very high-key clips
(highlight share above 0.35, down to 40%); undamped at 0.5 they added 0.02–0.5 codes of
mean luma to snow and overcast scenes, so snow fields do not turn into haze.

### Colour LUTs

```powershell
python -m reelmaker ./trip -m track.mp3 --lut mylook.cube --lut-strength 0.7
```

Any `.cube` LUT, at any strength. Five film looks ship with reelmaker in
`reelmaker/luts/` (Velvia, Kodachrome, Astia, Provia, Portra; MIT, from t3mujinpack, with
measurements in that folder's README); the Studio's Look console offers them as "Film look", for the whole reel or per clip.
A film emulation that rolls off its own highlights can turn the highlight shoulder off with a
sidecar beside it (`mylook.json` next to `mylook.cube`) holding `{"shoulder": false}`; it
applies when the LUT runs at strength 0.5 or more. After two spektrafilm LUTs (Portra 400 and
Velvia 100 printed) on snow frames and the control, nothing clipped with the shoulder off
(also at strength 0.5 and 0.7), and the shoulder added no highlight separation (distinct
16-bit luma levels above 0.85 within ±0.1%, their spread 0–2% lower with it); it only took
15–40% more chroma out of the film's highlights. The bundled LUTs keep it: Portra 400 clips
15% of an HDR frame without it, 0% with it.
The Studio's Post console keeps what goes on Instagram (hook text, caption versions, at most
5 hashtags, location, alt text) with Copy buttons; its hook text, when switched on, is burned
into the opening as `--hook` (emoji are dropped: the caption font has none).
The Studio has no other filters: its builds render with the look filters and automatic
grade off (motion blur, HDR-to-SDR conversion and the colour pipeline's base correction
and highlight shoulder still apply; halation and bloom when the look sets them). If you already grade your photography, this is how the
reel comes out matching your stills — no amount of auto-grading will guess your look.

### Light leaks

`--light-leaks 0.3` screens a drifting warm wash over the reel. The movement comes from
panning a pre-rendered texture rather than a per-pixel expression, which would be far too
slow at 1080×1920.

### Sky replacement

```powershell
python -m reelmaker ./trip -m track.mp3 --sky sunset.jpg
```

Uses the horizon the tool already detects and levels, so a flat grey sky becomes a
dramatic one with a feathered edge along the horizon. Only runs where horizon confidence
clears `--sky-min-conf` and the horizon is actually in frame.

**This is a straight-line mask.** It looks right on clean horizons — sea, desert, open
plains — and will cut through mountains, treelines and skylines. It is not segmentation.

### Motion-tracked text

```powershell
python -m reelmaker ./trip -m track.mp3 --track-text "Kinkaku-ji" --track-shot 2
```

Pins text to a feature in the shot, tracked with Lucas-Kanade optical flow and smoothed so
it does not vibrate. Tracking runs on the *finished* reel, so the reel is rendered twice.

### Seamless loop

`--loop` dissolves the ending back into the opening frames. The appended shot is exactly
as long as the transition that consumes it, so **the running time does not change**.

## Exact shot lists

The planner chooses shots well, but sometimes you know exactly what you want:
this splash from 5.0 s for two seconds, then the gate with the sign in frame.
`--shots` plays a hand-written list instead of choosing:

```
# file          in     dur   options
IMG_9543.MOV    5.0    2.0             # river crossing
VNTN2886.MP4    11.5   1.0   x=0.55    # crop centred on the rider
IMG_9261.MOV    1.3    1.0   zoom=off  # hold still so the sign stays in frame
IMG_9285.heic   1.0    2.0             # photos get Ken Burns as usual
```

`in` and `dur` are seconds (source and timeline). Options: `speed=`, `x=` (crop
centre, 0-1 across the source), `scale=` (frame zoom, 1-4: crop that much tighter) and `y=` (crop centre
down the source; with either, the crop is placed exactly and not levelled), `zoom=on|off`, `ramp=smash|bounce|rush[@seconds]`
(see [Motion](#motion); without `@` the hit is put on a beat), `trans=` (transition
into the shot), `reverse=on` (the same footage played backwards, from the out-point
down to the in-point; push-in and blends still run as planned; not with a ramp). `lut=off` keeps the
reel's `--lut` film look off one shot (the LUT otherwise applies even where `fx=off`), and
`lut=portra_400@0.5` gives one shot its own look: a bundled name (`velvia_50`,
`kodachrome_64`, `astia_100f`, `provia_100f`, `portra_400`) or a path to a `.cube`, with an
optional strength. `base=off` skips the automatic exposure correction for one shot;
`exposure=+0.3` (stops, ±2) and `warmth=+0.1` (log2 of the red/blue ratio, ±1) nudge it
by hand. A shot list gets automatic ramps only if `--ramps` is given. Levelling, grade, captions and render are unchanged. A name that matches
no input file, or a shot that runs past the end of its clip, is an error.

### Two halves, one hard stop

A reel that cuts from loud to quiet is best built as two renders joined with
ffmpeg. By default each render is normalised to -14 LUFS on its own, which
erases the difference you are cutting on - a quiet half comes out as loud as
the loud one. For renders that will be joined:

| Flag | Effect |
|---|---|
| `--loudness off` | keep the gains as set; only a limiter at -1 dBFS |
| `--music-fade-out 0` | music runs to the last sample instead of fading |
| `--music-delay S` | silence for S seconds before the music comes in |
| `--source-gain DB` | level of kept clip sound (`--keep-audio`), default -1 |
| `--hook-dur S` | how long the opening text card stays up |

Kept clip sound now ramps over 15 ms at every cut, so hard cuts do not click.

## Studio: browser consoles and a master file

`reelmaker.studio` serves the browser consoles for any reel and keeps every decision
in one file per reel. Click the **Reelmaker Studio** icon (taskbar, Start menu or
Desktop; `launcher\install_shortcut.ps1` makes it) or double-click **Reelmaker Studio.bat**
(repo root): it updates to the latest version, restarts an out-of-date Studio that is idle,
and opens your most recent reel. On the Projects page you can open another reel, or
**New reel** with a name and a footage folder (and optionally a song). Or from a terminal:

```
python -m reelmaker.studio new D:/Trips/Ladakh --name Ladakh [--music song.mp3]
python -m reelmaker.studio serve [<project folder>]      # opens http://127.0.0.1:8765/
python -m reelmaker.studio setup <project folder>        # (re)run setup in the terminal
python -m reelmaker.studio build <project>/studio/master.json [--dry-run]
```

A new reel goes to `Documents/Reels/<name>/` (`project.json` plus a `studio/` data
folder; footage is only read, never written). Setup (`reelmaker/studio_setup.py`)
runs in the background with progress on the page: it scans the footage (videos),
analyses each clip to pick its best 3 s windows, makes the picker's 270x480 preview
loops and the transition demos from your own clips, and, once a song is chosen in
Music & storyboard, its waveform, beat grid, sections, drops and hit map. Measured on
6 clips (8 s, 4K, two HDR): about 40 s in total, 20 s once the analysis is cached;
analysis is about 4 s per 4K clip, one clip at a time at below-normal priority. The
pages themselves live in `reelmaker/studio_web/` and are the same for every reel; a
reel's own data (catalogue, loops, proxies, song files, master) stays in its folder.
Clip descriptions (subject, rating) are optional: ask Claude to describe the clips.

Each console page loads `studio.js`, which adds a top bar linking all of them and a
**Save to master** button (Ctrl+S). Save posts that console's section (`picks`,
`music`, `transitions`, `shots`) to `/api/master`; the server merges it into
`master.json` and keeps the previous version in `history/`. On load, a console
takes its saved state from the master unless it has unsaved edits. While anything is
unsaved, a **Discard** button sits beside Save: after a confirmation it puts every
unsaved section back to its last save (a section never saved goes back to empty) and
reloads the open consoles. Discarding writes nothing to the master.

`build` reads the master's `shots` section - file, in-point, duration, crop `x`,
speed, push-in, transition and ramp per shot, plus the music start - writes a
`--shots` file, hard-links the clips it names into `inputs/studio_<name>`, and runs
the normal renderer. The server answers byte-range requests, so video and audio
in the consoles seek exactly. Other routes: `/api/clips` lists the clips picked
in the picker (Love or Maybe); `/proxy/<clip>.mp4` makes a light browser copy of a
clip the first time it is asked for; `POST /api/render` renders the master in the
background (a second press restarts it from the latest save), `/api/render` reports
progress and `/render/latest.mp4` serves the result. Saving picks keeps the reel in
step: a shot whose clip is no longer picked takes a picked clip the reel does not
use yet, keeping its timing. Saving never renders by itself.

## Render speed: shots in parallel, and a shot cache

Each shot is rendered on its own, several at once, to a lossless file kept in a
shot cache (`%LOCALAPPDATA%/reelmaker/shots`, pruned to 8 GB, oldest first, along
with the per-shot grade LUTs no cached shot uses any more); a
final pass joins them (cuts and blends) and applies the reel-wide look, audio and
captions. A shot whose filter chain and source file are unchanged is reused, so
after an edit only the changed shots render. Each clip is also opened at the shot
(`-ss` on input) instead of decoded from its start.

Measured on a 28-shot reel of 4K HEVC/HDR clips (i9-14900HX, RTX 4090 laptop):

| Render | Time | vs. single graph |
|---|---|---|
| Single graph, decoded from each clip's start | 191.9 s | - |
| + open each clip at the shot | 128.2 s | identical frames (SSIM 1.000) |
| Shots in parallel, then join (empty cache) | 89.2 s | SSIM 0.9994 (grain is random) |
| Re-render, nothing changed (all shots from cache) | 30.1 s | identical to the above |
| Re-render after editing one shot | 30.7 s | only that shot differs |

GPU decode (NVDEC) saved a further 3%, and NVENC encoding lost quality (SSIM
0.980 against x264 at the same setting), so neither is used: the time goes into
per-shot tone mapping, scaling and grading, which parallelism addresses.
`--no-parallel` renders the old way; `--workers N` and `--shot-cache DIR` tune it.

## Composition

A 16:9 frame cropped to 9:16 keeps its full height, so the horizon lands wherever the
camera put it. Gaining vertical freedom costs resolution, so reelmaker takes a modest
composition zoom (`--comp-zoom`, default 1.25) and moves the horizon *toward* the nearer
third rather than snapping it there and throwing away a third of the frame.

- `--compose thirds` (default) — level the horizon and place it on a third. For scenery.
- `--compose auto` — a face anchors the frame when one is found, composition otherwise.
- `--compose subject` — always centre the subject.

Camera roll is corrected by rotating before the crop, and the crop window is inset to
clear the empty corners rotation leaves behind. `--no-level` turns it off.

## Styles

```powershell
python -m reelmaker --list-styles
```

**punchy** (default) fast beat-matched cuts, punch-ins, flash transitions ·
**hype** cuts on every beat, hard zooms, speed ramps · **cinematic** long holds, slow
pushes, dip transitions · **vlog** natural pacing, keeps your clip audio under the music ·
**story** caption-led, calm visuals

## Key flags

| | |
|---|---|
| `-d/--duration` | target length (capped at 90s, Instagram's reel limit) |
| `--order` | `score` (best-first) or `chronological` |
| `--places` | comma-separated location names, in travel order |
| `--hook "text"` | big opening text card |
| `--captions script.txt` | one line per caption, placed on beats; or pass an `.srt` |
| `--transcribe` | auto-captions from speech (needs `pip install faster-whisper`) |
| `--variants 3` | three genuinely different cuts of the same footage, for picking |
| `--preview` | fast draft at 540x960 for auditioning looks; `--preview-height` to change |
| `--ramps N`, `--punch LEVEL` | automatic speed ramps and beat punch-ins; override the style |
| `--dry-run` | print the edit decision list without rendering |
| `--no-stills`, `--no-faces`, `--no-level`, `--no-scene-grade` | turn features off |
| `--fps`, `--crf`, `--preset` | encode controls |

`--dry-run` prints the full EDL, so you can see every decision before spending render time:

```
edit plan: 8 shots over 20.6s (avg 2.58s/shot)
   1.   0.00s +4.81s  photo.jpg    @ 5.09s photo cut   z1.00>1.19 golden   [Tokyo] HOOK
   2.   4.81s +3.21s  clip1.mp4    @ 2.69s video dip   z1.00>1.05 golden   [Tokyo]
   3.   8.01s +2.00s  clip2.mp4    @ 3.10s video dip   z1.00>1.05 golden   [Tokyo]
 * 4.  10.02s +4.01s  clip1.mp4    @ 0.25s video whip  z1.00>1.05 overcast [Kyoto]
   5.  14.02s +2.00s  photo.jpg    @ 7.25s photo dip   z1.00>1.19 overcast [Kyoto]
 * 6.  16.02s +2.00s  clip1.mp4    @ 4.70s video whip  z1.00>1.07 blue 0.60x [Bali]
```

`*` marks a location change.

## Verified behaviour

Measured against generated footage with known geometry, lighting and metadata:

| Check | Result |
|---|---|
| Tempo on 70 synthetic tracks at 60–178 BPM (two kick designs; noise, pads, offbeat hats, swing, intros, backbeat, kick on 1 and 3, half-time, drum and bass, breakbeats, tempo jumps) | steady tracks within 0.003 BPM; every beat within 8.5 ms of the true onset; 100% of bar starts on a downbeat (equal hits with no section change carry no bar) |
| Tempo ramps (two ritardandos, an accelerando, a ±2% drift) | 99.2–100% of beats within 20 ms (one beat 35 ms where the accelerando starts) |
| No beat (a pad, noise, silence) | grid confidence 0, shown as a guess on the Music page |
| Tempo of a real 9-minute 128 BPM song | 128.000 BPM, grid flat against the onsets (drift −0.02 ms per 12 s) |
| Rendered cuts vs detected beats | every cut within 0–11 ms |
| Horizon detection | within 0.01 of true position (0.42 / 0.55 / 0.62) |
| Horizon placed on thirds **in the output** | 0.329 / 0.660 / 0.674 against targets of 0.333 / 0.667 / 0.667 |
| Roll correction | 0.00° residual on a clip tilted 2.4° |
| Scene classification | golden / overcast / blue / night / daylight all correct |
| Face detection | located within 0.003 of true position; 0 false positives across 8 scenery clips |
| Face framing | `--compose subject` centres an off-centre face at 0.491 |
| EXIF | capture time and GPS read; folder names resolved to location labels |
| HEIC | 4032×3024 decoded, EXIF time + GPS read, horizon 0.419 vs 0.42 true, scene correct |
| RAW (DNG) | decoded via libraw; EXIF time + GPS read; horizon 0.549 vs 0.55 true; scene correct; colour round-trip within 10/255 in midtones |
| Conversion cache | 0.78s first convert, 0.000s cached |
| Missing decoders | files skipped with an install hint; no other feature affected |
| Transitions vs beats | all 13 cuts within one frame of the true beat grid, with blends active |
| xfade timeline math | output duration exactly 14.000s against a 14.0s plan |
| Optical-flow slowmo | 0 duplicate frames in 431 (PTS-stretching would repeat many) |
| Effect strengths | no-look / film look / LUT 25% / LUT 100% / light leaks all measurably distinct and proportionate |
| Seamless loop | running time unchanged (9.73s with and without); first-to-last frame difference 0.058 vs 0.302 without |
| Draft preview | colour within 0.4/255 of the full render at 540x960, 1.3/255 at 360x640; 2.5x / 3.7x faster |
| Sky replacement | applied to 3/3 shots; ground untouched, horizon edge feathered |
| Motion tracking | text followed a pan across 142 frames |
| Output | 1080×1920, 30 fps, H.264 high, audio −14.5 to −14.8 LUFS |

## Requirements

- ffmpeg and ffprobe on `PATH`
- Python 3.10+, `numpy`, `scipy`, `Pillow`
- `opencv-python-headless<5` for face detection (OpenCV 5 dropped Haar cascades).
  Without it, framing falls back to saliency and composition.
- `pillow-heif` for HEIC/HEIF/AVIF, `rawpy` + `exifread` for camera RAW
- optional: `faster-whisper` for `--transcribe`

All of these are optional — missing ones only disable their own feature.

```powershell
python -m pip install -r requirements.txt
```

## Known limits

- **Face detection is validated on a synthetic face, not on photographs of real people.**
  Haar cascades are also scale-sensitive and frontal-biased. Since this build is tuned for
  scenery, faces only act as a framing anchor — but if you start appearing in shot, test
  `--compose auto` on your own footage before trusting it.
- Tempo following is measured on synthetic ramps and drift, not on live recordings; free
  rubato may still drift (`--music-start` with a shorter `-d` is the workaround). A 70 BPM
  song with kick on 1 and 3 and snare on 2 and 4 reads as 140 BPM half-time.
- Loudness lands within about 1 dB of −14 LUFS, not exactly on it: `loudnorm` runs
  single-pass here. Instagram re-normalises anyway.
- Horizon detection keys on the strongest horizontal edge. Dense forest, interiors and
  close-ups have no horizon; confidence drops and framing falls back to saliency, which
  is the intended behaviour but means `--compose thirds` does nothing useful there.
- **RAW is validated against a synthetic DNG, not a file from a real camera.** The decode,
  metadata, caching and render paths are all exercised, and colour round-trips within
  10/255 in midtones — but a synthetic file has an identity colour matrix and no black-level
  calibration, so tonal fidelity can only really be judged on your own files. Try one
  `--dry-run` with a real RAW before committing to it.
- Compressed RAW variants depend on your libraw build. If a file fails it is skipped with
  the error, not silently dropped.
- A reel made mostly of photos holds each one longer (a still needs time to read), so a
  short photo-only reel will have few cuts however fast the style.
- Captions are rendered by libass and need the style's font installed (`Arial Black` on
  Windows). Swap the font names in `reelmaker/captions.py` to restyle.
- Sky replacement masks on a straight horizon line, so it suits sea and open plains and
  not mountains, treelines or city skylines. Proper sky segmentation needs an ML model.
- `--track-text` and `--transcribe` each render the reel twice, because both need the
  finished picture to work from.
- Optical-flow slow motion is expensive — expect renders several times longer. It is on by
  default because the judder it fixes is worse than the wait; `--no-smooth-slowmo` while
  you iterate, then leave it on for the final render.
- Effects that composite (halation, bloom, light leaks, LUT blending) run in RGB. Left in
  YUV, ffmpeg's `blend` screens the *chroma* planes and throws the picture magenta — worth
  knowing if you add your own. The grade's own YUV→RGB→YUV round trip is zscale at both
  ends with error-diffusion dither: against the exact 16-bit result after a film LUT it
  left 0.005 codes of low-frequency error (banding) where swscale left 0.07, and no
  bias. Other conversions use swscale's accurate rounding (`sws_flags` on every graph);
  the default fast path darkened real footage by 3.5 levels.
- Stabilisation is opt-in per clip and removed 52% of known synthetic shake in
  testing — useful, not transformative. There is no automatic detection of which
  clips need it.

## License

MIT — see [LICENSE](LICENSE).

reelmaker itself is MIT, but it drives tools with their own terms. ffmpeg is
LGPL or GPL depending on how your build was compiled, and a GPL build makes the
combined distribution GPL. The optional decoders carry their own licences too:
rawpy wraps LibRaw (LGPL/CDDL), and OpenCV is Apache 2.0. Any LUT or music you
use is licensed separately by whoever made it, which is why `.cube` files are
in `.gitignore`.
