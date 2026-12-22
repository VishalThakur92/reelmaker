"""Command-line entry point."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

from . import (__version__, cache, captions, decode, faces, meta as meta_mod,
               stabilise as stab, styles, vfx)
from .analyze import analyze_media
from .beats import BeatGrid, analyze_music
from .edit import add_loop_tail, build_plan, build_shot_plan, parse_shots
from .ffutil import (AUDIO_EXTS, IMAGE_EXTS, MEDIA_EXTS, VIDEO_EXTS, FFError,
                     check_tools, collect_media)
from .render import RenderOptions, _crop, music_offset, render
from . import motion


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="reelmaker",
        description="Turn raw clips and photos into an edited 1080x1920 Instagram reel.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  reelmaker ./trip -m track.mp3 -o reel.mp4\n"
            "  reelmaker ./trip -m track.mp3 --order chronological --place-cards\n"
            "  reelmaker ./trip -m track.mp3 --style cinematic --places \"Tokyo,Kyoto\"\n"
            "  reelmaker ./trip -m track.mp3 --variants 3 --dry-run\n"
        ),
    )
    g = p.add_argument_group("input / output")
    g.add_argument("inputs", nargs="*", help="clips, photos, folders or globs")
    g.add_argument("-o", "--out", default="reel.mp4", help="output file (default: reel.mp4)")
    g.add_argument("-m", "--music", help="music track to cut to")
    g.add_argument("-s", "--style", default="punchy", help="edit style (see --list-styles)")
    g.add_argument("-d", "--duration", type=float, help="target length in seconds")
    g.add_argument("--no-stills", action="store_true", help="ignore photos, use video only")
    g.add_argument("--raw-auto-bright", action="store_true",
                   help="auto-brighten RAW files instead of keeping the exposure as shot")
    g.add_argument("--raw-auto-wb", action="store_true",
                   help="use automatic white balance for RAW instead of the camera's")
    g.add_argument("--raw-max-edge", type=int, default=decode.MAX_EDGE,
                   help=f"longest edge of converted RAW/HEIC (default {decode.MAX_EDGE})")

    g = p.add_argument_group("story")
    g.add_argument("--shots", help="play exactly these shots: a text file, one per line, "
                   "`file in duration [speed= x= y= scale= zoom=on|off trans= ramp= fx=on|off "
                   "grade=auto|off|custom gsat= gcon= gwarm= gbri= blur=]`; overrides shot "
                   "selection, so -d and --variants do not apply")
    g.add_argument("--order", choices=["score", "chronological"], default="score",
                   help="shot order: best-first (default) or in capture order")
    g.add_argument("--places", help="comma-separated location names, in order of travel")
    g.add_argument("--place-cards", dest="place_cards", action="store_true", default=None,
                   help="show a title card when the location changes")
    g.add_argument("--no-place-cards", dest="place_cards", action="store_false")
    g.add_argument("--place-gap-hours", type=float, default=8.0,
                   help="time gap that starts a new location when there is no GPS (default 8)")

    g = p.add_argument_group("framing")
    g.add_argument("--compose", choices=["thirds", "subject", "auto"], default="thirds",
                   help="thirds: level the horizon and place it on a third (default). "
                        "subject: centre the subject. auto: subject when a face is found")
    g.add_argument("--comp-zoom", type=float, default=1.25,
                   help="crop-in used to gain vertical room for composition (default 1.25)")
    g.add_argument("--no-level", action="store_true", help="do not correct camera roll")
    g.add_argument("--no-faces", action="store_true", help="skip face detection")
    g.add_argument("--stabilise", "--stabilize", dest="stabilise", metavar="CLIPS",
                   help="stabilise only these clips: comma-separated name "
                        "substrings or globs, or 'all'. Off by default - it crops "
                        "in to hide the edges, and a deliberate pan is worse for it")
    g.add_argument("--stabilise-shakiness", type=int, default=8, choices=range(1, 11),
                   metavar="1-10", help="how shaky the footage is (default 8)")
    g.add_argument("--stabilise-smoothing", type=int, default=30,
                   help="lowpass window in frames*2+1; past ~30 it stops helping (default 30)")
    g.add_argument("--stabilise-zoom", type=float, default=0.0,
                   help="extra zoom %% if edges still show (default 0)")
    g.add_argument("--cut-sensitivity", type=float, default=6.0,
                   help="shot-detection threshold; raise it (e.g. 10) for footage "
                        "with fast whip pans that read as false cuts")
    g.add_argument("--tonemap", default="auto",
                   choices=["auto", "hable", "mobius", "reinhard", "clip", "linear", "none"],
                   help="HDR to SDR conversion for PQ/HLG footage (default auto: libplacebo on the GPU, "
                        "zscale + hable where no Vulkan device works). The others force the zscale "
                        "path with that curve; none disables it")
    g.add_argument("--no-scene-grade", action="store_true",
                   help="one grade for the whole reel instead of per-shot light matching")

    g = p.add_argument_group("effects")
    g.add_argument("--no-transitions", action="store_true",
                   help="hard cuts only; no blended transitions")
    g.add_argument("--look", default=None,
                   help="look overrides as JSON (or @file): enabled, auto_grade, motion_blur, "
                        "and {on, value} for saturation, warmth, contrast, brightness, vignette, sharpen, glow, grain. "
                        "Finishing (applies with the filters off too): base (false = no automatic exposure "
                        "correction), highlights (false = no highlight shoulder), and {on, value} 0..1.5 "
                        "for halation and bloom")
    g.add_argument("--look-report", default=None,
                   help="write each shot's automatic grade and look values to this JSON file, then stop")
    g.add_argument("--no-parallel", action="store_true",
                   help="render the whole reel as one ffmpeg graph (no per-shot parallelism or shot cache)")
    g.add_argument("--workers", type=int, default=0,
                   help="shots rendered at once (default: about a quarter of the CPU threads, 2-8)")
    g.add_argument("--shot-cache", default=None,
                   help="folder for rendered shots (default: %%LOCALAPPDATA%%/reelmaker/shots)")
    g.add_argument("--no-smooth-slowmo", action="store_true",
                   help="skip optical-flow interpolation on slow motion (much faster, judders)")
    g.add_argument("--no-motion-blur", action="store_true",
                   help="no frame blending on sped-up shots")
    g.add_argument("--ramps", type=int, default=None,
                   help="automatic speed ramps per reel: fast into a beat, slow motion "
                        "from the hit (default: the style's; 0 = none). Shot lists can "
                        "also ask per shot with ramp=smash|bounce|rush[@seconds]")
    g.add_argument("--punch", choices=["off", "light", "on", "heavy"], default=None,
                   help="zoom pulses on the beat, bigger with a flash on drops "
                        "(default: the style's)")
    g.add_argument("--film-look", type=float, default=1.0,
                   help="scale the style's halation/bloom/grain/fringe (0 = off, default 1)")
    g.add_argument("--lut", help="colour LUT to apply (.cube)")
    g.add_argument("--lut-strength", type=float, default=1.0, help="0..1 (default 1)")
    g.add_argument("--light-leaks", type=float, default=0.0,
                   help="drifting warm light leaks, 0..1 (default 0 = off)")
    g.add_argument("--sky", help="replace the sky above the detected horizon with this image")
    g.add_argument("--sky-min-conf", type=float, default=0.35,
                   help="only replace the sky when horizon confidence is at least this")
    g.add_argument("--loop", action="store_true",
                   help="dissolve the ending back into the opening so the reel loops")
    g.add_argument("--track-text",
                   help="text pinned to a moving point in the opening shot (needs OpenCV)")
    g.add_argument("--track-shot", type=int, default=1,
                   help="which shot --track-text attaches to (1-based, default 1)")
    g.add_argument("--list-transitions", action="store_true")

    g = p.add_argument_group("text")
    g.add_argument("--hook", help="big opening text card")
    g.add_argument("--hook-clip", help="force this clip as the opening shot")
    g.add_argument("--hook-at", type=float,
                   help="open at this timestamp in --hook-clip (seconds)")
    g.add_argument("--hook-dur", type=float,
                   help="how long the --hook card stays up (default: 2.6 s or 22%% of the reel)")
    g.add_argument("--captions", help="SRT file, or a text file / quoted string of script lines")
    g.add_argument("--transcribe", action="store_true",
                   help="auto-caption from clip speech (needs faster-whisper)")

    g = p.add_argument_group("audio")
    g.add_argument("--music-start", type=float, help="start the music here (default: auto)")
    g.add_argument("--music-gain", type=float, default=0.0, help="music gain in dB")
    g.add_argument("--keep-audio", dest="keep_audio", action="store_true", default=None)
    g.add_argument("--no-keep-audio", dest="keep_audio", action="store_false")
    g.add_argument("--no-duck", action="store_true", help="do not duck music under clip audio")
    g.add_argument("--source-gain", type=float, default=-1.0,
                   help="gain on kept clip audio in dB (default -1)")
    g.add_argument("--music-fade-out", type=float,
                   help="seconds of music fade at the end; 0 = stop dead (default: automatic)")
    g.add_argument("--music-delay", type=float, default=0.0,
                   help="seconds of silence before the music comes in")
    g.add_argument("--loudness", default="-14",
                   help="integrated loudness target in LUFS, or 'off' to keep the gains "
                        "as set (use 'off' for renders that will be joined)")

    g = p.add_argument_group("encode / run")
    g.add_argument("--fps", type=int, default=30, choices=[24, 25, 30, 50, 60])
    g.add_argument("--crf", type=int, default=19, help="quality, lower is better")
    g.add_argument("--preset", default="medium", help="x264 preset",
                   choices=["ultrafast", "superfast", "veryfast", "faster", "fast",
                            "medium", "slow", "slower", "veryslow", "placebo"])
    g.add_argument("--size", default=None,
                   help="output size WIDTHxHEIGHT, e.g. 1440x2560 (default 1080x1920); "
                        "keep it 9:16, other shapes stretch the picture")
    g.add_argument("--bitrate", type=float, default=None,
                   help="target video bitrate in Mbps (VBR, peaks capped at 1.15x) instead of --crf")
    g.add_argument("--maxrate", type=float, default=None, help="peak bitrate cap in Mbps (default 1.15x --bitrate)")
    g.add_argument("--two-pass", action="store_true", help="two-pass encode with --bitrate (better worst frames)")
    g.add_argument("--codec", choices=["h264", "hevc"], default="h264")
    g.add_argument("--audio-bitrate", default=None, help="AAC bitrate, e.g. 192k")
    g.add_argument("--seed", type=int, default=0)
    g.add_argument("--variants", type=int, default=1, help="render N different cuts")
    g.add_argument("--preview", action="store_true",
                   help="fast low-resolution draft for auditioning styles and LUTs; "
                        "writes <name>_preview.mp4")
    g.add_argument("--preview-height", type=int, default=960,
                   help="draft frame height (default 960 = half size; try 640)")
    g.add_argument("--dry-run", action="store_true", help="print the edit decision list only")
    g.add_argument("--list-styles", action="store_true")
    g.add_argument("--no-cache", action="store_true")
    g.add_argument("--clear-cache", action="store_true")
    g.add_argument("-q", "--quiet", action="store_true")
    g.add_argument("-V", "--version", action="version", version=f"reelmaker {__version__}")
    return p


def _input_root(inputs: list[str]) -> Path | None:
    dirs = [Path(i) for i in inputs if Path(i).is_dir()]
    if len(dirs) == 1:
        return dirs[0]
    if dirs:
        try:
            import os
            return Path(os.path.commonpath([str(d.resolve()) for d in dirs]))
        except ValueError:
            return None
    files = [Path(i).resolve().parent for i in inputs if Path(i).is_file()]
    if files:
        try:
            import os
            return Path(os.path.commonpath([str(f) for f in files]))
        except ValueError:
            return None
    return None


def _build_cues(args, plan, grid, workdir: Path,
                extra: list | None = None, transcribe: bool = False,
                music_start: float = 0.0) -> Path | None:
    """Caption cues as an .ass file. `transcribe` reads speech from the rendered
    reel at args.out, so only the call made after a render may set it.
    `music_start`: where in the track the reel's music begins (grid times are track
    times; cues are reel times)."""
    cues: list[captions.Cue] = list(extra or [])
    hook_end = min(2.6, plan.duration * 0.22)
    if args.hook_dur:
        hook_end = min(args.hook_dur, plan.duration)
    if args.hook:
        cues.append(captions.Cue(0.12, hook_end, args.hook, style="hook"))

    want_cards = args.place_cards
    if want_cards is None:
        want_cards = len(plan.places) > 1
    if want_cards:
        for c in captions.place_cards(plan):
            if args.hook and c.start < hook_end:
                c.start = hook_end + 0.05
                c.end = max(c.end, c.start + 0.8)
            cues.append(c)

    if args.captions:
        src = Path(args.captions)
        if src.exists() and src.suffix.lower() == ".srt":
            cues += captions.parse_srt(src)
        else:
            text = src.read_text(encoding="utf-8") if src.exists() else args.captions
            lines = [l.strip() for l in text.splitlines() if l.strip()]
            start = hook_end if args.hook else 0.2
            if len(lines) > 1:
                # Spread every line over the time after the hook (filtering
                # afterwards dropped the lines that fell under it).
                # grid.beats are track times; the reel hears beat b at b - music_start
                cues += captions.beat_cues(lines, grid.beats - music_start if grid else None,
                                           plan.duration, style="pop", start=start)
            else:
                cues += captions.chunk_script(" ".join(lines), plan.duration, start=start)
    elif args.transcribe and transcribe and captions.whisper_available():
        if Path(args.out).exists():
            print("  transcribing (first run downloads a model)...")
            tmp = workdir / "_speech.wav"
            from .ffutil import FFMPEG, run
            run([FFMPEG, "-v", "error", "-y", "-i", str(Path(args.out).resolve()),
                 "-vn", "-ac", "1", "-ar", "16000", str(tmp)])
            cues += captions.transcribe(tmp)
            tmp.unlink(missing_ok=True)

    if not cues:
        return None
    return captions.write_ass(sorted(cues, key=lambda c: c.start), workdir / "captions.ass")


def _cache_options(args, clip: Path, src: Path, raw_opts, orient: tuple[int, bool] = (0, False)) -> str:
    """The analysis settings that differ from the defaults, for the cache key.

    Empty for a default run, so analyses cached before these were keyed still hit.
    `orient` is the (turn, flip) the shot list asks of this file.
    """
    parts = []
    if orient[0]:
        parts.append(f"turn={orient[0]}")
    if orient[1]:
        parts.append("flip=h")
    if src != clip:
        parts.append(f"stab={src.name}")      # the name carries the vidstab settings
    if args.no_faces:
        parts.append("nofaces")
    if clip.suffix.lower() in VIDEO_EXTS:
        if args.cut_sensitivity != 6.0:
            parts.append(f"cut={args.cut_sensitivity:g}")
        if args.tonemap != "auto":
            parts.append(f"tm={args.tonemap}")
        elif not vfx.libplacebo_ok():
            parts.append("tm=cpu")            # HDR measured through the CPU fallback
    elif decode.needs_conversion(clip) and raw_opts != decode.RawOptions():
        parts.append(f"raw={raw_opts.auto_bright},{raw_opts.camera_wb},{raw_opts.max_edge}")
    return "|".join(parts)


def _orientations(specs) -> dict[str, tuple[int, bool]]:
    """(turn, flip) per lowercase file name, from the shot list. A file is
    analysed in one orientation (its crop, subject, faces and horizon are
    measured on the turned picture), so all its shots must agree."""
    out: dict[str, tuple[int, bool]] = {}
    first: dict[str, int] = {}
    for sp in specs or []:
        if sp.gap:
            continue                  # an empty slot (black) has no clip
        key = Path(sp.name).name.lower()
        o = (sp.turn, sp.flip)
        if key in out and out[key] != o:
            raise SystemExit(f"--shots line {sp.line}: {sp.name} has turn={sp.turn} "
                             f"flip={'h' if sp.flip else 'off'}, but line {first[key]} gives the same file "
                             f"turn={out[key][0]} flip={'h' if out[key][1] else 'off'}; "
                             "a clip has one orientation, so every shot of it must use the same")
        out.setdefault(key, o)
        first.setdefault(key, sp.line)
    return out


def _sideways_still(a) -> bool:
    """A JPEG analysed before its EXIF rotation was honoured: the cached analysis
    kept the stored (sideways) size, so its crop and framing are wrong."""
    p = a.info.path
    if getattr(a, "turn", 0) % 180:
        return False         # turned on purpose: its size is the turned one
    if not a.is_still or p.suffix.lower() not in (".jpg", ".jpeg"):
        return False
    try:
        from PIL import Image
        with Image.open(p) as im:          # reads the header only
            return (im.getexif().get(0x0112) in (5, 6, 7, 8) and im.size[0] != im.size[1]
                    and (a.info.width, a.info.height) == im.size)
    except Exception:
        return False


def _check_args(args) -> tuple[int, int] | None:
    """Reject bad values before any analysis runs (they used to fail late, inside
    ffmpeg, or do nothing). Returns the parsed --size."""
    size = None
    if args.size:
        try:
            w, h = (int(v) for v in args.size.lower().split("x"))
        except ValueError:
            raise SystemExit(f"--size must look like 1440x2560, not {args.size!r}")
        if w < 2 or h < 2:
            raise SystemExit(f"--size must be at least 2x2, not {args.size!r}")
        if abs(w / h - 9 / 16) > 0.01:
            # The crop is always 9:16, so any other size stretches the picture.
            print(f"  warning: --size {args.size} is not 9:16; the picture will be "
                  f"stretched to fit (use e.g. 1080x1920 or 720x1280)", file=sys.stderr)
        size = (w - w % 2, h - h % 2)
    if args.variants < 1:
        raise SystemExit("--variants must be 1 or more")
    if args.duration is not None and args.duration <= 0:
        raise SystemExit("-d/--duration must be more than 0 seconds")
    for flag, val in (("--bitrate", args.bitrate), ("--maxrate", args.maxrate)):
        if val is not None and val <= 0:
            raise SystemExit(f"{flag} must be more than 0 Mbps")
    if not Path(args.out).suffix:
        raise SystemExit(f"-o/--out needs a file extension, e.g. {args.out}.mp4")
    if args.bitrate is None:
        unused = [f for f, on in (("--two-pass", args.two_pass), ("--maxrate", args.maxrate)) if on]
        if unused:
            print(f"  note: {' and '.join(unused)} only apply with --bitrate; "
                  "this is a single-pass --crf encode", file=sys.stderr)
    if args.hook_at is not None and not args.hook_clip:
        print("  note: --hook-at only applies with --hook-clip; ignored", file=sys.stderr)
    # Only warn when it reads as a path: a caption file extension, or a folder
    # that exists. Plain text such as "Day 1/3" has a separator but no folder.
    cap = Path(args.captions) if args.captions else None
    if cap is not None and not cap.exists() and (
            cap.suffix.lower() in (".txt", ".srt", ".ass")
            or (("/" in args.captions or "\\" in args.captions)
                and str(cap.parent) not in ("", ".") and cap.parent.is_dir())):
        print(f"  warning: --captions file not found: {args.captions} "
              "(it will be shown as caption text)", file=sys.stderr)
    if args.shots:
        ignored = [f for f, on in (("-d", args.duration is not None),
                                   ("--variants", args.variants > 1)) if on]
        if ignored:
            print(f"  note: {' and '.join(ignored)} do not apply to a --shots list; "
                  "it plays exactly as written", file=sys.stderr)
            args.variants = 1
    return size


def _music_problem(path: Path) -> str | None:
    """Why this file cannot be the music, or None. Checked up front: an unreadable
    file used to end in a traceback, and one with no audio in a failed render."""
    from .ffutil import FFPROBE, run
    try:
        out = run([FFPROBE, "-v", "error", "-select_streams", "a",
                   "-show_entries", "stream=index", "-of", "csv=p=0", str(path)]).stdout
    except FFError as e:
        return e.args[0].strip().splitlines()[-1]
    return None if out.strip() else "it has no audio stream"


def _parse_look(text: str | None) -> dict | None:
    if not text:
        return None
    if text.startswith("@"):
        text = Path(text[1:]).read_text(encoding="utf-8")
    try:
        look = json.loads(text)
    except ValueError as e:
        raise SystemExit(f"--look is not valid JSON: {e}")
    if not isinstance(look, dict):
        raise SystemExit("--look must be a JSON object")
    return look


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    log = (lambda *a: None) if args.quiet else print

    if args.list_transitions:
        print("blended (xfade) transitions:")
        names = sorted(vfx.XFADE)
        for i in range(0, len(names), 6):
            print("   " + "  ".join(f"{n:14s}" for n in names[i:i + 6]))
        print("\nhead effects (applied after a hard cut):")
        print("   " + "  ".join(sorted(vfx.HEAD_EFFECTS)))
        return 0

    if args.list_styles:
        for name, st in styles.STYLES.items():
            print(f"{name:11s} {st.description}")
            print(f"{'':11s} cuts every {st.beats_per_cut} beats, {st.transition} "
                  f"transitions, ~{st.default_duration:.0f}s default")
        return 0

    if args.clear_cache:
        log(f"cleared {cache.clear()} cached analyses, "
            f"{decode.clear_converted()} converted photos, "
            f"{stab.clear_cache()} stabilised clips")
        if not args.inputs:
            return 0
    if not args.inputs:
        _parser().print_help()
        return 2

    try:
        check_tools()
    except FFError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    size = _check_args(args)
    shot_specs = None
    if args.shots:
        # Read now, so a missing file or a typo is reported before any analysis.
        try:
            shot_specs = parse_shots(Path(args.shots))
        except (OSError, UnicodeDecodeError) as e:
            raise SystemExit(f"--shots {args.shots}: cannot read it "
                             f"({e.strerror if isinstance(e, OSError) else 'not UTF-8 text; save it as UTF-8'})")

    if args.transcribe and not captions.whisper_available():
        print("  note: --transcribe needs faster-whisper "
              "(pip install faster-whisper)", file=sys.stderr)

    style = styles.get(args.style)
    keep_audio = args.keep_audio
    if keep_audio is None:
        keep_audio = bool(style.extras.get("keep_audio", False))

    exts = VIDEO_EXTS if args.no_stills else MEDIA_EXTS
    clips = collect_media(args.inputs, exts)
    if not clips:
        print("error: no video or photo files found in the given inputs", file=sys.stderr)
        return 1

    # Drop RAW/HEIC we have no decoder for, and say exactly what to install.
    skipped: dict[str, int] = {}
    usable = []
    for c in clips:
        if decode.needs_conversion(c) and not decode.available_for(c):
            hint = decode.install_hint(c)
            skipped[hint] = skipped.get(hint, 0) + 1
        else:
            usable.append(c)
    for hint, n in skipped.items():
        print(f"  skipping {n} file(s): {hint}", file=sys.stderr)
    clips = usable
    if not clips:
        print("error: no inputs left after skipping undecodable files", file=sys.stderr)
        return 1

    # Check the music before any analysis or stabilisation, so a bad -m file
    # fails in a second rather than after the whole footage pass.
    music_path: Path | None = None
    if args.music:
        found = collect_media([args.music], AUDIO_EXTS | VIDEO_EXTS)
        if not found:
            print(f"error: music file not found: {args.music}", file=sys.stderr)
            return 1
        music_path = found[0]
        problem = _music_problem(music_path)
        if problem:
            print(f"error: cannot use {music_path.name} as music: {problem}", file=sys.stderr)
            return 1

    # Stabilisation runs before analysis: it changes framing and motion, so the
    # analyser must see the same picture the renderer will.
    stab_patterns = stab.parse_selection(args.stabilise)
    stab_map: dict[Path, Path] = {}
    if stab_patterns:
        if not stab.available():
            print("  warning: this ffmpeg has no libvidstab; --stabilise ignored",
                  file=sys.stderr)
        else:
            sopts = stab.StabiliseOptions(shakiness=args.stabilise_shakiness,
                                          smoothing=args.stabilise_smoothing,
                                          zoom=args.stabilise_zoom)
            chosen = [c for c in clips
                      if stab.selected(c, stab_patterns) and c.suffix.lower() in VIDEO_EXTS]
            if not chosen:
                print(f"  warning: --stabilise {args.stabilise} matched no clips",
                      file=sys.stderr)
            for c in chosen:
                try:
                    stab_map[c] = stab.stabilise(c, sopts, verbose=not args.quiet)
                except FFError as e:
                    print(f"  stabilise failed for {c.name}: "
                          f"{e.args[0].splitlines()[-1]}", file=sys.stderr)
            if stab_map:
                log(f"  stabilised: {', '.join(p.name for p in stab_map)}")

    raw_opts = decode.RawOptions(
        auto_bright=args.raw_auto_bright,
        camera_wb=not args.raw_auto_wb,
        max_edge=args.raw_max_edge,
    )

    metas = [meta_mod.read_meta(c) for c in clips]
    by_path = {m.path: m for m in metas}

    n_photos = sum(1 for c in clips if c.suffix.lower() in IMAGE_EXTS)
    n_convert = sum(1 for c in clips if decode.needs_conversion(c))
    log(f"found {len(clips)} file(s) ({len(clips) - n_photos} video, {n_photos} photo"
        + (f", {n_convert} RAW/HEIC" if n_convert else "") + ")")
    if args.no_faces or not faces.available():
        log("  faces: off" if args.no_faces else "  faces: unavailable (pip install opencv-python-headless)")

    t0 = time.time()
    analyses = []
    done: list[Path] = []
    orients = _orientations(shot_specs)
    for c in clips:
        src = stab_map.get(c, c)
        orient = orients.get(c.name.lower(), (0, False))
        ckey = _cache_options(args, c, src, raw_opts, orient)
        a = None if args.no_cache else cache.load(c, ckey)
        if a is not None and not ckey and a.source_path is not None and not a.is_still:
            a = None      # a stabilised analysis saved before the key named it
        if a is not None:
            # A pickle written from another folder may hold the relative path it
            # was given then. Anything relative in it can only be this file.
            if not a.info.path.is_absolute():
                a.info.path = c
            if a.source_path is not None and not a.source_path.is_absolute():
                a.source_path = c
            if _sideways_still(a):
                a = None
        if a is not None and not args.quiet:
            print(f"  {c.name}: cached")
        if a is None:
            try:
                a = analyze_media(src, verbose=not args.quiet,
                                  detect_faces=not args.no_faces, raw_opts=raw_opts,
                                  cut_sensitivity=args.cut_sensitivity,
                                  tonemap=args.tonemap,
                                  source_path=c if src != c else None,
                                  turn=orient[0], flip=orient[1])
            except FFError as e:
                print(f"  skip {c.name}: {e.args[0].splitlines()[-1]}", file=sys.stderr)
                continue
            except decode.DecodeError as e:
                print(f"  skip {c.name}: {e}", file=sys.stderr)
                continue
            if a is None:
                print(f"  skip {c.name}: too short or unreadable", file=sys.stderr)
                continue
            if not args.no_cache:
                cache.save(c, a, ckey)
        m = by_path.get(c)
        a.capture_time = m.capture_time if m else 0.0
        analyses.append(a)
        done.append(c)
    if not analyses:
        print("error: none of the inputs could be analysed", file=sys.stderr)
        return 1
    # Group places from the files that were analysed: a skipped, unreadable file
    # used to add a location of its own.
    names = [n for n in (args.places or "").split(",") if n.strip()] or None
    places = meta_mod.group_places([by_path[c] for c in done], _input_root(args.inputs),
                                   names=names, gap_hours=args.place_gap_hours)
    for c, a in zip(done, analyses):
        a.place = places.get(c, "")
    log(f"analysed in {time.time() - t0:.1f}s")

    distinct = [p for p in dict.fromkeys(a.place for a in analyses) if p]
    if distinct:
        log(f"  locations: {', '.join(distinct)}")

    grid: BeatGrid | None = None
    if music_path is not None:
        grid = analyze_music(music_path, verbose=not args.quiet)
    else:
        log("  no music track: pacing from the style's own tempo")

    duration = args.duration or style.default_duration
    if grid is not None and grid.duration:
        duration = min(duration, grid.duration - 0.2)
    footage = sum(a.info.duration for a in analyses)
    duration = min(duration, max(4.0, footage * 0.9), 90.0)

    out_base = Path(args.out)
    rc = 0
    hook_clip = None
    if args.hook_clip:
        # Match the named clip against what was actually loaded. A bare
        # filename is resolved against the working directory otherwise, and
        # a miss used to be ignored without a word.
        want = Path(args.hook_clip)
        names = {a.path.resolve(): a for a in analyses}
        hit = names.get(want.resolve()) if want.exists() else None
        if hit is None:
            by_name = [a for a in analyses
                       if a.label.lower() == want.name.lower()
                       or a.path.name.lower() == want.name.lower()]
            hit = by_name[0] if len(by_name) == 1 else None
            if len(by_name) > 1:
                raise SystemExit(f"--hook-clip {args.hook_clip!r} matches several input files ("
                                 + ", ".join(str(a.source_path or a.path) for a in by_name)
                                 + "); give its path")
        if hit is None:
            raise SystemExit(f"--hook-clip {args.hook_clip!r} matches none of the "
                             f"{len(analyses)} input files")
        hook_clip = hit.path
    if str(args.loudness).lower() in ("off", "none"):
        loudness = None
    else:
        try:
            loudness = float(args.loudness)
        except ValueError:
            raise SystemExit(f"--loudness wants LUFS or 'off', got {args.loudness!r}")
    for v in range(args.variants):
        if shot_specs is not None:
            plan = build_shot_plan(analyses, shot_specs, style, grid=grid,
                                   xfade=not args.no_transitions)
        else:
            # Pick the music start before planning, so cuts follow the beats of the
            # part of the song that actually plays (findings 8 and 41).
            plan_start = args.music_start
            if plan_start is None and music_path is not None:
                plan_start = music_offset(music_path, duration, grid)
            plan = build_plan(
                analyses, grid, style, duration=duration, seed=args.seed + v,
                hook_clip=hook_clip,
                order=args.order, xfade=not args.no_transitions,
                hook_at=args.hook_at,
                music_start=plan_start if music_path is not None else None,
            )
            if (hook_clip is not None and plan.segments
                    and plan.segments[0].src.resolve() != hook_clip.resolve()):
                print(f"  warning: --hook-clip {args.hook_clip!r} could not open the reel "
                      "(no shot in it is long enough for the first slot)", file=sys.stderr)
        start = args.music_start
        if shot_specs is None and music_path is not None:
            start = plan_start                     # the start the plan was built for
        elif start is None and music_path is not None:
            start = music_offset(music_path, plan.duration, grid)
        music_avail = None
        if music_path is not None:
            from .ffutil import probe_audio_duration
            total = probe_audio_duration(music_path)
            if total > 0:
                music_avail = total - (start or 0.0)
                if music_avail <= 0.05:
                    raise SystemExit(f"error: the music starts at {start or 0.0:.2f} s, at or past the end "
                                     f"of {music_path.name} ({total:.2f} s). Use an earlier --music-start.")
                need = plan.duration - max(0.0, args.music_delay)
                if music_avail < need - 0.05:
                    print(f"  warning: the music runs out {need - music_avail:.1f} s before the reel ends "
                          f"({music_path.name} is {total:.1f} s, starting at {start or 0.0:.1f} s); "
                          f"it fades out there and the rest is silent")
        # Ramps need the music offset (their hits are beats) and must be fixed
        # before the loop tail copies the opening shot.
        n_ramps = style.ramps if args.ramps is None else max(0, args.ramps)
        if shot_specs is not None and args.ramps is None:
            n_ramps = 0          # a hand-written list only ramps where it says so
        for w in motion.resolve_ramps(plan, grid, start or 0.0, auto=n_ramps,
                                        analyses=analyses):
            print(f"note: {w}", file=sys.stderr)
        punch = style.punch if args.punch is None else args.punch
        punches = motion.plan_punches(grid, start or 0.0, plan.duration, punch)
        if args.loop:
            add_loop_tail(plan)
        label = "" if args.variants == 1 else f" [variant {v + 1}/{args.variants}]"
        if args.dry_run or not args.quiet:
            print(f"\nedit plan{label}: {plan.summary()}")
            if music_path is not None:
                print(f"music start: {start or 0.0:.2f}s"
                      + (" (auto)" if args.music_start is None else ""))
            if punches.zooms:
                big = sum(1 for _, a in punches.zooms if a >= 0.06)
                print(f"punch-ins ({punch}): {len(punches.zooms)} on the beat, "
                      f"{big} large, {len(punches.flashes)} flash"
                      + "".join(f" @{t:.2f}s" for t, _ in punches.flashes))
        if args.look_report:
            from .render import look_report
            Path(args.look_report).write_text(
                json.dumps(look_report(plan, style, _parse_look(args.look), args), indent=1), encoding="utf-8")
            return 0
        if args.dry_run:
            continue

        out_path = out_base if args.variants == 1 else out_base.with_name(
            f"{out_base.stem}_v{v + 1}{out_base.suffix}")
        if args.preview:
            # Never overwrite a finished render with a draft.
            out_path = out_path.with_name(f"{out_path.stem}_preview{out_path.suffix}")
        # A draft trades sharpness and encode quality for speed, but keeps the
        # grade, LUT, transitions and timing intact - those are what you audition.
        if args.preview:
            if size:
                # An explicit --size is the draft size too (it used to be dropped).
                out_w, out_h = size
            else:
                out_h = max(256, (args.preview_height // 2) * 2)
                out_w = max(2, int(round(out_h * 9 / 16 / 2)) * 2)
            geom = dict(out_w=out_w, out_h=out_h, supersample=1.0,
                        scale_flags="bilinear", audio_bitrate="96k")
            enc = dict(crf=max(args.crf, 30), preset="ultrafast")
            smooth = False
            if v == 0:
                dropped = [f for f, on in (("--bitrate", args.bitrate), ("--two-pass", args.two_pass),
                                           ("--audio-bitrate", args.audio_bitrate)) if on]
                if dropped:
                    print(f"  note: --preview ignores {', '.join(dropped)} "
                          "(a draft is a fast CRF encode)", file=sys.stderr)
        else:
            geom, enc, smooth = {}, {}, not args.no_smooth_slowmo
            if size:
                geom = dict(out_w=size[0], out_h=size[1])
            if args.audio_bitrate:
                geom["audio_bitrate"] = args.audio_bitrate

        opts = RenderOptions(
            fps=args.fps, crf=enc.get("crf", args.crf),
            preset=enc.get("preset", args.preset),
            music=music_path, music_start=start or 0.0, music_available=music_avail,
            music_gain_db=args.music_gain,
            music_fade_out=args.music_fade_out, music_delay=max(0.0, args.music_delay),
            keep_audio=keep_audio, duck=not args.no_duck,
            source_gain_db=args.source_gain, loudness=loudness,
            compose_mode=args.compose, comp_zoom=args.comp_zoom,
            level=not args.no_level, scene_grade=not args.no_scene_grade,
            tonemap=args.tonemap,
            smooth_slowmo=smooth,
            motion_blur=not args.no_motion_blur,
            **geom,
            film_look=max(0.0, args.film_look),
            lut=Path(args.lut) if args.lut else None,
            lut_strength=max(0.0, min(1.0, args.lut_strength)),
            light_leaks=max(0.0, min(1.0, args.light_leaks)),
            punches=punches,
            look=_parse_look(args.look),
            video_mbps=args.bitrate if not args.preview else None,
            max_mbps=args.maxrate, two_pass=args.two_pass and not args.preview,
            codec=args.codec,
            parallel=not args.no_parallel, workers=max(0, args.workers),
            cache_dir=Path(args.shot_cache) if args.shot_cache else None,
        )

        workdir = Path(tempfile.mkdtemp(prefix="reelmaker_"))
        try:
            args.out = str(out_path)
            if args.sky:
                sky_src = Path(args.sky)
                if not sky_src.exists():
                    print(f"error: sky image not found: {args.sky}", file=sys.stderr)
                    return 1
                masks = {}
                for i, seg in enumerate(plan.segments):
                    if seg.horizon_conf < args.sky_min_conf or seg.face_conf > 0.3:
                        continue
                    win = _crop(seg, opts)
                    hy = vfx.horizon_in_output(seg, win)
                    if not (0.08 < hy < 0.92):
                        continue      # horizon off-frame: nothing sensible to mask
                    m = workdir / f"_skymask{i}.png"
                    vfx.sky_mask_png(m, 540, 960, hy)
                    masks[i] = m
                if masks:
                    opts.sky = decode.ensure_renderable(sky_src)
                    opts.sky_masks = masks
                    log(f"  sky replacement on {len(masks)}/{len(plan.segments)} shots")
                else:
                    log("  sky replacement: no shot had a confident, in-frame horizon")
            extra = None
            opts.ass_path = _build_cues(args, plan, grid, workdir, music_start=start or 0.0)
            if args.preview:
                log(f"rendering DRAFT {opts.out_w}x{opts.out_h} -> {out_path} "
                    f"(look and timing are final; sharpness is not)")
            else:
                log(f"rendering {out_path} ...")
            t1 = time.time()
            render(plan, out_path, opts, verbose=not args.quiet)
            if args.track_text:
                idx = max(0, min(len(plan.segments) - 1, args.track_shot - 1))
                seg = plan.segments[idx]
                tr_a = seg.timeline_start + 0.05
                tr_b = min(plan.duration, seg.timeline_start + seg.duration - 0.05)
                track = vfx.smooth_track(vfx.track_point(
                    out_path, tr_a, tr_b, fps=args.fps,
                    seed_xy=(seg.subject_x, seg.subject_y)))
                if track:
                    extra = captions.tracked_cues(args.track_text, track)
                    opts.ass_path = _build_cues(args, plan, grid, workdir, extra=extra,
                                                music_start=start or 0.0)
                    log(f"  tracked '{args.track_text}' over {len(track)} frames")
                    render(plan, out_path, opts, verbose=not args.quiet)
                else:
                    print("  note: nothing trackable found for --track-text",
                          file=sys.stderr)
            if args.transcribe and not args.captions and captions.whisper_available():
                # Now the reel exists: transcribe it and render again with the
                # cues (keeping any tracked text from above).
                opts.ass_path = _build_cues(args, plan, grid, workdir, extra=extra,
                                            transcribe=True, music_start=start or 0.0)
                if opts.ass_path:
                    render(plan, out_path, opts, verbose=not args.quiet)
            log(f"done in {time.time() - t1:.1f}s -> {out_path.resolve()}")
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            rc = 1
        finally:
            for f in workdir.glob("*"):
                try:
                    f.unlink()
                except OSError:
                    pass
            try:
                workdir.rmdir()
            except OSError:
                pass
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
