# reelmaker: Developer Guide

This is the single reference for continuing development of reelmaker. It assumes no chat
history. Read it top to bottom once. After that, use the table of contents to look things up.

Every name in this guide (file, function, option, JSON key) was taken from the code.
Where something was not verified, the text says so.

Companion documents in the repo: `README.md` (user-facing features and measurements),
`CLAUDE.md` (short working notes and ffmpeg gotchas), `DEVELOPMENT.md` (pre-repo build
history and bug table), `reelmaker/looks/README.md` (own looks),
`reelmaker/studio_web/LOOK_FORMAT.md` (Studio look JSON).

---

## Table of contents

1. [What reelmaker is and its current status](#1-what-reelmaker-is-and-its-current-status)
2. [Quick start](#2-quick-start)
3. [Architecture](#3-architecture)
4. [Data and files](#4-data-and-files)
5. [The CLI pipeline, stage by stage](#5-the-cli-pipeline-stage-by-stage)
6. [Editing decisions](#6-editing-decisions)
7. [Render and colour pipeline](#7-render-and-colour-pipeline)
8. [The look library](#8-the-look-library)
9. [The Studio](#9-the-studio)
10. [How to extend (recipes)](#10-how-to-extend-recipes)
11. [Conventions, invariants and ffmpeg gotchas](#11-conventions-invariants-and-ffmpeg-gotchas)
12. [How to verify changes](#12-how-to-verify-changes)
13. [Working rules from the user](#13-working-rules-from-the-user)
14. [History](#14-history)
15. [Open issues and next steps](#15-open-issues-and-next-steps)
16. [Keeping this guide current](#16-keeping-this-guide-current)

---

## 1. What reelmaker is and its current status

reelmaker is a vertical (9:16) reel editor for travel footage, written in Python, with
ffmpeg doing all the pixel work. Python analyses clips, which means focus, exposure, motion,
shots, faces, horizon and scene light. It also analyses music (tempo, a phase-locked beat
grid, downbeats, sections, drops), makes the editing decisions (shot choice, order, cuts on
the beat, transitions, speed ramps, punch-ins), and writes one ffmpeg filter graph per shot.
The shots are rendered in parallel into a lossless cache and then joined. There are two
front ends:

- **CLI**: `python -m reelmaker`. It can edit automatically, or play a hand-written shot list (`--shots`).
- **Studio**: `python -m reelmaker.studio`, a local web app on `http://127.0.0.1:8765/`.
  It takes any footage folder through clip picking, music, transitions, a shot console,
  looks and post text, and then renders. The Studio writes a shot list and runs the CLI.

The tool is project-independent. Each reel is a project folder (default
`~/Documents/Reels/<Name>/`). Footage folders are only ever read.

### Status at a glance (2026-12-20)

| Item | State |
|---|---|
| `main` | `c576e26` (merge of `looks-pro`), pushed to `origin/main` after this guide edit. `main` is the single current state. |
| `looks-pro` | Merged into `main` in `c576e26`; the branch can be deleted. |
| Test suite | None. Verification is measured by hand (section 12). |
| Toolchain seen on the dev machine | Python 3.12.10, ffmpeg 8.1.1 (gyan.dev full build), Windows 11 |

**Most recent major change: the colour pipeline (merged 2026-12-20)** (27 files, +2849/-171 against the previous `main`):

- New: `reelmaker/lookgen.py` (1192 lines), `reelmaker/looks/README.md`, and 13 recipes `reelmaker/looks/*.json`.
- Changed:
  - `analyze.py`: exposure statistics, `base_ev`, gamut conversion before measuring, `gamut_709`.
  - `cache.py`: `CACHE_VERSION` 3 -> 4, wide-gamut staleness check.
  - `cli.py`: `--tonemap auto` default, `tm=cpu` cache key, new `--look` help keys.
  - `edit.py`: `base=`, `exposure=`, `warmth=` shot keys and `Segment.base_ev` etc.
  - `ffutil.py`: `MediaInfo.color_space`.
  - `render.py`: the 16-bit finishing block, grade LUT, base correction, shoulder, halation/bloom, `SHOT_CACHE_VERSION` 4 -> 5.
  - `vfx.py` (+556/−46): libplacebo, `ENTRY_16`/`EXIT_16`, generated LUTs, auto exposure, shoulder, `halation_bloom`, `gamut_filters` fixes.
  - `studio.py`: shot-line writer for the new keys, finishing keys passed through `--look`, `LOOK_REPORT_VERSION` 4, proxies use auto tone mapping.
  - `studio_setup.py`: `_loop_filters(..., info)`.
  - `studio_web/LOOK_FORMAT.md`: the "Finishing" section.
  - `CLAUDE.md` and `README.md`: the colour pipeline and new gotchas.
- Not in git: the `reelmaker-looks` worktree holds `_looks_review/` (git-excluded: comparison sheet,
  candidate cubes, test frames).

---

## 2. Quick start

### Requirements

- **Python** 3.10+ (README). The dev machine runs 3.12.
- **ffmpeg and ffprobe on PATH**, ffmpeg 8.x. The code relies on ffmpeg-8 behaviour (`crop` has no `eval`) and works around ffmpeg 8.1.1 bugs (`squeezev`). Needed filters: zscale, lut3d, lut1d, xfade, minterpolate, loudnorm, subtitles (libass). Optional filters: libvidstab for `--stabilise`; libplacebo plus a Vulkan device for GPU HDR tone mapping.
- **pip** (`requirements.txt`):

```
numpy>=1.24
scipy>=1.10
Pillow>=10.0
opencv-python-headless<5     # face detection: OpenCV 5 removed the bundled Haar cascades
pillow-heif>=0.15            # HEIC / HEIF / AVIF
rawpy>=0.19                  # camera RAW (libraw)
exifread>=3.0                # RAW metadata
# faster-whisper>=1.0        # optional, only for --transcribe
```

How each dependency degrades when missing:

| Dependency | Required | If missing |
|---|---|---|
| ffmpeg/ffprobe (`ffutil.FFMPEG`/`FFPROBE`) | yes | `ffutil.check_tools()` raises `FFError`. `main` prints `error: ... not found on PATH` and returns 1. |
| numpy, scipy | yes | import crash |
| Pillow | effectively | EXIF orientation and still metadata are skipped (try/except). `decode` needs it to write JPEGs. |
| OpenCV | no | `faces.detect` returns a zero-confidence track. The log says `faces: unavailable (pip install opencv-python-headless)`. `--track-text` also needs it. |
| pillow-heif / rawpy | no | Those files are dropped, with an install hint from `decode.install_hint`. |
| exifread | no | RAW capture time falls back to the filename, then the file mtime. |
| libvidstab | no | `--stabilise` is ignored with a warning (`stabilise.available()`). |
| libplacebo + Vulkan | no | `vfx.libplacebo_ok()` fails and the zscale + `tonemap=hable` fallback is used. `REELMAKER_NO_LIBPLACEBO=1` forces the fallback. |
| faster-whisper | no | `--transcribe` prints a note and is skipped. |

There is no `pyproject.toml` or `setup.py`. Run everything from the repo root.

### Running the CLI

```
python -m reelmaker <clips|folders|globs> -m song.mp3 -s punchy -o reel.mp4
python -m reelmaker footage/ -m song.mp3 --dry-run          # print the edit decision list only
python -m reelmaker footage/ --shots myreel_shots.txt -m song.mp3 -o reel.mp4
python -m reelmaker --list-styles | --list-transitions | --clear-cache
.\reel.ps1 ...                                              # PowerShell wrapper (python -m reelmaker @Args)
```

Entry point: `reelmaker/__main__.py` -> `cli.main(argv) -> int`. It returns 0 (ok), 1 (an error
was reported) or 2 (no inputs; help is printed). `-V` prints `reelmaker/__init__.__version__` ("0.1.0").

### Launching the Studio

- **The user's way: the "Reelmaker Studio" icon** (taskbar, Start menu, Desktop). `launcher/install_shortcut.ps1`
  makes the Desktop and Start-menu shortcuts (`powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle
  Minimized -File launcher\studio_launcher.ps1`, icon `launcher/reelmaker.ico`); the user pins one to the taskbar
  (right-click > Pin to taskbar: Windows 11 offers scripts no pin verb, checked). Run the installer through a real
  terminal (the user's, or `run_in_terminal`): the desktop app virtualises `%APPDATA%`, where the Start menu lives.
  `Reelmaker Studio.bat` now runs the same launcher (`%*` becomes `-Project`).
- **`launcher/studio_launcher.ps1`** (`-Project <folder>`, `-Port 8765`, `-NoBrowser` for tests), so a click always
  gives the latest Studio (a Studio left running from an old worktree once failed a render with old code):
  1. On `main` with no uncommitted changes to tracked files: `git pull --ff-only origin main` (no prompts,
     10 s low-speed limit; offline or diverged = skipped quietly).
  2. A Studio already on the port: `GET /api/about` (`studio.about()`: `code_dir`, `code_stamp`, `started`, `pid`,
     `busy`). Same checkout and same `code_stamp` (the newest whole-second mtime of `reelmaker/*.py` and
     `studio_web/*`; `studio.code_stamp()` and the script's `Get-CodeStamp` agree) = current: open the browser, exit.
  3. Otherwise out of date (another checkout, older code, or a Studio too old to answer `/api/about`; the port's
     owner must have `reelmaker.studio` in its command line, else "port used by another program"). If it is busy
     (`about.busy`: a render/export or setup in any project; old Studios: `/api/render` rendering or queued,
     `/api/setup` running) it is left alone and opened. If idle, the python process is stopped, and its console
     too when that is a `Reelmaker Studio.bat`/launcher window; then it waits for the port to be free.
  4. `python -m reelmaker.studio serve <most recently opened project in the registry> --port`: the window is the
     Studio (closing it stops the Studio); an error exit waits for Enter.
  Tested on ports 8920/8921 with a scratch registry: an old-code Studio (no `/api/about`) was replaced; a second
  click on a current one only opened it; touching `studio_web/studio.css` made it restart; a fake busy out-of-date
  Studio was left running.
- `launcher/make_icon.py` draws the icon (graphite tile, a 9:16 frame in the accent `#e8b04a` with sprocket
  holes and a play mark; bolder and without holes under 40 px; 16-256 px in one .ico; a 512 px preview PNG,
  git-ignored). The Studio serves the .ico as the browser-tab favicon (`ICON_FILE`).
- The old direct form: `python -m reelmaker.studio serve %*` with no arguments opens the **Projects page**.
  Closing the window stops the Studio, and an atexit hook kills any running render.
- Or use the module directly:
  - `python -m reelmaker.studio serve [root] [--port 8765] [--no-browser]`
  - `python -m reelmaker.studio new <footage> [--name N] [--parent DIR] [--music SONG] [--port] [--no-browser]`
    (creates the project, starts setup, then **keeps serving** as the Studio until closed; see "Creating a new project")
  - `python -m reelmaker.studio setup <project> [--steps scan analyse loops demos song]`
  - `python -m reelmaker.studio build <master.json> [-o OUT] [--source DIR] [--dry-run] [extra reelmaker args]`
  - Low level: `python -m reelmaker.studio_setup <project> [--steps a,b] [--quick] [--song PATH]`.
    Note that `--steps` is comma-separated here, and space-separated for `studio setup`.

If a Studio already holds the port, `serve` and `new` POST to it (`/api/projects/open` or
`/api/projects/new`) instead of starting a second server.

### Creating a new project (for example a new reel for a new trip)

1. Start the Studio and click **New reel** on the Projects page. Give the footage folder
   (required), a name (auto-filled from the folder name; it must match `\w[\w .\-]*`), an
   optional song and an optional parent folder. Or run
   `python -m reelmaker.studio new "D:\Trips\X" --name X --music song.mp3` (`--no-photos`: videos only).
   - **Include photos** (default on for a new reel; New reel form checkbox, `photos` in the `/api/projects/new` body,
     `--no-photos`) is stored as `project.json` `"photos"`, which `create_project` always writes. A project.json
     **without** the key (made before photos existed, such as ShalliTibba and Chandertal) and a legacy folder are
     **videos only** (`studio_setup.photos_on`: only `"photos": true` turns them on). It can be switched later on the
     Overview (`POST /api/project/photos`), which then runs setup steps scan, analyse and loops (section 9.4);
     a legacy folder (no project.json) cannot be switched and stays videos only.
   - `studio new` creates the project, starts setup inside the server it starts, and then keeps
     serving until the window is closed or Ctrl+C (`cmd_new` -> `_run_server`, blocking). Use
     `--no-browser` for scripts. If a Studio already holds the port, `new` hands the request to it
     (`_post_running`) and returns at once.
   - There is no create-only command. For a headless create, call
     `studio.create_project(name, footage, parent, music, photos=True)` from Python, then
     `python -m reelmaker.studio setup <project>`.
   - Creation fails if the footage folder has no videos at the top level or one level down — with photos on,
     no videos **and** no photos (`ValueError("no videos or photos in ... (or its subfolders)")`; a folder of photos
     alone makes a photo-only reel) — or if the target folder exists and is not empty.
   - Through the Studio and `studio new`, the default parent honours `REELMAKER_REELS`
     (`studio.default_parent`). Only a direct `studio_setup.create_project(parent=None)` call ignores it.
2. `studio.create_project` runs `check_new` (name, footage folder has videos, or photos when photos are on, target folder empty,
   not inside the footage, song suffix in `SONG_EXTS`), then `studio_setup.create_project` writes
   `<parent>/<Name>/project.json`, `studio/master.json`, `studio/clips.json` (`[]`) and
   `studio/setup.json` (`{state: "idle", ...}`). The server registers the project in
   `~/.reelmaker/projects.json` and starts setup (scan, analyse, loops, demos, then song if one was given).
3. Work through the steps: Clips, Music, Transitions, Shots, Look, Post. Then press Render or Export.
4. The project folder must be on the same volume as the footage, because clips are hard-linked
   into `inputs/`. **This is not validated up front**: a project on another drive is created fine,
   then fails at its first render/export with `could not link <clip> into <inputs>: ...`
   (`studio._link`, raised inside `prepare_build`). The project must not be inside the footage
   folder (refused by `check_new`).

Deleting a project means deleting its project folder (and optionally its registry entry). The
analysis cache in `~/.cache/reelmaker` is keyed by file path, size and mtime. It is shared
and harmless to keep.

---

## 3. Architecture

### Diagram

```
                       ┌──────────────────────── CLI: python -m reelmaker ────────────────────────┐
inputs ─ffutil.collect_media─▶ clips ─decode filter (HEIC/RAW→JPEG)─▶
   clips ─stabilise (opt-in)─▶ stab_map{orig→stab.mp4}
   clips ─meta.read_meta─▶ Meta(capture_time, lat/lon) ─meta.group_places─▶ place
   (stab|orig) ─cache.load │ analyze.analyze_media─▶ ClipAnalysis (shots, quality, face, horizon, colour[, base_ev])
   music ─beats.analyze_music─▶ BeatGrid
   ClipAnalysis[] + BeatGrid + Style ─edit.build_plan | edit.build_shot_plan(--shots)─▶ EditPlan(segments)
   EditPlan ─motion.resolve_ramps → motion.plan_punches → edit.add_loop_tail─▶ EditPlan + Punches
   EditPlan ─captions (_build_cues → captions.ass)─▶
   EditPlan + RenderOptions ─render.render─▶ per-shot ffmpeg jobs (shot cache .mkv) ─join graph─▶ reel.mp4
                       └──────────────────────────────────────────────────────────────────────────┘

Studio (python -m reelmaker.studio serve, 127.0.0.1:8765)
  browser pages (reelmaker/studio_web/*.html + studio.js + preview_fx.js + beatboard.js + studio.css)
     │  localStorage sections ──Save──▶ POST /api/master/<section> ──▶ studio/master.json (+history/)
     │  GET clips.json, clips/, proxy/, fx/, audio/   (served from the project's data folder)
     ▼
  studio.py Handler ── start_job ──▶ studio_setup.run_setup (scan→analyse→loops→demos→song)
                    │                    └─ worker subprocess (low priority) for analysis
                    └─ Renderer.schedule ──▶ prepare_build: master.json → <name>_shots.txt + hard links
                                              └─▶ python -m reelmaker ... --shots ... --look {...}  (the CLI above)
```

### Module table (`reelmaker/`)

| Module | Responsibility |
|---|---|
| `__main__.py` | `from .cli import main; raise SystemExit(main())` |
| `cli.py` | argparse (`_parser`), validation (`_check_args`), cache keys (`_cache_options`), orchestration (`main`), captions assembly (`_build_cues`) |
| `ffutil.py` | Holds the ffmpeg/ffprobe paths (`FFMPEG`, `FFPROBE`), plus `check_tools`, `run`, `probe` (memoised in `_PROBE_CACHE`), `MediaInfo`, `pcm_mono`, `probe_audio_duration`, `collect_media` and the extension tables. Not the only caller: `analyze`, `render`, `vfx`, `cli`, `meta`, `stabilise`, `studio` (`make_proxy` calls the literal `"ffmpeg"`), `studio_setup` and `lookgen` also run ffmpeg/ffprobe directly with `subprocess`. |
| `cache.py` | Analysis pickles in `~/.cache/reelmaker/<sha1>.pkl` (`load`, `save`, `clear`, `CACHE_VERSION`) |
| `analyze.py` | One streaming decode per clip: per-frame scalars, shots/cuts, subject, faces, horizon, scene colour, exposure statistics. `Candidate`, `candidates()` |
| `beats.py` | Onset envelope, tempo, beat grid fitted over the whole track (tempo segments when the song changes tempo), downbeats, per-beat band strengths, sections (`BeatGrid`, `analyze_music`, `cut_plan`, `BEATS_VERSION`) |
| `compose.py` | Horizon and roll tracking (`HorizonTrack`, `track_horizon`), 9:16 crop placement (`crop_window`, `manual_window`) |
| `faces.py` | Haar face detection (`FaceTrack`, `detect`). Optional. |
| `meta.py` | Capture time, GPS, place grouping (`read_meta`, `group_places`) |
| `decode.py` | HEIC/HEIF/AVIF and RAW to cached JPEG (`ensure_renderable`, `RawOptions`, `read_exif`) |
| `stabilise.py` | Opt-in two-pass libvidstab with a cached result |
| `motion.py` | Speed ramps (`Ramp`, `keyframes`, `source_span`, `ramp_fit`, `setpts_expr`, `resolve_ramps`), drops, punch-ins (`plan_punches`, `pulse_sum`) |
| `edit.py` | Editing decisions: `Segment`, `EditPlan`, `build_plan`, `build_shot_plan`, `parse_shots`, `_blend`, `_assign_transitions`, `add_loop_tail`, `resolve_lut` |
| `styles.py` | Named presets (`Style`, `STYLES`, `get`) |
| `vfx.py` | Filter-string builders: transitions (`HEAD_EFFECTS`, `XFADE`, `head_filters`), retime, tone mapping, gamut, LUTs, 16-bit block, generated LUTs, auto exposure, shoulder, halation/bloom, light leaks, sky, tracking |
| `render.py` | Builds and runs the ffmpeg graphs: `RenderOptions`, `_video_chain`, `_finish_filters`, `build_graph`, `_render_shots` (shot cache), `_render`, audio, encode, `resolve_look`, `look_report`, `music_offset` |
| `captions.py` | ASS subtitle generation (`write_ass`, `parse_srt`, `beat_cues`, `chunk_script`, `place_cards`, `tracked_cues`, `transcribe`) |
| `lookgen.py` | Own creative looks: JSON recipe to OKLab transform to baked `.cube`, plus an acceptance `check`. Standalone; nothing imports it. |
| `studio.py` | Studio server, projects registry, master.json save model, API, `Renderer` (render/export queue), `prepare_build`, `shot_lines`, proxies, `PROFILES`, `FILM_LOOKS` |
| `studio_setup.py` | Project creation and setup steps (scan, analyse, loops, demos, song), analysis worker |
| `studio_web/` | Static Studio pages (section 9) |
| `luts/` | 5 bundled film LUTs (t3mujinpack, MIT) + `LICENSE-t3mujinpack.txt` + README |
| `looks/` | 13 look recipes + README |

---

## 4. Data and files

### 4.1 Project folder (Studio)

```
<parent>/<Name>/                     default parent ~/Documents/Reels (env REELMAKER_REELS)
  project.json                       {"version":1,"id":<uuid hex>,"name":..,"footage":<posix abs>,"data":"studio","created":"YYYY-MM-DD HH:MM:SS","photos":true}
                                     ("photos" absent = videos only, as false; true = photos too, see 9.4)
  studio/                            data folder (legacy projects: "picker")
    master.json                      the master file (4.3)
    history/master_YYYYmmdd_HHMMSS[_NNN].json   copy of each replaced master; newest 500 kept (HISTORY_KEEP)
    clips.json                       catalogue of preview windows (9.4)
    setup.json                       setup progress/state
    scan.json                        probe results + window scores ("photos": the setting it was made with; "retired_ids": {loop name: retired photo entry})
    loops.json                       {clip: loop_sig}: what each preview loop shows, so stale loops are remade (a missing one is rebuilt by the loops step, see 9.4)
    setup.log                        stderr of the analysis worker
    clips/<key>_<k>.mp4              270x480 30 fps preview loops (a photo's: its Ken Burns move over the hold)
    proxy/<stem>.mp4                 540-short-side browser copies, made on demand (a photo's: a 10 s still video)
    fx/head_*.mp4, xf_*.mp4, mo_punch.mp4, mo_ramp.mp4, demos.json, pace_*.mp4, pace.json
    audio/full.mp3, audio/song.json, audio/hits.json
    look_auto.json                   cache for /api/look_auto
    <name>_shots.txt                 the --shots file written by prepare_build
    render.log, render_progress.json
  songs/<file>.mp3|m4a|wav|aac|flac  songs chosen with the Music page's Browse button (POST /api/song/upload, 9.2);
                                     a different file of the same name becomes "<stem> (2).<ext>"; a stale
                                     .upload_<hex>.part (Studio closed mid-upload) goes after an hour
  inputs/studio_<name>/              hard links to the clips the reel uses (flat by file name)
  studio_out/<name>.mp4              "best" render;  <name>_preview.mp4 quick preview
  studio_out/exports/*.mp4           exports (never overwritten)
```

For a legacy project (data folder `picker/`), `studio_out/` and `inputs/` sit in the data
folder's parent. A legacy project takes no uploaded songs (`/api/song/upload` 400): its parent may be the
footage folder, and the song step cannot run for it from the Studio anyway (`project_paths` wants project.json).

**Song paths.** A song inside the project folder is named **relative to it** in the master (`shots.music.file`,
`music.file`, `shots_state`'s `music.file`) and in `audio/song.json` `file`: `"songs/Trip Song.mp3"`
(`studio.song_ref(proj, path)`, written by `studio_setup._song_steps` for a project folder; a legacy data folder
keeps absolute paths). Every reader resolves it with `studio.song_path(proj, file)`: `prepare_build` (the `-m`
argument), `studio_setup._song_file`, `find_songs` `current.file` (absolute, so the page can mark it in the list),
`project_status`. So a project folder can be moved, renamed or copied and still builds with its song. A song
outside the project stays absolute. `song_path` also maps an absolute `.../songs/<name>` that no longer exists to
`<project>/songs/<name>` when that exists (masters written before the relative rule, then moved or copied).

### 4.2 Projects registry

`~/.reelmaker/projects.json` (env `REELMAKER_REGISTRY`):
`{"projects":[{"id","name","path","opened"}]}`, most recently opened first. It is written
atomically by `studio.register_project`. `studio.known_projects()` adds every folder with a
`project.json` under `default_parent()`. Duplicate ids (a copied folder) are re-issued by `_reid`.

### 4.3 master.json

Initial content (`studio_setup.create_project`):

```json
{"version":1,"project":"<id>","source":"<footage posix>",
 "shots":{"name":"<name>","source":"<footage>","style":"vlog","comp_zoom":1.0,"punch":"off",
          "keep_audio":false,"shots":[],"music":{"file":<song or null>,"start":0,"fade_out":0.3}}}
```

Top-level keys: `version`, `project`, `source`, `updated`, and the five sections
`picks`, `music`, `transitions`, `shots`, `post` (`studio.SECTIONS`, which must equal `KEYS` in `studio.js`).
Every section has `state` (the browser localStorage keys of that section, as strings), plus
`saved` (timestamp) and `rev` (hex `time_ns`, unique per save), both set by the server.

| Section | localStorage keys in `state` | Summary fields |
|---|---|---|
| `picks` | `picks` (JSON `{clipId: "love"\|"ok"\|"no"}`), `hidden` | `love`, `maybe`, `no`: lists of `{id,file,start,end}` |
| `music` | `music_sec` (`{start,len,snap}`), legacy `mal4_*` | `start`, `end`, `length`, `snap`, `song`, `file`, `moments` |
| `transitions` | `fx_choice` (`{pace, fx:{name:"all"\|"accents"\|"rare"}, motion:{punch?,ramp?}}`) | `pacing`, `motion` (list; `"punch"` turns punch-ins on at build time), `transitions` (`[{name,label,use}]`) |
| `shots` | `shots_state` (JSON reel `{shots, music, look}`) | `name`, `source`, `style`, `comp_zoom`, `punch`, `keep_audio`, `music{file,start,fade_out}`, `look`, `shots[]` |
| `post` | `post_state` | merged post_state: `hook{on,text,dur}`, `hook_options`, `captions`, `chosen`, `hashtags`, `location`, `alt_text`, `cover`, `credit`, `tips` |

**Shot dict** (in `shots.shots`): `file` (relative to the footage folder, at most one subfolder),
`in`, `dur`, and the optional keys `speed`, `x`, `y`, `scale`, `zoom` (false = no push-in; on a photo, no Ken Burns),
`kb` (photos only: `in|out|left|right`, absent = the automatic move), `turn` (0/90/180/270 clockwise) and `flip`
(true or `"h"`), the clip's orientation fix (see "Orientation" below), `trans`, `ramp {preset, hit[, auto, ...]}`, `reverse`, `note`, and
`fx {lut, motion_blur, base, exposure, warmth}`.
- `fx.lut`: missing means follow the reel, `false` means none, `{name, value}` means the shot's own look.
- `base`, `exposure` and `warmth` are read by the server.
- **Photo shots** (file extension in `studio.STILL_EXTS`): the pages set `in` 0, `speed` 1, no `ramp`/`reverse`,
  `x`/`y` from the catalogue entry's `crop`, `scale` from its optional `crop.scale` (null at 1), and `kb` from its
  `kenburns`, a missing `kenburns` being `in` as everywhere else (`studio.still_shot` = `STUDIO.stillShot`).
  The Shots page also normalises a photo shot it loads (an old master or a hand edit with `in`, `speed`, `ramp` or
  `reverse`) the way `fit` does, so it never shows a slow-motion or ramp label for a photo.
  `shot_lines` writes `in` 0 and drops `speed`, `ramp` and `reverse` for them whatever the master holds.
  `_check_payload` rejects a `kb` outside `in|out|left|right`.
- **Orientation** (`turn`, `flip`; `studio.file_orients` = `STUDIO.orientOf`): a fix for a clip that is still sideways
  (or mirrored) after ffmpeg's autorotation. It belongs to the **file**: the engine analyses a clip in one orientation.
  Per file it comes from the first shot of the reel that has a `turn` or `flip` key (the Shots page's Rotate/Mirror
  writes it on every shot of the file), else from the file's catalogue entry (`clips.json` `turn`/`flip`), else none.
  `shot_lines(shots, catalogue)` writes that per-file value on every shot of the file, so the CLI never sees two
  orientations of one file. A page or `reconcile_reel` that puts another clip into a shot drops the old `turn`/`flip`;
  the storyboard's drag moves them with the clip (`CONTENT`). `_check_payload` rejects a `turn` that is not one of
  0/90/180/270 (numbers only) and a `flip` other than true/false/"h". Shot `x`/`y` are on the turned picture.
  Readers of a catalogue or shot `turn` (`orient_of`, `entry_orient`, `STUDIO.orientOf`) take any whole number of
  degrees modulo 360 (-90 is 270) and anything else as 0, on both sides, so the proxies the pages ask for always match
  the build's.
  Changing a file's orientation moves its shots' `x`/`y` onto the new picture (`studio.remap_xy` = `STUDIO.remapXY`:
  back through the old turn/flip to the upright picture, then forward through the new; `None` stays `None`; a window
  placed by `x` alone keeps its place under a mirror and goes back to automatic framing under a turn). The Shots page's
  Rotate/Mirror does it in the browser; outside the Studio use `python -m reelmaker.studio orient <project> <file>
  [--turn 90|180|270] [--flip]` (`studio.set_orient`), which writes `clips.json` and remaps the master's shots of the
  file in the same step. A hand edit of `clips.json` `turn`/`flip` leaves shots already in the reel on the old picture.

**Empty slot** (in `shots.shots`; the Music page's **Delete from reel**): `{"gap": true, "in": 0, "dur": d[, "trans": t]}`
with **no `file`**. It keeps the slot's place, length and the transition into it; it has no clip, ramp, speed, crop,
orientation, note or look. The build writes it as the shot list's black slot (`@black`, 4.5) and it renders pure black
with the music going on (7.2). `studio.is_gap` = `STUDIO.isGap` (`gap === true` exactly); `STUDIO.gapOf(shot)` makes one
from a shot. Every reader of `shots[].file` asks first: `file_orients` (only string files), `shot_lines`, `prepare_build`
(nothing to link; a reel of nothing but empty slots is refused: "every shot of the reel is empty"), `reconcile_reel`
(skipped: an empty slot stays empty, only the user fills it), `look_auto` (its report row is `file: "@black"`, scene
`black`). `_check_payload` accepts a shot with `gap: true`, no file (a file beside it is refused as ambiguous), `dur` > 0
and an optional `in` >= 0. Picks and `clips.json` are never touched: the clip stays in Your clips.

**Reel look** (`shots.look`, documented in `studio_web/LOOK_FORMAT.md`):
- `film {on, name, value}`: a bundled LUT id and its strength.
- `motion_blur`: `light`, `off`, or absent (auto).
- finishing keys: `base`, `highlights`, `halation {on,value}`, `bloom {on,value}`.
  No page sets these yet; the build passes them through when present.

**How much of its clip a shot plays** (its *source span*): a ramped video shot plays what its ramp's curve consumes,
`motion.source_span(motion.keyframes(Ramp(preset, hit), dur), dur)`, whatever its `speed` (the engine ignores `speed=`
with `ramp=`); any other shot plays `dur × speed`. A bounce at hit 0.26 in a 1 s shot plays 1.27 s; a smash at the
same hit 0.73 s; a rush 1.44 s. `studio.src_span(shot)` and `STUDIO.srcSpan(shot)` compute it (6.6, 9.5). A ramped shot
followed by a blend (`trans` of the next shot not a cut or head effect) also needs `studio.ramp_tail` /
`STUDIO.rampTail` seconds after it (6.6). A hit of `null` is put on a beat by the engine; the pages take 45% of the shot.

Server validation runs in `studio._check_payload`.

### 4.4 Caches on disk

| Cache | Location | Key | Cleared by |
|---|---|---|---|
| Analysis | `~/.cache/reelmaker/<sha1>.pkl` | `CACHE_VERSION\|resolved path\|size\|int mtime[\|options]` | `--clear-cache` (`cache.clear`) |
| RAW/HEIC conversions | `~/.cache/reelmaker/converted/<stem>_<sha1[:20]>.jpg` | path, size, mtime, RawOptions, JPEG_QUALITY | `--clear-cache` (`decode.clear_converted`) |
| Stabilised clips | `~/.cache/reelmaker/stabilised/<stem>_<sha1[:20]>.mp4` (+`.trf`) | path, size, mtime, `StabiliseOptions.key()` | `--clear-cache` (`stabilise.clear_cache`) |
| Rendered shots | `%LOCALAPPDATA%/reelmaker/shots/<key24>.mkv` + `.ok` (or `~/.cache/reelmaker/shots`; `--shot-cache DIR`) | sha1 of `SHOT_CACHE_VERSION`, chain text, input args, src path, size, mtime_ns, size@fps | LRU prune to 8 GB (`RenderOptions.cache_gb`); not by `--clear-cache` |
| Generated grade/base LUTs | in the shot cache root (parallel) or the render workdir: `reelmaker_grade_<sha16>.cube`, `reelmaker_base_<sha16>.cube`, `reelmaker_shoulder_v4.cube` | content hash / fixed versioned name | Shot-cache root: only grade cubes are pruned (`_prune_grades`: not listed in any `.ok`, older than 6 h); `reelmaker_base_*.cube` and `reelmaker_shoulder_v4.cube` accumulate there forever. Render workdir: all generated cubes are deleted at the end of the render (tmpdir removal, or the cleanup list when the workdir is the captions folder). |
| Placed LUT copies | `lut_<sha1[:16]>.cube` in the workdir or cache root | content | cache root: never; workdir: deleted with the render's other temp files |
| Baked own looks | `~/.cache/reelmaker/looks/<size>/<name>.cube` | recipe-sha1 header | delete by hand |
| ffprobe | in-process `ffutil._PROBE_CACHE` | path, size, mtime | process exit |

The `options` part of the analysis key is built by `cli._cache_options`, joined with `|`:
- `stab=<stabilised file name>`
- `turn=<deg>` and `flip=h`: the orientation the shot list asks of the file (`cli._orientations`, `--shots` only)
- `nofaces`
- videos only: `cut=<g>` when `--cut-sensitivity` is not 6.0; `tm=<name>` when `--tonemap` is not `auto`;
  otherwise `tm=cpu` when `vfx.libplacebo_ok()` is false
- RAW/HEIC: `raw=<auto_bright>,<camera_wb>,<max_edge>` when not the default

The empty string is meant to be the default run. The Studio worker (`studio_setup._analyse_one`)
always uses `cache.load(p, "")` / `cache.save(p, a, "")` with `analyze.analyze_media(p)`.

**Known mismatch:** on a machine where `vfx.libplacebo_ok()` is False, the CLI keys
default video analyses with `tm=cpu`, but the Studio worker saves them under `""`. Every Studio
build then re-analyses each clip, and the Studio's `""` pickles are never used by the CLI. Possible
fixes: have the Studio worker use `cli._cache_options`-equivalent logic, or drop `tm=cpu` from the key.

Shot-cache behaviour (`render._render_shots`) that matters when changing the renderer:
- The `.ok` marker holds the mkv file size on its first line, then the names of the generated LUT
  files the shot used (`_mark_ok`; read by `_shot_refs`/`_prune_grades`).
- Identical shots (same cache key) render once (`Counter` over job outputs, `todo` deduped by path).
- A cached `.mkv` without a valid `.ok` (legacy) is adopted if `_count_frames` matches the expected frame count.
- Reused shots are `os.utime`'d so LRU pruning keeps them.
- `_prune_cache` sweeps `*.part.mkv`, `tmp*.txt` and `*.oktmp` older than 6 h.
- With `--keep-audio`, the join pass (`build_graph(prerendered=...)`) still opens every source again for its sound.

### 4.5 Shot-list format (`--shots FILE`, parsed by `edit.parse_shots`)

UTF-8 (a BOM is accepted). One shot per line: `file  in  duration  [key=value ...]`. `#` starts
a comment. File names with spaces or `#` are double-quoted. Values can never be quoted or
contain spaces. Keys are case-insensitive. An unknown key is an error that lists the valid keys.
Errors are `SystemExit("<path>:<line>: ...")`.

| Key | Values | Effect |
|---|---|---|
| `speed=` | > 0 | playback speed (ignored with `ramp=` or on photos) |
| `x=` / `y=` | 0..1 (clamped, with a warning) | crop centre. `y=` or `scale=` places the crop exactly (`compose.manual_window`, no levelling). `x=` alone only replaces the subject x passed to `compose.crop_window`, so composition rules and roll levelling still apply. |
| `scale=` | 1..4 | frame zoom (1 = widest 9:16 window) |
| `zoom=` | on/off | push-in (off also disables a still's Ken Burns) |
| `kb=` | `in\|out\|left\|right` | a photo's Ken Burns move (`edit.KB_MOVES`). Zoom span `edit.still_kb_span(style z1)` (vlog: 0.172). `in` 1 -> 1+span; `out` the reverse; `left`/`right` hold 1+span and pan the view across `KB_PAN` = ±0.55 of the zoomed headroom (`left` starts on the right of the frame and ends on its left). Absent: zoom in with a ±0.275 drift alternating per shot (the old behaviour). On a video it is ignored with a warning. |
| `turn=` | `0\|90\|180\|270` | clockwise quarter turns after ffmpeg's autorotation, for footage that is still sideways (an iPhone held flat: ShalliTibba's `IMG_9841/9864/9894/4525.mov` need `turn=270`). Applied first in the chain (7.2 step 2), so crop, roll, Ken Burns and everything after work on the turned picture. A file has one orientation: two shots of it that disagree are an error (`cli._orientations`). The file is analysed turned (cache key `turn=`), so its size, subject, faces and horizon are the turned picture's. |
| `flip=` | `h\|off` | mirror left-right after the turn (a mirrored selfie whose text reads backwards: `IMG_4535.JPG`, EXIF orientation 2, which ffmpeg applies). Same rules as `turn=`. |
| `trans=` / `transition=` | any name in `vfx.ALL_TRANSITIONS` | transition into this shot. It is locked (`trans_locked`). `dissolve` is rewritten to `fade`. Ignored on shot 1. |
| `ramp=` | `smash\|bounce\|rush[@seconds]` | speed ramp; without `@` the hit goes on a beat |
| `reverse=` | on/off | play backwards (dropped on ramps) |
| `fx=` | on/off | off: no grade LUT, sharpen, fringe, vignette, grain or halation/bloom on this clip. Still applied: base correction (`base_ev` + exposure/warmth nudges), the film LUT and the highlight shoulder (section 7.2 step 9). |
| `grade=` | `auto\|off\|custom` | with `gsat=` 0..3, `gcon=` -1000..1000, `gwarm=` -1..1, `gbri=` -1..1 (hard errors outside these ranges) |
| `blur=` | `default\|auto\|light\|off` | motion blur on sped-up shots |
| `lut=` | `on\|off\|name[@s]\|path.cube[@s]` | off: skip the reel LUT. A name is a bundled stem in `reelmaker/luts/`; a path is relative to the shot list. |
| `base=` | on/off | automatic exposure correction |
| `exposure=` | -2..2 stops | nudge added to `base_ev` |
| `warmth=` | -1..1 (log2 R/B, + is warmer) | white-balance nudge |

**Empty slot** (`edit.GAP_NAME` = `@black`, unquoted; a quoted `"@black"` is a file name): `@black  0.000  1.2000
[trans=<name>]` plays **pure black** for its duration (no clip is read; see 7.2). It takes only `trans=` (any other key
is an error: `@black (an empty slot, black) takes only trans=`); a non-zero in-point is ignored with a warning. It needs no
input file and is skipped by `cli._orientations`. `shot_lines` writes a Studio empty slot as
`@black                    0.000 <dur> [trans=..]   # <i> empty slot (black)`.

The Studio writes this format with `studio.shot_lines()`:
`<name> <in:7.3f> <dur:.4f> [x=] [scale=] [y=] [zoom=off|kb=] [speed=] [trans=] [ramp=p@h] [reverse=on] [lut=off|lut=id@v] [blur=] [base=off] [exposure=±x.xxx] [warmth=±x.xxx]   # <i> <note>`
followed by `[turn=] [flip=h]` (the file's orientation, 4.3)
(photos: `in` 0, never `speed`/`ramp`/`reverse`; `kb=` only when `zoom` is not false). Example from the ShalliTibba test:
`IMG_4483.JPG  0.000 2.5000 x=0.494 scale=1.000 y=0.445 kb=in trans=fade`.
**This format is the contract between the Studio and the engine.**

### 4.6 `--look` JSON (`cli._parse_look`, interpreted by `render.resolve_look`)

`--look '{...}'` or `--look @file.json`. The value must be a JSON object.

| Key | Meaning |
|---|---|
| `enabled` | `false` turns off sharpen, vignette, grain, fringe, grade ops and the legacy glow. It does **not** turn off the base correction, the film LUT or the highlight shoulder (gated only by `base`/`highlights`), nor explicitly set `halation`/`bloom`. |
| `auto_grade` | `false` turns off style contrast and the scene grade |
| `motion_blur` | `auto` (default), `light`, `off` |
| `saturation`, `warmth`, `contrast`, `brightness`, `vignette`, `sharpen`, `glow`, `grain` | each `{"on":bool,"value":num}`. Off gives the neutral value; a bad value gives the style value. `glow.on` also drives bloom; `grain.on` drives fringe. |
| `base` | flag, default on. false = no automatic exposure correction. |
| `highlights` | flag, default on. false = no highlight shoulder. |
| `halation`, `bloom` | `{on,value}`, clamped to 0..1.5. Independent of `enabled`. If absent, the legacy glow/bloom applies, but only when enabled. |

Studio builds always send `{"enabled":false,"auto_grade":false}` plus `motion_blur` and the finishing keys
(only when the master's `shots.look` sets them). `resolve_look` defaults `base` and `highlights` to True, so
**every Studio build gets the automatic exposure correction and the highlight shoulder**, even
though no page exposes them yet. Turn them off with `look.base:false` / `look.highlights:false` (or `base=off`
per shot).

The fixed arguments of every Studio build (`studio.prepare_build`) are
`-s <shots.style|vlog> --no-transitions --no-place-cards --comp-zoom <shots.comp_zoom|1.0> --punch <shots.punch, or on if transitions.motion has "punch">`,
plus `-m/--music-start/--music-fade-out`, `--keep-audio|--no-keep-audio`, `--look {...}`, the film-look
`--lut/--lut-strength`, and the hook `--hook/--hook-dur`. So automatic blends (`_assign_transitions`) and place
cards never apply to Studio reels; a blend in a Studio reel comes only from a shot's `trans=`.

`--look-report FILE` writes `render.look_report(...)` as JSON and exits without rendering.

### 4.7 LUT sidecars

A file `<lut>.json` beside a `.cube`, read by `vfx.lut_meta()`. Its only key is `"shoulder": false`,
which skips the highlight shoulder after that LUT when it runs at strength ≥ `vfx.SHOULDER_BYPASS_MIN` (0.5).
`vfx.lut_wants_shoulder()` returns True unless the value is literally false. The sidecar is read from the
**original** LUT path, before `_place_lut` copies the cube. **No sidecars ship today.**

`lut_meta` reads any same-stem `.json` beside a cube (`Path(lut).with_suffix(".json")`). The
`_looks_review/candidates/film/*.json` files are provenance/measurement records (keys such as `name`,
`tool`, `film`, `print`, `front`, `front_params`, `exposure_gain_stops`, `black_floor_code`, `lut_size`,
`paper_white_lin`) with **no `shoulder` key**. If one of these cubes were used in place, `lut_meta` would read
its JSON as a sidecar, find no `shoulder` key, and keep the shoulder on. To bypass the shoulder for a film
LUT, its sidecar must contain `"shoulder": false`, and the LUT must run at strength ≥ 0.5.

### 4.8 Look recipe format (`reelmaker/looks/<name>.json`, `lookgen.load_recipe` -> `Look`)

- Required: `name`, `title`, `mood` (one of `lookgen.MOODS = ("teal-orange","moody","vivid")`). Optional: `description`.
- Tone: `contrast` (S-curve on OKLab L about `MID_L`), `mid`, `lift`, `dim`, `chroma_follow`.
- Colour: `saturation`, `vibrance`, `shadow_desat`, `highlight_desat`, `density`.
- Split tone: `shadow_hue` (default 220), `shadow_tint`, `highlight_hue` (60), `highlight_tint`.
- `bands`: `[{hue,width,shift,sat,light}]` (raised-cosine windows; keep `abs(shift) < 0.6*width`).
- Protection and limits: `skin_protect` (0.8), `sky_protect` (0.85), `gamut_knee` (0.8), `tint_max` (0.04).
- Unknown keys raise an error. `sha` cannot be set.

---

## 5. The CLI pipeline, stage by stage

All of this happens in `cli.main`.

1. **Parse args** (`_parser`, seven groups: input / output, story, framing, effects, text, audio, encode / run). With `-q`, `log` is a no-op.
2. **Early exits:** `--list-transitions`, `--list-styles`, `--clear-cache` (clears the analysis, conversion and stabilisation caches). With no inputs: print help, return 2.
3. **`check_tools()`**.
4. **`_check_args`**:
   - validates `--size` (made even; warns if not 9:16), `--variants ≥ 1`, `-d > 0`, bitrates > 0, and that `-o` has a suffix;
   - prints notes for flags that have no effect;
   - with `--shots`, `-d` and `--variants` are ignored and variants is set to 1.
5. **`--shots` parsed early** (`edit.parse_shots`), so a typo fails before any analysis.
6. **Style**: `styles.get(--style)`. `keep_audio` is resolved from `--keep-audio` or `style.extras`.
7. **Collect media**: `collect_media(inputs, VIDEO_EXTS if --no-stills else MEDIA_EXTS)`.
   - Directories are walked recursively and filtered by extension.
   - A file named explicitly is taken with any extension.
   - Files with no decoder are dropped, with an install hint.
8. **Music check**: `_music_problem` (ffprobe for audio streams).
9. **Stabilisation** (opt-in, before analysis): `stab.stabilise` produces `stab_map{orig: stabilised}`.
10. **Metadata**: `meta.read_meta` for each clip (Apple tags first, then generic tags, then the filename, then mtime).
11. **Analysis** for each clip:
    - `cache.load(original path, _cache_options(...))`, or on a miss `analyze.analyze_media(src, ...)` then `cache.save`.
    - Stale or legacy pickles are rejected (legacy stabilised pickle, a sideways still).
    - `capture_time` is overwritten from meta on every run.
12. **Places**: `meta.group_places(...)`. The order is subfolders (≥2), then GPS clusters (25 km), then time gaps (`--place-gap-hours` 8). `--places` names them.
13. **Music**: `beats.analyze_music` produces a `BeatGrid`, or `None` without music.
14. **Duration**: `-d` or `style.default_duration`, then capped at music length − 0.2, at `max(4, 0.9 × footage)`, and at **90 s**.
15. **`--hook-clip`** resolved by path or name, and **`--loudness`** resolved.
16. **For each variant** `v`:
    - Plan:
      - with `--shots`: `build_shot_plan(analyses, specs, style, grid=, xfade=)`;
      - otherwise: `plan_start = --music-start or render.music_offset(...)`, then `build_plan(..., seed=seed+v, music_start=plan_start, ...)`.
    - Music length check: `probe_audio_duration(music)`. `SystemExit` if the music start is at or past the end
      of the track; a warning if the music runs out before the reel ends. The available length goes into
      `RenderOptions.music_available`, and `build_graph` fades the music where it actually ends
      (`plays = min(heard, avail)`) and pads the rest with silence.
    - `motion.resolve_ramps(plan, grid, start, auto=n_ramps, analyses=)`. It runs before the loop tail. With `--shots` the automatic ramps are 0 unless `--ramps` is given.
    - `motion.plan_punches(grid, start, duration, punch)`.
    - `add_loop_tail` if `--loop`.
    - Print `plan.summary()` (the EDL), the music start and the punch-ins.
    - `--look-report` writes the report and returns 0. `--dry-run` skips to the next variant.
    - Output name: `<stem>_v{n}` for variants, `<stem>_preview` with `--preview`. The preview uses height `--preview-height` 960, supersample 1.0, bilinear scaling, crf ≥ 30, ultrafast, audio 96k, and no optical flow.
    - Build `RenderOptions` and a temp workdir. **`args.out` is mutated** to the variant's path.
    - Sky masks (`--sky`), captions (`_build_cues` -> `captions.ass`), then `render.render(...)`.
    - `--track-text` and `--transcribe` each analyse the rendered output and **render again**.

Key CLI defaults:
- `-s punchy`, `-o reel.mp4`, `--order score`, `--compose thirds`, `--comp-zoom 1.25`, `--cut-sensitivity 6.0`.
- `--tonemap auto`.
- `--fps 30`, `--crf 19`, `--preset medium`, `--loudness -14`, `--source-gain -1`, `--film-look 1.0`, `--lut-strength 1.0`, `--seed 0`, `--variants 1`.

The full list is in `cli._parser()`; use `python -m reelmaker -h`.

### Analysis details (`analyze.analyze_clip`)

- Decode settings:
  - `_stream_frames` decodes at `ANALYSIS_FPS=8`, fixed 384x216 (so vertical footage is squashed), rgb24, with tone mapping **after** the downscale. stderr goes to DEVNULL.
  - HDR (transfer `smpte2084`/`arib-std-b67` only) goes through `vfx.tonemap_filters`.
  - Wide-gamut SDR (`color_primaries == bt2020` and not HDR) goes through `vfx.gamut_filters`. This is the same conversion as the renderer.
- Per-frame measures: sharpness (Laplacian), mean luma, blown/highlight/crushed shares, contrast, motion (frame diff), interest map, saturation, RGB mean.
  `_ExposureAcc`: a linear BT.709 luma histogram plus a log2 average over pixels that are neither clipped nor near black.
- Cuts: `spike = (raw - median_filter(raw,9)) / (median|raw - baseline| + 1e-5) > cut_sensitivity`, at least 0.4 s apart.
  Shots are the pieces of at least 0.5 s between cuts (the analysis covers at most 600 s).
- Detection at 2 fps (`DETECT_EVERY=4`): faces (`faces.detect`) and horizon (`compose.track_horizon(aspect=)`). The subject is blended toward a confident face.
- Scene colour:
  - `warmth = log2((R+4)/(B+4))`.
  - `classify_scene` checks in order: night, blue, golden, overcast, else daylight.
  - `base_ev = vfx.auto_exposure(log_avg, p995, highlight_share, label)`, section 7.3.
- `quality = 0.32 sharp + 0.20 bell(motion) + 0.19 exposure + 0.13 stability + 0.09 audio + 0.07 face`, smoothed.
- Stills: `analyze_still` runs `decode.ensure_renderable` and measures one frame with a 10 s nominal length. Quality is redistributed because a photo has no motion or audio.
- `ClipAnalysis` (pickled) fields: `info`, the per-frame arrays, `cuts`, `subject_x/y`, `face`, `horizon`, `colour`, `shots`, `is_still`, `capture_time`, `place`, `source_path`, `gamut_709`.
  `path` is the decoded file (the stabilised or converted copy); `label` is the original file name.
- `candidates(clip, min_len, max_len, stride=0.25)` slides windows inside shots, with a 0.10 s handle.
  Score = `mean quality + 0.08 tanh(6·arc) − 0.25·cuts_inside − edge_pen`.

### Music (`beats.analyze_music`)

`BEATS_VERSION` = 3 (2026-12-22; 2 on 2026-12-21). Bump it whenever the grid a song gets changes: the Studio's song step
makes `audio/song.json` again when its `beats_version` differs, and opening a project with a stale grid runs it (9.4).
The CLI analyses the song on every run (no cache).

- **Envelopes** (`_envelopes`): STFT at SR 22050, hop 512 (43.07 frames/s), window 2048, log1p(50|S|), positive
  flux, cleaned (`_clean`: 3-frame mean, 0.25 s median baseline subtracted, 99th percentile = 1). Frames are stamped
  at the window centre (`FRAME_OFFSET`). Full band (`onset_env`, `hits.json`) and three bands `PHASE_BANDS`
  0-200 / 200-2000 / 2000+ Hz (`BAND_NAMES` low, mid, high), each normalised on its own; their mean is the
  band-balanced phase envelope (offbeat hats cannot pull the grid off the kicks). `power=True` also returns each band's
  rise in linear power per frame, on one scale (for `_lanes`).
- **Octave** (`_estimate_bpm`): autocorrelation over 60-190 BPM with harmonic reinforcement and a log-Gaussian
  prior at 118, folded into 78-182. It only picks the octave now; its period is ~0.3% off (below).
- **Period** (`_fold_search`): the phase envelope is folded at trial periods within ±1.5% of that (coarse scan on
  the envelope's peaks, then two 10x finer zooms on every frame above 0.02, then a parabola); the period whose fold
  piles the onsets highest wins. Over a whole track a 0.27% error smears 1150 beats over 1.4 s, so the fold finds
  the period to ~0.001 BPM.
- **Phase** (`_phase`): the fold's peaks within half of the highest are candidates (beat, offbeat, 16ths); version 1's
  rule picks among them (median pulse strength + 0.3 x mean, `_pulse_score`).
- **Fit** (`_fit`): the sub-frame onset peak within ±P/6 of each beat (height ≥ `MIN_PEAK` 0.12), weighted least
  squares of peak time against beat number, three passes dropping outliers (3 x MAD, at least 1.5 frames).
- **Octave** (`_octave`, after the first fit). *Doubling*, if twice the tempo is ≤ 182 BPM: the doubled lattice's four
  bar places (at the grid's own phase, then a quarter period off) are checked for drum hits (max of the low and mid
  bands, padded a frame): 3 of the 4 with a lower quartile ≥ `DOUBLE_REL` 0.6 x the median on the grid's beats doubles it
  (version 2 doubled only on kicks half-way between the beats: a 174 BPM four-to-the-floor came out 86.9 before it; drum
  and bass, kick on 1 and 3& with snares on 2 and 4, still came out 86 with the grid on the snares; a 170 BPM break
  locked to its off-beat kicks at 85). *Halving*, if half the tempo is ≥ `HALF_MIN_BPM` 60: kicks (low median ≥ 0.3) on
  both beats of one parity and neither kick nor snare/body on the other two (both medians ≤ `HALF_REL` 0.25 x the kick)
  halves it, phase on the kicks (the fold range 78-182 gave every song under 78 BPM twice its tempo: 72 came out 144).
  A kick on 1 with a snare on 3 (half-time) is not halved: the snare beat holds no kick. Not resolved: a 70 BPM ballad
  with kick on 1 and 3 and snare on 2 and 4 is the same pattern as 140 BPM half-time and stays 140.
- **Tempo changes** (`_local_periods`, `_segments`): local tempo in 12 s windows every 3 s (autocorrelation, put in
  the octave nearest the global tempo, then folded); runs of windows within 1.2% (`SEG_TOL`) of each other, at least
  4 windows (`SEG_MIN`), are stretches. A stretch gets its own lattice (fold + fit over it) only if some stretch's
  lattice hits at least 25 points more of its beats than the whole-track lattice (`_hit_rate`, `SEG_GAIN`);
  a stretch at another tempo that gains nothing is dropped (the reel song's 228-240 s breakdown read ~106 BPM
  in a few windows). Lattices are joined at the switch that puts the most onset strength under the beats
  (`_stitch`). `BeatGrid.tempos` = `[(start s, bpm)]`, one entry for a steady song (entries within 1.2% of the one
  before are merged). `bpm` is the steady tempo, or 60 / the median beat interval when it changes.
- **Gradual tempo changes** (`_repair`, `_follow`): lattices are constant tempos, so a ritardando, accelerando or live
  drift was a staircase (up to 246 ms off). If a clear-pulse 12 s window has fewer than `FOLLOW_GATE` 75% of its live
  beats hit by the grid, or its beats sit more than `FOLLOW_OFF` 0.5 frame from their onsets (median), a dynamic-
  programming tracker (Ellis 2007: onset strength minus `FOLLOW_TIGHT` 100 x log(interval / local period)², the local
  period interpolated from the 12 s windows) runs over the track; its frames move to the sub-frame onset peak within a
  sixth of a beat and are smoothed by a weighted quadratic over 9 beats. Its beats replace the grid only in runs of at
  least `FOLLOW_RUN` 4 grid beats that are more than 0.5 frame off its beats, where it has an onset on ≥ `FOLLOW_HIT` 80%
  of its live beats and either hits 25 points more of them than the grid or (runs of 8+) as many, with its beats
  `FOLLOW_CLOSER` 0.75 frame (17 ms) closer to their onsets; and never when it is the same number of beats a steady half
  beat away (median offset ≥ P/4 with a 10-90% spread < P/8: an off-beat stretch). Looser rules took the reel song's
  steady 128 for 119 BPM over its 244-262 s breakdown (a free tracker finds synth notes there) and moved 28 beats of
  its 211-224 s stretch; with these the reel song's grid is unchanged (0.0 ms). Costs ~0.3 s when it runs.
- **Placement**: beats = frame / FPS + `FRAME_OFFSET` + `ATTACK_SHIFT` (0.010 s): the flux-peak stamp sat 10 ms
  before the attack on the synthetic kicks (and 8-15 ms on the reel song against an independent reference). The
  grid covers [0, duration); a beat up to 25 ms before 0 is put at 0.
- **Downbeats** (`_bar_phase`, with each band's raw strength per beat): when one pair (1+3 or 2+4) is heavier on
  both beats than the other pair (contrast ≥ 8%), the bands say whose pair it is: low (kick) ≥ 1.25 x the other pair's
  (+0.02) -> kick-led, the bars start on that pair (kick on 1 and 3 with a soft snare, half-time with the kick on 1 and
  the snare on 3); low no more than 1.1 x (+0.02) and more mid -> a snare/clap backbeat, the bars start on the other
  pair. With no pair structure, one beat ≥ 3% heavier than the rest is the downbeat; otherwise all four. Among the
  candidates the bars start where the song changes: per-beat loudness, the step from the two beats before to the two
  after, steps under `STEP_DB` 2 dB and the track's tail ignored, squared and summed per beat of the bar; a clear winner
  (≥ 1.3x) decides, else the clearly heaviest kick (≥ 3%), else the heaviest hit. Version 1 took the heaviest beat,
  which on a backbeat is beat 2 or 4 (the reel song's drop at 90.03 s fell on the 2); version 2 took every strong pair
  for a backbeat, so kick-led 1+3 and half-time music got its downbeats on the 2 or the 4 (0% of bar starts, even with
  9 dB section changes on bar 1). `BeatGrid.bar_pos` (0-3, 0 = downbeat) per beat. Equal hits with no section change
  (clicks, a kick-only loop) carry no bar information: their bar phase is arbitrary.
- **Per-beat strengths** (`_lanes`, `BeatGrid.beat_bands`, n x 3): each band's strongest onset within 50 ms (and a
  quarter beat) of the beat, scaled by that band's 95th percentile over the beats, clipped to 0..1. Low ≈ kick/bass,
  mid ≈ snare/clap/body, high ≈ hats/crash. Since `_clean` scales each band to its own loud hits, an almost silent band
  read as full strength (a kick-only track: 0.92 on every lane). Two corrections: *presence*, each band's power rise at
  the beats (95th percentile) in dB under the loudest band's, 0 at ≤ −40 dB, untouched from −25 dB (`PRESENCE_DB`;
  the kick-only track's hats −58 dB); and the *mid* lane minus what the kick explains, c x low with c the lower
  quartile of mid/low over the clear kicks (low ≥ 0.5) among the 32 beats around (a kick's body reaches past 200 Hz:
  −18 dB on one kick design, the mid lane read 0.93). The high lane keeps its own (hats played with the kick are
  common). For the Music page's beat view (song.json `grid.strength`, 9.4).
- **Confidence** (`_confidence`, `BeatGrid.confidence`, song.json `grid.confidence`): a track with no beat still got a
  grid (a pad 93.9 BPM, silence 99.4). hits = share of beats with an onset peak ≥ `MIN_PEAK` within 1.5 frames;
  contrast = mean phase-envelope strength on the beats against a quarter, half and three quarters of a beat off them;
  confidence = min(1, hits / 0.5) x clip((contrast − 1.5) / 1.5, 0, 1). Under `CONFIDENT` 0.5 the Music page greys
  the lines and says the grid is a guess. Measured: noise and a pad 0.0 (contrast 1.2), silence 0.0, a pad whose
  chords change every 2.5 s 0.31, every beat control 0.99-1.0 (half-time 0.989), the reel song 1.0.
- Sections: the top 3% of the loudness gradient, at least 4 s apart (unchanged; independent of the grid).
- `power` per hop feeds `motion.drops`.
- `cut_plan(grid, total, beats_per_cut, start)` produces the cut slots.
- **Measured** (2026-12-22, version 3; harness in the scratchpad, see the `beat-grid` rows of section 14): 70
  synthetic tracks with known beats from three generators and two kick designs: 60-178 BPM four-to-the-floor, noise,
  pad, progressive-house offbeat hats and bass, intros, swing, breakdowns, backbeats, kick-led 1+3 (pop and rock, soft
  snare), half-time, hip-hop, drum and bass, breakbeats at 136 and 170, jitter, 9 minutes, three tempo jumps, two
  ritardandos, an accelerando and a ±2% live drift. Steady tracks: tempo within 0.003 BPM of the true one (60-77 BPM now
  their own tempo, was double; drum and bass and the 170 break now 172/174/170, were half), every beat within 8.5 ms
  of the true onset (the builder's kick 0-2.7 ms; the other kick design a constant +4 to +8 ms: `ATTACK_SHIFT` was
  tuned on the first, less than a frame at 30 fps either way), 100% of true bar starts on a downbeat (kick-led 1+3,
  half-time, pop with 9 dB sections: 0% in version 2). Tempo ramps: 99.2-100% of beats within 20 ms (max 9.6-20.4 ms;
  version 2: 29-85%, max 122-246 ms), the drift 100% (max 19.5 ms; was 28%, 237 ms), the accelerando 99.3% (one beat
  35 ms at the start of the ramp; was 83%, 229 ms), downbeats 98.5-100%. Not resolved: a 70 BPM kick 1+3 / snare 2+4
  ballad comes out 140 (the half-time pattern); equal hits with no sections have an arbitrary bar phase. The reel song ("I Remember", 547.6 s): 128.000 BPM (was 128.343), phase against an independent
  onset reference flat: drift −0.02 ms per 12 s (was a +31 ms per 12 s sawtooth, −229..+201 ms); the 12 s windows
  led by the beat are within ±3.4 ms (full band, 34 of 45) / ±12.6 ms (kick band, 39 of 45); the 9 full-band
  windows led by offbeats (no kick there) sit at exactly half a beat. Version 3 gives the reel song exactly version 2's
  grid (1169 beats, max difference 0.0 ms, same downbeats); its mid lane now shows the claps (mean by beat of the bar
  0.14 / 0.41 / 0.17 / 0.50, was 0.40 / 0.57 / 0.46 / 0.64). CPU 1.14 s (version 2 0.83 s, version 1 0.72 s; decode not
  included): the tracker runs (the gate trips in its breakdowns) and changes nothing.

---

## 6. Editing decisions

### 6.1 Data structures (`edit.py`)

`Segment` is one shot on the timeline. Its field groups:
- **Timing:** `src`, `src_in`, `src_out`, `timeline_start`, `duration`, `speed`, `ramp`, `reverse`.
- **Blends:** `transition`, `trans_dur`, `lead_in`, `tail_out`, `trans_locked`. Lead and tail are **timeline** seconds.
- **Shot bounds:** `shot_start`, `shot_end`, the detected camera shot the window came from (for spare footage).
- **Motion and framing:** `zoom_from`, `zoom_to`, `pan_from`, `pan_to`, `shake`, `subject_x/y`, `frame_zoom`, `frame_x/y`.
- **Composition:** `horizon_y`, `horizon_conf`, `roll`, `face_conf`, `face_x/y`.
- **Orientation:** `turn`, `flip` (copied from `ClipAnalysis.turn/flip` by `_make_segment`; `width`/`height` are already the turned picture's). `summary()` shows `turnN` / `flip:h`.
- **Clip info:** `width`, `height`, `fps`, `src_duration`, `label`, `is_still`, `is_hdr`, `scene`, `highlight_share`.
- **Story:** `is_hook`, `score`, `place`, `new_place`.
- **Per-clip look:** `fx_enabled`, `grade_mode`, `grade_custom`, `blur_mode`, `lut_enabled`, `lut_path`, `lut_strength`, and `base_ev`, `base_on`, `exposure_nudge`, `warmth_nudge`.

`EditPlan` holds `segments`, `duration`, `grid` (unshifted), `style` and `places`. `summary()` is the `--dry-run` EDL:
one line per shot with the time, duration, label, source in-point, transition, zoom, scene and any non-default
extras (`x/y/s`, `fx:off`, `grade:…`, `blur:`, `reversed`, `lut:…`, `base:off`, `ev±`, `exposure±`, `warmth±`).

### 6.2 Automatic edit: `build_plan(analyses, grid, style, *, duration, seed, hook_clip, order, xfade, hook_at, music_start)`

1. **Grid.** With fewer than 4 beats, an even 110-BPM grid is used.
   With `music_start`, the grid is shifted into played time and slot 0 starts at 0, so every cut lands on a heard beat. Measured: within 17 ms; previously 183–250 ms off.
   `slots = beats.cut_plan(grid, duration, style.beats_per_cut)`, where `beats_per_cut` cycles.
2. **`MIN_SLOT`** = `max(0.30, 0.55 × shortest slot)`. With more than 50% stills: `max(MIN_SLOT, 0.6 + 0.8 × still_share)`.
3. **Hook hold**: `style.hold_first` extends slot 0 by **whole beats**.
4. Slots shorter than `MIN_SLOT` are merged backwards.
5. **Candidate pool** from `analyze.candidates`. With `seed != 0`, each candidate gets a bias `uniform(-0.09, 0.09)`; this is how variants differ. Seed 0 is deterministic.
6. **Order**:
   - `score`: every slot draws from the whole pool.
   - `chronological`: places in first-visit order; slots are shared out by footage duration (largest remainder, ≥1 per place); each slot takes a consecutive band of its place's candidates.
     A single forward cursor plus `no_rewind` means a take is never replayed from an earlier moment.
7. **Slow motion**: only when there are more than 3 slots, the `style.slowmo_count` strongest-beat slots (excluding slot 0) play at `style.slowmo_rate`, with a stronger push-in (zoom `1.0 -> max(z1, 1 + (z1−1)·1.4)`).
8. **`_pick`** rejects spans shorter than 0.85× the need and windows overlapping a used window of the same file by more than 0.15 s. Penalties: same file as the previous shot −0.30, over the clip budget −0.45, no room for a blend −0.12.
   Fallback chain: hook rules, scoped pick, shrink (0.75/0.5/0.35), forward places (chronological), speed-up (score only), any piece of at least 0.4 s (score only), skip.
9. A shortfall is trimmed to **whole beats** so later cuts stay on the beat.
10. **Per shot**:
    - `new_place` (only after the previous place held ≥2 shots) forces `whip`.
    - Zoom follows `style.zoom_mode` (`in`/`out`/`alternate`/`none`). Stills get Ken Burns.
    - Transition: `style.transition`, where `mixed` is `["flash","cut","whip" if style.whip_pan else "cut","dip"][idx % 4]` (whip only for `hype`). Slot 0 is always `cut`. Downbeats force `flash` for flash/mixed styles.
    - Shake when the beat strength is above 0.55.
    - `_make_segment` copies composition, scene, HDR and `base_ev` from the analysis.
11. **After selection**: fold short shots, top up to the full duration (the last shot is trimmed to a beat first; in the top-up loop any place change sets `new_place` and gets `whip`, with no ≥2-shot requirement), `_assign_transitions`, recompute `timeline_start` cumulatively.

### 6.3 Blended transitions

- `_assign_transitions(segments, style, enabled)`: a cut gets a blend when its shot index `i` (1-based from the
  second shot) satisfies `i % style.xfade_every == 0` and it is not a `new_place`, `trans_locked` or already-blended
  shot. Skipped shots still use up their index. The name is `xfade_pool[picked % len(pool)]`, and `picked` advances
  only when `_blend` succeeds. **This also runs for shot lists**; use `trans=cut` or `--no-transitions` to prevent it.
  Studio builds always pass `--no-transitions` (section 4.6).
- `_blend(prev, seg, name, want)`: the blend is **centred on the cut**.
  - `half = min(want, 0.6·prev.dur, 0.6·seg.dur)/2`, limited by spare source on each side, divided by the speed at that edge. Reversed shots swap sides; stills have infinite room.
  - Refused if `half < min(0.08, want/2)`.
  - On success it sets `seg.trans_dur = 2·half`, `prev.tail_out += half`, `seg.lead_in += half`.
- Catalogue (`vfx.py`):
  - `HEAD_EFFECTS = {cut, flash, dip, whip, glitch, shutter}`: hard cuts with an effect on the incoming head (`head_filters`).
  - `XFADE`: a name -> ffmpeg xfade dict. `squeezev` is a custom expression, because the built-in segfaults in 8.1.1.
  - `ALL_TRANSITIONS = sorted(HEAD_EFFECTS | set(XFADE))`.

### 6.4 Shot lists: `build_shot_plan(analyses, specs, style, *, grid, xfade)`

- Each name must match exactly one clip by lowercase basename or label.
- A non-ramped video that runs past the clip end by more than 0.05 s is an error.
- Photos ignore `in` and `speed`. Their Ken Burns follows `kb=` (4.5); without it, zoom in with an alternating drift.
- A spec's `turn`/`flip` must equal the analysis's (`ClipAnalysis.turn/flip`, set by `cli` from the shot list); otherwise `SystemExit`.
- Named blends are honoured even with `--no-transitions` (length `style.xfade_dur`, or 0.25); with no spare footage they become a cut, with a note.
- Studio builds always pass `--no-transitions --no-place-cards`, so a Studio blend comes only from a shot's `trans=`.
- Not set in shot plans: `new_place` (so only one place card), shake, slow motion.
- An empty slot (`ShotSpec.gap`) becomes `edit.gap_segment(dur, trans)`: `src` `@black`, label `(empty: black)`,
  `gap` and `is_still` true (so `_blend` gives a blend into or out of it all the overlap it wants, as a photo does),
  `fx_enabled`, `lut_enabled`, `base_on` false, zoom 1, scene `black`. The `--dry-run` line reads
  `2.00s +1.50s  (empty: black)  @ 0.00s black cut ...` with no extras. `edit.ramp_shortfalls` takes an empty slot as an
  endless still, so a blend from a ramped shot into one is counted as for a clip (checked: bounce@0.26 then
  `@black trans=fade` needs the same 0.20 s tail as a clip with room; without the fade 0).
- Ignored: `-d`, `--variants`, `--seed`, `--order`, `--hook-clip`.

### 6.5 Loop tail: `add_loop_tail(plan, dur=0.8)` (`--loop`)

Appends a copy of shot 1 that is all lead-in, playing the source just before the opening and
fading into the first frame. It does **not** update `plan.duration`.

### 6.6 Ramps and punch-ins (`motion.py`)

- Ramp presets `smash`, `bounce`, `rush`. `DEFAULT_FAST=2.2`, `DEFAULT_SLOW=0.4`, `EASE=0.28` (smoothstep).
  - `setpts_expr` builds a balanced expression tree (`_balanced_sum`), because a flat ~100-term sum fails in ffmpeg's parser.
  - `resolve_ramps`: hand ramps are strict (`SystemExit` if they don't fit). The message names the source needed, the
    blend out of the shot and how much is missing: `shot 12: IMG_4490.MOV needs 1.27s of source from 33.94s for a bounce
    ramp; the clip is 34.98s long, so 0.23s is missing`.
  - **Does a ramp fit:** `ramp_fit(seg, ramp) -> (span, room)`, used by `resolve_ramps` and by the build pre-check.
    `span = source_span(keyframes(ramp, dur), dur)`; `room = min(src_duration, shot_end) - src_in - tail_out × (last
    keyframe speed)` (a still: `src_duration`). It fits when `span <= room + FIT_TOL` (1e-3). In a shot list
    `shot_end` is the file's end (`build_shot_plan` gives every segment `shot_start` 0 and `shot_end` = clip
    duration), so a detected camera cut never limits a Studio ramp; only the planner's segments end at cuts.
  - **The blend quirk:** named blends are made in `build_shot_plan`, before ramps are resolved, so `_blend` measures a
    ramped shot's spare footage from `src_in + dur × speed` (the shot's own `speed`, ignored by the ramp) and lends
    `tail_out` from it; the ramp must then fit with that `tail_out` at its last speed. The pages therefore keep the
    largest blend tail `_blend` could take free after a ramp (`ramp_tail`, below); the engine was left as it is.
  - **`edit.ramp_shortfalls(specs, clips, style)`**: the hand ramps of a shot list that the engine would refuse,
    without analysing anything. `clips`: lowercase name -> (probed duration, is photo). It builds stub segments with
    `build_shot_plan`'s timing fields (`src_out = min(in + dur × speed, duration)`, `shot_end` = duration, reverse
    dropped on ramps, shot 1 a cut), runs the same `_blend` for a blend into the next shot, and tests `ramp_fit`. For
    each misfit it returns `need`, `blend`, `room`, `clip_dur`, `latest_in` (the latest in-point on the shot list's
    1 ms grid that fits, by bisection: the room only grows as the in-point moves earlier), `shift` (`in -
    latest_in` rounded up to 0.01 s; `None` if not even an in-point of 0 fits) and `hit` (the hit it was checked
    at). **A ramp without a hit must fit at every hit the engine could pick**: `pick_hit` puts it on the strongest
    beat in 25-75% of the shot (45% with no beat there), chosen for the music, not the fit, and a smash's span
    moves a lot with its hit (2 s shot: 1.45 s of source at 25%, 3.25 s at 75%). The beat is unknown without the
    music analysis, so the hit-less ramp is checked at the hit (45%, or 25-75% in 1% steps) that lacks the most
    (`worst_hit`; span against hit is monotone for all three presets: smash and bounce need the most at 75%,
    rush at 25%). Until 2026-12-20 it was reported only when *no* hit fitted, so a hit-less smash at
    33.997 s on IMG_4490 passed the pre-check and failed in the engine (`0.05s is missing`); 16 of the review
    fuzz's pre-check/engine disagreements were of this kind. Measured: 600 random hit-less shot lists
    (`build_shot_plan` + `resolve_ramps` with one fake beat per shot at 25, 30 ... 75% and `drops` stubbed):
    the pre-check passed exactly those that built at every beat, and for every refused one `latest_in` built at
    every beat and `latest_in + 1 ms` failed at one. The Studio pages write the hit they check (`STUDIO.fitRamp`
    pins a missing hit at 45%), so hit-less ramps come only from older saves and hand edits. Measured against the engine (`build_shot_plan` +
    `resolve_ramps` on cached ShalliTibba analyses, random shot lists of 4 videos and a photo, random presets, hits,
    speeds, in-points near the clip end, blends/head effects/reverse after the ramp): 900 of 900 verdicts agree; for
    all 534 refused ones the message's in-point builds, `latest_in` builds and `latest_in + 1 ms` does not.
  - Automatic ramps skip shot 0, stills, shots under 1.4 s, blended shots, and shots whose speed differs from 1 by more than 0.02. An automatic ramp that does not fit lowers `fast` in 0.2 steps (down to 1.3) before it is skipped. Score = beat strength + 1.0 on a drop + 0.8 × motion. The preset is `bounce` for shots ≥1.6 s, else `smash`.
- `drops(grid)`: needs a loudness rise as well as a harder attack. Onset strength alone flagged every breakdown and was rejected.
- Punches: `LEVELS` for `light`/`on`/`heavy`. `pulse_sum` builds the zoom and flash expressions.

### 6.7 Styles (`styles.py`)

| Style | beats_per_cut | transition | zoom | xfade pool / dur / every | ramps / punch | duration |
|---|---|---|---|---|---|---|
| `punchy` (default) | [2,2,2,4,2,2,1,1] | flash | (1.0,1.10) alternate | zoomin, pixelize, hblur / 0.18 / 4 | 1 / on | 22 |
| `hype` | [1,1,2,1,1,1,2,4] | mixed (+whip) | (1.0,1.16) alternate | pixelize, hlslice, zoomin, squeezev, distance / 0.12 / 3 | 3 / heavy | 18 |
| `cinematic` | [8,8,4,8,4,4] | dip | (1.0,1.05) in | fade, fadeblack, smoothleft, smoothright, radial / 0.55 / 2 | 0 / off | 28 |
| `vlog` | [4,4,2,4,2,4] | cut | (1.0,1.04) alternate | fade / 0.30 / 5 | 0 / off | 30 (keep_audio) |
| `story` | [8,4,8,8,4] | cut | (1.0,1.06) in | fade / 0.60 / 2 | 0 / off | 35 (keep_audio) |

Styles also carry `saturation`, `contrast`, `warmth`, `vignette`, `sharpen`, `shake`, `slowmo_*`,
`speedup_rate`, `hold_first`, and the film finish `halation`, `bloom`, `grain`, `fringe`.
`caption_style` and `freeze_hook` are **unused**. The Studio default style is `vlog`; Studio builds
switch off the style's colour filters.

### 6.8 Captions (`captions.py`, `cli._build_cues`)

- ASS at 1080x1920. Styles in `STYLE_BLOCKS`: `pop`, `subtitle`, `lower-third`, `hook`, `place`, `track`.
- `_escape` runs before `_wrap`.
- Sources:
  - `--hook` (style `hook`, from 0.12 s to `min(2.6, 0.22·dur)` or `--hook-dur`);
  - place cards (default on when there is more than one place);
  - `--captions`: an `.srt` goes to `parse_srt`; multi-line text goes to `beat_cues`; one line goes to `chunk_script`;
  - `--transcribe` (faster-whisper; re-render);
  - `--track-text` (re-render).
- Burned in with `subtitles=captions.ass:fontsdir=.`, with ffmpeg's cwd set to the ASS file's folder.
- `_build_cues(..., music_start=)`: multi-line captions go to `beat_cues` with `grid.beats - music_start` (reel
  time; the grid is track time). Until 2026-12-21 the track times were used as they were: with a music start of
  40 s at 128 BPM every cue sat 156 ms off the heard beat (measured with a stubbed `write_ass`); now 0 ms. Like the
  cuts, ramps and punch-ins, the cues ignore `--music-delay`.

---

## 7. Render and colour pipeline

### 7.1 Flow (`render.render` -> `_render`)

1. Remove stale `reelmaker_<pid>_*` tmpdirs of dead processes, then create a private tmpdir.
2. `workdir` = the folder of the captions file, else the tmpdir. Files are referenced by bare name, because Windows absolute paths break the filtergraph parser.
   - The final join pass and the single-graph pass (`run_pass`) run with `cwd=workdir`.
   - Each per-shot ffmpeg in the parallel path (`_render_shots.one`) runs with `cwd=<shot cache root>` (`_cache_root(opts)`).
     Every file a shot chain opens by bare name must therefore be written into the cache root too: `_render` places
     LUT copies there (`_place_lut(src_lut, root)` when parallel), and `_shot_job` writes generated cubes there
     (`vfx.write_generated(root, ...)`).
3. LUTs are placed as content-named copies (`_place_lut` -> `lut_<sha16>.cube`). The sidecar is read first into `opts.lut_shoulder`. Per-shot LUTs go into `opts.lut_map`.
4. Light-leak texture; ramped kept audio is resampled in numpy (`ramp_audio`).
5. Choose a path:
   - **Parallel** (default, when there are >1 shots and no sky): `_render_shots` renders each shot to a lossless mkv in the shot cache (libx264 `-qp 0` ultrafast). Workers = `max(2, min(8, cpus//4))`, most expensive first. A 0-frame result raises and is never cached.
     Then `build_graph(prerendered=...)` joins them. Cache details (`.ok` contents, dedup, adoption, sweeps) are in section 4.4.
   - **Single graph** (`--no-parallel`, one shot, or sky replacement): one graph with every source.
6. The graph text is `SWS_PREFIX + graph`, written to a temp `.txt` and passed with `-filter_complex_script`.
7. Output goes to `<stem>.part<ext>`, then `os.replace`. A name containing `.rendering` (Studio scratch) is written directly. A failure keeps the previous reel.
8. Progress JSON goes to the file named by env `REELMAKER_PROGRESS`.

Frame exactness:
- `frame_spans` rounds shot boundaries on the reel clock; `frame_aligned` snaps lead and tail to whole frames.
- `_src_window` reads `RETIME_PAD = 0.12` s extra. Input-side seek is `-ss (window − SEEK_PAD 1.0)`.

### 7.2 Exact per-shot filter order (`render._video_chain`)

1. Trim and retime timestamps: a ramp uses `trim` + `setpts=motion.setpts_expr(...)`; reverse and normal use `trim` + `setpts=(PTS-STARTPTS)/speed`.
2. Orientation: `vfx.orient_filters(seg.turn, seg.flip)`: `transpose=clock` (90), `hflip,vflip` (180), `transpose=cclock` (270),
   then `hflip` (180 + mirror is `vflip`). Nothing for an unturned shot, so its chain and shot-cache key are unchanged
   (checked: the filter scripts of a 4-shot list are byte-identical before and after). transpose/hflip/vflip keep the pixel
   format: on an HLG clip the graph has no auto-inserted scaler and frames leave libplacebo as yuv420p10le.
   Roll: `rotate`, if more than 0.05°.
3. Crop: `crop=cw:ch:cx:cy` from `_crop` = `_fit_aspect(_crop_916(...))`. That uses `compose.manual_window` (exact placement, no levelling) when `seg.frame_zoom > 0`, which `build_shot_plan` sets only for `y=` or `scale=`; otherwise `compose.crop_window` with `level=opts.level`. `x=` alone only overrides `subject_x`.
4. HDR or gamut:
   - If HDR and not the GPU path: `vfx.tonemap_filters(opts.tonemap, out=yuv420p10le|yuv420p)`.
   - Else if wide-gamut SDR: `vfx.gamut_filters(info)`.
   - `gpu_frame = hdr and tonemap=="auto" and not interp and libplacebo_ok()`.
5. Retime: `vfx.retime`. That is `minterpolate` (mci/aobmc/bidir) for speed < 0.95 with smooth slow motion, else `fps=`; plus `tmix` motion blur for speed > 1.05 (2–5 frames; `light` = 2; none on ramps).
6. Framing:
   - GPU: `vfx.libplacebo_frame(...)` tone maps, zooms, pans and scales in one pass at 10 bits.
   - Otherwise: `scale` to output × `supersample` (1.45; 1.0 for previews), `setsar=1`, then `zoompan` (`d=1`) with zoom, pan, shake and the beat punch-ins.
7. Reverse (`tpad`, `trim`, `reverse`) or head hold (`tpad start clone`).
8. `_look_filters`: `unsharp` (only when the look is enabled, `fx_enabled`, and sharpen > 0.01).
9. **`_finish_filters`, the 16-bit block**: `vfx.ENTRY_16`, then the parts below, then `vfx.EXIT_16`. If no part applies, the block is omitted.
   1. **Grade LUT**: `vfx.grade_filters(_scene_ops + _look_ops)` produces `lut3d=file=reelmaker_grade_<sha16>.cube:interp=tetrahedral`. This replaces 8-bit `eq`/`colorbalance`. `_scene_ops` = custom grade, or style contrast × `contrast_damping` + `SCENE_GRADE[scene]`.
   2. **Base correction**: `vfx.base_filters(ev, warm)` produces `lut1d=file=reelmaker_base_<sha16>.cube`. `ev = (seg.base_ev if look.base and seg.base_on else 0) + seg.exposure_nudge`; `warm = seg.warmth_nudge`.
   3. **Chroma fringe**: `rgbashift`, `style.fringe × --film-look`.
   4. **Film LUT**: per-shot `lut_path`, else the reel `--lut` (if `lut_enabled`), at strength > 0.005, built by `vfx.lut_filters`. It applies even with `fx=off`.
   5. **Highlight shoulder**: `lut3d=file=reelmaker_shoulder_v4.cube`, unless `highlights` is off, or the LUT strength ≥ 0.5 and its sidecar says `shoulder:false`.
   6. **Halation + bloom**: `vfx.halation_bloom(halation × film_look × glow_damping, bloom × ..., w, h, tag)`, when `fx_enabled`.

   Gating summary: grade ops, fringe, `unsharp`, vignette and grain need `_clip_on` (look `enabled` **and** `seg.fx_enabled`).
   Halation/bloom need only `seg.fx_enabled`. The base correction (`_base_ev`: `L["base"]`, `seg.base_on`), the film LUT and
   the shoulder (`L["highlights"]` + sidecar) ignore both, so they still run with `fx=off` or `enabled:false`.
10. `_post_filters`: `vignette` (8-bit, so after the block).
11. Grain: `noise=alls=...:allf=t+u`.
12. Sky replacement: `maskedmerge` in gbrp.
13. Head transition effect (`vfx.head_filters`) when the transition is not an xfade.
14. Exact length: `tpad=stop_mode=clone:stop_duration=2`, `trim=end_frame=N`, `setpts=PTS-STARTPTS`, `settb=1/fps`, ending in `[v{idx}]`.

**Empty slot** (`seg.gap`, `render._gap_chain`): input `-f lavfi -i color=c=black:s=<out_w>x<out_h>:r=<fps>:d=<lead+dur+tail+0.5>`
(`_source_input`; nothing is opened from disk, `_shot_job`'s cache key uses the source string instead of a file's
size/mtime), chain `format=yuv420p, setparams=bt709 primaries/trc/matrix range=tv, setsar=1`, the head effect into it
when its transition is not a blend, then step 14. None of steps 1-13: no grade, film LUT, base correction, shoulder,
halation/bloom, vignette or grain, so nothing can lift the black. The reel-wide passes (beat flashes, light leaks,
captions/hook) still draw over it, as over any shot. Measured (360x640 30 fps, synthetic 3-shot list, 1.5 s slot in the
middle, kodachrome LUT, then portra + halation 1 + bloom 1 + film look 1): the slot's 45 frames are Y 16 exactly (max 16),
U = V = 128.000, frames 60-104 exactly; the reel 5.500 s like its control; shot 3 bit-identical to the control's, shot 1 47 dB
(encode); music samples identical to the control's over the whole reel (max difference 0, no clip sound kept). `trans=fade`
into and out of it blends through to black (37 full-black frames); `flash` into it: one white frame (Y 235), then 16;
`dip` out of it ramps 16 -> 137. Parallel and single-graph (`--no-parallel`) paths both give the same black; a slot as
the first and last shot with `--loop` and `--keep-audio` renders (the slot is silent there; music goes on).

On main, steps 9.1–9.6 do not exist. Instead there are 8-bit `eq`/`colorbalance` from `_scene_filters`,
plus the old `vfx.halation()`, `bloom()` and `highlight_rolloff()`.

### 7.3 Colour internals

- `ENTRY_16 = setparams=...bt709...:range=tv,zscale=m=gbr:r=full,format=gbrp16le`
- `EXIT_16 = setparams=colorspace=gbr:range=pc,zscale=m=709:r=limited:dither=error_diffusion,format=yuv420p`
- **Grade cube**:
  - Ops are `("eq", contrast, brightness, gamma, saturation)` or `("cb", {...})`, rounded to 3 decimals so shots share cubes.
  - 65³ cube, values with 5 decimals. Name `reelmaker_grade_<sha16>.cube`.
  - `grade_apply` reproduces ffmpeg: `EQ_LUMA_ROUNDING=True` keeps eq's luma rounding, and chroma is scaled exactly (`GRADE_VERSION=2`; v1 drifted greys about 7 codes green).
- **Base cube**: 1D, `LUT_1D_SIZE 4096`. `gain_curve(x, g)` is a linear-light gain with a Hermite ease to white above `KNEE_LIN=0.75`. R gets `g·2^(w/2)`, B gets `g·2^(-w/2)`.
- **Auto exposure** (`vfx.auto_exposure`):
  - Target `EXPOSURE_TARGET=0.25` linear, raised by up to 0.3 stop for high-key scenes.
  - Deadband 0.10 stop, limit ±0.5.
  - Night and blue are never brightened; golden is held to ±0.25.
  - Brightening is capped so P99.5 ≤ `EXPOSURE_P995_CAP=0.95`.
- **Shoulder**: above `SHOULDER_KNEE=56/64` on max(RGB), OKLab chroma eases by `1 − 0.5·t^3`, and luminance is restored in linear light (gamma 2.4). The knee sits exactly on a lattice point; identity below it.
- **Halation/bloom**:
  - Half-size work. Halation threshold 0.80: an orange tight halo plus a wide red halo, weighted toward dark surroundings. Bloom threshold 0.70, gblur 0.035.
  - All screen blends at **opacity 1 with pre-scaled layers**.
  - `glow_damping(hs) = clamp(1 − max(0, hs−0.35)·2.5, 0.4, 1)`.
- `write_generated(folder, name, text)` writes atomically, or touches the mtime of an existing file so pruning keeps it.

### 7.4 HDR

- `vfx.LIBPLACEBO_TONEMAP`: spline, `peak_detect=0`, `contrast_recovery=0`, `apply_dolbyvision=0`, `gamut_mode=perceptual`, BT.709 tv. Each choice was measured (comments in `vfx.py`).
- `tonemap_filters(method="auto", out, npl=FALLBACK_NPL=140)`. The CPU path is
  `zscale=t=linear:npl=140 -> format=gbrpf32le -> zscale=p=bt709 -> tonemap=tonemap=<m>:desat=0:peak=<1000/npl> (7.1429) -> zscale=t=bt709:m=bt709:r=tv -> format=<out>`.
- Studio: proxies (`studio.make_proxy`) use `tonemap_filters()` (auto, libplacebo when available);
  the 270x480 picker loops (`studio_setup._loop_filters`) still force `tonemap_filters("hable")`.
- `TONEMAP_ALGORITHMS = ("auto","hable","mobius","reinhard","clip","linear","none")`, mirrored by `--tonemap`.
- `gamut_filters(info)`: BT.2020 SDR to BT.709 with no tone curve. Untagged transfer is assumed 709 and untagged matrix 2020_ncl, with a warning.
- HDR plus optical-flow slow motion cannot use libplacebo, so it is tone mapped to 8-bit before minterpolate.

### 7.5 Join, reel-wide passes, audio (`build_graph`)

- **Video fold**: `xfade` (when the incoming shot has an xfade transition and the overlap is ≥1 frame), else `concat`. Each followed by `settb=1/fps`.
  Then beat flashes (`eq=brightness=pulse_sum`), light leaks (screen blend in gbrp), and `subtitles`.
- **Audio**:
  - Kept clip audio per shot: `_audio_chain` with atrim, atempo steps, 15 ms fades.
  - Music: atrim, auto fade-out `max(0.4, min(1.2, 0.08·dur))`, `adelay`.
  - Ducking: `sidechaincompress` + `amix`.
  - `loudnorm=I=<-14>:TP=-1.5:LRA=11`, or `alimiter` with `--loudness off`.
- Dead or vestigial code: `render._grade`; and the `damp` parameter of `_look_filters` plus `extra['damp']`
  (set from `reel_damp(plan)` in `build_graph` and `_shot_job`, but feeding only that unused parameter). `reel_damp`/`vfx.look_damping`
  survive only to fill `look_report()['glow_damp']` for the Studio preview; halation/bloom use the per-clip `vfx.glow_damping(seg.highlight_share)`.

### 7.6 Encode and export

- H.264: `libx264 -preset P -profile:v high -level h264_level(w,h,fps) -pix_fmt yuv420p -x264-params colorprim=bt709:transfer=bt709:colormatrix=bt709:open-gop=0`.
- HEVC: `libx265 -tag:v hvc1` with the same colour tags.
- CRF 19 by default, or VBR with `--bitrate`/`--maxrate`, and optional `--two-pass`.
- Common: `-r fps -g 2fps -movflags +faststart`. Audio AAC 192k at 48 kHz.
- Studio presets are in section 9.6.

---

## 8. The look library

### 8.1 Bundled film LUTs

`reelmaker/luts/`: `velvia_50`, `kodachrome_64`, `astia_100f`, `provia_100f`, `portra_400`.
- t3mujinpack HaldCLUTs (MIT, `LICENSE-t3mujinpack.txt`), resampled to 33³, sRGB display-referred.
- `studio.FILM_LOOKS` gives default strengths: 0.70, 1.00, 1.00, 0.50, 0.50.
- These are the only LUTs the Studio offers (`/api/luts`, `/luts/<id>.cube`). Shot lists resolve them by bare name (`edit.resolve_lut`).
- `.gitignore` ignores `*.cube` except `reelmaker/luts/*.cube`.
- The user judged them "too basic" on 2026-12-19.

### 8.2 Own looks: `lookgen.py`

- 13 recipes in 3 moods:
  - teal-orange: blockbuster, commercial, sunset_teal, warm_earth
  - moody: bleach_lite, documentary, faded_matte, nordic, overcast_steel
  - vivid: clean_pop, glacier, slide_rich, travel_vivid
- `Look.apply(rgb)` works on display-referred Rec.709, in OKLab/OKLCh, in this order: hue bands, tone on L (toe slope 1), saturation/vibrance, density, split tint (skin/sky protected), skin hue lock + chroma floor (`SKIN_C_FLOOR=0.8`, `TAN_C_FLOOR=0.5`), gamut shoulder, highlight and shadow guards.
- Commands:
  - `python -m reelmaker.lookgen bake [--size 17|33|65] [--out DIR] [--look NAME ...] [--force]` writes `~/.cache/reelmaker/looks/<size>/<name>.cube`. The header carries a recipe-sha1 that includes a hash of `lookgen.py`, so code changes force a re-bake.
  - `python -m reelmaker.lookgen check --frames GLOB... [--controls GLOB...]` is the acceptance suite. It exits 1 on failure. Treat `--frames` as required.
  - `python -m reelmaker.lookgen preview --frames ... --previews DIR`.
- Check gates: `mono`, `jump`, `hue`, `tint`, `skin`, `warm`, `bump`, `brown`, `prim`, `sky`, `clip` (including **delivered** clipping through the real `EXIT_16`), `crush`, `strength`, and pairwise distinctness ≥ `DISTINCT_MIN=0.03` on real frames. Thresholds are listed in section 11.3.
- **Integration status: none.** Nothing imports `lookgen`. Looks are not in `FILM_LOOKS` and not resolvable by name in shot lists. Use them by path: `--lut ~/.cache/reelmaker/looks/65/<name>.cube` or `lut=<path>.cube@0.8`.
  They are designed to sit after base correction, which is where the pipeline applies film LUTs. `lookgen.cube_path(name, size)` bakes on demand.
- **Own looks cannot be chosen through master.json.** Both the per-shot `fx.lut` (`studio.shot_lines` writes `lut=<name>@v`
  only if the name is in `FILM_IDS`) and the reel `look.film` (`studio.film_look_args` returns `[]` unless the name is in
  `FILM_IDS`) are dropped for any other ID. `FILM_IDS` comes from `FILM_LOOKS` (the 5 bundled t3mujinpack LUTs). Studio
  integration needs new entries in `FILM_LOOKS`/`FILM_IDS` and a path resolver (for example `lookgen.cube_path`) in
  `film_look_args`, `shot_lines` and `edit.resolve_lut` (recipe in section 10, "Add a look").
- **Acceptance frames**: 7 real frames (`frame_dark_valley.png`, `frame_hdr_sunbeams.png`, `frame_overcast_snow.png`,
  `frame_people.png`, `frame_sky_snow_lake.png`, `frame_tents_colour.png`, `frame_turquoise_water.png`) plus their source
  segments (`seg_*.MOV`, `seg_tents_colour.MP4`). They are kept in
  `reelmaker-looks/_looks_review/frames/` (git-excluded, local only; never commit them). Scripts elsewhere may
  still name the old temporary scratchpad path `.../scratchpad/looks/test/`; read that as `_looks_review/frames/`. To regenerate: take each segment, the frame at t=1.5 s,
  a 9:16 centre crop scaled to 540x960, through the real render chain up to the 16-bit block (see
  `_looks_review/sheet/scripts/prep.py` and `_looks_review/sheet/work/prep.json`, which record the source paths, `base_ev`
  and the chain). New recipes must pass pairwise distinctness against all existing looks on these frames.

### 8.3 Candidate sources and licences (research in `_looks_review/looks_research.txt`)

| Source | Licence (as recorded in the research notes) | Where |
|---|---|---|
| spektrafilm (Andrea Volpato), spectral film simulation | CC BY-SA 4.0 for profiles and derived LUTs. Bundle in their own folder with attribution, the unchanged licence file and a CHANGELOG. Its GPL-3 code must not be copied in; it was run as an external tool. | `_looks_review/candidates/film/sf_*.cube`: 11 stocks, each with a `.json` (`"tool": "spektrafilm"`), plus `ATTRIBUTION.txt`, `CHANGELOG.txt`, `SPEKTRAFILM_LICENSE.txt`, `measure.json`, `measure_synthetic.json` (and `candidates/film_measure.txt`) |
| M-MODE LUTs (monoproxy/m-mode-luts) | 12 originals CC BY 4.0 (credit M-MODE, link m-mode.cam). Film looks CC BY-SA 4.0. Tri-X MIT. | `_looks_review/candidates/mmode/` |
| Spectral Film LUT (JanLohse/spectral_film_lut) | MIT (v0.20.1 confirmed in the notes). Generated LUTs are our output. Input spaces and stocks were undocumented and still had to be checked by running it. | 3 cubes, dropped from the comparison: `_looks_review/candidates/film/_dropped/sfl_{eterna500_3513,velvia50_slide,vision3_250d_2383}.cube` (+ `.json`, `"tool": "sfl"`) |
| Own looks | ours (MIT) | `_looks_review/candidates/mine/*.cube` + `check_report.txt` |

The notes reject sources with no clear redistribution licence (EaryChow AgX, Q-DDL, G'MIC
CLUTs, various free packs).

### 8.4 Comparison sheet

`C:/Users/visha/OneDrive/Documents/GitHub/reelmaker-looks/_looks_review/sheet/index.html` shows own looks against the
film candidates and M-MODE on the user's frames. It was built by the scratch scripts in `_looks_review/sheet/scripts/`
(`prep.py`, `render_all.py`, `metrics.py`, `match.py`, `equiv.py`, `contact.py`, `jpegs.py`, `build_sheet.py`, `template.html`).
The folder is git-excluded. Do not commit it: the cubes are large, and some are CC BY-SA.
**The user's picks from this sheet are pending.** Only the picked looks get Studio integration.

---

## 9. The Studio

### 9.1 Server (`studio.py`)

- `StudioServer(ThreadingHTTPServer)` binds **127.0.0.1 only**, with `SO_EXCLUSIVEADDRUSE` on Windows, so there is one Studio per port.
  The `Renderer` is constructed only after a successful bind, because `_clean_stale` deletes files.
- `Studio.active` is the open project. Each `Handler` captures it once per request (`self.project`, `self.root` = the data folder).
- Every response sends `Cache-Control: no-store`, plus `X-Studio-Project: <url-quoted id>` while a project is open
  (`Handler.end_headers`). `/luts/<id>.cube` also adds `Cache-Control: max-age=86400`, so that response carries two
  `Cache-Control` headers.
- `_foreign()` returns a bool: True when a `Host` or `Origin` header is present and is not `127.0.0.1:<port>` /
  `localhost:<port>`. A missing header is allowed. `_guarded()` answers **403** when `_foreign()` is True (as does
  `do_HEAD` for `/render/latest.mp4`).
- A second `serve`/`new` on a busy port forwards to the running Studio (`_bind` fails, then `_post_running(port,
  "/api/projects/open" or "/api/projects/new", body)`), and exits 0.
- A POST whose `X-Studio-Project` differs from the active project gets **409** with `project_changed: true`.
- `locate(path, lenient)` resolution: a folder with `project.json`; a data folder with `master.json` (legacy); a folder whose `studio/` or `picker/` holds `master.json`.
- `name_problem` validates names, including Windows reserved names. `reel_name` (used at build) raises **`SystemExit`**.

### 9.2 API routes

GET:

| Route | Response |
|---|---|
| `/api/projects` | `{active: <id>\|null, projects:[{id,name,path,footage,data,data_path,created,opened,status ("ready"\|"setting up"\|"needs song"\|"error"),clips,thumb,legacy,active:bool}], default_parent}` (works with no project open). Top-level `active` is the open project's id; each item's `active` is true for the open project (`project_public` gives the first six fields). |
| `/api/projects/thumb/<id>.mp4` | first catalogue loop |
| `/api/luts` | `{looks:[FILM_LOOKS + url], credit}` |
| `/luts/<id>.cube` | bundled LUT (ids in `FILM_IDS` only) |
| `/` | `index.html`, or `projects.html` with no project |
| `/<page>` | page from `WEB_DIR` (only names in `WEB_FILES`) |
| `/api/project` | `{id, name, path, footage, data, data_path, photos, legacy}` (`photos`: project.json `"photos"` is true; absent = false) |
| `/api/setup` | `setup_status(data)`; `stale`: `["song"]` while `audio/song.json`'s `beats_version` is not `beats.BEATS_VERSION` (`song_grid_stale`, cached by the file's mtime and size), else `[]` |
| `/api/songs` | `{current, found:[{path,name,size_mb}]}`: song files in the footage folder (any depth), the project folder and its `songs/` folder (`.`-names skipped) |
| `/api/files?dir=clips\|fx\|proxy\|audio` | `{files:[...]}` |
| `/api/song` | `audio/song.json` or null |
| `/api/master` | master.json |
| `/api/clips` | `picked_clips(root)` |
| `/api/render` | `Renderer.info()` |
| `/api/exports` | `{exports:[newest 20], presets:{key:label}}` |
| `/api/look_auto` | per-shot look report (cached in `look_auto.json`, keyed by version, shots, look, style and, when any is set, the files' orientations `file_orients(catalogue, shots)`, since a `clips.json` turn changes the build's shot lines; slow on a miss) |
| `/render/latest.mp4` | latest render (range requests supported) |
| `/proxy/<file>[@t<deg>][h].mp4` | proxy, made synchronously if missing. A turned or mirrored clip's copy carries `orient_tag` (`IMG_9841@t270.mp4`, `IMG_4535@h.mp4`), so a change of orientation is a new copy; `make_proxy` reads the tag (only when the whole name is not itself a catalogue file's proxy name or a footage file's stem: `selfie@h.jpg` is served as itself, measured: the old code served `selfie.jpg` mirrored) and applies `vfx.orient_filters` (a photo: `orient_image` in Pillow) (`make_proxy`: libx264 crf 27 veryfast, 540 short side, 30 fps; HDR via `tonemap_filters()` auto). A photo (`still` entry, or a still extension when not catalogued): `_still_proxy`, the upright picture (`studio_setup.open_upright`) as a 10 s (`PROXY_STILL`) still video, `-tune stillimage`, bt709 matrix and tags |
| other | static file from the data folder |

POST:

| Route | Body | Effect |
|---|---|---|
| `/api/projects/new` | `{name, footage, parent?, music?, photos?}` (`photos` default true) | create, activate, start setup. Returns `{id, path[, warning]}`; 400 on validation, 409 if the current project is busy, 503 if `studio_setup` is unavailable (`SetupUnavailable`) |
| `/api/projects/open` | `{id}` or `{path}` | activate; returns `project_public` + `ok`. 404 unknown id, 400 bad path, 409 only if the current project is rendering/exporting **and** the target is another project |
| `/api/project/photos` | `{on: bool}` | include or leave out photos: `studio_setup.set_photos` writes project.json `"photos"` (400 for a legacy project without project.json, either direction: it stays videos only). Runs nothing: the Overview then posts `/api/setup/run {steps:["scan","analyse","loops"]}` |
| `/api/setup/run` | `{steps?}` | start setup; returns `{ok, setup}`. 409 if a job runs, 503 if `studio_setup` is unavailable, 400 for unknown steps |
| `/api/song` | `{path}` | run song analysis (`run_song`, steps `["song"]`; path not inside the data folder). Returns `{ok, setup}` |
| `/api/song/upload?name=<file name>` | the file's raw bytes (`Content-Length` required; the Music page sends `application/octet-stream`) | the Browse button. Read **before** the JSON body parser (`_post`). Everything that can be refused is checked **before the body is read**: foreign request 403, no project 409, other project id 409, bad name 400, no `Content-Length` 411, over `SONG_UPLOAD_MAX` (300 MB) 413, not a project folder / `songs/` inside the footage folder / `project_paths` fails (legacy) 400, a setup job running here (`Studio.setup_running`) 409. Any answer given while body bytes are unread first reads and drops them in 1 MB pieces (`_json` -> `_skip_body`, counted by `do_POST`'s `_unread` and `_upload_read`), so a browser still sending gets the JSON answer instead of a reset connection; only 411/413 close without reading. `song_upload_name`: base name only (any `/` `\` folder part dropped, so `../../x.mp3` is `x.mp3`), `<>:"|?*` and control characters -> `_`, trailing dots/spaces cut, stem at most 120 chars, a device name prefixed `_` (`con.mp3` -> `_con.mp3`), suffix in `SONG_EXTS` (lower-cased). `store_song_upload` first deletes `songs/.upload_*.part` older than an hour (`clean_upload_parts`, also run when a project folder is activated), then streams the body in 1 MB pieces to `<project>/songs/.upload_<hex>.part` (never in memory; SHA-256 on the way; socket timeout `SONG_UPLOAD_TIMEOUT` 60 s -> 400 "the upload stalled"), refuses a short body, refuses the same bytes as `audio/full.mp3` (the Studio's own re-encoded copy: Browse hides the path, so `/api/song`'s "not the Studio's own copy" check is made on size + SHA-256, under any name), checks ffprobe finds an audio stream (`_has_audio`, below-normal priority), then under `_upload_lock`: a free name -> `os.replace`; an existing file of that name with the **same size and SHA-256** is reused (`reused: true`); a different one is kept and the upload becomes `<stem> (2).<ext>`, `(3)`, ... The `.part` is always deleted. Then `start_job(... "run_song", path)` as `/api/song` (the master then names it `songs/<name>`, 4.1). Returns `{ok, setup, path, name, reused}`. 400 also for empty / short body / no audio / own copy, 500 disk error, 503 setup unavailable; a job that started during the copy -> 409 with **the file kept** (`{error, setup, path, name, reused}`; listed by `/api/songs`). The server speaks HTTP/1.0 (one request per connection); a move to HTTP/1.1 relies on `_skip_body` so an unread body is never parsed as the next request |
| `/api/render` | `{profile?: "best"\|"preview"}` | `Renderer.schedule` |
| `/api/export` | `{preset \| "custom", custom?}` | queue an export. An identical export (same out path and same master snapshot) already queued or running is not queued again: 200 with `dict(renderer.info(), note="already queued: <label> of this same reel")` |
| `/api/render/cancel` | `{kind?}` | cancel |
| `/api/reveal` | `{path}` | Explorer `/select,` (only under `studio_out`) |
| `/api/master/<section>` | section payload | `save_section`, then `reconcile_reel` for picks/shots and `follow_regrid` for shots/music (a music start still at song.json `regrid.from` moves to `regrid.to`; see the `song` step in 9.4). Returns `{ok, saved, rev, file, changes, render}` |

Errors and extras:
- `/favicon.ico` -> 204. `do_HEAD` supports pages and `/render/latest.mp4`.
- With no project open (`_no_project`): any `/api/` route other than the project routes -> 409 `no project is open`; other paths -> 404.
  `/index.html` with no project -> 302 to `/projects.html` (`_page`).
- Unmatched POST -> 404. Save errors -> 400 (an unknown section raises `ValueError` in `save_section`). `GET /api/master` unreadable -> 500.
- `/proxy` failures: 404 `no source clip`, or 422 when ffmpeg failed. Failures are cached in `_proxy_failed` per source size/mtime.
- `/api/files` lists at most 2 path levels and skips `.part` files.

### 9.3 Save model

- **Server**: `save_section` runs under `_master_lock`. It validates, copies the current file to history, replaces the **whole section**, and stamps `saved` and `rev`. It writes a temp file and then `_replace` (40 retries for Windows locks). A failure deletes the new history copy.
- **`reconcile_reel`** (`_reconcile_reel`): replaces shots whose clip is no longer picked with unused picked clips (love first, same category, same orientation). It rewrites both `shots.shots` and `shots_state` and keeps `look`. Empty slots (gaps) are skipped: they have no clip to un-pick.
  - A candidate must be at least `span + 0.1` s long, `span = src_span(shot) + ramp_tail(shots, i, style)`: a ramped
    shot's real source span plus room for a blend out of it (it was `dur·speed·1.5`, a guess that could be short). The
    in-point is centred on the new clip's window and kept `span + 0.05` s from its end. Rank = `(not love, different cat, different vertical, −id)`.
  - The replaced shot gets `x=None` for vertical clips (else 0.5), `scale=None`, `y=None`, `note="auto: replaced <file> (no longer picked)"`, and `in` centred on the new clip's window. "Vertical" is as the reel sees it: the catalogue's `vertical` swapped for a quarter turn (`file_orients`), in the ranking too; the pages do the same (`STUDIO.isVertical`). A photo gets `still_shot(entry, orientation)`.
  - It saves through `save_section`, which makes a **second history copy** for the same press.
- **Client** (`studio.js`):
  - A synchronous `GET /api/master` in `<head>` copies sections into localStorage. Every restore of a saved section goes
    through `putBack(s, section)`: remove the section's keys, write the master's `state` with the **unpatched** storage calls
    (`orig`/`origRemove`, captured before the patch below; a restore is not an edit), set `studio_loaded_<s>` to its stamp.
    Page load, `pullFromMaster` and Discard all use it.
  - `fetch` is patched so every POST carries `X-Studio-Project`.
  - `Storage.prototype.setItem/removeItem` are patched so section keys mark sections dirty (`studio_dirty_<s>`).
  - Save (button or Ctrl+S) posts dirty sections one at a time (`saveNow`, serialised through `saveChain`). `todo` = the dirty
    sections, plus the page's own section on its first save if the master lacks it. `saving` counts the saves running or
    queued in this tab (`save()` increments, the chain's `finally` decrements; `saveGen`'s odd/even state is only for
    `watchMaster` and is not reliable once a second save is queued). While it posts, `saveNow` keeps a per-tab
    `studio_saving_<random>` timestamp fresh in localStorage (written before each section, removed in a `finally` and on
    `pagehide`; older than `MARK_MS` = 20 s counts as a tab that died mid-save and is deleted). `save()` does nothing while
    Discard is under way here (`discardBusy` / `STUDIO.discarding`), toasts and does nothing while the Discard dialog is
    open, and toasts "another Studio tab is discarding" while a fresh `studio_discarding` mark exists; `saveNow` writes its
    own mark first and then checks `studio_discarding` again (Discard does the same the other way round, so of two tabs
    racing one sees the other). `startJob` (Render, Export) goes through `save()`, so it stops there too.
  - `payload()` rebuilds summaries from state when another page saves the section: the `picks` love/maybe/no lists; the
    `transitions` pacing/motion/transitions; the `music` start/end/length/snap; the `shots` summary from `STUDIO.reel()`
    (`shots`, `music`, `look`) merged over the previous master section; and `post` merges `post_state` into the body.
  - `watchMaster` polls every 4 s and pulls clean sections. Dirty and changed sections raise a conflict card.
  - **Discard** (`#studioDiscard`, a ghost button directly left of Save; `paint()` shows it only while `STUDIO.dirty()` is
    non-empty and the page is not stale, so it follows edits in this tab and, through the `storage` event, in other tabs; its
    tooltip names the sections). The click opens `discardDialog()` (while a save runs here or in another tab, `saving` or a
    fresh `studio_saving_*`, it only toasts "A save is running"): the `#studioPop.dialog.discard`
    box lists each unsaved section with the save it goes back to ("never saved: back to empty"), says it cannot be undone,
    and has **Keep editing** (focused, so Enter keeps the edits; Escape and a click outside also cancel) and **Discard
    changes** (`.go.danger`: `--bad` text and line, not the accent). The dialog is modal: the capture-phase keydown handler
    keeps Tab / Shift+Tab inside any `#studioPop.dialog` (Export too), and stops every other key from reaching the page's
    own listeners, Ctrl+S included (default actions such as typing in a field or Enter on a button still happen); Escape
    closes it, except while Discard is under way. Discard changes calls `discard(listed, shown)` with the sections the
    dialog listed and the stamps of the saves it named. `discard()` sets `discardBusy` and a `studio_discarding` timestamp
    (no new saves here or in other tabs), waits for any save still running or queued here (`await saveChain`) or in another
    tab (a fresh `studio_saving_*`, polled every 250 ms), then fetches `/api/master` fresh (no answer -> alert, nothing
    changed), and fetches again if a save started meanwhile. It goes ahead only if `STUDIO.dirty()` is still exactly the
    listed sections and each listed section's stamp in the fresh master is the one shown. Otherwise (a save ran, another
    tab made a section unsaved, or another browser saved a listed section) nothing is discarded: with nothing unsaved left
    it closes with "A save ran while the Discard dialog was open, so everything is saved and nothing was discarded",
    else it shows the dialog again with the current list under a note saying so. Before this, a save started while the
    dialog was open (Ctrl+S behind it, Ctrl+S right after confirming, or `STUDIO.save()` in another tab) saved the edits
    being discarded into `master.json`. Going ahead, it sets `STUDIO.navigating` and `STUDIO.discarding` (the storage
    patch then ignores section writes, so no page code can mark a section unsaved again before the reload), and for each
    dirty section removes `studio_dirty_<s>`, then `putBack(s, m[s])`, or, with no master entry, removes its keys and
    `studio_loaded_<s>`. It does not call `pullFromMaster`: that runs the page's `studioRefresh`, and reloads early on a page
    without one. It removes `studio_discarding`, writes `studio_discard` (a timestamp; no section's key) and reloads; every other tab's `storage` handler
    reloads on that key (also setting `navigating`/`discarding`). Nothing is POSTed: `master.json` is untouched. Other reels'
    `studio_stash_<pid>` entries are left alone; edits of this reel brought back from its stash are ordinary unsaved edits and
    are discarded like any other. A stale tab (`takenOver()`) shows the stale overlay instead. No page may mark a
    section unsaved just by opening (the reload after Discard would make it unsaved again): the Storyboard's music start
    and song file and the Shots page's load-time ramp fit (`fitRampsOnLoad`, 9.5) are kept in memory until an edit.
  - localStorage is per origin, so another project's edits are stashed under `studio_stash_<pid>`. A tab whose project is no longer open shows the stale overlay.
- **Saving never renders.**

### 9.4 Setup jobs (`studio_setup.py`)

`STEPS = ("scan","analyse","loops","demos","song")` always run in this order. Every step skips work already done.
Progress goes to `setup.json`. Subprocesses run at below-normal priority. Outputs are written as `.part` files and then replaced.

| Step | Output | Notes |
|---|---|---|
| `scan` | `scan.json` | videos at the top level and one subfolder down; skips files under `MIN_CLIP=1.0` s. Per file: dur, size, vertical, hdr, wide_sdr, lowres, capture time `t`, `trip` (gap > 36 h between **videos**; a photo joins the trip of the video nearest in time; with no videos the dated photos make the trips), loop `key`, `is_still`. Names like `ScreenRecording` are skipped for videos too (reason "screen recording"; a catalogue entry made before this stays, since video entries are never dropped). **Photos** (`PHOTO_EXTS` jpg/jpeg/png/heic/heif, same two levels) unless project.json `"photos"` is false: size and camera make from the header (`photo_size`, EXIF orientation applied), `dur` = `HOLD` 2.5, `lowres` when the widest 9:16 window is under 720 px wide, `camera`, `undated` (no capture time in EXIF or the name, so `t` is the file time: a PNG, an edited export; it never splits a trip, joins T1 and gets an empty `when`; an older scan entry without the key is re-read). Skipped: names like `Screenshot`/`ScreenRecording`, short side under `MIN_PHOTO` 1000 px, no camera make **and** an aspect over 1.9 (a phone screenshot; ShalliTibba's 1170x2532 `IMG_9789.HEIC`), HEIC without pillow-heif (install hint; reason starts with `NO_DECODER` "no decoder: "). A photo whose stem a video uses gets the loop key `<stem>_photo`; video keys are computed from the videos alone, so they never change |
| `analyse` | `clips.json` | worker subprocess (`_worker`, stdout `@@ {json}` lines). `cache.load(p,"")` and `pick_windows` (up to two 3 s windows); a photo gets one entry: `analyze_still`'s light label and its subject as `crop` (about 0.2 s a photo on ShalliTibba). Rescans first when `scan.json` was made with the other photos setting. Photo entries whose file the scan no longer lists (photos turned off, file gone) are removed; the **whole entry** goes to `scan.json` `retired_ids` (by loop name) and when the photo returns it gets back its id and `RESTORE` = start, end, dur, crop, kenburns, cat, appeal, subject, issues (older scans stored the id alone: `_retired_id` reads both); no id is ever reused for another clip. A photo skipped only for a missing decoder (`NO_DECODER`, e.g. setup run by a Python without pillow-heif) is **not** retired: its entry stays, with a warning naming the Python. Checked on a Mixed test project: hold 6.0 s, `kenburns` left, `crop.scale` 1.4 and a subject survived photos off and on; a HEIC entry survived a scan with the decoder patched out. `--quick` (`python -m reelmaker.studio_setup` CLI only; not reachable from `reelmaker.studio setup` or the API) runs in-process with no worker and uses `quick_windows` at 1/3 and 2/3. `step_analyse` runs `step_scan` itself when `scan.json` is missing. **Ids are stable** (picks reference them). Republished after every clip. Entry: `{id,file,clip,start,end,dur,hdr,vertical,lowres,light,when,trip,cat,appeal,subject,issues}`; a photo adds `still: true, crop: {x, y}, kenburns` (see "Catalogue entries" below) |
| `loops` | `clips/<key>_<k>.mp4` | 270x480, 30 fps, crf 26. An entry's `turn`/`flip` (`entry_orient`) comes first in the chain (`_loop_filters(..., orient)`; a photo: `orient_image` after `open_upright`, before the crop) and joins `loop_sig` only when set, so only those loops are remade (checked on a copy of ShalliTibba: `turn: 270` on the 4 sideways clips' 8 entries and `flip: true` on IMG_4535 remade exactly those 9 of 92 loops in 16 s; a second run made 0). HDR via `tonemap_filters("hable")`; wide-gamut SDR (`scan.json` `wide_sdr`) via `gamut_filters(info)`. A loop is (re)made when it is missing **or** its `loop_sig` (file, start, end; a photo's crop and kenburns) differs from `loops.json`, so editing `start`/`end`/`crop`/`kenburns` in `clips.json` and running `loops` is enough. A **video** loop from before `loops.json` is adopted only when its frame count equals `round((end-start)*30)` **and** `loop_matches` (first and last frame against the source decoded at the same moments through the loop's filters, 54x96 grey, mean abs diff) is at most `ADOPT_MAE` 4.5 levels; photo loops are never adopted (remade, about 0.5 s each). Measured on the 55 ShalliTibba loops: right window 1.0-3.1, window moved 0.5 s 5.0-96 (median 32) except two near-static shots (screen recording, locked-off view) at 1.5-4.4, which look the same anyway. Repeating the review's case on a copy (IMG_9793_0 9.5-12.5 -> 2.0-5.0, same length; IMG_9794_0 -> 2.0-8.0) remade both and adopted the other 53 in 53 s, against about 2 min to remake all. So an agent can edit `clips.json` and run `--steps loops` even on a project with no `loops.json` yet. Entries whose window is not inside the clip are skipped with a reason. **Photo loops** (`make_still_loop`): Pillow opens the photo upright (`open_upright`: `exif_transpose`, mirrors too; HEIC via pillow-heif), crops the build's own window (`still_window` = `compose.manual_window` on `crop` at `crop.scale`, default 1), resizes it to 1080x1920, and `zoompan` plays `kb_motion` (the engine's `kb=` rule, vlog span) over `end-start` s; RGB->YUV with the bt709 matrix to match the tags. Measured on 5 ShalliTibba photos (EXIF 6, mirrored EXIF 2, two HEIC, a Lightroom crop): frame 0 against the upright window MAE 4.1-7.7 levels (stored orientation 37-62), mean RGB within 1.5 levels, about 0.5 s a photo |
| `demos` | `fx/head_*.mp4`, `fx/xf_*.mp4`, `fx/mo_punch.mp4`, `fx/mo_ramp.mp4`, `fx/demos.json` | two good loops from different files (videos only: `_ranked_loops` leaves photos out, as do the pacing demos) |
| `song` | `audio/full.mp3`, `audio/song.json`, `audio/hits.json`, `fx/pace_*.mp4` | `song_analysis`: beat grid, per-bar band dB, `bar_kinds` (drop/build/quiet/groove), drops, presets. A drop is the bar where the bass crosses ref − 2.5 dB after a dip; given the per-bar full-band and 2-5.5 kHz levels, it moves to the earliest of the two bars before that comes out of the dip (bass ≤ ref − 10.5) with a step of `DROP_STEP_DB` (full band ≥ 4 dB or high band ≥ 10 dB, and bass ≥ 12 dB) over the bar before and whose bass is within `DROP_FULL_DB` 4 dB of the drop bar's (ShalliTibba's second drop: bar 130 at 243.78 s -> bar 128 at 240.03 s, crash +14 dB, mix +7.8 dB; a bar where the music returns only for its last beat, −6 dB, keeps the drop on the next). **song.json** keys: `song`, `file`, `audio`, `beats_version` (`beats.BEATS_VERSION`; absent = 1), `bar` (240/bpm), `grid` {`beats`, `downbeats`, `bpm`, `duration`, and from version 2 `bar_pos` (0-3 per beat, 0 = downbeat), `strength` {`low`,`mid`,`high`: per beat, 0..1, 2 decimals}, `tempos` [[start s, bpm], ...], and from version 3 `confidence` (0..1, under `beats.CONFIDENT` 0.5 the grid is a guess)}, `regrid` (only when a regrid moved the music start: {`from`, `to`, `versions` [old, new], `made`}), `kind`, `drops`, `drop_method`, `presets`, `duration`, `low`, `times`, `bands`, `src`, `made`. The analysis is reused only when the file, its size/mtime **and** `beats_version` match; a grid from an older tracker is made again (and the pacing demos with it, their key holds the bpm) the next time the song step runs: `POST /api/setup/run {"steps":["song"]}`, `python -m reelmaker.studio setup <project> --steps song`, choosing the song again, or **opening the project** (`studio.refresh_stale_song`, called by `serve` and `/api/projects/open` after `Studio.activate`: it starts the song step in the background when the grid is stale and the song file is there; the pages then show setup running). A regrid of the same file by a newer tracker moves a music start that sat within `SNAP_TOL` 20 ms of the old grid (`resnap_start`: an old downbeat -> the nearest new downbeat, an old beat -> the nearest new beat; a start placed off the grid stays) in every copy the master keeps (`_move_music_start` -> `studio.set_music_start`: `shots.music.start` and its `shots_state`, `music.start`/`end` and its `music_sec`; up to two history copies), records `regrid` in song.json and logs "beat grid remade; the reel's music start moved from A s to B s". ShalliTibba: 84.187 s (a version 1 downbeat) -> 84.404 s. "The same file" for the move is its name and size (`same_song`), not its mtime: a project copied without its file times (`cp -r`) was regridded with its start left 217 ms before the new downbeat and no `regrid` record (the reuse of the analysis still needs the mtime too). **Unsaved edits from before the regrid follow it too**: they live in browser storage, which the server cannot reach, and saving them put 84.187 back (both sections dirty: master, `music_sec` and `shots_state` all at 84.187 under a version 3 grid that no longer moves it) or left the reel at 84.187 and the music section at 84.404 (only the reel dirty). On page load `studio.js` asks `/api/song` (only when the music or reel section is dirty and was loaded from an older save than the master's) and moves a stored `music_sec`/`mal4_sec` or `shots_state.music` start within 2 ms of `regrid.from` to `regrid.to` (the edits stay unsaved; the Music page's grid note says it, other pages, or once the note was dismissed, a toast). Backstop for a page that was open across the regrid: after every save of `shots` or `music` the server runs `follow_regrid`, which moves any copy within `REGRID_TOL` 2 ms of `regrid.from` to `regrid.to` and says so in the save's `changes` (the page then pulls the moved section, as after `reconcile_reel`). A start set by hand to within 2 ms of the old one would be moved too. Shot lengths never move (its 26 hand-length cuts: median 88 ms off a beat on the version 1 grid at 84.187, 103 ms on the version 3 grid at 84.404). `_set_master_song` saves `shots` (`music.file`, also inside `shots_state`) and `music` `{file, song}`: up to two history copies. The name is `studio.song_ref(proj, path)`: relative to the project folder for a file inside it (4.1). Skipped when the master names no song (`_song_file` reads `shots.music.file` or `music.file`; log "no song chosen yet: song step skipped"). `POST /api/song` runs `run_song` (steps `["song"]`). `pace_*.mp4` are rebuilt when the `fx/pace.json` key `{file,start,bpm}` changes |

**Catalogue entries** (`clips.json`, a list; written by `analyse`, and may be written by another tool, which then runs `loops`):

- Video window: `{id, file, clip, start, end, dur, hdr, vertical, lowres, light, when, trip, cat, appeal, subject, issues}`.
  `dur` is the source clip's length. `start`/`end` may be any window inside the clip: every page and the build
  handle 1.0-6.0 s windows (checked with 1 s and 6 s windows on the ShalliTibba copy) and any number of windows per file.
  `clip` must be unique (`clips/<key>_<k>.mp4`); `id` must be unique and is what picks refer to.
- Optional on any entry: `"turn": 0|90|180|270` (clockwise, after autorotation) and `"flip": true` (or `"h"`), the
  clip's orientation fix (4.3). All entries of a file should agree (the first one wins). The loops step applies it;
  the pages copy it into `picked_clips` / `STUDIO.pickedClips` (`turn`, `flip`, the proxy name, and `vertical`
  swapped for a quarter turn); the build writes it unless a shot overrides it. **An entry's `vertical` stays the
  unturned picture's** (scan.json's value, after autorotation): never set it to the turned shape by hand, or the
  turn is applied twice and the pages treat a landscape picture as 9:16 (no crop box on the Shots page). This
  happened on ShalliTibba's four sideways clips and was fixed by copying `vertical` back from scan.json. **A photo's `crop` is always on the
  upright, unturned picture** (`open_upright`: what setup analysed and what a reviewer sees), so adding, changing or
  removing `turn`/`flip` never needs the crop moved. Every reader maps it onto the turned picture where it reads it:
  `studio_setup.turned_crop` (each quarter turn (x, y) -> (1 - y, x), then a mirror x -> 1 - x; scale kept) in
  `make_still_loop`, `studio.still_shot(entry, orientation)` and `picked_clips`, and `STUDIO.asStill(d, it, catalogue)`
  in the pages (so `STUDIO.stillShot` and every clip object's `crop` are on the turned picture, like shot `x`/`y`).
  A turned photo's `loop_sig` ends `,upright`, so loops made when the crop was read on the turned picture are remade.
  Measured (scratch copies, loop frame 0 and 540x960 engine renders at 0.75 s, MAE 0-255): a mirrored photo with
  `crop.x` 0.2 frames the mirror image of the unmirrored photo at 0.2, i.e. shot `x` 0.8: loops 1.3 (synthetic) and
  3.7 (IMG_4535), renders 0.6 / 1.4; reading 0.2 on the mirrored picture (the old code) gave 78 / 68 and 85 / 78.
  Quarter turns against the same photo saved already turned (numpy `rot90`), cropped at the pixel tracked through the
  rotation: loops 0.0-1.2 for turn 90/180/270, 90 + mirror and mirror alone (old 39-67), renders 0.4 (turn 90, turn
  270 + mirror; old 61 / 73). The analysis step itself does not read `turn`/`flip` (its windows and photo subject
  are measured unturned, which is the frame `crop` is kept in).
- Photo: the same keys plus `"still": true`, `"start": 0`, `"end"` = the hold (default `HOLD` 2.5 s), `"dur"` = the
  hold too, `"crop": {"x": 0..1, "y": 0..1[, "scale": 1..4]}` (centre of the 9:16 window; default the analysis subject).
  **Every phone photo (3:4 portrait, 4:3 landscape, 16:9) is wider than 9:16, so at scale 1 the window is the photo's
  full height and only `x` places it: `y` does nothing** (`compose.manual_window(3024,4032,cx=.5,cy=.1)` and `cy=.9`
  give the same window; the analysis still writes a `y`). To choose vertical framing set `scale` > 1 (the window is
  `scale` times smaller, as the build's `scale=`; then `y` moves it: on a 3024x4032 photo at scale 1.5, y 0.1 and 0.9
  give window tops 0 and 1344). A reviewing agent should set `x` (and `scale` with `y` only when the subject needs
  a tighter, vertically placed frame). Ken Burns moves are horizontal pans or zooms to the window's centre.
  `loop_sig` adds the scale only when it is over 1, so older loops keep their signature. Checked: a scale-2 loop's
  frame 0 is 6.9-7.8 levels MAE from the Pillow window at y 0.2 and 0.8, and the two differ by 61.6.
  `"kenburns": "in"|"out"|"left"|"right"|"off"` (default `"in"`, in `still_shot`, `STUDIO.asStill`/`stillShot` and
  the loop alike; the automatic alternating drift is only a Shots page choice). `hdr` false.
- The pages turn a photo entry into a clip object with `STUDIO.asStill(d, it, catalogue)`: `still`, `hold`, `crop` (on the turned picture), `kenburns`, and
  `dur` = `PROXY_STILL` (10 s, the proxy's length), so no page slows, trims or shortens a photo to fit. A photo shot
  can be any length: the music decides it, not the hold. `picked_clips` adds `still`, `hold`, `crop`, `kenburns`.

CLI difference: `reelmaker.studio setup --steps scan loops` (space-separated, no `--quick`) versus
`reelmaker.studio_setup --steps scan,loops` (comma-separated, with `--quick` and `--song`). `/api/setup/run` accepts only `{steps}`.

`studio.setup_status(data)` (in **studio.py**, not studio_setup.py) turns a `running` state with a dead owner, or one
older than 15 min, into `error`. `studio.project_status(info)` returns `setting up`, `error` (also when `clips.json`
is empty), `needs song` (also when the master's song file, resolved by `song_path`, no longer exists: the build
would fail with "music file not found") or `ready`.

### 9.5 Pages (`reelmaker/studio_web/`)

Every page uses `<html data-theme="graphite">` and loads `theme.js` first in `<head>`, then `studio.js`, then
`studio.css`; previewing pages also load `preview_fx.js`, and `storyboard.html` loads `beatboard.js` (Count & cut, below). `projects.html` loads `theme.js` but not `studio.js`.

| Page | Step tab | Master section | What it does |
|---|---|---|---|
| `projects.html` | (grid icon) | none | reel cards (hover thumbnails), New reel form (with **Include photos**, default on; with it a folder of photos alone is accepted), setup progress, open a folder |
| `index.html` | Overview | none | step summaries from the master, song card, **Photos included / left out** card (switch + setup scan/analyse/loops), setup progress, master path |
| `picks.html` | 1 Clips | `picks` | looping clip cards (lazy, hover-to-play); Love/Maybe/No; grouped by `cat` if any clip has one, else by `light`, else one group (`BY`); filter chips (stored in localStorage `hidden`) for categories, light, "Cropped from landscape", "Low-res", "Photos"/"Videos" and "Clips marked No". Photos carry a small `Photo` badge (`STUDIO.photoBadge`, `.photo-badge`) and "photo, held N s" in place of the window |
| `storyboard.html` | 2 Music & storyboard | `music` (+writes `shots_state`) | song chooser (found songs, **Browse…**, paste a path; for "Choose a song" and "Change song" alike). Browse is a hidden `<input type=file accept="audio/*,.mp3,.m4a,.wav,.aac,.flac">`: the browser's own file dialog, so it works from any device that opens the Studio. `sbUpload` checks suffix and size (`SB_EXTS`, `SB_MAX`, mirroring `SONG_EXTS` / `SONG_UPLOAD_MAX`), then what the server would refuse, before sending any bytes: `/api/setup` running -> "The Studio is busy (...); try again when it finishes"; `/api/project` (`sbProject`) id not `STUDIO.project` -> "another reel open now ... Reload the page"; `legacy` -> "Songs cannot be added to this reel". It then POSTs the file by XHR (upload progress bar "Copying <name> into the project, x of y MB"; XHR sets `X-Studio-Project` itself, since studio.js patches only `fetch`), then follows the song step with `sbWatch` like a picked file; errors inline. `x.onerror` asks `/api/project`: if the Studio answers, "the upload was cut off ... Reload the page and try again", else "the Studio did not answer". `#bchange[hidden]` is hidden by its own rule (`.btn`'s `display` beat the attribute, so Change song showed with no song); waveform section picker with beat/bar snapping; `#gridnotes` above the waveform: "The beat grid was remade ... moved from A to B so it stays on the bar" while song.json has `regrid` and the section starts at its `to` (OK hides it: localStorage `sb_regrid_<made>`, not a section key), and "No clear beat in this song. The faint beat lines are a guess" when `grid.confidence` < 0.5 (`GUESS`: beat and bar lines drawn at 1/3 and 1/2 of their alpha); reel strip (drag to reorder content; `dur`/`trans`/`ramp` stay with the slot, `kb` travels with the photo; after a move, a clip swap
(`useClip`) or a length change (`fitReel`) every shot goes through `fitShot(x, i)`: a ramped one has its in-point moved back
as far as its ramp needs (`STUDIO.fitRamp`), and loses the ramp, with a note, if the clip is too short for it even from 0;
notes stay up 45 ms a character; the last shot grows with the section only while its own ramp
and a ramp on the shot before it still fit from in-point 0 (`rampFitsAt(i, d)`: that shot's blend tail is capped by 0.6 ×
the next shot's length, so it grows with it); after the grow `refitAround` re-fits the ramp before it (`fitShot(sh[li-1])`;
before, a 0.45 s last shot after a fade grown to 1.65 s left the ramp before it 0.01 s past its clip, and the build
refused it); a shrinking last shot is re-fitted only when it has a ramp: a shot without one keeps its in-point, as
before, though the Shots page lets a shot end 0.02 s from its clip's end and the Storyboard's own room is 0.05 s); picks tray (photos: "#id · Photo", their whole move loops); fill; canvas preview with music. A photo put into a slot takes `STUDIO.stillShot`; `fitShot` never slows or trims a photo. On load the section (`S`) follows the reel's music start and length **in memory only**, as `studioRefresh` does; it used to `save()` it, which marked `music` unsaved every time the page opened while the master's `music` section had no `state` (as after the song step), so the Studio always had an unsaved music section and Discard could never come clean. The next edit stores it. The same holds for the reel's song file: when the reel's `music.file` differs from `song.json`'s, the page sets it on `REEL` in memory and stores it only if the reel is already unsaved (`setReel` on load marked the reel unsaved every time the page opened on a master with no `shots` section, an older or hand-made master, and Discard could never come clean there); `storeReel` writes it with the next edit, and `STUDIO.reel()` fills a missing `music.file` from the saved reel's, else from the master's `music.file` (which `_set_master_song` keeps current), so a reel saved from another page still names the song. **Two views** (`#bbSw`, header right, beside Change song): **Song section** (`#secView`: the overview, zoomed view and Start/End/Length/Zoom/Snap rows, unchanged) and **Count & cut** (`#cutView`, `beatboard.js`, below); the Reel strip and Your clips stay under both. `#secinfo` counts cuts **on the beat** (within 40 ms of a grid beat, `onBeat`), the same count as the board's meter; it used the attacks in `hits.json` before ("7 of 26 on a hit" against the board's 3 of 26 on the beat), which the page no longer loads. Moving the section start (`setStart`) calls `BB.slid()`: "The music slid under your cuts: N of M now on the beat. [Snap them]" |
| `transitions.html` | 3 Transitions | `transitions` | pace/head/xfade/motion demo cards; "Apply to reel" places effects on cuts by hit strength and **saves immediately**; renderer mirrors (`XFD` = `STUDIO.xfadeDur()`, `blendLen`, `kfs`/`rampSpan` = `STUDIO.rampKeyframes`/`rampSpan`; a photo lends a blend unlimited overlap, as `edit._blend` gives stills). Apply puts a blend after a ramped shot only where the ramp still fits its clip with the blend's tail (`rampRoom`, `STUDIO.maxIn`) | An empty slot lends a blend unlimited overlap there too (`endless`), and Apply does not put its speed ramp on an empty last shot.
| `shots.html` | 4 Shot console | `shots` | timeline (a full-width row above the editor, so it reads from the left edge to the right one; the user found it "too small to read" inside the source column. Each shot's length on it when the tile is 50 px or wider (96 px with a ramp tag), a title with its start-end, and a ruler under it: a tick every second, a label every 5 s and the total, placed from the tiles' real positions by `layoutTimes()` (on build and on resize), since the 3 px gaps make a plain percentage drift; 84 px thumbs. The page never scrolls (the user: "I should not be needing to scroll down in the shots section"): `fitPage()` sets `--work-h` to the window's height below the editor's top, minus this page's 16 px bottom padding, floor 360 px; it runs on build, on resize and, through a ResizeObserver, when the header, help or timeline change size. The source video's cap is `--work-h` − 270 px, the result stage `--work-h` − 108 px, settings scroll inside their own box), source crop box, filmstrip (drag window/edges for in/speed; the box is the shot's source span, `STUDIO.srcSpan`, so a ramped shot's box is what its ramp plays, labelled with the preset, with no speed handles, and a dashed box after it for the blend tail it keeps free). Every in-point clamp (drag, click, nudges, arrow keys, the `inr` slider) stops at `maxIn()` = `STUDIO.maxIn`. A ramp switched on, a new preset or hit, or a blend chosen into the next shot moves the in-point back if the ramp no longer fits (`rampFit` / `STUDIO.fitRamp`, with a note under the result); if it cannot fit even from 0 the old ramp (or transition) is kept and the note says why. A clip swap does the same and drops the ramp if the new clip is too short. Speed is disabled on a ramped shot (the ramp sets it). On load, `fitRampsOnLoad` moves any ramped shot the build would refuse (an older save), gives a hit-less ramp its 45% hit, and says so in a box. This stays **in memory** (as the Storyboard's music start does): it used to `store()`, so the page marked `shots` unsaved every time it opened while the saved reel held such a ramp, and Discard (which reloads the page) could never come clean. The box's **Keep it** link (`keepRampFits`) stores it (then Save writes it); any edit stores it too, since `store()` writes the whole reel; if `shots` is already unsaved it is stored at once. Until then the render uses the saved placement, and the build pre-check explains it. Ramp edits are fitted **from the in-point the user chose** (`RAMP_ORIG`, per shot: `rampOrigin(i, in0)` puts the shot back at its origin before `STUDIO.fitRamp`; the origin is forgotten once the shot's clip or in-point changes another way): a hit-slider drag to a late hit and back, a preset tried and changed back, or a blend into the next shot chosen and taken back now returns the shot to where it was ("Shot 12 is back at 33.69 s, where you put it"); before, every step fitted from where the last one left it, so the shot only ever moved earlier. A shot without a ramp keeps the old clamp and warning: `clampIn` is `min(clip - span - 0.02, t)` rounded to 3 decimals, and "This runs past the end of the clip" shows only past `clip + 0.02` (a ramped shot: floored to the ms, warned past `maxIn()`). Controls (clip, zoom, x/y, transition, note, LUT, blur, speed, push-in, reverse, ramp); result loop and full-reel preview. On a photo the filmstrip, nudges, speed, direction and ramp are hidden, a line says how long it is held and how it moves, and Push-in becomes **Ken Burns** (zoom in, zoom out, pan left, pan right, automatic, off -> `kb`/`zoom`). **Orientation** row under Clip: Rotate 90° and Mirror (`reorient`) set `turn`/`flip` on every shot of the file, carry each shot's crop centre onto the new picture (`STUDIO.remapXY` from the old orientation to the new: on an unmirrored clip 90° clockwise is (x, y) -> (1 - y, x), mirror x -> 1 - x; a mirrored clip's picture turns the other way, which the old fixed (1 - y, x) got wrong; a video shot without `y` goes back to automatic x), and reload the clip list so previews use the turned proxy. Its players are keyed by proxy name, not file, so a reel changed in another tab also swaps the video; the Look and Storyboard pages rebuild their clip lists on `shots_state` for the same reason | **Empty slot** (Music page Delete from reel): its timeline tile is black, dashed, "Empty", with the empty icon (`STUDIO.shotIcon`); selecting it puts the editor in `gapmode` (`loadGap`): the source, filmstrip, nudges, Play loop, Orientation, Frame zoom, Note, Look and More are hidden, a black `#gapbox` says it plays black for its length and how to fill it, Length and Transition in stay, and the Clip select shows "Empty: plays black. Choose a clip to fill it" (`clipEmptyOpt`); choosing a clip fills the slot (a plain shot of the clip: `speed` 1, push-in on, no ramp, at the slot's length, through `fit`). The result and Play reel draw it black (`PFX`). Nudges, arrows and the crop drag do nothing on it.
| `look.html` | 5 Look | `shots` | film look grid with hover preview, strength, motion blur, per-clip LUT/blur table with up to 8 hover loops. Each hover loop is a one-shot reel (`oneShot(i)`) whose shot carries `_j: i`, its place in the reel, so `PFX` runs the automatic Ken Burns drift and the push-in the way the reel does (checked: shots 1 and 2 drift +0.275 -> -0.275 and back) | An empty slot's row reads "Empty · plays black (no look)", has no look or blur choice and no hover loop (its canvas is black, `data-gap`; `loopTick` never gives it a player).
| `post.html` | 6 Post | `post` | hook text (burned in at build), caption versions, hashtags, extras, tips; canvas preview of the hook |

Shared files:
- `studio.js`:
  - tables `PAGES`, `KEYS`, `ICON`, `RAIL`, `NAMES`, `PRESETS`;
  - `window.STUDIO` (`reel`, `setReel`, `pickedClips`, `proxyOf` (adds the orientation tag), `orientOf(file, catalogue[, shots])`, `isVertical(it, catalogue)`, `turnPoint`, `remapXY(x, y, fromOrient, toOrient)`, `warmProxies`, `save`, `pull`, `hoverPlay`, `hovering`, `watch`, `render`, `discard` (opens the Discard dialog), `icon`, ...);
  - the Graphite top bar (`graphiteChrome`), render status polling, render menu, export dialog, toasts, conflict cards.
  - Page hooks: `window.studioExport()` and `window.studioRefresh(key)`.
- `studio.css`: Graphite tokens (`--bg #141414`, `--ac #e8b04a` the one accent, `--bar-h 52px`, `--rail-w 0`), the z-index ladder, the responsive bar,
  and the light mode (see "Light and dark mode" below).
- `theme.js` (`window.STUDIO_THEME`: `pref()`, `mode()`, `set(p)`, `button()`): see below.

**Count & cut (the beat board, `beatboard.js`, Music page).** For a non-musician: see the beats, choose which beats get
a cut, and know each cut is on the beat. Built to the design review in `scratchpad/beats/design/SPEC.md` (Counting won 47
against Timeline 44 and Sequencer 38). Needs a BEATS_VERSION 3 song.json (`grid.strength`, `bar_pos`, `tempos`, `confidence`);
an older one gets 18 px dots, no Drums, and a "Re-analyse the song" button (`POST /api/setup/run {"steps":["song"]}`; the
page polls `/api/setup` and reloads when the step has finished; when it fails, as it does when the song file is missing,
which is exactly when the server could not regrid on open, the note shows the setup error and a "Choose the song again"
button that opens `sbChooser`).
- **Wiring.** `beatboard.js` (in `WEB_FILES`) defines `window.BB`; the end of the `#sbmain` script sets `window.SB`, the one
  object the board reads the page through (`REEL`, `S`, `CAT`, `PICKED`, `playing`, `mode`, `stopAt`, `t0ctx` are getters, since
  another tab's edit replaces them; plus `starts`, `total`, `fitShot`, `refitAround`, `rampFitsAt`, `storeReel`, `playFrom`,
  `pos`, `stopAll`, `thumb`, `clipOf`, `clipDur`, `isPhoto`, `span`, `render`, `load`, `setLen`, `drawIdle`, `AC`, `player()`,
  `selectShot(k)`), then calls `BB.mount(SB)`. Hooks in the page: `render()` ends with `BB.render()`; `tick()` calls
  `BB.tick(pos)` while the board is shown (and skips the hidden waveforms); `playFrom` calls `BB.onPlay()`, `stopAll`
  `BB.onStop()`; the page's keydown handler returns while `BB.active()`; `studioRefresh("shots_state")` calls `BB.external()`
  (clears the board's undo, which would otherwise overwrite another tab's edit). The page's own reel edits call
  `BB.pageEdit(kind)`: `useClip` and `moveShot` (tray swap, Reel strip move) pass `"shots"` (pushed on the board's undo
  stack first, so Ctrl+Z undoes them too); `setStart` (when the start moved), `setLen` and the preset buttons pass
  `"section"` (clears undo/redo and drops a take, whose times belong to the old section). While Count & cut is shown, the page's `#cv`
  reel canvas moves into the board's 270x480 preview and `.top .pv` is hidden; Song section puts it back.
- **Thumbnails agree across pages** (the user: the Shots timeline "look[s] different ... as compared to the ones that I've
  just set in the music section"). Two bugs. (1) The Music page cached each shot's still by file, proxy, in-point and crop
  (`thumbKey`), but the still is the frame at `in + span/2`, so after Snap, a pattern or a speed/ramp change it kept the
  old length's picture while the Shots page drew the new one (3 of 33 shots after one Snap, one of them plainly
  another moment). `thumbKey` now holds that frame time; the board uses `SB.thumbKey` too (its own key lacked it as well).
  (2) The Shots page's thumbnail queue threw on a clip that had left the reel (a Music-page pattern or swap, reaching an
  open Shots tab through `studioRefresh`): `clip(s.file)` was undefined, `thumbBusy` stayed true and no thumbnail after
  it was ever drawn (64 stuck). `nextThumb` now skips gone clips and replaced tiles, gives up on a silent video after
  6 s (both pages), and `buildStrip` empties the queue. The Shots timeline also carries the photo/video icon
  (`STUDIO.kindIcon`, kept when an edit rewrites the shot's number).
- **Photo or video at a glance** (the user: "I want to be able to differentiate between photos and videos"). `STUDIO.kindIcon(still)`
  (studio.js; new `ICON.video` camera and `ICON.photo` picture, class `kind-ico`, 12 px, `--media-tx`, with a `<title>`)
  sits before the number in every Reel strip tile's `.n`, before `#id` in every tray card's `.id` (replacing the old
  " · Photo" text), and on the board in the `.n` of each shot's widest piece (`iconBar(k, st, en)`; a first piece can be a
  sliver at a bar's end). A piece shows its length only when there is room beside the number and icon
  (`52 + 7 × digits + 14 if iconed` px), which also fixed a two-digit number overlapping the length at 63 px.
- **Delete from reel** (the user: "there should be an option to delete the clip from the reel ... there should be an empty
  space here. When the reel would play with that section, it would be just all black"; and "I do not mean you need to remove
  it from your clips section"). `deleteShot(i)` (storyboard.html) turns shot i into an empty slot (`STUDIO.gapOf`: same
  length, same transition in; 4.3), selects it, stores the reel (unsaved like any edit) and toasts what happened. Cut times,
  the music, every other shot and the reel's length do not move; picks and the tray are untouched (the clip's "in reel"
  mark goes when no other shot uses that window). Ways in: **right-click** a Reel strip tile or a Count & cut piece
  (`shotMenu` -> `sbMenu`, `#sbMenu`: "Delete from reel" with a Del hint; on an empty slot the item is disabled "Already
  empty"; right-click anywhere else keeps the browser's own menu), and **Delete** or **Backspace** with a shot selected
  (click a tile; Song section: the page's keydown; Count & cut: `onKey` keeps Delete's old meaning when a **cut** is
  selected (the cut goes, `planJoin`) and empties the selected shot only when no cut is). **The last click decides**: a
  click on a shot's piece clears a cut selected before it (`wireGrid`, `.bb-sh` onclick), so cut 5 then the piece of shot
  10 then Delete empties shot 10 (before: cut 5 was joined, 38 -> 37 shots); a piece then a cut handle still removes the cut.
  **No key edits the page behind the Watch reel player**: both key handlers (storyboard.html's keydown and the board's
  `onKey`) return while `#studioWatch` is open, so Delete, Backspace, Ctrl+Z / Ctrl+Y and Space pressed in the player do
  nothing to the reel (before: Backspace there emptied the selected shot, with its toast hidden behind the overlay). The menu takes focus (arrow keys
  move, Enter (or Space, as on any focused button) or a click runs, Escape, a click elsewhere, a scroll, a resize or leaving
  the window close it) and while it is open no plain key reaches the page (a capture listener, `sbMenuKey`), so Delete there
  does nothing. **Ctrl/Cmd combinations pass**: `sbMenuKey` closes the menu and lets Ctrl+S, Ctrl+Z and Ctrl+Y act as usual
  (before, it swallowed them: Ctrl+S neither saved nor stopped the browser's own Save page); Ctrl pressed alone keeps the
  menu open. The menu is placed inside `document.documentElement.clientWidth/clientHeight` (the window less its scrollbar;
  `innerWidth` put it under the vertical scrollbar at the right edge) and its items do not wrap (`white-space:nowrap`;
  "Delete from reel" broke onto two lines there, item 51 px tall, now 31.5). Undo: every delete is a
  `BB.pageEdit("shots")`, on the board's stack; **Ctrl+Z / Ctrl+Y now also work in Song section view** (`BB.undo`/`BB.redo`,
  new), so the toast's "Ctrl+Z undoes it" holds in both views. Discard and Save as for any reel edit. A selection is
  dropped when the number of shots changes (`load`, `loadN`): a board split or join moves every later shot, and Delete
  would have emptied the wrong one. Escape on the board, with no cut or part selected, clears the shot selection.
  **The empty slot on the page**: Reel strip tile `.gapth` (black, dashed `--media-mu`, "Empty / black", the dashed-frame
  icon `STUDIO.gapIcon`, number, start and length kept); no thumbnail and no hover loop (`tileHover`, `thumb` skip it);
  a tray clip dropped on it or clicked after selecting it fills it (`useClip`: `gap` dropped, `speed` 1, push-in on, no
  ramp, then as any clip swap); it drags and reorders like any tile (`moveShot`: `gap` is CONTENT, so the empty slot
  travels and the slots keep their lengths, transitions and ramps, except that an empty slot never takes a ramp and keeps
  `in` 0); `fitShot` leaves it alone. On the board its pieces are `.bb-sh.gap` (black, dashed, "Empty" at the top of the widest piece, inset clear of the
  cut line, and the empty icon), hover plays nothing (the preview shows idle and "empty: black in the reel"), and the edits treat it as a
  shot with no footage (PURE `isGap`): `contFrom`/`growBack`/`fillPart` keep `in` 0 and give it no ramp; **a cut inside it
  (`splitAt`) makes two empty slots, never a pick**; `joinAt` lets an empty slot grow or go ("the empty slot goes");
  `moveCut`, `retime` (Snap) only change lengths. **Patterns, taps and Snap**: an empty slot is one of the part's shots like
  any other: the part's own shots fill the new slots in order, so the empty slot keeps its order and takes its new slot's
  length; when the pattern has fewer slots the shots at the end of the part leave the reel, an empty slot among them too
  (the text says "an empty slot goes"); picks only ever fill the extra new slots, never an empty slot (node: a 5-slot
  re-cut of [A, empty, C] gave [A, empty, C, pick, pick]; a 2-slot one [A, empty] with C leaving). Preview: `PFX.Player`
  draws an empty slot black (`_drawGap`; a flash or glitch head into it still flashes), so Play with shots, the board and
  every page show black there. A **glitch** head into a slot lifts the black a little in the render (vfx's `noise=alls=26`
  for 0.09 s: one white frame, then 3 frames at Y 18.1, brightest 19-20, then Y 16); `_drawGap` draws the same faint grain
  (`_noise` at alpha 0.02, `source-over`, since the shots' `overlay` grain does nothing on black): the canvas measures
  Y 18.1 (max 20) at 0.05-0.08 s and 16 from 0.1 s (before: pure black from 0.05 s). Tested in headless Edge over CDP (scratch copy of ShalliTibba, port 8990, 1440x900 and
  1920x1080, dark and light): real right-click on tile 4 -> menu (focused) -> Delete from reel: shot 4 `{gap, in 0, dur 1.1,
  trans cut}`, 39 shots and 36.85 s before and after, the 38 other shots and `picks` byte-identical, tray 43 cards before
  and after (in reel 28 -> 27), `STUDIO.dirty()` `["shots"]`; hover on it: no canvas; click tile 6 + Delete key: empty;
  Backspace on it: "already empty"; Ctrl+Z / Ctrl+Y in Song section view undo and redo it; Delete inside the open menu: nothing
  (menu stays), Enter runs the item; fill by a tray click and by a drop: filled, note ""; Ctrl+Z empties it again; moving an
  empty slot from 3rd to 5th place: lengths per slot unchanged. Board: right-click a piece -> Delete; a selected cut + Delete
  removes the cut (39 -> 38 shots, no slot emptied); Escape, click a piece, Delete: emptied; a dot click inside an empty
  slot: two empty slots of 0.4688 / 0.4687 s; "Every bar" on its part: 9 -> 4 shots, one empty slot of three went;
  Snap: empty slots stay `in` 0. The preview canvas at an empty slot's middle: max channel 0 on both views. Discard after a
  delete: back to the save, `master.json` SHA-256 unchanged, nothing unsaved; a Save (Ctrl+S): `master.json` holds the
  empty slot in `shots.shots` and `shots_state`, reopening is clean, the Overview says "39 shots, 1 empty"
  (`index.html` counts them), `/api/look_auto` 200 with 39 rows. No console errors from the change.
- **Hover to play on the Music page** (the user: "all the clips that are in the reel don't play when I hover over them. They
  should loop without sound"). Reel strip tiles were stills (`thumb()`): `tileHover(d, x)` in storyboard.html puts a
  `canvas.hv` over the hovered tile and loops the shot's own window of its clip (`in` to `in + span(x)`, `playbackRate` =
  speed clamped to 0.25-4) from one shared hidden muted `<video>` (`hv`), cut by `cropRect` as the thumbnail is (a turned or
  mirrored clip's copy is already oriented, so no flip on the canvas); a photo stays still; leaving or dragging the tile
  removes the canvas and pauses. A reversed shot loops forwards. On the board, hovering a shot (`hoverPlay(k)`) loops it
  in the 270x480 preview and now also in its own pieces: a `canvas.hvc` per `.bb-sh[data-k]` piece is tiled with the
  preview canvas's frame (look included) at the piece's 9:16 tile width, the same tiling as the still background.
- **Pure half** (top of the file; node loads it as a module, `require("beatboard.js")`): `reelBars` (the bar holding the start,
  a start within 20 ms after a downbeat is on it, to the bar holding the end; each bar's beats from the grid, so 3- or 5-beat
  bars keep their count), `makeParts` (runs of the same `kind` per bar; the 4 bars from each drop are their own part; runs over
  4 bars split into 4-bar phrases counted from the drop; a piece under 2 whole bars, and the partial end bar, join the part
  before; names Bass out / Build / The drop / Groove, the last "+ end"), `patternCuts` (every beat, every 2 beats, every bar,
  every 2 bars, build-up = every bar for ceil(N/2) bars, then every 2 beats, every beat in the last bar; a beat that would leave
  under `MIN` 0.4 s to the part's start or end is not used), `snapPlan`/`snapTargets` (nearest beat or half beat; a taken
  target or one leaving a shot under 0.4 s moves the cut to the next target; if that runs into the next cut it stays and is
  reported; the reel's start and end never move), `snapTaps` (within `TAP_TOL` 80 ms onto the beat, else exact; one under
  `TAP_GAP` 0.4 s after the last kept tap is ignored), `tapDelayFrom` (median of tap − click over the last 12 taps; refused
  when the median absolute deviation is over 35 ms), and the edits `fillPart`, `splitAt`, `joinAt`, `moveCut`, `retime`
  (with `contFrom`, `growBack`, `resize`). Positions are reel times rounded to 0.1 ms, so durations are exact differences
  and the total never drifts.
- **Reversed shots** (`reverse: true`; the preview plays source `in + (dur − u)·speed`, render.py renders forwards and
  flips): the first frame is the source's last (`in + span`), the last frame is `in`. So every edit that keeps a forward
  shot's `in` moves a reversed one's: `resize(x, d)` sets a length on the same first frame (`in += (dur − d)·speed`; used by
  `splitAt`'s earlier piece, `joinAt`, `moveCut`, `retime`, and a shot from before a part cut or grown to its start in
  `fillPart`); `contFrom` (the piece after a cut) keeps `in`; `growBack` (a shot starting earlier) keeps `in`. Checked in
  node (`rev2.js`): reversed shots (speed 1 to 1.5) through every edit show the same source frame at 410 of 410
  sampled reel times (the code before: 410 wrong, e.g. a 1.5 s jump after a pattern; split with no picks left swapped the
  halves); forward shots 0 of 410 changed either way. 80 random board edits with every third shot reversed: 0 shots past
  a clip's end, length unchanged.
- **Edit rules** (`fillPart`, used by patterns and taps): the part's own shots (those starting in it) fill the new slots in
  order, each keeping its clip and centre (as `moveShot`'s `_mid`); extra shots leave the reel (their clips go back to the
  tray); missing ones are the next unused picks in `PICKED` order (`note: "added by pattern"`; photos through
  `STUDIO.stillShot`); a shot from before the part is cut at its start, and one running past its end keeps its piece after
  it, in-point moved on by overlap × speed (a piece under 0.4 s goes to the neighbour instead). So a part's re-cut can
  reach one cut past its edges, and the notes say so (`fillPart` returns `edges`, `edgeTx` words them; the summary's
  "3 shots (was 5)" counts the part only): "New cut at bar 4, on 1, where the next part starts: the shot running past
  the part's end is cut there"; "The cut at bar 8, beat 1.8 moves 375 ms earlier, to where the next part starts (bar
  8, on 1): the piece of the shot running past the part's end would be under 0.4 s"; "The cut at ... goes (under 0.4 s
  before the part): the shot before it grows to the part's start". (A take on part 1 moved part 2's first cut from
  97.904 to 97.529 and a part 0 take added a cut at 90.029 with nothing said.) Cuts own their transition and
  ramp: a slot starting on an old cut keeps them, a new cut is a plain cut, a ramp whose cut goes is dropped with a note.
  Click a dot: cut there (`splitAt`: the piece after takes the next unused pick, or continues the same clip). Click a dot with
  a cut: remove it (`joinAt`: the shot before grows). Drag a cut's handle (the line under the dots, or the diamond of an
  off-beat cut): along beats, half beats with ½ beat on, Alt freely, never closer than 0.4 s to its neighbours; both shots keep
  their first frame (`moveCut`; a forward shot's in-point). Snap keeps every first frame (`retime`). The click that ends a
  drag is swallowed (a capture listener while `dragged` is set, cleared after the event): a cut dragged by its dot and
  dropped back on the same beat used to be removed by the dot's click handler (27 shots became 26). A release within
  4 px of the press point cancels, as Esc does: the drop was snapped and applied as a move, so an off-beat cut dropped
  back jumped onto the nearest beat (cut 1: 86.004 -> 85.810, the reel unsaved, an undo step); now unchanged and clean.
  After every edit the page's own `fitShot` runs on the
  shots it touched (a shot only moved along is left as it was, so split + join is byte-identical) and `refitAround` re-fits a
  ramp before it; what they say ("Shot 24 needs 0.11 s more footage, so its in-point moves earlier", "Shot 22 now starts at
  11.78 s ...") is in the hover preview and the toast. A blend on a shot under 2 × the style's blend gets a note. A pattern
  that needs more picks than are left is refused on hover ("Needs 11 more clips; you have 9 unused in your picks", plus
  "(K long enough)" when some unused picks are too short; the unused count is taken before the attempt, which used them
  up and always said 0).
- **One model**: hovering a chip, Snap, a dot or Use taps draws the result (ghost cuts, arrows, the meter's after count,
  the bottom bar's text) in the present tense ("Removes cut 12 ...", "... leaves the reel", `res.text`); a click applies it
  through `storeReel()` (the reel is unsaved like any edit; Save and Discard as before) and the toast says what was done
  ("Cut 12 removed ...", `res.done`). `Ctrl+Z` / `Ctrl+Y` (and ↶ ↷) walk an in-memory stack of 30 `{shots}` copies: shots
  only, never `music` (restoring an old `music.start` after a Song section edit left the reel's start 84.404 under a section
  at 85.342, and the board measured against a start the build would not use). Board edits never change the reel's length;
  the page's section edits clear the stack (`pageEdit`, above), tray swaps and Reel strip moves are pushed on it.
  "End on the beat" (last part, when the reel ends more than 40 ms after a beat) calls `setLen`, a section edit. With an
  empty reel a chip builds the whole reel from the picks in that pattern.
- **Tap to cut**: a part's Tap chip, `6`, or `T` with a part selected plays from one bar before it (count-in: "Get ready",
  clicks on 1-2-3-4 even with Click off) to its end. `T` while the music plays starts a take on the fly: from there to the
  selected part's end (from its start if it is still to come), else to the reel's end. A take is `{part, from, to, go,
  taps, snap, running, stopped}`: `[from, to)` is the range it re-cuts, `go` where recording starts. Each `T` records
  `pos()` − the tap delay; key repeat and presses under 120 ms apart are dropped, timed on `performance.now()` (it used the
  song position, which goes back on a Retake, so every tap after one was dropped until playback passed the last take's
  final tap: 0 of 4 recorded, now 4 of 4). **Only the take's own range counts**: a tap before `from`, at or after `to`
  (a tap within 80 ms of the part's end snaps onto the next part's downbeat), or under 0.4 s from its part's start or end
  is drawn grey and listed ("2 not used: before the part starts; …"), never used; a part take uses its own part only, and
  `partOf` returns −1 outside the reel (it returned the last part, so a tap 150 ms before a whole-section take re-cut the
  last part from 5 cuts to 1, and a tap 150 ms early in a part take re-cut the part before it). Within the range, Use taps
  replaces each tapped part's cuts inside `[from, to)` (cuts before an on-the-fly take's start stay; part boundaries stay
  cuts). **Pause and carry on**: `Space` pauses a take (`stopped`, "Paused at bar 5, beat 4.3 · T carries on"); `T` then
  plays again from one bar before the stop and records from there (`go`), its taps kept; `T` while the section plays
  again (Space) carries on the paused take too. A finished take (or one with no pause point) is never replaced by `T`: "This
  take has 4 taps: Use taps, Retake (R) or Discard it before a new take"; nor by Tap it or `6` on any part (also after
  Measure; `startTake` checks first): the take's own part carries a paused take on, as `T` does, any other part (or a
  take still recording) gets that message. (Tap it on part 3 replaced a paused 5-tap take on part 1 with an empty one.)
  A take with no taps is replaced as before. The take bar: "7 taps in bars 12–15 → replace 6
  cuts · 6 on a beat, 1 exact (bar 14, 240 ms after beat 3)", Snap to beats (off keeps every tap exact), Retake (R), Discard,
  Use taps. Measure: 16 clicks at the song's BPM.
- **Drawing**: one row per part, 4 cells of 40 px per bar (a 3-beat bar is 120 px), up to 5 bars a row (fewer when narrower);
  a cell's centre is its beat, so a box shows from half a beat before its downbeat to half a beat before the next. Dot size
  12 + 16·s px and opacity .30 + .60·s, s = max(low, mid, high) / its 95th percentile over the reel's beats; no hue. Cut on
  the beat (40 ms): solid accent line from the dot's centre and a ring; on a half beat (between two dots): solid line, a
  half-filled 14 px ring and a "½" badge (it was drawn like an on-beat cut, while the meter left it out of "On the beat");
  the meter's ticks: filled on the beat, half-filled on a half beat, empty off. Off: dashed line and a hollow diamond.
  Selected: 3 px with a halo. The reel's end: a `--tx` line "end 2:01.25". Hatched: the cells of the beats before the reel's
  start (the beats with no dot, so a reel starting on a downbeat hatches nothing; it hatched the half cell before beat 1) and
  the time after its end. Snap's preview: an arrow per moving cut and one label per bar, in the bar's label row ("189 ms
  earlier", or "2 cuts, up to 208 ms"), so labels never meet (measured on the real reel in light mode: 18 labels, 0 overlaps
  with each other or the bar labels; they collided at bars 1–2, 6–7, 13–15). "No cut on the drop · Cut here" over a drop bar
  without a cut within 40 ms; its row gets 22 px above the bars (`.bb-row.call`), so at 1100 px the callout clears the part
  card folded above (call top 532.5 px, card bottom 525.5). The meter lives in the toolbar, and `renderTools` redraws it
  (Play/Stop redraw only the toolbar and emptied it until the next full render). Playing: the counter's beat fills
  the accent, the current bar is outlined, a `--tx` playhead runs through the dots and strip (requestAnimationFrame, from
  `pos()`), beat dots pulse unless `prefers-reduced-motion`, the page follows the playing row until the user scrolls.
  Clicks are oscillators scheduled on the audio clock at `t0ctx + beat`. Under 1200 px the part card folds into a line
  above its row. Light mode (measured): faintest dot 2.03:1 on its box (dark 2.65), ring 3.73:1 (dark 8.81).
- **Storage**: no new reel fields. View settings use `beat_*` keys, which no `KEYS` predicate matches (never saved, never
  unsaved; checked: setting `beat_tap_delay` on a fresh page leaves `STUDIO.dirty()` `[]`): sessionStorage `beat_view`
  (`sec`/`cut`; default Count & cut when the reel has shots), localStorage `beat_tap_delay` (seconds), `beat_drums`,
  `beat_click`, `beat_parts` (`{"<song file>|<start, 2 dp>": [first bar of each part]}` from Split here / Join with previous).
- **Keys** (Count & cut only; the `?` help lists them): Space play/stop (pauses a take) · R run-up (Retake in a take) · T tap
  (carries on a paused take) · ↑ ↓ part ·
  1–6 its pattern (6 taps it) · S snap to the beat, Shift+S to the half beat · ← → the selected cut a beat (Shift half,
  Alt 10 ms) · Delete removes it · Ctrl+Z / Ctrl+Y, Ctrl+Shift+Z · D drums · Esc stop, cancel a drag, deselect. The start and
  end arrows of Song section do not work here (moving the start would slide the music under the cuts).

**Light and dark mode.** Dark is the default. The top bar has a small sun/moon icon button (`#studioTheme`, `.studio-theme-btn`,
beside the ? button; on Projects it sits in the page header) that cycles **Dark -> Light -> System** (System follows the
OS `prefers-color-scheme`, live, and is re-checked on focus). The choice is a browser setting, not part of a reel:
localStorage `studio_theme` (`"light"`/`"system"`; absent = dark), which no `KEYS` predicate in `studio.js` matches, so it is
never saved into `master.json`, never stashed with a project's edits and never marks a section unsaved (checked: toggling
on every page leaves `STUDIO.dirty()` unchanged). `theme.js` runs in `<head>` before the body is parsed and sets
`<html data-mode="dark|light">` (and `data-mode-pref`), so there is no flash of the other mode; another tab's change arrives
through the `storage` event. It fires `studio-theme` on `window` when the mode changes.
- Colours: `html[data-theme=graphite][data-mode=light]` in `studio.css` overrides the tokens only (`color-scheme: light`
  too, for scrollbars and native controls). **Chrome colours must come from tokens**; tokens added for this:
  `--line-3`/`--line-4`/`--line-5` (the old literal hover borders `#4a4a4a`/`#555`/`#666`), `--ac-hover`, `--ac-tx` (the accent
  used as text: the accent itself in dark, a darker amber in light), `--bad-line`, `--shadow`, `--shadow-lg`, `--scrim`,
  `--scrim-2`, `--scrim-player`, `--step-hover` (a hovered step tab: `--panel` in dark; `#efefef` in light, because white on
  the near-white rail is 1.03:1 and hard to see, against 1.11 now and 1.12 in dark), and for canvases `--ink` (strongest
  mark: white in dark, black in light) and `--paper` (label plates).
- The player (`#studioWatch`, `STUDIO.watch()`) stays a dark theatre in light mode on purpose: the render is footage, and
  a white frame around it changes how bright it looks. `--scrim-player` is `rgba(0,0,0,.85)` in both modes, and in light
  mode `#studioWatch` re-declares the dark `--panel`/`--panel-2`/`--line`/`--line-2`/`--tx`/`--tx-2`, so its box, caption
  row and Close button are the dark ones.
- Footage is not chrome: video, preview canvases and look swatches keep their black stages and their own colours in both
  modes, as do the `PFX` effects, the hook text and the crop mask. Labels laid over footage (shot numbers, "Photo",
  "Hover to play", the filmstrip playhead, the Shots timeline tags) use `--media-tx`/`--media-tx-2`/`--media-mu`, which are
  the same in both modes. The transitions cards' "Choose" chips and the picks' state dots stay dark scrims with white text.
- Canvas: the storyboard waveforms read the tokens into `TH` (`readTH()`) and re-read and redraw on `studio-theme`
  (beat lines `TH.ink + alpha`, label plates `TH.paper + alpha`, start/end text `TH.act`). Any new canvas that paints
  chrome must do the same.
- Contrast (WCAG 2 ratio). Worst case = the lowest over exactly these surfaces: `--bg`, `--rail`, `--panel`, `--panel-2`,
  and the accent tint `--ac-soft` composited over `--bg`. The tint is used over `--bg` (look cards `.film.on`, storyboard
  `.row .btn.on`, `#trayf span.on`) and over `--panel` (the song chooser's `.so.cur`, the Render dialog's checked `.opt`):
  the parents' computed backgrounds were checked in the browser (the dialog's `.box` is `--panel` in `studio.css`). The
  Shots window `.film .win` sits on footage. In light mode the tint over `--panel` is higher
  than over `--bg` on every row; in dark it is lower (the tint over panel: `--mu` 3.77, `--bad` 3.90, `--ac-tx` 6.65,
  predates light mode).

| Pair | Dark | Light |
|---|---|---|
| `--tx` body text | 11.98 (15.59 on bg) | 14.15 (15.68 on bg) |
| `--tx-2` supporting text | 5.81 | 7.55 |
| `--mu` hints | 4.10 on the accent tint, 4.55 on panel-2 | 4.89 |
| `--ac-tx` accent as text | 7.24 | 5.08 (5.15 on panel-2) |
| `--bad` errors | 4.25 on the tint, 4.72 on panel-2 | 4.70 |
| `--on-ac` on `--ac` (main button) | 9.49 (hover 10.72) | 4.98 (hover 6.10) |
| `--ac` ring/fill against the surface (non-text, 3:1 needed) | 7.24 on the tint, 8.04 on panel-2 | 3.03 on the tint (3.07 on panel-2, 3.36 on bg) |

  **Light mode: do not put the accent tint on `--panel-2`.** There the ring drops to 2.79, `--bad` to 4.32 and `--mu` to
  4.49 (no page does it today). The light tint is `.10` alpha, not `.14`: at `.14` the ring on the tint over bg was 2.90
  (a selected card on the page background). Darkening `--ac` instead (e.g. `#a86e10`, ring 3.27) was rejected: it takes
  `--on-ac` on the main button down to 4.33, under 4.5.

  Light tokens: bg `#f3f3f3`, rail `#fbfbfb`, panel `#ffffff`, panel-2 `#e9e9e9`, line `#dddddd`, line-2 `#c2c2c2`, tx `#1a1a1a`,
  tx-2 `#474747`, mu `#636363`, ac `#b47812`, ac-soft `rgba(180,120,18,.10)`, ac-tx `#875600`, on-ac `#1a1204`, bad `#bd3127`,
  step-hover `#efefef`. The dark `--mu` on the accent
  tint (4.10) predates this and was left as it was.
- `studio.js` **ramp maths** (the one copy in the pages; `preview_fx.js` and `transitions.html` use it):
  `STUDIO.rampKeyframes(r, d)`, `rampSpeedAt(kf, t)`, `rampSpan(r, d)` are `motion.keyframes`, `speed_at` and
  `source_curve`/`source_span` ported line for line (1/1200 s trapezoid sum, same operation order, numpy's "later piece
  wins at a shared knot"), with the build's default fast 2.2 / slow 0.4 (a shot's `ramp.fast`/`slow` are never written to
  the shot list), the hit rounded to 3 decimals and the length to 4 as `shot_lines` writes them. `STUDIO.srcSpan(shot)`,
  `rampTail(shots, i)` (half of `min(xfadeDur, 0.6 × dur, 0.6 × next dur)` at the ramp's last speed when the next shot's
  `trans` is a blend, `STUDIO.isBlend` = not `cut` or a `vfx.HEAD_EFFECTS` name; `xfadeDur()` from the reel's style),
  `srcNeed = srcSpan + rampTail`, `maxIn(shots, i, clipDur) = clipDur - srcNeed - SRC_MARGIN` (0.02), `fitRamp(shots, i,
  clipDur)` (first writes a missing hit as `round(dur × 0.45, 2)`, the value the Shots page gives a new ramp, so the build
  plays the hit the page checked (`pinned`); then moves the in-point to `floor(maxIn, 1 ms)`; returns `{note, moved | short |
  pinned}`. When it moves a shot whose own transition is a blend and `in / first ramp speed` is under the blend's half
  `min(xfadeDur, 0.6 × prev dur, 0.6 × dur) / 2`, the note adds that `edit._blend` will shorten the blend into it, or play a
  cut under `min(0.08, xfadeDur / 2)`: a ramp's lead-in plays at 2.2x, so a blend into it needs about 0.33 s of source
  before the in-point; checked against `build_shot_plan`: in 0.252 s -> fade of 0.229 s, in 0.012 s -> cut) and
  `fitRamps(shots, durOf)`. **`rampTail` is deliberately an upper bound**: it reserves the blend `_blend` could make from
  the two shots' lengths, but `_blend` also caps it by the next shot's lead room (`next in / its first speed`) and by the
  ramped shot's tail room from `in + dur × speed`, and gives no blend at all under the minimum. Folding the next shot's
  in-point in would make shot i's fit depend on shot i+1's in-point, so every in-point edit would have to re-fit the
  shot before it; the pages accept the margin instead (review fuzz: 8 of ~1000 cases the engine built but the page
  moved the shot earlier, by up to 0.58 s). It never errs the other way.
  Python twins: `studio.src_span`, `studio.ramp_tail`. **Measured agreement**: 3000 random shots (presets, hits -0.2 to
  d+0.2 and null, lengths 0.3-8 s with 2-6 decimals, speeds 0.25-4, reverse, nine next-shot transitions; node running the
  studio.js section against Python): the largest difference was 0 (bit-identical) for the span against both
  `studio.src_span` and the engine's own parse (`shot_lines` -> `parse_shots` -> `keyframes` + `source_span`), and 0 for
  the blend tail. 500 random ramped shots placed at the page's clamp (`floor(maxIn)` with clips.json's lengths, next
  shot with a random blend/head effect/reverse) all built in `build_shot_plan` + `resolve_ramps`. Re-run after the
  hit pinning (3400 random reels, a quarter of the ramps hit-less): every `fitRamp` placement, with the hit it pinned,
  built in the engine and passed the pre-check; for a hit set, pre-check and engine agreed on every verdict.
- `preview_fx.js` (`window.PFX`):
  - `Player` draws the reel on a canvas, mirroring renderer timing: head effects, centred blends of length `min(0.30, 0.6 × previous shot dur, 0.6 × this shot dur)` (`XFADE_DUR`, mirroring `edit._blend`), ramp keyframes (`STUDIO.rampKeyframes`), push-in 1.00 -> 1.04, motion blur, film LUT (trilinear), reverse.
  - Its per-shot video is cached by proxy name (not file), so a Rotate/Mirror on the Shots page swaps the picture at once.
  - Photos: `kbMotion(shot, j)` mirrors the engine's still Ken Burns (span `(1.04-1)*1.8+0.10`, `kb`, alternating drift when absent).
  - Empty slots (`gap`): `_drawGap` fills black; a `flash`/`glitch` head into it still flashes; no video is opened for it.
  - It does **not** preview base correction, the shoulder, halation/bloom, punch-ins, or style blend lengths.
- `LOOK_FORMAT.md`: the look JSON contract.

### 9.6 Render, export and build

- `Renderer` (one per data folder):
  - `schedule` snapshots the master at press time.
  - A render replaces any queued or running render (`kill_tree` = `taskkill /T /F`). Exports queue; an identical export
    (same out path and same master snapshot) already queued or running is not queued again (`schedule` returns the note
    `already queued: <label> of this same reel`, and the POST answers 200).
  - `_job` runs `prepare_build(... ["-q"] + args)` writing to `<stem>.rendering.mp4` (`<stem>.rendering_preview.mp4` for
    `--preview`, because `--preview` renames its own output), with `REELMAKER_PROGRESS`. `render.log` is rewritten for each job.
    On cancel or failure `_clean_after` deletes the output, `tmp*.txt`, `_2pass_*`, `x265_2pass.log*`, `_ramp_audio_*` and the
    shot cache's `*.part.mkv` newer than the job start.
  - Publishing: a render replaces its own output (falling back to a timestamped name if the file is locked). Exports never overwrite.
  - On startup the Renderer adopts the newest existing best/preview output as the "last render", and `_clean_stale` deletes
    `*.rendering*.mp4`, `_2pass_*`, `x265_2pass.log*`, `tmp*.txt` and `_ramp_audio_*` in `studio_out` and `exports`.
  - A failure sets `state: "error"`, `message: "render failed: <reason>"` and `failed` (a new uuid per failure). The
    reason is the `SystemExit` text when `prepare_build` refuses (the pre-check below; `render.log` is rewritten with it),
    else the last line of `render.log`. The pages (`pollRender`) show it in a toast once per `failed` id
    (localStorage `studio_failed_seen`, shared by every tab), and again on a click on the red chip, with "Watch the
    previous reel" when there is one. Before, the chip said only "Render failed" and the reason sat in its tooltip.
- **Status and ETA** (`Renderer.info()`): `status {state: idle|queued|rendering|done|exported|error, version, message, started,
  finished, seconds, last_seconds, file, label, kind, export?, failed?}` plus `queued`, `watch_label` and, while rendering, `elapsed`,
  `stage` and `seconds_left`. `eta()` reads `render_progress.json` (stages `shots` and `join`, written by the CLI through
  `REELMAKER_PROGRESS`); `smoothed()` limits jumps in the estimate.
- `prepare_build(master_path, out, source, dry, extra, m, shots_txt, prune)` returns `(command, cwd, out)`; **cwd is the repo root**
  (`Path(__file__).resolve().parent.parent`).
  1. Validates: the master has shots; a footage folder exists (`--source`, `shots.source` or `source`); each shot file is Empty slots are skipped (nothing to link or check); a reel of empty slots only is refused.
     relative, has no `\`, `:`, empty, `.` or `..` parts, at most 2 parts, exists in the footage folder, and lowercase
     basenames are unique.
  2. **Ramp pre-check** (`ramp_problems(text, files, style, where)`): parses the shot list text it is about to write
     (`edit.parse_shots(where, text=...)`, warnings swallowed), probes the clips of ramped shots and of the shots after
     them (`ffutil.probe`, the duration the engine reads; a probe failure leaves that shot to the engine) and runs
     `edit.ramp_shortfalls`. Any misfit raises `SystemExit` with one line per shot, before anything is linked, analysed
     or rendered (1.7 s instead of the engine's error after the analysis), and the edit is never changed:
     `Shot 12 (IMG_4490.MOV): its bounce speed ramp (hit at 0.26 s) needs 1.27 s of the clip from 33.935 s, but
     IMG_4490.MOV ends at 34.98 s: 0.23 s of footage is missing. Move the shot at least 0.23 s earlier (start it at
     33.705 s or before) in the Shot console, or remove the ramp.` (with `, plus X s for the blend into shot N` when a
     blend takes footage; "The clip is too short for this ramp even from its start: ..." when no in-point fits). The
     missing amount is rounded as the engine rounds it (`:.2f`; "less than 0.01 s" under 0.005), the shift up to 0.01 s.
     A hit-less ramp says so: `its smash speed ramp has no hit set, so the build puts the hit on a beat 0.25-0.75 s into
     the shot; with the hit at 0.75 s it needs 1.50 s ...`, and suggests setting its hit in the Shot console.
     Dry runs (`studio build --dry-run`) run it too.
  3. Writes the shot list from `shot_lines`:
     - normal: to `shots_txt` or `<data>/<name>_shots.txt`; then, if `prune`, unlinks files in `inputs/studio_<name>/`
       the reel no longer uses (`look_auto` passes `prune=False` and its own temp shots file); then hard-links the clips;
     - **dry run**: to a temp file `<name>_shots_*.txt` (deleted by `build()`), with no links; inputs are existing links or
       footage paths.
  4. Builds the command `python -m reelmaker <inputs> --shots <txt> -s <style|vlog> --no-transitions --no-place-cards --comp-zoom <..> --punch <..> -o <out>`
     (`--punch on` when `shots.punch` is off but `transitions.motion` contains `"punch"`), then adds:
     - `-m song --music-start --music-fade-out` (unless `--no-music`, which is stripped from `extra`),
     - `--keep-audio|--no-keep-audio`,
     - `--look '{"enabled":false,"auto_grade":false, motion_blur?, base?, highlights?, halation?, bloom?}'`,
     - `film_look_args`: `--lut <absolute path to reelmaker/luts/<id>.cube> --lut-strength v` (skipped if `film.on` is false,
       the id is not in `FILM_IDS`, or v ≤ 0.005),
     - `hook_args` (`--hook`, `--hook-dur`),
     - `--dry-run` for a dry run, then `extra`.

`PROFILES` (`IG_BEST = --size 1440x2560 --fps 60 --bitrate 23 --maxrate 25 --two-pass --preset slow --audio-bitrate 192k`):

| Key | kind | Output | Args |
|---|---|---|---|
| `preview` | render | `{name}_preview.mp4` | `--preview` |
| `best` | render | `{name}.mp4` | IG_BEST |
| `instagram_best` | export | `exports/{name}_instagram_2k60.mp4` | IG_BEST |
| `instagram_best_hevc` | export | `exports/{name}_instagram_2k60_hevc.mp4` | + `--codec hevc` |
| `instagram_best_nomusic` | export | `exports/{name}_instagram_2k60_nomusic.mp4` | + `--no-music` (stripped by prepare_build) |
| `instagram_standard` | export | `exports/{name}_instagram_1080p30.mp4` | 30 fps, 14/16 Mbps, two-pass |
| `master_4k` | export | `exports/{name}_4k60_master.mp4` | 2160x3840, 60 fps, 60 Mbps |
| `phone` | export | `exports/{name}_phone.mp4` | 30 fps, 8 Mbps |
| `custom` | export | `exports/{name}_custom_...mp4` | `custom_profile` (360–4320 x 640–7680, even; fps 24/25/30/50/60; 2–150 Mbps; h264/hevc; 64–320 kbps) |

Environment variables: `REELMAKER_REGISTRY`, `REELMAKER_REELS` (not read by `studio_setup.default_parent`),
`REELMAKER_PROGRESS`, `REELMAKER_NO_LIBPLACEBO`, `LOCALAPPDATA`.

---

## 10. How to extend (recipes)

**Add a CLI option**
1. Add it to the right group in `cli._parser()` with an explicit `default=`.
2. Validate it in `_check_args` if it must be rejected early.
3. If it changes analysis: add a part to `_cache_options` that is empty at the default, and pass it through `analyze_media`.
4. If it changes rendering: add a field to `render.RenderOptions` and set it in `main`.
5. Expose it in the Studio separately: through `prepare_build`, a `PROFILES` entry, or a look key.

**Add a per-shot (shot-list) key**
1. Add a `ShotSpec` field with a default.
2. Add a `parse_shots` branch (use the helpers `num`, `clamped`, `onoff`) and add the key to the unknown-key message.
3. Add a `Segment` field with a neutral default.
4. Copy it in `build_shot_plan`.
5. Add a token to `EditPlan.summary` for non-default values.
6. Consume it in `render.py`, per segment. Add it to `look_report` if it is a look setting (bump `studio.LOOK_REPORT_VERSION`).
7. Studio: emit it in `studio.shot_lines`, add UI in `shots.html`/`look.html` through `fxEdit`/`upd`, and document it in `LOOK_FORMAT.md` and the README.
8. Make sure it changes the per-shot filter chain text, or bump `SHOT_CACHE_VERSION`.
9. **Colour keys meant for the Studio**: ask the user first (section 13: the Studio has no filters; colour comes only from
   looks). Such a key must not be gated by `L["enabled"]`/`fx_enabled`: Studio builds send `enabled:false`, which zeroes
   `_scene_ops` (`if not (L["enabled"] and seg.fx_enabled) or seg.grade_mode == "off": return out`) and `_look_ops`
   (`[]` when not `_clip_on`), so the existing `grade=custom gsat=` never applies there (and `shot_lines` never writes
   `grade=`/`gsat=`). Follow the `exposure=`/`warmth=` pattern: a `Segment` field (for example `sat_nudge`), then in
   `_finish_filters` append an ungated grade op `("eq", 1, 0, 1, sat)` to the list passed to `vfx.grade_filters`, so it
   lands in the shared grade cube and changes the chain text (no `SHOT_CACHE_VERSION` bump needed). In the Studio it lives
   in `shot.fx.<key>`: add it in `studio.shot_lines` (clamp it, skip it at the neutral value), add a control in `shots.html`
   through `fxEdit(f => f.<key> = ...)`, and optionally mirror it in `preview_fx.js` (`effectiveLook`/`gradeFilter`). The
   shots summary is rebuilt from `STUDIO.reel()` in `studio.js` `payload()`, so a key inside `fx` persists with no server change.

**Add a transition**
1. Head effect: add it to `vfx.HEAD_EFFECTS` and a branch in `vfx.head_filters` (scale pixels with `px()`). Blend: add it to `vfx.XFADE` (an ffmpeg name or `custom:expr=...`).
2. `ALL_TRANSITIONS` and `--list-transitions` update automatically.
3. Optionally add it to a style's `xfade_pool`.
4. Studio: `shots.html` `TRANS`; `transitions.html` `D.head` or `D.xf` (and `HEADS`); `studio_setup` `HEADS`/`XFS` for the demo; `preview_fx.js` `BLENDS`/`_xfade` or `HEAD`/`_drawShot`.
   - `transitions.html` `D.head`/`D.xf` rows are `[name, title, description]`; the card video is `fx/head_<name>.mp4` or
     `fx/xf_<name>.mp4`. `HEADS` there is a hard-coded set. `shots.html` `TRANS` rows are `[name, label]`.
   - Existing projects get the new demo only after `python -m reelmaker.studio setup <project> --steps demos`
     (`step_demos` makes only missing demos).
   - In `preview_fx.js`, an xfade name missing from `BLENDS` previews as a hard cut (blend duration 0); a head effect
     needs a duration in `HEAD` and a branch in `_drawShot`.
5. Check a 2-shot `--shots` render against the transitions demo.

**Add a style preset**
- Add a `Style(...)` to `styles.STYLES`, with all required fields.
- `xfade_pool` names must be keys of `vfx.XFADE` (never `dissolve`).
- `transition` must be in `HEAD_EFFECTS` or be `mixed`.
- If the Studio should show the blend length, add it to `transitions.html` `XFD`.

**Add a look**
- Bundled LUT (Studio):
  1. Put `reelmaker/luts/<id>.cube` in place (id matches `\w+`).
  2. Add `{id,title,desc,strength}` to `studio.FILM_LOOKS`.
  3. Add a `<id>.json` sidecar with `{"shoulder": false}` only if measured.
  4. Update `luts/README.md`, the licence files and `LOOK_FORMAT.md`.
- Own look:
  1. Add `reelmaker/looks/<name>.json`.
  2. Run `lookgen bake`, then `check --frames ... --controls ...`. It must print ALL PASS, including pairwise distinctness.
  3. Run `preview`, add it to the sheet, and let the user pick.
  4. Add a row to `looks/README.md`.
- To expose own looks by name (not done yet):
  1. Add an `{id,title,desc,strength[,mood]}` entry and a resolver `look_cube(id) -> Path` (`LUT_DIR` for bundled ids,
     `lookgen.cube_path(id, size)` for own looks). Use it in `film_look_args`, in the `/luts/<id>.cube` route, and in
     `edit.resolve_lut` (and `bundled_luts`), so that `lut=<id>` in a shot list works. Today all four build paths from
     `LUT_DIR` (`reelmaker/luts/`), while lookgen cubes live in `~/.cache/reelmaker/looks/<size>/`.
  2. `studio.shot_lines` writes per-clip `lut=<id>@v` only for ids in `FILM_IDS`, so `FILM_IDS` must include the new ids.
  3. `look.html` (reel grid and per-clip table) and `shots.html` (per-clip select) list whatever `/api/luts` returns
     (`FILMS`); no page change is needed unless you group by mood.
  4. The browser parses the whole cube in JS (`preview_fx.js` `loadLut` fetches `/luts/<id>.cube`), so serve the 33³ bake
     to the browser rather than 65³.
  5. Bundled LUTs are 33³ sRGB; check that own looks at 65³ sit at the same point in the chain (after base correction).

**Add a finishing stage in the 16-bit block**
1. Write `vfx.<x>_filters(...) -> (list[str], dict[name,text])`, with content-hashed or versioned file names.
2. Insert it in `render._finish_filters` and merge its files.
3. Only 16-bit-safe filters are allowed (lut1d, lut3d, curves, colorchannelmixer, gblur, screen blend at opacity 1).
4. Add the `resolve_look` key, the `look_report` effective tuple entry, the `prepare_build` pass-through tuple, the `--look` help text, and `LOOK_FORMAT.md`.

**Add a Studio page**
1. Create `studio_web/<page>.html` (Graphite, `theme.js` then `studio.js` in `<head>`; colours from the `studio.css` tokens
   only, `--media-*` for text over footage, so it works in light and dark mode, 9.5).
2. Add it to `studio.py` **`WEB_FILES`**.
3. Add `PAGES` and `RAIL` entries (and an `ICON` if needed) in `studio.js`.
   - `PAGES` rows are `[file, masterSection|null, "N Label"]`. The section decides what Save writes and what `studioExport`
     merges (`STUDIO.section`, and the tab's save dot); `look.html` shares `shots`. A page missing from `PAGES` silently
     falls back to the Overview entry (section null) and cannot save.
   - Inserting a step in the middle renumbers the labels after it (and any page headings that repeat the number).
   - `RAIL[file] = [shortLabel, iconName]` is required (the steps bar crashes without it), and the icon must exist in `ICON`.
4. Add a row to the `C` table in `index.html`: `[file, section, title, desc, m => summary, icon]`.
5. Use `STUDIO.reel()`/`setReel()`, define `studioRefresh`, and use `STUDIO.hoverPlay` for every video.
6. Check the responsive bar breakpoints, since an extra tab narrows the bar (`studio.css` 1100/1250/1320/1600).
- Example, a burned-in **Captions** page: store the cues in a section (for example `post` or a new one), then add a
  `captions_args()` in `prepare_build` that writes an `.srt` or text file and passes `--captions` (see `cli._build_cues`, and
  the `beat_cues` music-start bug in 6.8). Note that the existing `post.captions` are Instagram caption texts, not
  subtitles, and that `prepare_build` passes only `hook_args` today, never `--captions`.

**Add an API route**
1. Add a branch in `Handler._get`/`_post`. Routes that work with no project go in `_get_projects` or before the `self.root is None` check.
2. Use `self.root` and `self.project`, not `Studio.active`.
3. Respond with `self._json(code, obj)`.
4. Validate input (400) and check paths with `_inside`. POSTs get the origin and project checks automatically.

**Add a setup step**
1. Write `step_<name>(data, footage, pr)` or `step_<name>(data, pr)` using `pr.step/tick/end_step`. Signatures vary:
   `step_scan/analyse/loops(data, footage, pr)`, `step_demos(data, pr)`, and the song step through `_song_steps(data, song, pr)`
   (run only when `_song_file(data)` is set). Pass only what the step needs.
2. Write outputs through `_ffmpeg` or `_write_json`, and skip existing outputs.
3. Add it to `STEPS` in execution order and add a branch in `run_setup`.
4. Put heavy Python in the worker: add an `elif req.get("op") == "<name>":` branch in `_worker_main` before the default
   file loop (today only `op == "song"` is handled; any other request is treated as a file list to analyse), then call it
   through `_worker({"op": "<name>", ...}, data)`.
5. Add the label to `projects.html` `STEPS` (an ordered array; progress uses its index) **and** to `index.html` `STEP`
   (a map). Add the name to the hard-coded `--steps` help in `studio.py` `main` (`setup` subparser:
   `"only these steps (scan analyse loops demos song)"`). The `studio_setup --steps` help is built from `STEPS`, and
   `/api/setup/run` validates against `STEPS`, so neither needs a change.

**Add a master.json key or section**
- Key in an existing section:
  - (a) Simplest: put it inside an existing state key. For `shots`, put it in the reel object (`STUDIO.setReel`), inside a
    shot (`shot.fx.<k>`, which also travels with clips in the storyboard `CONTENT` list) or in `reel.look`; `payload()`
    copies `r.shots`/`r.look` into the summary automatically.
  - (b) A new localStorage key must be matched by that section's `KEYS[s]` predicate in `studio.js`, or it never marks
    the section dirty and is never saved.
  - (c) A new top-level summary field of `shots` must be added in `payload()`'s `if (s === "shots")` branch (`shots.html`
    has no `studioExport`; only picks, storyboard, transitions and post define one). Otherwise it is only carried over
    from the old master. For other sections, return it from `studioExport` and, if another page can save that section,
    add rebuild logic to `payload()`.
  - Then validate it in `_check_payload` and read it in `prepare_build`, which reads `m["shots"]` summary fields, not
    `shots_state`. Check that `_reconcile_reel` (which rewrites `shots.shots` and `shots_state`) keeps it. The server's
    `save_section` replaces the whole section.
- New section:
  - `studio.SECTIONS`;
  - `studio.js` `KEYS`, `NAMES`, the `paint()` names, `PAGES`;
  - `projects.html` `openProject` names;
  - `_check_payload`.

**Add an export preset**: add a row to `studio.PROFILES` and a matching row to `studio.js` `PRESETS`. Non-CLI pseudo-args must be stripped in `prepare_build`.

**Change an export bitrate**
1. `studio.IG_BEST` (shared by `best`, `instagram_best`, `instagram_best_hevc` and `instagram_best_nomusic`, so this also
   changes the "best" render, not only exports) or the preset's own `args`, plus each `label` (they repeat "23 Mbps (VBV 25)").
2. `studio.js` `PRESETS`: the description text **and** the 4th field (measured average video+audio Mbps used for the size
   estimate, for example 23.19).
3. `studio.js` render-menu "Best quality" text (around line 501, "... two-pass, 23 Mbps.").
4. The custom dialog default `#xMbps` (`value="25"`) if the custom default should follow.
5. Keep maxrate ≤ 25 for Instagram (VBV bounds one second to bufsize + maxrate, gotcha 23).
- CLI defaults: no bitrate (CRF 19); `--maxrate` defaults to 1.15× `--bitrate`; AAC defaults to 192k
  (`RenderOptions.audio_bitrate`). Re-measure VMAF as recorded in the comments above `PROFILES`.

**Add an analysis signal**: compute it in the frame loop (`analyze_clip`) and in `analyze_still`. Add a field with a class-level default. Bump `cache.CACHE_VERSION`. Validate it on a control before it feeds scoring.

**Add a media format**:
- ffmpeg-readable video: `ffutil.VIDEO_EXTS`.
- Image: `ffutil.PLAIN_IMAGE_EXTS` **and** `meta.IMAGE_EXTS`.
- Python-decoded: `decode` sets, plus `available_for`, `install_hint`, `ensure_renderable`, `read_exif`, and `requirements.txt`.
- The Studio scans **videos only** (`studio_setup.step_scan` and the footage detection in `studio.py` use
  `ffutil.VIDEO_EXTS`), so a new image format reaches the CLI but not the Studio. Studio loops and proxies are always
  transcoded, so a new video container needs only ffmpeg support.
- Song formats live in three tables that must change together: `ffutil.AUDIO_EXTS` (CLI `-m`), `studio_setup.AUDIO_EXTS`,
  and `studio.SONG_EXTS` (Studio song chooser and `/api/song` validation, plus its error text and the `studio new --music` help).

---

## 11. Conventions, invariants and ffmpeg gotchas

### 11.1 Conventions

- **Measure, don't assert.** A heuristic that cannot be shown to beat what it replaces on a control does not ship.
- Tonal effects are applied **per shot**, never after the concat.
- Optional dependencies degrade to skip-plus-hint, never a crash. Unknown shot-list names and keys are errors.
- Graphs go through `-filter_complex_script` (Windows command length).
- Never commit media or `.cube` files (except `reelmaker/luts/*.cube`).
- Defaults stay put: a reel without a new option renders as before. Check with an identical dry-run plan, old against new.
- Commit messages: an imperative title; a body with measurements before and after, plus "Rejected" and "Known limit" notes; a `Co-Authored-By` trailer.
- Version constants to bump when outputs change:

| Constant | Current | Bump when |
|---|---|---|
| `cache.CACHE_VERSION` | `"4"` (main `"3"`) | analysis output changes |
| `render.SHOT_CACHE_VERSION` | `"5"` (main `"4"`) | pixel output changes without a chain-text change |
| `studio.LOOK_REPORT_VERSION` | `4` (main `3`) | look report fields change |
| `vfx.GRADE_VERSION` | `2` | grade cube maths changes |
| `vfx.SHOULDER_FILE` | `reelmaker_shoulder_v4.cube` | shoulder content changes (new name) |
| lookgen cube header | recipe + code sha | automatic |

### 11.2 Invariants (do not break)

**Graph and render**
- Every graph starts with `render.SWS_PREFIX = "sws_flags=accurate_rnd+full_chroma_int;"`.
- The 16-bit block uses zscale at both ends (`ENTRY_16`/`EXIT_16`): one round trip per shot, none when empty. No `lut`, `lutrgb`, `eq` or `vignette` inside it.
- Every shot chain ends `tpad stop clone, trim=end_frame=N, setpts, settb=1/fps`. Every join adds `settb=1/fps`. Build from `frame_aligned` segments.
- Labels inside a chain are unique per shot index.
- LUTs and generated files are opened by bare name from ffmpeg's cwd. `_place_lut` and `write_generated` must target that folder.
- File contents enter the shot cache key through the chain text, so files are content-named. Never cache a 0-frame shot. `.ok` markers list the generated files a shot uses.
- Output goes through `.part` and is replaced on success.

**Analysis and caches**
- Analysis and render use the same HDR/gamut conversion, and the cache key changes when it does.
- `MediaInfo.is_hdr` is decided by the transfer only. A primaries check made BT.2020 SDR 36% darker.
- `MediaInfo.width/height` are display geometry, with rotation applied.
- Stabilisation runs before analysis, on the whole clip. The cache key is the original path with `stab=`.
- New `ClipAnalysis` fields need class-level defaults (not `default_factory`).
- A clip is analysed in the orientation its shots render in (`turn=`/`flip=` in the cache key); `_sideways_still` skips
  quarter-turned analyses, whose size is meant to differ from the file's.

**Editing**
- Cuts stay on beats: whole-beat trims, whole-beat hook hold, blends centred on the cut, the grid shifted to played time.
- `timeline_start` is always the cumulative sum of durations. Blends overlap through `lead_in`/`tail_out`.
- `trans_locked` and blended segments are never overwritten. Shot 1 is `cut` and `is_hook`.
- Ramps are resolved before `add_loop_tail`, with the same music start the plan used.
- A preview never overwrites a final render.
- Shot-list values never contain whitespace, `#` or `"`.

**Studio**
- Never write into a footage folder.
- Every master read and write takes `_master_lock`. A section save replaces the whole section, and `rev` changes on every save.
- `clips.json` ids are stable.
- `proxy_name` (Python) equals `STUDIO.proxyOf` (JS), and `picked_clips` equals `STUDIO.pickedClips`.
- Every page is listed in `WEB_FILES`. Pages are always served from the repo.
- Every POST carries `X-Studio-Project`. Keep `_foreign()` and the 127.0.0.1 bind.
- A song inside the project folder is stored relative to it; read `music.file` / `song.json` `file` only through `studio.song_path` (4.1).
- `/api/song/upload` refuses before reading the body, and every early answer drains it (`_skip_body`); the footage folder is never written to.
- Renders snapshot the master at press time. Exports never overwrite.
- Preview mirrors (`preview_fx.js`, transitions.html `kfs`/`blendLen`/`XFD`) change together with `edit._blend`, `vfx.head_filters`, motion keyframes and `vfx.retime`.
- The ramp maths has one page copy, `studio.js` (`STUDIO.rampKeyframes`/`rampSpan`/`srcSpan`/`rampTail`), equal to
  `motion.keyframes`/`source_span` and `studio.src_span`/`ramp_tail`; a change to either side re-runs the agreement
  check (9.5). `edit.ramp_shortfalls` must keep `build_shot_plan`'s segment timing and `motion.ramp_fit`: change them together.
- A build never changes the edit: a ramp that does not fit fails the build with the fix in words; only the pages move shots.

### 11.3 ffmpeg gotchas (all paid for)

1. `blend` `all_opacity`: in `normal` mode it weights the **first** input, so strength S needs `1 − S`. In `screen` and the other effect modes use S. Getting this backwards made glow and light leaks work in reverse.
2. A screen `blend` must run in RGB (`format=gbrp`). In YUV the picture goes magenta.
3. Auto-inserted YUV↔RGB uses swscale's fast path, which darkens the picture about 3.5 levels. Hence `SWS_PREFIX` on every graph.
4. A screen blend on gbrp16le with opacity < 1 lifts black (77/255 at 0.3). Pre-scale the layer with `colorchannelmixer` and blend at opacity 1.
5. `colorlevels` in gbrpf32le does not clamp.
6. swscale converts 8 to 16 bits as ×256 (white 65280), while zimg expects 65535. Use zscale at both ends and keep them matched.
7. `lut`/`lutrgb` at 16 bits clamp at 65280. Use `lut1d`, `lut3d` or `curves`.
8. `zoompan` and `minterpolate` are 8-bit only. HDR shots use libplacebo's per-frame crop instead.
9. libplacebo `apply_dolbyvision=1` shifts colour on iPhone DV 8.4 clips, so it is off.
10. `xfade=transition=dissolve` is a random per-pixel dither, not a crossfade. Use `fade`.
11. `xfade` refuses mismatched timebases, and `concat` emits its own. Pin with `settb=1/fps`.
12. `eq` and `vignette` are 8-bit only, and `eq`'s fixed-point path takes a code off per call. Hence the grade LUT.
13. `lut3d` tetrahedral SIMD misreads tightly packed rawvideo when width % 8 ≠ 0. Tests that pipe raw frames need a filter in front (`hflip,hflip`). Renders are unaffected.
14. `crop` in ffmpeg 8 has no `eval` option; its x/y expressions are already per frame.
15. `zoompan` needs `d=1` plus a matching `fps` to pass frames 1:1.
16. Composition zoom only suits landscape to 9:16. On native vertical footage it throws pixels away.
17. ffmpeg 8.1.1 `xfade=squeezev` segfaults, so `vfx._SQV_X` is a custom expression.
18. The expression parser fails ("Cannot allocate memory") on a flat sum of about 100 terms. Use `motion._balanced_sum`.
19. `asendcmd`+`atempo` drops about 20 ms per command. Ramp audio is resampled in numpy instead.
20. `minterpolate` stops at the last input timestamp, hence `RETIME_PAD`.
21. The `-color_*` flags don't reach the H.264 VUI. Use `-x264-params colorprim/transfer/colormatrix`.
22. zscale error 3074 ("no path between colorspaces") on untagged wide-gamut clips, hence the assumed tags in `gamut_filters`.
23. VBV bounds one second to bufsize + maxrate (export presets).
24. Filter-option paths on Windows are awkward. Pass bare file names with `cwd` set (vidstab `.trf`, LUTs, ASS).
25. A reversed HDR shot with a push-in crashed libplacebo (`Assertion failed: src.new_w == img->w && src.new_h == img->h, file src/renderer.c`): a reversed shot is rendered forwards over a few frames more than it keeps, and its zoom counts frames from the end (`last - n`), which went negative there, so the zoom fell below 1 and the crop asked for more than the picture. zoompan clamps its zoom; libplacebo asserts. `render.zoom_pan` holds the reversed count at 0 (`max(last - n, 0)`), which changes only the dropped frames.

lookgen acceptance thresholds:
- `MID_TINT_MAX` 0.006, `TINT_TOLERANCE` 0.02
- skin hue drift ≤ 5°, `SKIN_C_RATIO_MIN` 0.7, `TAN_RATIO_MIN` 0.45, `WARM_FOLLOW_TOL` 0.12
- `BUMP_MAX` 0.15, `BROWN_COOL_MAX` 0.05, `PRIMARY_DL_MIN` −0.12, sky hue 228–290
- `CLIP_ADDED_MAX` 0.0001, `DELIVER_CLIP_MAX` 0.005 (codes ≥ 254 after a +0.1 stop base)
- `CRUSH_ADDED_MAX` 0.0005, `TOE_STEP_MIN` 0.5 code
- `JUMP_MAX` 6, `FOLD_DE_MAX` 0.002
- `DISTINCT_MIN` 0.03

### 11.4 Other gotchas

- `cli.main` mutates `args.out` per variant.
- `--look-report` returns during the first variant; `--dry-run` still analyses everything.
- `--track-text` and `--transcribe` each cost a full extra render.
- `collect_media` accepts any extension for an explicitly named file.
- `_stream_frames` hides decoder errors, so a failure shows up as "0 frames"; a warning is printed for that case.
- `vfx.libplacebo_ok()` costs one ffmpeg launch per process. Without Vulkan, every video's cache key gets `tm=cpu`, so the CLI and the Studio analyse the same clip twice.
- `meta.IMAGE_EXTS` duplicates `ffutil.PLAIN_IMAGE_EXTS`. `decode` must never import `ffutil` (circular import).
- Dead or unused code: `ffutil.gray_frames`, `render._grade`, `_look_filters`' `damp`, `Style.caption_style`, `Style.freeze_hook`, `captions.tracked_cues(fade=)`, the HALD `apply` line in `vfx.lut_filters`.
- Studio loops still force `"hable"` while proxies use auto tone mapping. Loops are cached; delete `clips/` to rebuild them.
- Hard links need footage and project on the same volume.
- `studio_setup.default_parent()` ignores `REELMAKER_REELS`.
- Category labels in `picks.html` `NAMES` and storyboard `CATNAME` are travel-specific leftovers. Unknown categories are title-cased.
- Stale UI copy: `index.html` mentions "the rail"; `look.html` says "Studio.bat".

---

## 12. How to verify changes

There is no test suite (no `tests/`, no pytest). Verify every change by measurement and
record the numbers in the commit body.

1. **`--dry-run`** prints the full EDL without rendering. For the Studio: `python -m reelmaker.studio build <master.json> --dry-run`.
   Standard regression check: the user's real 28-shot reel gives an **identical dry-run plan** old against new, for any change that should not alter edits.
   A Studio dry run first runs the ramp pre-check (9.6); a ramp that does not fit stops it with the fix in words.
   **Ramp maths in the pages** (after touching `motion.keyframes`/`source_span`, `edit._blend` or the studio.js ramp
   section): in node, evaluate the studio.js text between `// ---- speed ramps: how much of its clip` and
   `function state(s) {` with a stub `window.STUDIO` (`isStill`, `master.shots.style`), and compare `STUDIO.srcSpan` /
   `rampTail` / `maxIn` on random shots with `studio.src_span` / `ramp_tail` and with the engine
   (`shot_lines` -> `edit.parse_shots(text=)` -> `build_shot_plan` + `resolve_ramps` on cached analyses); and compare
   `studio.ramp_problems` with the engine's verdict on random shot lists (9.5 and 6.6 give the last numbers).
   **Beat board** (after touching `beatboard.js` or the grid): `require` the file in node and check its pure functions on
   the song and the reel (14 gives the numbers: on the beat now, Snap, patterns on the drop, taps), and every edit on a
   reversed and a forward shot (the source frame at each reel time where the shot still plays must not change); in a
   browser, taps just outside a part (150 ms early, 30 ms before its end) must leave the other parts' cuts alone, and a
   Retake must record its taps; then, after a Save on a
   sandbox copy, plan the build in process (`studio.prepare_build(..., dry=True, prune=False)`, `cli.build_shot_plan`
   captured) and check every cut's first frame (`render.frame_spans`) is within half a frame of its beat at 30 and 60 fps.
2. **Synthetic controls with known properties**: a known tempo, a horizon or tilt, EXIF, flash+beep clips for sync, a clip whose luma encodes its frame index (ramps and reverse), a grid (punch-ins), flat colour (dissolve), a locked-off clip with synthetic shake (stabilisation), BT.2020-tagged clips, colour charts. Keep a synthetic control alongside real footage; they fail differently.
3. **Matched-timestamp statistics, not eyeballing**: mean RGB, luma p1/p50/p99, clipped share, SSIM, VMAF, distinct levels, at the same timestamp in source and output. The overbright grade looked plausible and was clipping 39% of a frame.
4. **Short scratch renders**: 2–4 shot `--shots` files at 360x640 or 540x960, with an isolated `--shot-cache` folder. Never use the user's live project or footage for experiments; use a sandbox copy.
5. **Looks**: `python -m reelmaker.lookgen check --size 65 --frames <real frames> --controls <charts>` must print ALL PASS. Deliberately broken control recipes must fail the check meant to catch them. Where the real frames are, and how to regenerate them: section 8.2 ("Acceptance frames").
6. **Studio pages**: test in a browser at **1440 and 1920** px wide against a sandbox project (on a different port or with `REELMAKER_REGISTRY`/`REELMAKER_REELS` pointed at a temp folder, not the user's live Studio on 8765). Check:
   - the console for errors;
   - hover-to-play (no autoplay);
   - Save and conflict flows across two tabs;
   - that previews stay big and settings compact;
   - the responsive bar breakpoints (1600/1320/1250/1100/900).
7. **Before deleting a function**, grep for callers in `render.py`, `studio.py` and `studio_setup.py`. `2d0dec3` deleted `gamut_filters` while it was still called, and every wide-gamut clip crashed.
8. An independent re-test of risky batches has caught real bugs (the audit batches; an adversarial pass in `4c9f652` found 8).

### Why was this shot used?

- **Studio render**: shots are never chosen by `build_plan`. A shot comes from `master.json` `shots.shots`, written by the
  user, by the storyboard fill (`storyboard.html`, around line 250) or by `reconcile_reel` (the save response field
  `changes`). Diff `studio/history/master_*.json` to see when it entered, and read `<data>/<name>_shots.txt` and
  `render.log` for the exact list rendered.
- **CLI automatic edit**: `--dry-run` (`EditPlan.summary()`) shows the chosen window but not its score, and `_pick` logs
  no reasons, although `Segment.score` is set. To inspect, run in Python
  `analyze.candidates(cache.load(path, ""), min_len, max_len)` and sort by `score` (seed 0 adds no bias), or print
  `seg.score` for each segment after `build_plan`. The selection rules are in 6.2 steps 5-8 (`_pick` penalties and the
  fallback chain). Consider adding the score to `summary()` behind a flag if this comes up often.

---

## 13. Working rules from the user

These are non-negotiable unless the user changes them.

- **Visual picking.** Never choose shots or looks silently from file names. Show looping 9:16 previews of the exact window, contact sheets or a picker page, and wait for the user's picks before rendering. Variants change one thing at a time. (For the Chandertal reels: videos only, no photos.)
- **Render only on request.** Saving never renders. Renders start from the Render button, `POST /api/render`, or an explicit build command.
- **No filters in the Studio; colour only from looks.** Studio builds always pass `{"enabled":false,"auto_grade":false}`. What still applies: motion blur, HDR to SDR, the chosen film LUT, base correction and the shoulder (both on by default), plus halation/bloom when set. The user picks looks by eye, per clip or per reel.
- **Film-look wishes**:
  - studio-grade looks, 20 or more, in 4 moods (teal-orange, moody/muted, vivid/punchy, true film stock);
  - automatic base correction first;
  - halation/bloom, highlight roll-off; **no film grain**;
  - free sources with licences checked;
  - no clipping, banding or colour breakup (process in 16-bit, measure on the user's bright mountain frames);
  - the user won't hunt for or upload LUTs; packs with heavy purple, pink or green tints were rejected;
  - show a picker sheet of the user's own frames before adding a look.
- **User decisions not to reverse without asking**: filters removed from the Studio; eq chroma rounding removed (`GRADE_VERSION` 2); look picks; the tan-skin floor (`TAN_C_FLOOR=0.5` is Claude's default and may be changed).
- **Graphite UI**:
  - neutral dark chrome with one warm accent (selection and the Render button);
  - minimal text, help behind the ? button;
  - **videos play only while hovered, never autoplay**;
  - steps as horizontal top-bar tabs;
  - big previews (the look preview at least as large as the main panel), compact settings;
  - use the `studio.css` tokens;
  - dark is the default; a light mode (same neutral chrome, one warm accent) is a top-bar switch (asked for 2026-12-20).
- **Keep CPU low**: setup is one clip at a time at below-normal priority, previews are hover-to-play, and the shot cache keeps re-renders short.
- **Change pages in the repo** (`reelmaker/studio_web/`), never in a project folder. Test on a sandbox, never on the user's live Studio or footage.
- When asked, Claude fills the clip descriptions (`subject`, `cat`, `appeal`) in `clips.json`, and writes post texts into the master.
- **Never commit media.** Generated cubes are a cache.
- **Branch, then merge**: big work goes on a branch (the colour work was done on `looks-pro` in a separate worktree, merged 2026-12-20). Commit or push only when asked.
- **The tool stays project-independent.** Nothing project-specific belongs in code; projects are folders created by the Studio.

---

## 14. History

### Pre-repo (DEVELOPMENT.md "Build order")

The core editor came first, then travel features (faces, horizon, EXIF/GPS, places, scene
grading, stills), HEIC/RAW, effects (xfade, optical-flow slow motion, LUTs, film look, sky,
tracking), and draft previews. First real footage was a three-clip Himalayan trek.

### Commit log

Rows are grouped by topic, so they are not strictly chronological. `git log --reverse c576e26^1..c576e26^2` gives the exact
order of the colour commits from branch `looks-pro`, merged in `c576e26` (it ends `... 7749a2d, f3f9e5d, 0b70dcf, 2fc5a55, e0ca2e3, d2987e2, bf0c4c2, 45bca7a`).

| Date | Commit | What and why (measurements; rejected approaches) |
|---|---|---|
| 12-15 | `38c4b88` | Initial commit: streaming analysis, beat grid, five styles, 54 xfades, minterpolate slow motion, LUTs, sky, tracked text, previews. Glow tuned on synthetic footage (13% of the frame above threshold) blew out real scenes (31–67%), so tonal effects scale per shot. |
| 12-15 | `087728a`, `8e9254c` | CLAUDE.md; MIT licence (`.cube` gitignored) |
| 12-15 | `710a439` | HDR tone mapping (PQ/HLG to BT.709 before analysis). Unconverted HLG measured saturation 0.19 against 0.31. Tagging through `-x264-params`. |
| 12-15 | `388b3ab` | Opt-in stabilisation (libvidstab, two passes, whole clip). Removes 52% of synthetic shake. **Rejected**: `interpol=bicubic` (39%) and a sharpening pass (46%). |
| 12-16 | `00452f5` | Apple capture time/GPS tags. 64/125 clips had the export date. 87 videos fixed, 0 mismatches on 377 files. |
| 12-16 | `f6d4b1e` | Chronological order across clips: inversions went from 39/150 etc. to 0 |
| 12-16 | `be09529` | Hook slot, hook-clip matching, no top-up rewinds, `dissolve` replaced with `fade` |
| 12-16 | `fd4d47e` | `--shots` shot lists; audio flags (`--loudness`, `--music-fade-out`, `--music-delay`, `--source-gain`, `--hook-dur`) |
| 12-16 | `768a83a` | Speed ramps and punch-ins. **Rejected**: drop detection from onset strength alone. |
| 12-16 | `74f7a82`, `d954384` | Studio server; `scale=`/`y=`; named blends in shot lists; clip and render routes; **saving never renders** |
| 12-17 | `abf2b32` | Parallel shots plus shot cache: 191.9 s -> 89.2 s cold, 30.1 s cached. **Rejected**: NVDEC (3%), NVENC (SSIM 0.980). |
| 12-17 | `75ba6e4`, `71c95c9` | Per-clip look, `--look` JSON, look report, export flags, render queue; two-pass, HEVC, VMAF-measured presets |
| 12-17 | `43e36aa` | Audit batch 1: lost Look on un-pick, racing master saves (lock, temp file, retried replace, `rev`), balanced ramp expressions |
| 12-18 | `0215838` | Batch 2: frame-exact timing (`frame_spans`, `RETIME_PAD`), numpy ramp audio |
| 12-18 | `e0032e2` | Batch 3: screen opacity was backwards; `SWS_PREFIX` (fixes −3.5 levels); motion blur setting |
| 12-18 | `550b5b0` | Batch 4: Studio hardening (queue snapshots, scoped cancel, origin check, path containment) |
| 12-18 | `d48b461`, `910b98f` | Batch 5: planner in played time (cuts within 17 ms, were 183–250 ms off); roll on vertical footage was about 3x too weak (`CACHE_VERSION` 3) |
| 12-18 | `8456077` | custom `squeezev` (ffmpeg 8.1.1 segfault) |
| 12-18 | `f494cbf` | `reverse=on` |
| 12-18 | `7ecc124`, `fa3c166` | Five bundled film LUTs; per-clip `lut=`; **user decision: the Studio applies no filters** |
| 12-18 | `29d62e4`, `40d656b` | Post section with burned-in hook; no-music export preset |
| 12-18 | `4c9f652` | Generic Studio: pages in the repo, `studio_setup.py`, projects registry, `Reelmaker Studio.bat`, CLI new/serve/setup/build; Chandertal migrated |
| 12-18 | `8db4438`, `2f64c93` | Graphite theme, top-bar steps, hover-to-play, big previews (tip of main before the colour merge) |
| 12-20 | `2d0dec3` | 16-bit finishing block, base exposure, libplacebo HDR at 10 bits. **Rejected**: automatic white balance (estimators read 8–14% casts into balanced clips) and 16-bit deband (moved skies further from the truth, 0.07 -> 0.29 codes). |
| 12-20 | `9dcb050` | Pipeline documentation and gotchas |
| 12-20 | `9990f4e` | Own look library (lookgen), 14 looks |
| 12-20 | `08e91d9` | Restore `gamut_filters` (its deletion crashed wide-gamut clips); analysis measures in BT.709 |
| 12-20 | `458818b` | Grade moved into the 16-bit block as a 65³ LUT (eq was 8-bit) |
| 12-20 | `837d49e`, `0b70dcf` | Monotone shoulder (the old one darkened saturated colours by 63–77%); knee at 56/64, cubic onset |
| 12-20 | `a6b2aaf` | LUT sidecar `{"shoulder": false}` (measured on spektrafilm LUTs) |
| 12-20 | `7749a2d` | Documentation |
| 12-20 | `f3f9e5d`, `d2987e2`, `45bca7a` | Looks fixes: toe, deep skin, no teal rock, distinctness 0.03 on real frames (Golden Vivid merged, leaving 13), skin-only chroma floor, no shadow chroma bump, tan floor 0.5, delivered-clipping check. **ALL PASS.** |
| 12-20 | `2fc5a55` | Grade cubes shared (3-decimal params) and pruned through `.ok` refs |
| 12-20 | `e0ca2e3` | Untagged wide-gamut SDR (zscale 3074); `MediaInfo.color_space`; 0-frame warning |
| 12-20 | `bf0c4c2` | Grade LUT with exact chroma (greys had been about 7 codes green) |
| 12-20 | `878c2df` / `03923fa` | This guide (DEVELOPER_GUIDE.md) written from the code and fact-checked; CLAUDE.md points to it |
| 12-20 | `c2ed740` / `2344daa` | `.githooks/pre-push`: a push that changes the tool without changing this guide is refused |
| 12-20 | `1234c40` | **Photos in the Studio** (branch `studio-photos`, worktree `reelmaker-photos`). Setup catalogues photos (JPG/PNG/HEIC) with `still: true` entries (hold, crop, kenburns), photo preview loops (Ken Burns, EXIF orientation via Pillow), photo proxies (10 s still videos), per-project switch (`project.json` `"photos"`, New reel checkbox, Overview card, `POST /api/project/photos`, `studio new --no-photos`), every page handles photo shots, new shot-list key `kb=`. Loops are remade when their window changes (`loops.json`), so windows of any length (1.0-6.0 s checked) work. Measured on a copy of ShalliTibba (31 videos, 106 photos): 105 photos catalogued, 2 files skipped (a 0.9 s video and a 1170x2532 HEIC screenshot); analysis 19.5 s for 105 photos, loops 55 s; loop frame 0 within 4-8 levels MAE of the upright window (37-62 for the stored orientation); dry-run build of 2 videos + 2 photos plans `z1.00>1.17` for `kb=in` and `z1.17>1.17` for `kb=right`. **Rejected**: ffmpeg `-loop 1` on the full-size JPEG for loops (decodes the 12 MP picture every frame); trips over photos too (a crop saved six days later started a second trip and renumbered the videos'). |
| 12-20 | `82cd9eb` | **Photos: review fixes** (branch `studio-photos`). Stale loop adoption checks the picture (`loop_matches`, `ADOPT_MAE` 4.5; photo loops never adopted); photo `crop.scale` (1-4) so vertical framing can be chosen, and the docs now say `y` does nothing at scale 1; retired photos keep their whole entry (hold, crop, move, notes) and a HEIC skipped for a missing decoder is not retired; `"photos"` absent = videos only (existing projects, Chandertal); photo-only reels can be created; Shots page normalises stale photo shots; one Ken Burns default (`in`) and the Look page passes the reel index; undated photos join T1; screen recordings skipped in the video scan. Numbers in 9.4. |
| 12-20 | `67648e1` | **Clip orientation fix** (branch `studio-photos`): shot-list keys `turn=90|180|270` (clockwise, after autorotation) and `flip=h`, applied first in the shot chain (`vfx.orient_filters`); the clip is analysed turned (`analyze_* turn/flip`, cache key `turn=`/`flip=h`, `ClipAnalysis.turn/flip`), one orientation per file (`cli._orientations`). Studio: `clips.json` `turn`/`flip`, loops and proxies apply them (`loop_sig`, `orient_tag` `@t270`/`@h`), shot dicts may override per file, `shot_lines` writes them, Shots page Rotate 90° / Mirror. Measured on ShalliTibba (stored 3838x2160, rotation -90, sideways after autorotate): 540x960 renders, frame 0.75 s into the shot against an independent `transpose=2` reference with the same crop: IMG_9841 MAE 18.9 (sideways old render 52.5; a `transpose=1` reference 49.9), IMG_9864 13.9 (old 66.8, transpose=1 82.5); the pipeline's own baseline (unturned render against its unturned reference) is 13.9 / 8.5, the gap being the look the reference lacks. IMG_4535 `flip=h`: 17.7 against the stored (un-mirrored) pixels, 85.0 against the EXIF-mirrored ones; the old render is 17.8 from the mirrored ones; HILFIGER reads correctly. Loops on a project copy: 1.2 levels from a transpose=2 reference (old loops 41-100); photo loop 1.5 from the un-mirrored window (67.8 from the mirrored). Proxies: 2.4 (transpose=1: 59.7) and 1.3 (mirrored: 65.9). Turned analysis found more faces on IMG_9864 (coverage 0.55 against 0.27 sideways) and a horizon on the real picture, which is why the clip is re-analysed rather than its unturned results transformed (Haar faces and horizon lines are orientation-bound; what the sideways pass missed cannot be transformed back). HLG through the turn: no auto-inserted scaler, yuv420p10le out of libplacebo. Unturned shot lists: per-shot filter scripts byte-identical to `b9e812c`. |
| 12-20 | `78df332` | **Orientation review fixes** (branch `studio-photos`). A photo's catalogue `crop` is kept on the upright picture and mapped through `turn`/`flip` where it is read (`studio_setup.turned_crop`: loops, `still_shot`, `picked_clips`, `STUDIO.asStill`), so a turn set in `clips.json` no longer frames the wrong region; turned photo loops get `,upright` in `loop_sig` and are remade. `studio.remap_xy` / `STUDIO.remapXY` carry shot `x`/`y` between orientations (fixes the Shots page's Rotate on a mirrored clip, which turned the crop the wrong way); `python -m reelmaker.studio orient` (`set_orient`) writes `clips.json` and remaps the reel's shots in one step. JS reads `turn` modulo 360 like Python (-90 = 270). Look/Storyboard rebuild their clip lists on `shots_state`; Shots/Storyboard players keyed by proxy. `make_proxy` serves `selfie@h.jpg` as itself. Default framing of a replaced shot uses the turned `vertical`. `look_auto` key includes the files' orientations. Measured (MAE 0-255): mirrored photo, `crop.x` 0.2, against the mirror image of the unmirrored one at 0.2: loops 1.3 / 3.7 (old 78 / 68), engine renders 0.6 / 1.4 (old 85 / 78; the shot gets `x=0.8`); quarter turns against a pre-rotated copy cropped at the tracked pixel: loops 0.0-1.2 (old 39-67), renders 0.4 (old 61 / 73). JS `remapXY` and `orientIn` agree with Python on 400 random cases and 7 turn values; `pickedClips`/`stillShot` crops equal Python's. Unturned loop signatures and look-report keys are unchanged. |
| 12-20 | `c576e26` | Merged looks-pro into main. Smoke test on merged main: 8 s reel from the 7 test segments rendered OK (1080x1920, h264 yuv420p, bt709; HDR segment tone-mapped, exposure +0.07). Luma outside 16-235: 0.0155% of pixels above 235 (worst frame 0.165%), ~0 above 245, 0.103% below 16; pre-merge code on the same inputs 0.0012% / 0.059%, but the edit picked different shots (exposure analysis changed scores), so not a like-for-like comparison. |
| 12-20 | `0c0c709` | **Music page Browse button** (branch `studio-song-picker`): the song chooser opens the browser's file dialog; the file is uploaded (`POST /api/song/upload`, streamed, 300 MB cap, audio checked by ffprobe) into `<project>/songs/` and analysed from there, so the master names a file that stays put. Chosen over a server-side tkinter dialog, which can open behind the browser, blocks a request thread until closed and does nothing for a Studio opened from another device. Same-named different files are kept side by side (`Trip Song (2).mp3`), identical ones reused. Checked on scratch copies of ShalliTibba (port 8890): first choice and Change song both analysed and loaded the storyboard (120 bpm file -> grid 119.80, 100 bpm -> 99.86; `song.json` `file` is the `songs/` copy); re-uploading the first file reused it (two files in `songs/`, MD5s equal to the sources); a text file named `.mp3` -> 400 "no audio" and nothing left behind; `../../evil.mp3` stored as `evil.mp3`; `con.mp3` -> `_con.mp3`; chunked -> 411; `Content-Length` 1 TB -> 413 at once; 1000 of 100000 bytes then hang-up -> 400 and no `.part`; foreign `Origin` 403; other project id 409; upload during a song job -> 409 with the file kept and listed. No console errors. Also: Change song no longer shows before a song exists. |
| 12-20 | `9b3ec5d` | **Song picker review fixes** (branch `studio-song-picker`). (1) Early refusals of `/api/song/upload` (403, no project, other project 409, bad name, setup busy 409, legacy 400, failed copy) now read and drop the body before answering (`_skip_body`; 411/413 still close at once); the page also checks busy / other reel / legacy before sending and `x.onerror` tells "cut off" from "not running". (2) Songs inside the project folder are stored relative (`songs/<name>`, `song_ref` / `song_path`), so a moved, renamed or copied project still builds; `project_status` says `needs song` when the song file is gone. (3) Uploads refused for a legacy data folder or a `songs/` inside the footage, before the body is read. (4) Stale `.upload_*.part` (over an hour) deleted at project activation and at each upload; 60 s socket timeout -> 400 "the upload stalled". (5) Busy check before the body. (6) The same bytes as `audio/full.mp3` are refused under any name. (7) Dropped `close_connection = False` (HTTP/1.0). Measured on a scratch copy of the Adv test project (ports 8893/8894, own registry): 50 MB bodies with a wrong project id, name `..mp3`, `w.ogg`, foreign Origin and non-audio each got their JSON answer (409/400/400/403/400 in 0.03-0.6 s; before: ConnectionAbortedError 10053); 413 still aborts at once. In the browser pane: 50 MB `..mp3` -> "not a song file", wrong `STUDIO.project` -> "another reel open now (Fix)", a raw 50 MB XHR with a wrong id -> 409 JSON (before: "the Studio did not answer"). Upload of `Trip Song.mp3` -> master `shots.music.file`, `music.file`, `shots_state` and `song.json` all `songs/Trip Song.mp3`; `/api/songs` `current.file` equals the list's path (marked current); picking `Kick.mp3` from the list also stored `songs/Kick.mp3`. The project copied to `moved/Fix Renamed`: `prepare_build` `-m` = `moved/Fix Renamed/songs/Trip Song.mp3` (exists), status `ready`; an absolute `.../OldPlace/songs/Kick.mp3` resolved to the copy's `songs/Kick.mp3`; song deleted -> `needs song`. Legacy layout (footage/picker/master.json): 400 "songs cannot be added", no `songs/` in the footage folder (before: written there, then the song step failed). 5 MB of a declared 100 MB then silence: 400 "the upload stalled (no data for 60 s)" at 60.02 s, `.part` removed; server killed mid-upload left a 5 MB `.part`, aged 2 h -> removed at the next start, a fresh one kept. During a song job a 143 MB `Long Mix.wav` -> 409 in 0.13 s, nothing stored (before: stored in full, then 409); the page says "The Studio is busy". `audio/full.mp3` uploaded as `full.mp3` and as `My Song.mp3` -> 400 "the Studio's own copy", nothing stored. |
| 12-20 | `8f4f9d1` | **Studio light mode** (branch `studio-light-mode`, worktree `reelmaker-theme`). New `studio_web/theme.js` (in `WEB_FILES`, first in every page's `<head>`, Projects too): Dark (default) / Light / System toggle in the top bar and on Projects, stored in localStorage `studio_theme` (not a section key: never saved, never unsaved), applied before first paint. `studio.css` light token set; every chrome literal in the pages routed through tokens (new `--line-3..5`, `--ac-hover`, `--ac-tx`, `--bad-line`, `--shadow*`, `--scrim*`, `--ink`, `--paper`, `--media-*`); storyboard waveforms re-read the tokens on `studio-theme`. Contrast table in 9.5. Tested in headless Edge at 1440x900 against a copy of ShalliTibba (served on 8896/8897, registry in scratch): all 8 pages in both modes, no console errors from the change (the only messages, "Blocked attempt to show a beforeunload panel", come from the storyboard's automatic music section and appear with the old code too). **Dark is pixel-identical** to the base commit `45b23aa` on every page except the 12x12 toggle icon (and the ? icon moving 38 px left): 0 changed pixels outside that area, also on the storyboard with a waveform. Built-in browser: the toggle persists across pages and reloads, System follows an emulated light/dark scheme at load, the waveform recolours on toggle (overview wave 138 -> 99 grey), and `STUDIO.dirty()` is unchanged by toggling. |
| 12-20 | `aab2894` | **Light-mode review fixes** (branch `studio-light-mode`). Step tabs: new `--step-hover` (light `#efefef`, 1.11:1 on the rail; white was 1.03:1, only the text changed). Player: `--scrim-player`, and the player stays a dark theatre in light mode (dark tokens re-declared on `#studioWatch`), instead of a white frame on near-black. Light `--ac-soft` alpha .14 -> .10: the ring on the tint over bg was 2.90:1, now 3.03 (the review's `#a86e10` accent would have put text on the main button at 4.33); contrast table now names its surfaces, lists the tint over panel, and says not to put the tint on panel-2 in light mode (ring 2.79). Checked on a copy of ShalliTibba (8897, registry in scratch), built-in browser and headless Edge, both modes: hovered Clips tab 239 grey light / 27 dark; player box 27 grey on .85 black in both; the tint sits on bg (look cards, storyboard buttons and tray filters) or panel (song chooser) only; no new console messages. Dark screenshots against the previous commit: 0 changed pixels on 6 pages, the rest only a timestamp and video thumbnails. |
| 12-20 | `2660120` | **Discard button** (branch `studio-discard`, worktree `reelmaker-discard`). Top bar: **Discard** directly left of Save, shown only while something is unsaved (live, also from other tabs); a small Graphite confirmation lists each unsaved section and the save it goes back to, says it cannot be undone, and defaults to Keep editing. Confirming puts each dirty section back with `putBack` (now shared by page load, `pullFromMaster` and Discard), empties a section the master has never saved, writes nothing to the server, and reloads this and every other Studio tab (`studio_discard` key). Also fixes a pre-existing bug: the Music page stored its automatic section on load, so `music` showed unsaved every time it was opened while the master's music section had no `state` (measured on a fresh copy of ShalliTibba: opening storyboard.html made `STUDIO.dirty()` `["music"]`; now `[]` on every console page), which would also have re-dirtied Music right after every Discard. Tested in headless Edge (CDP) against a copy of ShalliTibba on port 8900: edits on Clips (a mark), Shots (+0.1 s nudge), Music (+1 beat), Look (Astia), Post (hook text) -> button shown, tooltip and dialog name the four sections; Keep editing, Escape, a click outside and Enter each left localStorage identical; Discard changes -> every section's keys equal the master's `state` (none for music and post), no section dirty on any page or after a master poll, and `master.json` byte-identical (SHA-256) before and after. Also: Discard after a Save goes back to that save; a Music section saved once stays clean on reopening; edits brought back from this reel's stash are discarded while another reel's `studio_stash_*` is kept; two tabs: an edit in one shows the button in the other, Discard reloads both; with a user gesture a plain reload asks "leave the page?" (control) and Discard does not. Both modes screenshotted; dark `--bad` on the dialog 5.17:1 (hover on panel-2 4.72; the red tint would be 4.45), light 5.78. No console errors from the change. |
| 12-20 | `b6cbaf7` | **Discard review fixes** (branch `studio-discard`). (1) A save during the Discard dialog or the discard itself saved the edits being discarded into `master.json` (review t2/t11/t9: Ctrl+S behind the dialog, Ctrl+S right after confirming, `STUDIO.save()` in a second tab). Now: `saving` counts saves running or queued; `save()` refuses while the dialog is open or Discard runs; per-tab `studio_saving_*` and a `studio_discarding` mark keep saves and Discard apart across tabs; `discard()` waits for running saves, then re-checks. (2) The Music page's `setReel` on load (song file differs from `song.json`) marked the reel unsaved on a master with no `shots` section; now in memory unless the reel is already unsaved, and `STUDIO.reel()` fills a missing song file from the master. (3) `discard()` now goes ahead only if the unsaved sections and their save stamps are still what the dialog listed; otherwise it asks again with the current list. (4) Dialogs (`#studioPop.dialog`, Discard and Export) keep Tab inside and stop page keys and Ctrl+S. Tested in headless Edge (CDP) on copies of ShalliTibba with the synthetic song (8904; 8905 with `shots` removed from the master, registry in scratch): Ctrl+S by real key events with the dialog open -> dialog stays, Save never says Saving..., then Discard changes -> `post_state` in the master unchanged and the page clean (before: the edit saved); Discard changes then Ctrl+S and `STUDIO.save()` at once -> master unchanged; tab A's save with its POST held 3 s while tab B confirms -> B waits, then "A save ran ... nothing was discarded", A's save kept, dialog closed; B confirming with its master read held 3 s, then A saves -> A toasts "another Studio tab is discarding", master unchanged; another tab making Transitions unsaved while the dialog lists only Post, and another browser saving a listed section (new rev) -> dialog shown again with the current list and dates, nothing discarded until confirmed again; no `studio_saving_*`/`studio_discarding` keys left behind. Focus: Tab x4 / Shift+Tab x3 cycle Keep editing <-> Discard changes; letter and arrow keys reach no page listener while open, and do after Escape; Export: typing in the bitrate field works, 12 Tabs stay inside. No-`shots` master: every page clean on fresh storage, the Music page twice included (before: `["shots"]`); a reel stored without a song file saves `shots.music.file` = the master's song. Regular master: every page clean, a Music edit discards clean. Re-asked dialog screenshotted in dark and light. No console errors. |
| 12-20 | (data, guide) | **Turned clips lost their crop box**: ShalliTibba's `clips.json` had `vertical: false` on the 9 entries of the four `turn: 270` clips (set by hand to the turned shape), so `STUDIO.isVertical` swapped it again and the Shots page treated landscape pictures as 9:16 and hid the crop. Fixed in the data by copying `vertical` back from scan.json; section 9.4 now states that `vertical` is always the unturned picture's. |
| 12-20 | `dd10655` | **Ramped shots past their clip's end** (branch `studio-ramp-span`, worktree `reelmaker-ramp`). A Studio render of ShalliTibba failed after the analysis with `shot 12: IMG_4490.MOV needs 1.27s of source from 33.94s for a bounce ramp; the clip is 34.98s long`, and the page said only "Render failed". Cause: the Shots and Storyboard pages took a shot's source as `dur × speed` (1.00 s) whatever its ramp (1.27 s for bounce@0.26), so the filmstrip, drags, nudges, clip swaps and ramp toggles let a ramp run 0.23 s past the end; `reconcile_reel` guessed `× 1.5`. Fix, one ramp maths: `studio.js` `STUDIO.rampKeyframes/rampSpan/srcSpan/rampTail/maxIn/fitRamp` (bit-identical to `motion.keyframes`/`source_span` and `studio.src_span`/`ramp_tail` on 3000 random shots; `preview_fx.js` and `transitions.html` use it instead of their own copies), used by every span and clamp on both pages, ramp/hit/transition changes, clip swaps, `fitReel`, Apply and `reconcile_reel`; a placement the build would refuse is moved on load with a note. Engine: `motion.ramp_fit` (shared fit test), clearer error, `edit.ramp_shortfalls` + `studio.ramp_problems`: a build pre-check that stops before linking or analysing with the shot, the footage missing and the fix (agrees with `resolve_ramps` on 900 of 900 random shot lists; its suggested in-point builds and is tight to 1 ms). Camera cuts: a shot list's segments end at the file's end (`shot_end` = duration), so no Studio ramp is limited by a detected cut and the pages need no cut data. Render failures now carry an id and the pages show the reason in a toast once (and on a click on the chip). Tested on a scratch copy of ShalliTibba: before, the dry run failed in the engine; after, the pre-check failed in 1.7 s with the message above, the Shots page moved shot 12 to 33.69 s with a note, the render error toast showed the message, and the saved copy (with a crossfade into shot 13, in-point then 33.36 s) dry-ran clean. Not done: a real render (one ffmpeg at `-threads 4` is not reachable through the CLI's worker split). |
| 12-20 | `df369e2` | **Ramp-span review fixes** (branch `studio-ramp-span`). (1) A hit-less ramp passed the pre-check and failed in the engine (V2 master: smash, in 33.997 s, `0.05s is missing`): `edit.ramp_shortfalls` now checks it at the hit the engine could pick that needs the most (`worst_hit`, 25-75% and 45%), and the message says the hit is unset; `STUDIO.fitRamp` writes a missing hit (45%) so the build plays what the pages checked (600/600 hit-less shot lists agree with the engine at every beat). (2) Storyboard `fitReel` grew the last shot without re-fitting the ramp before it, whose blend tail grows with the next shot's length (0.01 s past the clip): `rampFitsAt` checks both ramps, `refitAround` re-fits shot i-1. (3) The Shots page's load-time ramp fit stays in memory (Keep it link, or any edit, stores it), so Discard comes clean. (4) Hit slider, preset and next-shot blend changes fit from the in-point the user chose (`RAMP_ORIG`), so going back restores it. (5)/(6) Shots without a ramp keep the old clamp and warning thresholds; the Storyboard shrink path re-fits only ramped shots. (7) `rampTail`'s upper bound documented as deliberate (9.5). (8) The pre-check rounds the missing footage as the engine does. (9) `fitRamp` notes when moving a shot costs the blend into it its footage. Tested on a scratch copy (port 8913): Discard clean after load, slider/preset/blend return, storyboard grow fixed placement builds, saved fit dry-runs. |
| 12-21 | (this commit) | **One-click launcher**: `launcher/` (`studio_launcher.ps1`, `install_shortcut.ps1`, `make_icon.py`, `reelmaker.ico`); `Reelmaker Studio.bat` runs the launcher. The Studio gains `GET /api/about` (`about()`, `code_stamp()`, `CODE_DIR`) and serves the icon as its favicon. The launcher updates main, opens a current Studio, restarts an idle out-of-date one (another checkout or older code), leaves a busy one alone, and starts the most recent project. See 2, Launching the Studio. |
| 12-21 | `16a3d92` | **Beat grid fitted to the whole track** (branch `beat-grid`, worktree `reelmaker-beats`). Cause: the period came from the autocorrelation's peak lag (one lag ≈ 6 BPM at 43 frames/s) with a biased sub-lag parabola, so ShalliTibba's 128.000 BPM song got 128.343: a perfectly even grid drifting +31 ms per 12 s and wrapping (−229..+201 ms against an independent onset reference); in the reel section (84.2-121 s) it went from on the beat to ~0.2 s early. Fix (`beats.py`, `BEATS_VERSION` 2): fold search for the period, fold-peak phase, weighted least-squares fit of onset peaks to the lattice, octave doubling from the kick band, tempo stretches with their own lattices, downbeats from accents + section changes (version 1 put the backbeat on 1), `ATTACK_SHIFT` 10 ms, per-beat band strengths and `bar_pos`. song.json gains `beats_version`, `grid.bar_pos`, `grid.strength`, `grid.tempos`; stale grids are remade by the song step. Also fixed: `beat_cues` used track times (156 ms off at a 40 s music start; 0 ms now). Measured, old -> new: real song 128.3434 -> 128.0000 BPM, full-band 12 s windows on the beat 8 -> 34 of 45 (max 3.4 ms), drift −0.02 ms/12 s; synthetic controls (90, 100, 120, 128, 128.34, 140, 150, 174 BPM, clicks + noise, pad + noise, progressive house at 128 and 128.34, 4 s intro, swing, breakdown, backbeat, 9 min, three tempo changes): BPM error up to 0.52 (and 87 at 174, the octave) -> ≤ 0.003; max beat error 74-621 ms -> ≤ 8.2 ms (29 ms at a tempo switch); true bar starts on a downbeat 0-62% -> 100%. Real song: drops [47, 130] at 89.80/245.01 s -> [48, 130] at 90.03/243.78 s (the first now exactly on the drop; bar indices +1 because bar 0 now starts at 0.029 s), presets the same lengths, sections unchanged. CPU 0.59 -> 0.73 s (9-min song, decode excluded). Studio check on a sandbox copy (port 8931): the song step remade the stale song.json (16.7 s, pacing demos rebuilt), reused it on the next run (0.0 s); the Music page loads it with no console errors. ShalliTibba's Studio build does not depend on the grid (no ramps, punch off), so its plan is unchanged. **Rejected**: deciding tempo changes from the fit's residuals alone (missed 128 -> 124: an off-beat lattice loses its hits rather than showing residuals); accepting every 3-window tempo stretch (the reel song's breakdown read ~106 BPM). |
| 12-22 | `e34ef88` | **Beat-grid review fixes, `BEATS_VERSION` 3** (branch `beat-grid`). Verified review findings, each re-measured on 70 synthetic controls (three generators, two kick designs) and the reel song. (1) Downbeats: version 2 took every strong pair for a backbeat, so kick-led 1+3 (pop/rock with a soft snare) and half-time got bar 1 on the 2 or 4: `_bar_phase` now asks the bands (kick-led pair -> bars start on it; snare-led -> on the other pair); pop 1+3 with 9 dB sections, rock 1.2/0.15, half-time (two generators): 0% -> 100% of bar starts. (2) Stale grids: opening a project whose song.json is from an older tracker runs the song step (`refresh_stale_song`), `/api/setup` reports `stale`, and a music start snapped to the old grid moves with it (`_move_music_start`, song.json `regrid`, a note on the Music page): on a copy of ShalliTibba (port 8933) the job ran on open (6 s), 84.187 -> 84.404 s in `shots`, `shots_state`, `music`, `music_sec`; the page showed the note, `STUDIO.dirty()` stayed `[]`, no console errors, dark and light. (3) Songs under 78 BPM came out double: halving check in `_octave`; 60/66/72/77 BPM (two generators) 2x -> 1x, downbeats 0 -> 100%. (4) Drum and bass 172/174 and a 170 break came out half with the grid on the snares: doubling on drum hits over 3 of 4 bar places, also a quarter period off; 50% -> 100% of beats, downbeats 0 -> 100%. (5) Tempo ramps: `_repair`/`_follow` (Ellis DP seeded by the 12 s tempos, spliced in only where clearly better); ritardandos 29-85% -> 99.2-100% within 20 ms (max 122-246 -> 9.6-20.4 ms), accelerando 83 -> 99.3% (229 -> 35 ms), ±2% drift 28 -> 100% (237 -> 19.5 ms). (6) Lanes: presence from band power and the kick's share taken out of the mid lane; kick-only track lanes 0.93/0.94/0.93 -> 0.93/0.08/0.00 (beats with hats ≥ 0.5: 98% -> 0%); house backbeat mid lane on 1,3 vs 2,4: 0.28/0.66 -> 0.01/0.63. (7) `ATTACK_SHIFT` claims softened to within 8.5 ms (the other kick design sits +4 to +8 ms; constant, under a frame). (8) `grid.confidence`: pad, noise, silence 0.0; beat controls 0.99-1.0; the page greys a guessed grid. (9) `bar_kinds` drop step rule: ShalliTibba's second drop bar 130 (243.78 s) -> 128 (240.03 s); third preset starts at bar 122. Real song: grid identical to version 2 (1169 beats, 0.0 ms), first drop 90.03 s, drops [48, 130] -> [48, 128], CPU 0.83 -> 1.14 s. All 20 builder controls unchanged (tempo, beats, downbeats). **Rejected**: looser follow rules (25-point gain or 0.5-frame-closer alone) took the reel song's breakdown for 119 BPM and moved 28 beats at 211-224 s; a tempo-moves test against the global period missed stair-stepped drifts; subtracting the kick's share from the high lane would erase hats played with the kick. |
| 12-22 | `5f8e605` | **Count & cut: the beat board on the Music page** (branch `beat-grid`, worktree `reelmaker-beats`). The user: "a better visualization of the beats ... so that I'm able to decide, over which beats, what the beat pattern is"; before it, "the switch is not happening at the right beat": the reel's 26 hand-length cuts sat a median 103 ms off the beat (3 of 26 within 40 ms), and the drop at 1:30.03 fell 0.52 s into shot 5. New `studio_web/beatboard.js` (in `WEB_FILES`) and a view switch on the Music page, **Song section | Count & cut** (9.5): 1-2-3-4 dots per bar sized by how hard the beat hits, one row per part of the song, the shots under them, each cut drawn on or off the beat, an "On the beat N of M" meter; one-click patterns per part (every beat / 2 beats / bar / 2 bars / build-up), Snap to the beat or half beat, click a beat to cut or uncut, drag cuts, Tap to cut with a count-in and a measured tap delay, hover previews, undo. `#secinfo` now counts on the beat from the grid (was hits on `hits.json`: 7 of 26 against the board's 3 of 26). Measured on a scratch copy of ShalliTibba (start 84.404, 27 shots; ports 8940-8942, headless Edge over CDP) and in node on the pure functions: **Snap to beat** 26 of 26 cuts on a grid beat (0.0 ms after rounding), median move 103 ms, max 219, 0 collisions, shortest shot 0.9375 s, total unchanged, shot 24 needs 0.11 s more footage (its in-point moves earlier, said in the preview); **½ beat** median 65 ms, max 113, 0 collisions (17 on beats, 9 on half beats). **The drop on Every 2** 8 shots of 0.9375 s, every cut 0.0 ms off a beat, 3 added from the picks, shots outside the part unchanged, the drop callout gone. All 25 part × pattern combinations: 21 applied, every cut in the part 0.0 ms off a beat, 0 shots past their clip's end (`in + STUDIO.srcNeed` against the clip), undo byte-identical each time; 4 refused on hover (every beat in a 4-bar part needs more picks than are left: "Needs N more clips; M left in your picks"). With smash/bounce/rush ramps on shots 9, 15, 22: 23 edits applied, 0 past a clip's end; shot 22's smash at its latest in-point: removing the cut after it moves it 12.18 -> 11.78 s with the page's note, a pattern that removes its cut drops the ramp with a note. **Direct edits**: a click on a beat and a click again is byte-identical; a drag lands cut 1 exactly on bar 2 beat 1 with both in-points unchanged; arrows stop 0.4 s from the next cut, Shift ½ beat, Alt 10 ms. **Taps** (node, 69 ms delay, 22 ms jitter): 6 of 7 on a beat, 1 exact (bar 14, 240 ms after beat 3); the same taps 80 ms late and uncalibrated: 2 of 7. Browser: a real `T` press recorded `pos()` − 69 ms inside the measured window, a second within 120 ms was dropped; Use taps put 6 cuts on beats (0.0 ms) and kept the exact one at its time; with Snap off, three taps kept to 0.0 ms. **Build**: after Snap + Every 2 on the drop + Build-up in bars 12–15 and a Save on the copy (34 shots), the dry run's plan (captured in process) has every segment exactly the master's length and all 33 cuts' first frames within half a frame of their beat: max 16.37 ms at 30 fps (half frame 16.67), 8.03 ms at 60 fps (8.33). **Controls** (synthetic, `song_analysis` on the wav): 174 BPM: Every beat disabled in all 7 parts ("Shots would be 0.34 s"), Snap 26 of 26; 100 -> 140 BPM at 40.2 s: 21 bars, every one 4 dots and 160 px, the part across the change titled "100 → 140 BPM", grid within 1.6 ms of the truth, Snap 26 of 26. Opening the page writes no section key (`STUDIO.dirty()` `[]`); `beat_tap_delay` and the other `beat_*` keys leave it `[]`; Discard comes back clean and `master.json` is byte-identical (SHA-256) before and after; an empty reel built by Every bar: 20 shots, 19 of 19 cuts on the beat; Song section's keys and buttons unchanged (→ moves the start 0.05 s there, nothing in Count & cut). Light mode: faintest dot 2.03:1 on its box (dark 2.65), the cut ring 3.73:1 (dark 8.81). Screenshots dark and light at 1440x900, 1280 and 1100 wide. No console errors. Not done: taps by a person's hand (only one real key press, in headless Edge), a real render. |
| 12-22 | `467d235` | **Count & cut review fixes** (branch `beat-grid`). Verified findings, each re-tested on a scratch copy of ShalliTibba (start 84.187, 27 shots; ports 8948-8949, headless Edge over CDP with real key events) and a synthetic 174 BPM control copy, and in node. (1) **Retake dropped every tap**: the 120 ms key-bounce guard compared the song position with the last tap and was never reset, so after a Retake (or a take on an earlier part) the gap was negative: 0 of 4 taps; now on `performance.now()` and reset per take: 4 of 4 (control: 3 of 3). (2) **A tap just outside a part re-cut another part**: `partOf` sent a time before the reel to the last part and the take window reached 250 ms back; a part take now uses its own part, `partOf` is −1 outside the reel, and a tap outside `[from, to)` or under 0.4 s from its part's start or end is drawn grey with its reason ("1 not used: before the part starts"). Measured: a part take with a tap 150 ms early left the part before it at 5 cuts (was 5 → 1); a last tap 30 ms before the part's end left the next part at 6 (was 6 → 1); a whole-section take with a tap 150 ms before the start left the last part at 5 (was 5 → 1); control: 7 parts, only the tapped part's cuts change. (3) **Undo restored `music`** across Song section edits it never recorded (reel start 84.404 under a section at 85.342; total 36.85 s under a 38.725 s section): undo holds shots only; `setStart`, `setLen` and the presets clear it (`BB.pageEdit("section")`), tray swaps and Reel strip moves go on it (`"shots"`); Ctrl+Z after a start move or a preset changes nothing, reel/section/board start all equal (78.7787 after the preset); move + Ctrl+Z, swap + Ctrl+Z byte-identical. (4) **Dropping a dragged cut back on its beat removed it** (27 → 26 shots): the click after a drag is swallowed; 27 → 27, a real one-beat drag moves the cut exactly 1.000 beat, the next click on a beat still cuts (27 → 28). (5) **The meter vanished on Play** (`renderTools` emptied it): "On the beat 5 of 26 · 6 on a ½ beat" before, while playing and after Stop. (6) **Reversed shots** did not keep their content with the music through patterns, Cut here, beat clicks (`contFrom`/`growBack` assumed forward playback): `resize` keeps a reversed shot's first frame, `contFrom`/`growBack` keep its `in`; node: 0 of 410 sampled frames moved (was 410 of 410), forward unchanged; 80 random edits with 8 reversed shots: 0 past a clip's end. (7) **"Needs N more clips; 0 left"** counted after the attempt used the picks: "Needs 11 more clips; you have 9 unused in your picks" (29 picks, 20 in the reel); an empty reel: "Needs 39 more clips; you have 29 unused". (8) **Pause, play, T threw the take away**: `T` carries on a paused take from where it stopped (its 3 taps and part kept: `{part 1, taps 3, go 92.434}`), a finished take is never replaced ("This take has 4 taps: Use taps, Retake (R) or Discard it ..."), `T` on the fly keeps the selected part. (9) **Re-analyse the song failed silently** (it reloaded on any state but running): the setup error shows ("song file not found: ...") with "Choose the song again" (opens `sbChooser`). (10) Clarity: half-beat cuts get a half-filled ring and "½" (meter ticks half-filled); Snap labels one per bar in the label row (0 overlaps of 18, were colliding); the hatch covers only beats before the start (none for a downbeat start, 80 px for a start on beat 3); the drop callout's row makes room (no overlap with the folded card at 1100 px); previews in the present tense ("Removes cut 12 ...", "... leaves the reel"), toasts in the past. Unchanged: the pure checks on the song (node, same numbers as before for forward shots), Snap 26 of 26 on the beat, Save/Discard clean (`STUDIO.dirty()` `[]`, master SHA-256 restored), no console errors (a 500 on `/api/look_auto` only on the copy with no song file). Screenshots dark and light (Snap hover) at 1440x900, 1100 dark. |
| 12-22 | `376df85` | **Regrid and Count & cut review fixes, round 2** (branch `beat-grid`). Verified findings, each re-measured before -> after with the test that found it, on a fresh copy of ShalliTibba (song file times kept; ports 8950-8951, headless Edge over CDP, real key and mouse events). (1, high) **Unsaved edits from before a regrid saved the old music start back**: the browser held `music_sec` 84.1868 and `shots_state` 84.187 over a master regridded to 84.404; Keep my edits + Save wrote 84.187 into every copy (the grid note hidden, the song no longer stale, so nothing moved it again), and with only the reel dirty the master said 84.187 (`shots.music.start`, which the build reads) and 84.404 (`music.start`). Now `studio.js` moves such a stored start to `regrid.to` on load (edits kept, still unsaved; grid note on the Music page, a toast elsewhere) and the server's `follow_regrid` does the same after any shots/music save, reported in `changes`: both cases now save 84.404 in all four copies with the edit kept (note0 "MY UNSAVED EDIT"); a raw POST of the pre-regrid sections (an old page never reloaded) also lands on 84.404. `studio.set_music_start` is the one writer of the four copies (`_move_music_start` uses it; its regrid of the original master is byte-for-byte the same apart from revs). (2) **Tap it / `6` replaced a paused take holding taps**: Tap it on part 3 turned a paused 5-tap take on part 1 into an empty part 3 take; now the take is kept with "This take has 5 taps: Use taps, Retake (R) or Discard it ...", Tap it on the take's own part carries it on (go 92.529), a take still recording is kept too, an empty take is still replaced. (3) **A drag released where it started moved the cut**: cut 1 86.004 -> 85.810 and cut 12 100.804 -> 100.810, the reel unsaved; a release within 4 px of the press cancels: no cut changes, `STUDIO.dirty()` `[]` (handle, diamond and dot); a real one-beat drag still moves exactly 1 beat (100.804 -> 101.279). (4, low) **A part's re-cut moved the next part's first cut without saying so**: notes now name it ("The cut at bar 8, beat 1.8 moves 375 ms earlier, to where the next part starts ..."; "New cut at bar 4, on 1, where the next part starts ..."), patterns too (`fillPart` `edges`). (5, low) **The regrid's start move needed the song's mtime**: a copy with a new mtime got a version 3 grid, no `regrid` and its start still at 84.187; the move now goes by name and size: 84.187 -> 84.404 with `regrid` recorded. Unchanged: node pure checks (`pure_song`, `pure_controls`, `rev2`, `prop`: identical output), Snap 26 of 26 on the beat, Discard clean (`STUDIO.dirty()` `[]`, master SHA-256 identical), Save then reload clean, no console errors (dark and light). |
| 12-22 | `80bece2` | **Hover to play on the Music page** (branch `reel-hover`). Reel strip tiles loop their shot muted on hover (`tileHover`, one shared `hv` video, the shot's own window at its speed, cropped as rendered; photos stay still); Count & cut's hovered shot loops in its own board pieces as well as the preview (`canvas.hvc`). Tested in the built-in browser on a scratch copy (port 8961): a tile looped 14.18-15.58 s of IMG_4493 muted, a second tile switched clip and looped 5.94-7.44 s, leaving removed the canvas and paused, the photo tile did nothing, `STUDIO.dirty()` stayed `[]`, no console errors. |
| 12-22 | `74f0f8d` | **Shots page: full-width timeline** (branch `shots-timeline`). The timeline left the source column for its own row across the page, with taller thumbs, shot lengths, a per-second ruler (`layoutTimes`, from the laid-out tiles) and shot titles; the result keeps its size and moves down. Checked in the built-in browser on a scratch copy (port 8962): at 1920 px wide the strip is 1831 px (was about 1270 in the left column), ruler labels land on the tiles (0 s at 0, the total at the last tile's right edge, 1831 px), 19 of 27 tiles show their length, clicking a tile selects it, nothing marked unsaved, no console errors; at 1024 px it scrolls sideways with no vertical scrollbar. |
| 12-22 | `a9068ca` | **Shots page fits one screen** (branch `shots-fit`). After the full-width timeline the Play buttons were below the fold. `fitPage()` now sizes the editor to the window below it (16 px bottom padding on this page, floor 360 px; also run directly from `buildStrip`, since a hidden tab never runs the animation frame). Measured in the built-in browser on a scratch copy (port 8963): no page scroll at 2000x922 (the user's), 1920x1080, 1440x900, 1366x768 and 1280x720; result stage 491 / 649 / 469 / 337 / 292 px tall; source column never overflows; nothing marked unsaved, no console errors. |
| 12-22 | `d2be01b` | **Photo or video icons on the Music page** (branch `kind-icons`). `STUDIO.kindIcon` on Reel strip tiles, tray cards and each board shot's widest piece. Checked in the built-in browser on a scratch copy (port 8964): 27 of 27 tiles, 46 of 46 tray cards, 27 of 27 board shots iconed once each; the reel's one photo (shot 17) and the tray's 3 photos show the picture icon, the rest the camera; 0 label overlaps on the board; nothing marked unsaved, no console errors. |
| 12-22 | `7094eca` | **Thumbnails agree across pages** (branch `thumb-key`). Music page stills keyed by the frame they show (`in + span/2`), board too (`SB.thumbKey`); Shots page thumbnail queue no longer stalls on a clip that left the reel, with a 6 s guard on both pages; photo/video icon on the Shots timeline. Reproduced and re-checked in the built-in browser on a scratch copy holding the user's saved reel (port 8965), Shots open in one tab while Music snapped, applied Every 2 bars and swapped a clip in another: before, 3 of 33 stills differed (mean difference up to 46/255) and the Shots queue stuck with 64 waiting after a TypeError; after, 33 of 33 identical (difference 0), queue empty, board pieces equal the Reel strip's stills, no console errors. |
| 12-22 | `673edda` | **Delete from reel: empty slots** (branch `reel-gap`, worktree `reelmaker-gap`). The user: right-click a shot (or Delete) on the Music page to remove it from the reel, leaving an empty space that plays black, the clip staying in Your clips. A shot becomes `{gap: true, in: 0, dur[, trans]}` (no file; 4.3); the shot list gets the reserved `@black  0  <dur>  [trans=]` (4.5, `edit.GAP_NAME`, `gap_segment`), rendered from lavfi `color=black` by `render._gap_chain` with no look on it (7.2); `studio.is_gap` in `shot_lines`, `prepare_build`, `reconcile_reel`, `_check_payload`; `STUDIO.isGap`/`gapOf`/`gapIcon`/`shotIcon`; Music page right-click menu (`sbMenu`), Delete/Backspace, Ctrl+Z/Y in Song section view too, gap tiles; Count & cut menu, Delete (cut first), gap pieces and edits (a split empty slot is two); Shots page `gapmode` editor filled from the Clip select; Look, Transitions, Overview and `PFX` handle it (9.5). Measured: synthetic 3-shot reel, 1.5 s slot: frames 60-104 Y 16 / UV 128 exactly, 5.500 s, music samples identical to the control (max diff 0), black kept under portra + halation + bloom; Studio build of a 4-shot ShalliTibba reel (scratch, `--preview 360x640`): slot frames 48-74 Y 16.000, 5.100 s like the control, shots 1, 3 and 4 decode frame-identical to the control's cached renders, music identical (max diff 0, RMS 0.1299 in the slot's second both). Browser tests (headless Edge, CDP, real right-click/Delete/Ctrl+Z/Enter/Escape, dark and light) in 9.5; the real 39-shot reel's dry-run plan is identical to `7ad561a`'s. |
| 12-22 | `6ddfef5` | **Count & cut: the Empty label clear of the cut line** (branch `reel-gap`). An empty slot's "Empty" label sits at the top of its widest piece, inset 8 px from the left, instead of centred, where the accent cut line at the piece's left edge hid its first letter (headless Edge screenshot); re-checked on a scratch copy (port 8990): label inset 8 px on a 94 px piece, no console errors (9.5). |
| 12-22 | `30d371c` | **Delete from reel: review fixes** (branch `reel-gap`). Count & cut: a click on a shot's piece clears a cut selected before it, so Delete empties the clicked shot (cut 5, then the piece of shot 10, then Delete: was 38 -> 37 shots, cut joined; now shot 10 empty, 38 shots). Both key handlers ignore keys while the Watch reel player (`#studioWatch`) is open (Backspace there emptied the selected shot; now the reel is unchanged). `sbMenuKey` lets Ctrl/Cmd combinations through after closing the menu (Ctrl+S with it open: was no save and no `preventDefault`; now saved, `dirty` []). `#sbMenu` placed inside `clientWidth/clientHeight` and `white-space:nowrap` (1440x900 right edge: right 1425 -> 1417, item 51 -> 31.5 px). `_drawGap` draws glitch's noise lift (canvas Y 18.1, max 20 at 0.05-0.08 s; render frames Y 18.1, max 19-20). Re-checked: synthetic 5.5 s reel with a glitch and a cut into empty slots, one ffmpeg at a time, below-normal priority: slot frames 49-74 and 120-130 pure black (Y 16, UV 128), slot cores Y 16.00, 165 frames like the photo control, music identical (max diff 0), frames before the slot identical; real 38-shot ShalliTibba master's `studio build --dry-run` identical to `7ad561a` apart from the temp shot-list name; headless Edge, dark and light: right-click delete, Delete key, tray fill, Ctrl+Z/Y, board Delete, Discard back to the saved `master.json`, Shots page `gapmode` with no scrolling, no console errors (9.5). |
| 12-22 | (this commit) | **Reversed HDR push-in no longer crashes the render** (branch `reverse-zoom-fix`). The user's Best-quality render failed on shot 17 (IMG_9841, HDR, turned, push-in, reverse) with libplacebo's `src.new_w == img->w` assertion: the reversed zoom counter `last - n` went negative on the extra frames read past the shot, zoom < 1, crop larger than the frame. Not the empty slots (they rendered). `zoom_pan` clamps the reversed counter at 0. Measured on a scratch copy of the user's reel with the same 1440x2560 60 fps command: before, shot 17 failed; after, the render completes (33 shots reused, 4 re-rendered, 36.85 s); the other reversed shots 2, 5, 6 (new cache keys) decode frame-identical to their old cached renders (framemd5); forward shots keep their keys. |

### Approaches tried and rejected (summary)

- Cut verification by luma histogram: real cuts scored 0.94 overlap, higher than a 0.89 false positive.
- Cut verification by phase-correlation residual: missed a cut and added a false positive. `--cut-sensitivity` exposes the threshold instead.
- Drops from onset strength alone.
- Stabilisation extras (bicubic interpolation, sharpening).
- NVDEC/NVENC.
- Automatic white balance.
- 16-bit deband.
- libplacebo Dolby Vision.
- Mixing the shoulder toward encoded luma.
- Distinctness measured on synthetic charts.

---

## 15. Open issues and next steps

1. **Look picks pending.** The user picks from `_looks_review/sheet/index.html` (own 13 against spektrafilm film candidates against M-MODE).
2. **Integrate the picked looks into the Studio**: `FILM_LOOKS`, `film_look_args`, the `/luts/` route, `edit.resolve_lut`, `look.html`/`preview_fx.js`, and `LOOK_FORMAT.md`. Third-party CC BY-SA/BY LUTs go in their own folder with attribution and licence files. Generated looks are baked from code, not committed.
3. **Look console controls for the finishing keys**: reel `base`, `highlights`, `halation`, `bloom`; per-clip `fx.base`, `fx.exposure`, `fx.warmth`. The server already passes them through. The preview does not model them.
4. **Update the CLAUDE.md layout table** (it lacks `lookgen.py`, `studio*.py`, `studio_web/`, `motion.py`, `stabilise.py`, `cache.py`) and DEVELOPMENT.md (no Studio or colour entries).
5. **Mood and count target**: the user wants 20+ looks in 4 moods. `lookgen.MOODS` has 3, and there are 13 own looks. "True film stock" would come from the film candidates.
6. **Tan-skin floor** is Claude's default; confirm with the user.
7. **Chandertal project**: its footage moved to `D:\2026\Chandertal\Chandertal`, but its `project.json` still points at the old Downloads path. The user may want it updated, or the project closed.
8. Small loose ends:
   - `reelmaker_base_*.cube`, `reelmaker_shoulder_v4.cube` and `lut_<sha16>.cube` copies in the shot-cache root are never pruned.
   - Loops use `hable` while proxies use auto tone mapping.
   - Studio and CLI analysis pickles diverge without Vulkan (`tm=cpu`, 4.4).
   - The same-volume requirement for hard links is not checked at project creation (section 2).
   - Multi-place shot lists get one place card.
   - Folding short shots can cross a camera cut (unverified).
   - Two `default_parent` implementations.
   - Unused style fields.
   - Travel-specific category labels in the pages.
9. **Known limits**:
   - Pan versus cut detection is unsolved.
   - minterpolate is slow on 4K.
   - Sound onsets in slowed shots arrive 20–40 ms early.
   - Faces and RAW are validated only on synthetic inputs.
   - Sky replacement uses a straight-line mask.
   - loudnorm is single-pass (within about 1 dB).
   - Deep blues at the gamut edge are 4–6 codes off in the shoulder LUT.
10. **Photos, open points** (branch `studio-photos`):
    - iPhone JPEG/HEIC are Display P3; the loops and proxies (Pillow) read them as sRGB, like the engine's
      analysis of photos. Not measured against a colour-managed decode.
    - The preview does not show the engine's lead-in/tail frames on a photo's Ken Burns (a blend lengthens the move slightly).
    - A photo's catalogue `light` comes from `analyze_still` (ShalliTibba's foggy forest photos: 39 "golden"); the light chips group by it.
    - The default `kenburns` is `"in"` for every photo; choosing per photo is left to the user (or a reviewing agent).
    - Orientation: the setup's own analysis (windows, photo subject) ignores `turn`/`flip` (fine for the photo crop,
      which is kept on the upright picture; a turned video's windows are still chosen sideways); loops follow the
      catalogue only (a Shots page override changes the proxies and the build, not the Clips page loops). A hand edit
      of `clips.json` `turn`/`flip` does not move the `x`/`y` of shots already in the reel (use `studio orient`).
      A file named like an orientation tag (`selfie@h.jpg`) is served as itself (`_names_a_file`), but if `selfie.jpg`
      is also mirrored both want `proxy/selfie@h.mp4`; the first one asked for wins. A turned clip is decoded, autorotated by ffmpeg and turned back
      (two full-frame transposes on 4K); `-noautorotate` with one combined transpose would be cheaper, not measured.
11. **Beat grid, open points** (branch `beat-grid`):
    - ShalliTibba's 26 cuts are hand lengths in tenths of a second: the regrid moves the music start onto the new
      downbeat (84.404 s) but not the cuts (median 103 ms off a beat). Snapping the cuts is the planned beat view's job.
    - The pages take `D.bar` (240/bpm) as every bar's length (`barIdx`, nudges, length buttons); with `tempos` of more
      than one entry that is only near. Snapping uses the real `beats`/`downbeats` arrays.
    - Octave limits: a 70 BPM ballad with kick on 1 and 3 and snare on 2 and 4 comes out 140 (it is the half-time
      pattern); a slow song with chords or vocals on its off-beats is not halved (the off-beats must hold no mid-band
      hit). Equal hits with no section change (clicks, a kick-only loop) have an arbitrary bar phase.
    - Tempo following is measured on synthetic ramps and a ±2% drift only, not on live recordings; one beat 35 ms off
      where an accelerando starts. The reel song's breakdowns trip the follower's gate (0.3 s) without changing it.
    - The mid lane subtracts the kick's share; a snare always layered on the kick would read low there.
    - `follow_regrid` (on save) cannot tell a stale start from one set by hand within 2 ms of `regrid.from` (an old
      version 1 downbeat that is no longer a grid point); such a start would be moved, and the save's toast says so.
    - A conflict card ("The master has a newer reel ... Keep my edits") stays up after you Save without answering it
      (seen before and after this round's fixes); the save itself is right, and "Load the master's version" then loads
      what was just saved.
12. **Ramps and blends, open points**:
    - The engine sizes a named blend before it resolves ramps (`_blend` measures a ramped shot's spare footage from
      `in + dur × speed`), so a blend out of a ramped shot near its clip's end makes the build fail rather than
      shrink. The pages and the pre-check work around it (they keep the largest tail free); sizing the blend from the
      ramp's real span in `build_shot_plan` would fix it in the engine, but changes existing renders' blend lengths.
    - The Shots page's on-load note box (`fitRampsOnLoad`) is not updated by later edits; the pages measure against
      clips.json's `dur` (3 decimals), the pre-check against `ffutil.probe` (the margin `SRC_MARGIN` 0.02 covers it).
    - Transitions page: the blend effects offered (`D.xf`) do not include `fade`, so "Apply" can never place a crossfade
      (only the Shots page can); not checked whether that is intended.
13. **Check where the few >235 luma pixels come from** (halation/bloom or vignette after `EXIT_16`?) with a like-for-like shot list (see the `c576e26` row in section 14).
14. **Count & cut, by hand.** Tap to cut was measured with simulated tap times and key presses sent to headless Edge (takes, a Retake, a pause and carry-on), not by a person's hand; try a take by hand (with Measure) and check the 80 ms window and the 120 ms key-bounce rule feel right. When the picks run out a pattern is refused; reusing another window of a clip already in the reel is the obvious next step. Parts the user split or joined are kept per song and start (`beat_parts`), so moving the start forgets them.
15. **Empty slots, open points** (branch `reel-gap`): dragging a tray clip onto an empty tile was tested with synthetic
    DragEvents (the page's own handlers), not a real mouse drag; the Studio's Render button on a reel with an empty slot
    was not run (the same `prepare_build` was, through `studio build --source <copies> --preview`). A ramp sitting on an
    emptied slot is dropped and does not come back when the slot is filled. Seen while measuring, not caused by this
    change: with no 16-bit block (no LUT, `highlights` and `base` off) a flat grey clip renders Y 126 in the parallel path
    and 123 with `--no-parallel` (both with and without an empty slot); worth a look.
    - Already on `main` (`7ad561a`), not caused by empty slots: with `--keep-audio` and `--loop` together, two renders of
      the same reel differ in the last ~0.15 s of audio (max difference 0.1073 at 4.30-4.44 s on a 4.5 s synthetic reel,
      twice on main's code and twice on the branch's; `--keep-audio` alone and `--loop` alone are identical, difference 0).
      When comparing a render against a control, leave out the loop tail or do not combine the two flags.

---

## 16. Keeping this guide current

**Rule: every change to reelmaker updates this guide in the same commit.**

- Update the section that describes the changed behaviour (options, keys, filter order, routes, pages, file formats, version constants).
- Add a row to the history table (section 14): date, commit, what and why, measurements, anything rejected.
- Move items in and out of section 15 as they open or close.
- When a branch merges, remove any branch-only tags and update the status table in section 1.
- New ffmpeg behaviour goes in section 11.3 **and** in `CLAUDE.md`. New user preferences go in section 13.
- If this guide and the code disagree, the code wins. Fix the guide.
- **Findable:** `CLAUDE.md` (read automatically by every new AI session) tells the reader to read this guide first and
  to update it in the same commit as every change.
- **Enforced:** `.githooks/pre-push` refuses a push whose commits change the tool (`reelmaker/**`, root
  `*.py`/`*.bat`/`*.ps1`, `requirements.txt`) without also changing `DEVELOPER_GUIDE.md`. Docs-only pushes pass.
  Git hooks are not active by default, so every clone runs this once:

      git config core.hooksPath .githooks

  (Already set in the user's clone; the `reelmaker-looks` worktree shares that config.) Only the user may bypass it,
  once, with `git push --no-verify`; an AI session must never do so. If the hook refuses, update the affected section
  and section 14, commit, and push again.
