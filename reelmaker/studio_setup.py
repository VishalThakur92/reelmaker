"""Studio setup: turn a footage folder into a Studio project.

    create_project(name, footage, parent=None, music=None) -> project folder
    run_setup(project_dir, steps=None, progress=print, quick=False)
    run_song(project_dir, path, progress=print)

Steps, in order: scan (probe the footage), analyse (two 3 s windows per clip,
scene light), loops (270x480 preview loops), demos (transition demos), song
(beat grid, bar kinds, drops, presets, hits, pacing demos). Every step skips
work already done, so a re-run only fills the gaps. Progress goes to the
callback (one line of text) and to <data>/setup.json, which the Studio polls.

Footage is read-only: nothing is ever written into the footage folder. The
heavy work runs below normal priority, one ffmpeg at a time: the analysis and
the song analysis run in a worker process started with low priority (every
ffmpeg it starts inherits that), the encodes are started low directly.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import numpy as np

from . import ffutil, vfx

PROJECT = "project.json"
DATA = "studio"
SETUP = "setup.json"
SCAN = "scan.json"            # private: probe results and window scores
STEPS = ("scan", "analyse", "loops", "demos", "song")
NAME_RE = re.compile(r"\w[\w .\-]*")
WIN = 3.0                     # catalogue window length (s)
PAIR_LOSS = 0.1             # see pick_windows
MIN_CLIP = 1.0                # shorter clips are not catalogued
TRIP_GAP = 36 * 3600          # a gap this long starts a new trip
LOOP_W, LOOP_H, FPS = 270, 480, 30
ENC = ["-c:v", "libx264", "-crf", "26", "-preset", "veryfast", "-pix_fmt", "yuv420p",
       "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
       "-color_range", "tv", "-movflags", "+faststart"]
HEADS = ["cut", "flash", "glitch", "whip", "shutter", "dip"]
XFS = ["slideup", "slideleft", "smoothleft", "circleopen", "pixelize", "hblur", "radial",
       "squeezev", "vertopen", "diagtl", "fadewhite"]
PACES = {"every_beat": lambda k: 1, "every_2_beats": lambda k: 2, "every_bar": lambda k: 4,
         "mixed": lambda k: [2, 2, 1, 1, 2, 1, 1, 1, 1][k] if k < 9 else 1}
HL = 1.2                      # each shot's time on screen in a transition demo
XD = 0.25                     # xfade length in the demos
PACE_LEN = 8.0
AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".aac", ".flac"}

_run_lock = threading.Lock()  # one setup job at a time in this process


def default_parent() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home()) / "Documents" / "Reels"


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _posix(p: Path) -> str:
    return Path(p).resolve().as_posix()


def _inside(p: Path, folder: Path) -> bool:
    try:
        Path(p).resolve().relative_to(Path(folder).resolve())
        return True
    except ValueError:
        return False


# --------------------------------------------------------------------------
# small file helpers
# --------------------------------------------------------------------------

def _read_json(p: Path, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(p: Path, obj, indent=1) -> None:
    """Atomic: a reader (the server, a page) never sees half a file. Retried, as
    Windows refuses the rename while another thread has the target open."""
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, indent=indent, ensure_ascii=False), encoding="utf-8")
    for i in range(40):
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            if i == 39:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.05)


def _low() -> dict:
    """subprocess kwargs: below normal priority, no console window."""
    if os.name == "nt":
        return {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {"preexec_fn": lambda: os.nice(10)}


def _ffmpeg(args: list[str], out: Path) -> None:
    """Run one ffmpeg into out via a temp name, so a half-written file never
    looks finished (the steps skip outputs that exist)."""
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.stem + ".part" + out.suffix)
    cmd = [ffutil.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y", *args, str(tmp)]
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **_low())
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        tail = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-4:]
        raise ffutil.FFError(f"ffmpeg failed for {out.name}: " + " | ".join(tail))
    os.replace(tmp, out)


# --------------------------------------------------------------------------
# project
# --------------------------------------------------------------------------

def _videos(folder: Path) -> list[Path]:
    """Videos at the top level and one level of subfolders, in name order."""
    folder = Path(folder)
    out = []
    for p in ffutil.collect_media([str(folder)], ffutil.VIDEO_EXTS):
        rel = p.relative_to(folder)
        if len(rel.parts) <= 2 and not any(s.startswith(".") for s in rel.parts):
            out.append(p)
    return out


def create_project(name: str, footage, parent=None, music=None) -> Path:
    """Make the project folder, project.json, the data dir and the seed master.
    Raises ValueError with a message fit for the user."""
    name = (name or "").strip()
    if not NAME_RE.fullmatch(name) or ".." in name:
        raise ValueError(f"reel name {name!r} may only use letters, digits, spaces, '-', '_' and '.'")
    # Windows drops a trailing dot ('dots.' became folder 'dots') and keeps device names
    if name.endswith(".") or re.fullmatch(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", name, re.I):
        raise ValueError(f"reel name {name!r} cannot be a folder name on Windows: choose another name")
    if not footage or not Path(footage).expanduser().is_dir():
        raise ValueError(f"footage folder not found: {footage}")
    footage = Path(footage).expanduser().resolve()
    if not _videos(footage):
        raise ValueError(f"no videos in {footage} (or its subfolders)")
    parent = Path(parent).expanduser() if parent else default_parent()
    proj = (parent / name).resolve()
    if _inside(proj, footage):
        raise ValueError("the project folder can't be inside the footage folder: the footage is never written to")
    if proj.exists() and (not proj.is_dir() or any(proj.iterdir())):
        raise ValueError(f"project folder already exists and is not empty: {proj}")
    song = None
    if music:
        m = Path(music).expanduser()
        if not m.is_file():
            raise ValueError(f"song file not found: {music}")
        song = _posix(m)
    pid = uuid.uuid4().hex
    data = proj / DATA
    data.mkdir(parents=True, exist_ok=True)
    _write_json(proj / PROJECT, {"version": 1, "id": pid, "name": name, "footage": _posix(footage),
                                 "data": DATA, "created": _now()})
    _write_json(data / "master.json", {
        "version": 1, "project": pid, "source": _posix(footage),
        "shots": {"name": name, "source": _posix(footage), "style": "vlog", "comp_zoom": 1.0,
                  "punch": "off", "keep_audio": False, "shots": [],
                  "music": {"file": song, "start": 0, "fade_out": 0.3}}})
    _write_json(data / "clips.json", [])      # the picker reads it from the start (filled in as setup runs)
    _write_json(data / SETUP, {"state": "idle", "step": None, "done": 0, "total": 0,
                               "message": "not started", "started": None, "finished": None,
                               "error": None})
    return proj


def project_paths(project_dir) -> tuple[Path, Path, dict]:
    """(data dir, footage dir, project.json). Accepts a project folder, or a
    legacy data dir holding master.json (footage from master source)."""
    p = Path(project_dir).expanduser().resolve()
    pj = _read_json(p / PROJECT)
    if pj:
        data = p / (pj.get("data") or DATA)
        footage = pj.get("footage")
    elif (p / "master.json").exists():
        data, pj = p, {}
        m = _read_json(p / "master.json", {})
        footage = (m.get("shots") or {}).get("source") or m.get("source")
    else:
        raise ValueError(f"not a Studio project: {p} (no project.json)")
    if not footage or not Path(footage).is_dir():
        raise ValueError(f"footage folder not found: {footage}")
    footage = Path(footage).resolve()
    if _inside(data, footage):
        raise ValueError("the data folder is inside the footage folder; refusing to write there")
    return data, footage, pj


def _song_file(data: Path) -> str | None:
    m = _read_json(data / "master.json", {}) or {}
    return (((m.get("shots") or {}).get("music") or {}).get("file")
            or (m.get("music") or {}).get("file") or None)


# --------------------------------------------------------------------------
# progress
# --------------------------------------------------------------------------

class _Progress:
    """Mirrors the run into setup.json and the callback."""

    def __init__(self, data: Path, cb, steps, quick=False):
        self.path = data / SETUP
        self.cb = cb
        old = _read_json(self.path, {}) or {}
        self.s = {"state": "running", "steps": list(steps), "step": None, "done": 0, "total": 0,
                  "message": "starting", "started": _now(), "finished": None, "error": None,
                  "quick": bool(quick), "skipped": old.get("skipped", []),
                  "timings": old.get("timings", {}),
                  "pid": os.getpid()}       # who runs it: the Studio can tell a run that died from one in a terminal
        self._t = time.time()
        self.write()

    def write(self):
        try:
            _write_json(self.path, self.s)
        except OSError:
            pass

    def say(self, msg: str):
        self.s["message"] = msg
        self.write()
        if self.cb:
            try:
                self.cb(msg)
            except Exception:
                pass

    def step(self, name: str, total: int = 0, msg: str | None = None):
        self._t = time.time()
        self.s.update(step=name, done=0, total=total)
        self.say(msg or f"{name}...")

    def tick(self, done: int, msg: str | None = None):
        self.s["done"] = done
        if msg:
            self.say(msg)
        else:
            self.write()

    def end_step(self, name: str, msg: str):
        self.s["timings"][name] = round(time.time() - self._t, 1)
        self.s["done"] = self.s["total"]
        self.say(msg + f" ({self.s['timings'][name]:.1f} s)")

    def finish(self, error: str | None = None):
        self.s.update(state="error" if error else "done", finished=_now(), error=error)
        self.say(f"error: {error}" if error else "setup done")


# --------------------------------------------------------------------------
# 4.1 scan
# --------------------------------------------------------------------------

def _keys(files: list[str]) -> dict[str, str]:
    """Loop names come from the file stem; two files with one stem (subfolders,
    MOV and MP4) get the folder or a number added."""
    stems: dict[str, list[str]] = {}
    for f in files:
        stems.setdefault(Path(f).stem, []).append(f)
    out = {}
    for stem, fs in stems.items():
        if len(fs) == 1:
            out[fs[0]] = stem
            continue
        for i, f in enumerate(fs):
            par = re.sub(r"[^\w\-]+", "_", Path(f).parent.name) if "/" in f else ""
            out[f] = f"{stem}_{par}" if par else f"{stem}-{i + 1}"
        if len(set(out[f] for f in fs)) < len(fs):
            for i, f in enumerate(fs):
                out[f] = f"{stem}-{i + 1}"
    return out


def step_scan(data: Path, footage: Path, pr: _Progress) -> dict:
    from . import meta
    vids = _videos(footage)
    old = {f["file"]: f for f in (_read_json(data / SCAN, {}) or {}).get("files", [])}
    pr.step("scan", len(vids), f"scanning {len(vids)} video(s)")
    files, skipped = [], []
    for i, p in enumerate(vids, 1):
        rel = p.relative_to(footage).as_posix()
        st = p.stat()
        prev = old.get(rel)
        if prev and prev.get("size") == st.st_size and prev.get("mtime") == int(st.st_mtime):
            files.append(prev)
            pr.tick(i)
            continue
        try:
            info = ffutil.probe(p)
        except Exception as e:      # FFError or a malformed probe
            skipped.append({"file": rel, "reason": f"unreadable: {str(e).splitlines()[-1][:160]}"})
            pr.tick(i, f"skip {rel}: unreadable")
            continue
        if info.width == 0 or info.duration < MIN_CLIP:
            skipped.append({"file": rel, "reason": f"too short ({info.duration:.1f} s)"})
            pr.tick(i)
            continue
        try:
            t = float(meta.read_meta(p).capture_time or 0.0)
        except Exception:
            t = float(st.st_mtime)
        files.append({"file": rel, "size": st.st_size, "mtime": int(st.st_mtime),
                      "dur": round(info.duration, 3), "width": info.width, "height": info.height,
                      "vertical": bool(info.is_vertical), "hdr": bool(info.is_hdr),
                      "wide_sdr": bool(info.is_wide_sdr),
                      "lowres": min(info.width, info.height) < 720, "t": t})
        pr.tick(i, f"scanned {i}/{len(vids)}: {rel}")
    files.sort(key=lambda f: (f["t"], f["file"]))
    # trips: split where the gap between captures passes TRIP_GAP
    trip, n, last = [], 1, None
    for f in files:
        if last is not None and f["t"] - last > TRIP_GAP:
            n += 1
        trip.append(n)
        last = f["t"]
    for f, k in zip(files, trip):
        f["trip"] = f"T{k}" if n > 1 else ""
        f["when"] = time.strftime("%d%b %H:%M", time.localtime(f["t"])) if f["t"] > 0 else ""
    keys = _keys([f["file"] for f in files])
    for f in files:
        f["key"] = keys[f["file"]]
    scan = {"footage": _posix(footage), "scanned": _now(), "files": files, "skipped": skipped,
            "scores": (_read_json(data / SCAN, {}) or {}).get("scores", {})}
    _write_json(data / SCAN, scan)
    pr.s["skipped"] = skipped
    pr.end_step("scan", f"{len(files)} video(s), {len(skipped)} skipped")
    return scan


# --------------------------------------------------------------------------
# 4.2 analyse
# --------------------------------------------------------------------------

def pick_windows(a) -> list[list[float]]:
    """Up to two non-overlapping WIN-second windows by reelmaker's window score
    (analyze.candidates), as [start, end, score] in time order.

    The clip is scored as one take: phone clips are single takes, and motion
    (a splash, a pan) cut them into 0.5-1.6 s "shots" that left no 3 s window
    at all; a detected cut inside a window still costs it 0.25. Two windows
    when the best pair averages at most PAIR_LOSS below the best single one."""
    import dataclasses
    from . import analyze
    dur = float(a.info.duration)
    q = float(np.mean(a.quality)) if getattr(a.quality, "size", 0) else 0.0
    if dur < WIN + 0.2:
        return [[0.0, round(dur, 3), round(q, 4)]]
    cs = analyze.candidates(dataclasses.replace(a, shots=[(0.0, dur)]), min_len=WIN, max_len=WIN)
    if not cs:
        s = max(0.0, dur / 2 - WIN / 2)
        return [[round(s, 3), round(s + WIN, 3), round(q, 4)]]
    best = max(cs, key=lambda c: c.score)
    chosen = [best]
    pair = max(((x, y) for x in cs for y in cs if y.start >= x.end), default=None,
               key=lambda p: p[0].score + p[1].score)
    if pair and pair[0].score + pair[1].score >= 2 * best.score - 2 * PAIR_LOSS:
        chosen = list(pair)
    return [[round(c.start, 3), round(c.end, 3), round(float(c.score), 4)] for c in chosen]


def quick_windows(dur: float) -> list[list[float]]:
    """No analysis: windows centred at 1/3 and 2/3 of the clip."""
    if dur < WIN + 0.2:
        return [[0.0, round(dur, 3), 0.0]]
    if dur < 2 * WIN + 0.5:
        s = dur / 2 - WIN / 2
        return [[round(s, 3), round(s + WIN, 3), 0.0]]
    out = []
    for c in (dur / 3, 2 * dur / 3):
        s = min(max(0.0, c - WIN / 2), dur - WIN)
        out.append([round(s, 3), round(s + WIN, 3), 0.0])
    return out


def _analyse_one(p: Path) -> dict:
    """In the worker: the clip's analysis (reelmaker's cache, default options,
    so it is shared with command-line runs), its windows and light."""
    from . import analyze, cache
    a = cache.load(p, "")
    hit = a is not None
    if a is not None and not a.info.path.is_absolute():
        a.info.path = p
    if a is None:
        a = analyze.analyze_media(p)
        if a is None:
            return {"error": "too short or unreadable"}
        cache.save(p, a, "")
    return {"windows": pick_windows(a), "light": a.colour.label, "cached": hit}


def _worker_main() -> int:
    """python -m reelmaker.studio_setup _worker < request.json. Prints one
    '@@ {json}' line per result; anything else on stdout is ignored."""
    req = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if req.get("op") == "song":
        try:
            out = song_analysis(Path(req["path"]))
        except Exception as e:
            out = {"error": f"{type(e).__name__}: {e}"[:400]}
        sys.stdout.write("@@ " + json.dumps(out) + "\n")
        sys.stdout.flush()
        return 0
    for i, f in enumerate(req.get("files", [])):
        try:
            out = _analyse_one(Path(f))
        except Exception as e:
            out = {"error": f"{type(e).__name__}: {e}"[:400]}
        out["i"] = i
        sys.stdout.write("@@ " + json.dumps(out) + "\n")
        sys.stdout.flush()
    return 0


def _worker(req: dict, data: Path):
    """Start the low-priority worker and yield its results as they come."""
    log = open(data / "setup.log", "ab")
    try:
        proc = subprocess.Popen([sys.executable, "-m", "reelmaker.studio_setup", "_worker"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                                cwd=str(Path(__file__).resolve().parent.parent), **_low())
        proc.stdin.write(json.dumps(req).encode("utf-8"))
        proc.stdin.close()
        try:
            for line in proc.stdout:
                line = line.decode("utf-8", "replace").strip()
                if line.startswith("@@ "):
                    yield json.loads(line[3:])
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.wait()
    finally:
        log.close()
    if proc.returncode:
        raise RuntimeError(f"the analysis worker stopped (exit {proc.returncode}); see {data / 'setup.log'}")


def _entry(f: dict, k: int, w: list[float], light: str) -> dict:
    return {"id": 0, "file": f["file"], "clip": f"clips/{f['key']}_{k}.mp4",
            "start": w[0], "end": w[1], "dur": f["dur"], "hdr": f["hdr"], "vertical": f["vertical"],
            "lowres": f["lowres"], "light": light, "when": f["when"], "trip": f["trip"],
            "cat": "", "appeal": None, "subject": "", "issues": ""}


def step_analyse(data: Path, footage: Path, pr: _Progress, quick=False) -> list[dict]:
    scan = _read_json(data / SCAN) or step_scan(data, footage, pr)
    files = scan["files"]
    scores = scan.setdefault("scores", {})
    have = _read_json(data / "clips.json", []) or []
    done_files = {e.get("file") for e in have}
    todo = [f for f in files if f["file"] not in done_files]
    pr.step("analyse", len(files), f"analysing {len(todo)} clip(s)"
            + (f", {len(done_files)} already in the catalogue" if done_files else "")
            + (" (quick: no analysis)" if quick else ""))
    order = {f["file"]: i for i, f in enumerate(files)}
    new: dict[str, list[dict]] = {}
    next_id = max([e.get("id", 0) for e in have] + [0]) + 1

    def publish():
        # existing entries keep their ids (picks refer to them); new ones are
        # numbered on after them, in time order
        nonlocal next_id
        for fname in sorted(new, key=order.get):
            for e in new[fname]:
                if not e["id"]:
                    e["id"] = next_id
                    next_id += 1
        allv = have + [e for es in new.values() for e in es]
        allv.sort(key=lambda e: (order.get(e["file"], 1 << 30), e["start"]))
        _write_json(data / "clips.json", allv)

    skipped = pr.s.setdefault("skipped", [])
    ndone = len(files) - len(todo)
    if quick:
        results = ({"i": i, "windows": quick_windows(f["dur"]), "light": ""} for i, f in enumerate(todo))
    else:
        results = _worker({"op": "clips", "files": [str(footage / f["file"]) for f in todo]}, data) \
            if todo else iter(())
    for r in results:
        f = todo[r["i"]]
        ndone += 1
        if r.get("error"):
            skipped.append({"file": f["file"], "reason": r["error"]})
            pr.tick(ndone, f"skip {f['file']}: {r['error']}")
            continue
        es = []
        for k, w in enumerate(r["windows"]):
            es.append(_entry(f, k, w, r.get("light") or ""))
            scores[es[-1]["clip"]] = w[2]
        new[f["file"]] = es
        publish()       # progressive: the picker shows clips as they come
        pr.tick(ndone, f"analysed {ndone}/{len(files)}: {f['file']}"
                + (" (cached)" if r.get("cached") else ""))
    if not new and not (data / "clips.json").exists():
        _write_json(data / "clips.json", [])
    elif new:
        publish()
    _write_json(data / SCAN, scan)
    out = _read_json(data / "clips.json", [])
    pr.end_step("analyse", f"{len(out)} window(s) from {len({e['file'] for e in out})} clip(s)")
    return out


# --------------------------------------------------------------------------
# 4.3 loops
# --------------------------------------------------------------------------

def _loop_filters(hdr: bool, wide: bool, info=None) -> str:
    # fps and the downscale first: tone mapping a 4K frame per output frame is
    # most of the work, and the analysis already tone maps after its downscale.
    chain = [f"fps={FPS}", f"scale={LOOP_W}:{LOOP_H}:force_original_aspect_ratio=increase:flags=bicubic",
             f"crop={LOOP_W}:{LOOP_H}", "setsar=1"]
    if hdr:
        chain += vfx.tonemap_filters("hable")
    elif wide:
        chain += vfx.gamut_filters(info)
    chain.append("format=yuv420p")
    return ",".join(chain)


def make_loop(src: Path, start: float, end: float, out: Path, hdr: bool, wide: bool = False) -> None:
    # -t alone gave 89 frames for 3.0 s of 29.97 fps footage: count frames instead
    _ffmpeg(["-ss", f"{start:.3f}", "-i", str(src), "-t", f"{end - start + 0.2:.3f}", "-an", "-sn", "-dn",
             "-map_metadata", "-1", "-vf", _loop_filters(hdr, wide, ffutil.probe(src) if wide else None),
             "-frames:v", str(max(1, round((end - start) * FPS))), *ENC], out)


def step_loops(data: Path, footage: Path, pr: _Progress) -> int:
    clips = _read_json(data / "clips.json", []) or []
    wide = {f["file"]: f.get("wide_sdr", False) for f in (_read_json(data / SCAN, {}) or {}).get("files", [])}
    todo = [e for e in clips if not (data / e["clip"]).exists()]
    pr.step("loops", len(clips), f"making {len(todo)} preview loop(s)"
            + (f", {len(clips) - len(todo)} already made" if len(todo) < len(clips) else ""))
    n, made = len(clips) - len(todo), 0
    for e in todo:
        n += 1
        src = footage / e["file"]
        if not src.exists():
            pr.tick(n, f"skip {e['clip']}: {e['file']} is missing")
            continue
        try:
            make_loop(src, e["start"], e["end"], data / e["clip"], e["hdr"], wide.get(e["file"], False))
            made += 1
            pr.tick(n, f"loop {n}/{len(clips)}: {e['clip']}")
        except ffutil.FFError as err:
            pr.s.setdefault("skipped", []).append({"file": e["file"], "reason": f"loop failed: {err}"[:300]})
            pr.tick(n, f"loop failed: {e['clip']}")
    pr.end_step("loops", f"{made} loop(s) made")
    return made


# --------------------------------------------------------------------------
# 4.4 demos (method of malare/make_fx_demos.py)
# --------------------------------------------------------------------------

def _ranked_loops(data: Path, min_len: float = 0.0) -> list[dict]:
    """Loops that exist, best first: vertical, then the analysis score, then length."""
    scores = (_read_json(data / SCAN, {}) or {}).get("scores", {})
    clips = [e for e in (_read_json(data / "clips.json", []) or [])
             if (data / e["clip"]).exists() and e["end"] - e["start"] >= min_len]
    return sorted(clips, key=lambda e: (not e["vertical"], -scores.get(e["clip"], 0.0),
                                        -(e["end"] - e["start"]), e["id"]))


def demo_pair(data: Path) -> tuple[dict, dict] | None:
    """Two good loops from different files (prefer vertical, long enough)."""
    for min_len in (2.9, 2.4, 1.6):
        r = _ranked_loops(data, min_len)
        if not r:
            continue
        a = r[0]
        b = next((e for e in r[1:] if e["file"] != a["file"]), None) or (r[1] if len(r) > 1 else a)
        return a, b
    return None


def _beat(data: Path) -> float:
    s = _read_json(data / "audio" / "song.json", {}) or {}
    bpm = (s.get("grid") or {}).get("bpm")
    return 60.0 / bpm if bpm else 0.5


def demo_jobs(A: Path, B: Path, beat: float) -> list[tuple[str, list[str]]]:
    jobs = []
    for h in HEADS:
        hf = ",".join(vfx.head_filters(h, fps=FPS, scale=LOOP_W / 1080)) or "null"
        fc = (f"[0:v]trim=0.6:{0.6 + HL},setpts=PTS-STARTPTS[a];[1:v]trim=0.3:{0.3 + HL},setpts=PTS-STARTPTS,{hf}[b];"
              f"[a][b]concat=n=2:v=1:a=0,fps={FPS}[v]")
        jobs.append((f"head_{h}.mp4", ["-i", str(A), "-i", str(B), "-filter_complex", fc, "-map", "[v]", "-an", *ENC]))
    for x in XFS:
        fc = (f"[0:v]trim=0.6:{0.6 + HL + XD / 2},setpts=PTS-STARTPTS,fps={FPS},settb=1/{FPS}[a];"
              f"[1:v]trim={0.3 - XD / 2}:{0.3 + HL},setpts=PTS-STARTPTS,fps={FPS},settb=1/{FPS}[b];"
              f"[a][b]xfade=transition={vfx.XFADE[x]}:duration={XD}:offset={HL - XD / 2:.3f}[v]")
        jobs.append((f"xf_{x}.mp4", ["-i", str(A), "-i", str(B), "-filter_complex", fc, "-map", "[v]", "-an", *ENC]))
    punch = (f"scale=w='{LOOP_W}*(1+0.09*exp(-mod(t,{beat:.5f})*14))':h='{LOOP_H}*(1+0.09*exp(-mod(t,{beat:.5f})*14))'"
             f":eval=frame,crop={LOOP_W}:{LOOP_H}")
    jobs.append(("mo_punch.mp4", ["-i", str(B), "-vf", f"trim=0:2.4,setpts=PTS-STARTPTS,{punch},fps={FPS}", "-an", *ENC]))
    ramp = "setpts='if(lt(T,0.9),T/2.2,if(lt(T,1.5),0.409+(T-0.9)/0.4,1.909+(T-1.5)/2.2))/TB'"
    jobs.append(("mo_ramp.mp4", ["-i", str(A), "-vf", f"{ramp},fps={FPS},trim=0:2.6", "-an", *ENC]))
    return jobs


def step_demos(data: Path, pr: _Progress) -> int:
    fx = data / "fx"
    pair = demo_pair(data)
    if pair is None:
        pr.step("demos", 0)
        pr.end_step("demos", "no loops yet: demos skipped")
        return 0
    a, b = pair
    jobs = demo_jobs(data / a["clip"], data / b["clip"], _beat(data))
    todo = [(n, args) for n, args in jobs if not (fx / n).exists()]
    pr.step("demos", len(jobs), f"making {len(todo)} transition demo(s) from {a['clip']} and {b['clip']}")
    k, made = len(jobs) - len(todo), 0
    for name, args in todo:
        k += 1
        try:
            _ffmpeg(args, fx / name)
            made += 1
            pr.tick(k, f"demo {k}/{len(jobs)}: {name}")
        except ffutil.FFError as err:
            pr.s.setdefault("skipped", []).append({"file": f"fx/{name}", "reason": str(err)[:300]})
            pr.tick(k, f"demo failed: {name}")
    if made:
        _write_json(fx / "demos.json", {"a": a["clip"], "b": b["clip"], "made": _now()})
    pr.end_step("demos", f"{made} demo(s) made")
    return made


# --------------------------------------------------------------------------
# 4.5 song (methods of malare/map_song.py and make_storyboard.py)
# --------------------------------------------------------------------------

def _band_db(x: np.ndarray, sr: int, lo: float, hi: float) -> float:
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / sr)
    v = float(np.sqrt(np.mean(np.abs(X[(f >= lo) & (f < hi)]) ** 2)) / len(x) ** 0.5 + 1e-9)
    return 20 * np.log10(v)


def bar_kinds(low: np.ndarray) -> tuple[list[str], list[int]]:
    """make_storyboard.py's rule on the per-bar bass level, with its fixed dB
    thresholds (5, 1, -3 on 'En Malare', whose loud bars sit at 7.5 dB, the
    90th percentile) made relative to the song's own loud level."""
    n = len(low)
    if n == 0:
        return [], []
    ref = float(np.percentile(low, 90))
    hit, quiet, dip = ref - 2.5, ref - 6.5, ref - 10.5
    drops = [i for i in range(4, n) if low[i] >= hit and low[i - 1] < hit and low[i - 4:i].min() <= dip]
    return _kinds(low, drops, quiet, dip), drops


def _kinds(low, drops, quiet, dip) -> list[str]:
    out = []
    ds = set(drops)
    for i, v in enumerate(low):
        if i in ds:
            out.append("drop")
        elif i + 1 in ds and v > dip:
            out.append("build")
        elif v < quiet:
            out.append("quiet")
        else:
            out.append("groove")
    return out


def song_presets(drops: list[int], kind: list[str], bar: float, n: int) -> list[dict]:
    """Up to three sections: ~24 s starting 6 bars before each drop (and ~30 s,
    8 bars before, for the first), or from the first strong bar if none."""
    out: list[dict] = []

    def add(start: int, secs: float, drop: int | None):
        bars = max(4, int(round(secs / bar)))
        if n < bars:
            start, bars = 0, n
        start = max(0, min(start, n - bars))
        if bars <= 0 or any(p["start"] == start and p["bars"] == bars for p in out):
            return
        lab = f"{bars * bar:.0f} s"
        if drop is not None:
            lab += f", drop at {(drop - start) * bar:.0f} s"
        out.append({"label": lab, "start": int(start), "bars": int(bars)})

    for j, d in enumerate(drops):
        if len(out) >= 3:
            break
        add(d - 6, 24, d)
        if j == 0 and len(out) < 3:
            add(d - 8, 30, d)
    if not out:
        s = next((i for i, k in enumerate(kind) if k != "quiet"), 0)
        add(s, 24, None)
        add(s, 30, None)
    return out[:3]


def song_analysis(path: Path) -> dict:
    """Beat grid, per-bar bands and kinds, drops, presets and the hit envelope."""
    from . import beats, motion
    g = beats.analyze_music(path)
    db = [float(x) for x in g.downbeats]
    sr = 11025
    pcm = ffutil.pcm_mono(path, sample_rate=sr)
    rows = []
    for a, b in zip(db, db[1:]):
        seg = pcm[int(a * sr):int(b * sr)]
        if seg.size < 64:
            rows.append((a, -90.0, -90.0, -90.0, -90.0))
            continue
        rms = 20 * np.log10(np.sqrt(np.mean(seg.astype(np.float64) ** 2)) + 1e-9)
        rows.append((a, rms, _band_db(seg, sr, 30, 150), _band_db(seg, sr, 150, 2000), _band_db(seg, sr, 2000, 5500)))
    r = np.array(rows) if rows else np.zeros((0, 5))
    low = r[:, 2] if len(r) else np.zeros(0)
    kind, drops = bar_kinds(low)
    method = "bass"
    if not drops and len(low):
        # no bass drop: reelmaker's loudness-and-attack drops, as bar indices
        md = motion.drops(g)
        drops = sorted({int(np.argmin(np.abs(np.array(db[:len(low)]) - t))) for t in md})
        if drops:
            ref = float(np.percentile(low, 90))
            kind = _kinds(low, drops, ref - 6.5, ref - 10.5)
            method = "loudness"
    bar = 240.0 / g.bpm if g.bpm else 2.0
    presets = song_presets(drops, kind, bar, len(low))
    grid = {"beats": [round(float(x), 4) for x in g.beats], "downbeats": [round(x, 4) for x in db],
            "bpm": round(float(g.bpm), 4), "duration": round(float(g.duration), 3)}
    hits = {"t0": round(float(g.env_times[0]), 5) if g.env_times.size else 0.0,
            "step": 1.0 / beats.FPS, "v": [round(float(x), 4) for x in g.onset_env]}
    return {"bar": round(bar, 5), "grid": grid, "kind": kind, "drops": drops, "drop_method": method,
            "presets": presets, "duration": grid["duration"],
            "low": [round(float(x), 1) for x in low], "times": [round(float(x), 3) for x in r[:, 0]] if len(r) else [],
            "bands": [[round(float(x), 1) for x in row[1:]] for row in r], "_hits": hits}


def _pace_jobs(data: Path, song: dict, audio: Path) -> list[tuple[str, list[str]]]:
    grid = song["grid"]
    beats_t = np.array(grid["beats"])
    p0 = song["presets"][0] if song.get("presets") else {"start": 0}
    t0 = grid["downbeats"][p0["start"]] if grid["downbeats"] else 0.0
    j0 = int(np.argmin(np.abs(beats_t - t0))) if beats_t.size else 0
    beat = 60.0 / grid["bpm"] if grid.get("bpm") else 0.5
    loops = _ranked_loops(data, 1.0)
    # one of each file first, then second windows
    seen, road, rest = set(), [], []
    for e in loops:
        (rest if e["file"] in seen else road).append(e)
        seen.add(e["file"])
    road += rest
    if not road:
        return []

    def bt(k: int) -> float:    # time of beat j0+k, extrapolated past the grid's end
        j = j0 + k
        return float(beats_t[j]) if j < beats_t.size else float(beats_t[-1] + (j - beats_t.size + 1) * beat) \
            if beats_t.size else t0 + k * beat

    jobs = []
    for name, per in PACES.items():
        cuts, k, i = [], 0, 0
        while True:
            a, b = bt(k) - t0, bt(k + per(i)) - t0
            if a >= PACE_LEN - 1e-6:
                break
            cuts.append((a, min(b, PACE_LEN)))
            k += per(i)
            i += 1
        ins, fc, parts = [], [], []
        for n, (a, b) in enumerate(cuts):
            e = road[n % len(road)]
            ins += ["-i", str(data / e["clip"])]
            nf = round(b * FPS) - round(a * FPS)       # frame exact: cut k lands on frame round(t_k*fps)
            off = min(0.4, max(0.0, (e["end"] - e["start"]) - nf / FPS))
            fc.append(f"[{n}:v]trim=start={off:.3f},setpts=PTS-STARTPTS,fps={FPS},tpad=stop_mode=clone:stop_duration=4,"
                      f"trim=end_frame={nf},settb=1/{FPS}[s{n}]")
            parts.append(f"[s{n}]")
        m = len(cuts)
        fc.append("".join(parts) + f"concat=n={m}:v=1:a=0[v]")
        fc.append(f"[{m}:a]atrim=0:{PACE_LEN},asetpts=PTS-STARTPTS,afade=t=out:st={PACE_LEN - 0.3}:d=0.3,"
                  f"loudnorm=I=-14:TP=-1.5,aresample=44100[a]")
        jobs.append((f"pace_{name}.mp4", [*ins, "-ss", f"{t0:.3f}", "-t", f"{PACE_LEN + 0.5}", "-i", str(audio),
                                          "-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]",
                                          *ENC, "-c:a", "aac", "-b:a", "160k"]))
    return jobs


def _set_master_song(data: Path, path: str, stem: str) -> None:
    from . import studio
    m = studio.load_master(data)
    sh = dict(m.get("shots") or {})
    if sh:
        mu = dict(sh.get("music") or {})
        if mu.get("file") != path:
            mu["file"] = path
            mu.setdefault("start", 0)
            mu.setdefault("fade_out", 0.3)
            sh["music"] = mu
            st = sh.get("state")
            if isinstance(st, dict) and isinstance(st.get("shots_state"), str):
                try:
                    ss = json.loads(st["shots_state"])
                    if isinstance(ss, dict) and isinstance(ss.get("music"), dict):
                        ss["music"]["file"] = path
                        sh["state"] = dict(st, shots_state=json.dumps(ss))
                except ValueError:
                    pass
            for k in ("saved", "rev"):
                sh.pop(k, None)
            studio.save_section(data, "shots", sh)
    mus = dict(m.get("music") or {})
    if mus.get("file") != path or mus.get("song") != stem:
        mus.update(file=path, song=stem)
        for k in ("saved", "rev"):
            mus.pop(k, None)
        studio.save_section(data, "music", mus)


def _song_steps(data: Path, path: Path, pr: _Progress) -> dict:
    path = Path(path).expanduser()
    if not path.is_file():
        raise ValueError(f"song file not found: {path}")
    fpath = _posix(path)
    st = path.stat()
    src = {"size": st.st_size, "mtime": int(st.st_mtime)}
    adir = data / "audio"
    old = _read_json(adir / "song.json", {}) or {}
    same = old.get("file") == fpath and old.get("src") == src
    pr.step("song", 4, f"song: {path.name}")
    full = adir / "full.mp3"
    if not same or not full.exists():
        _ffmpeg(["-i", str(path), "-vn", "-sn", "-map_metadata", "-1", "-ac", "2", "-ar", "44100",
                 "-c:a", "libmp3lame", "-b:a", "160k"], full)
    pr.tick(1, "song: audio/full.mp3 ready; analysing the beat")
    if same and (adir / "hits.json").exists() and old.get("grid"):
        song = old
    else:
        res = (list(_worker({"op": "song", "path": str(path)}, data)) or [None])[0]
        if not res or res.get("error"):
            raise RuntimeError(f"song analysis failed: {(res or {}).get('error', 'no result')}")
        hits = res.pop("_hits")
        _write_json(adir / "hits.json", hits, indent=None)
        song = {"song": path.stem, "file": fpath, "audio": "audio/full.mp3", **res, "src": src,
                "made": _now()}
        _write_json(adir / "song.json", song, indent=None)
    pr.tick(2, f"song: {song['grid']['bpm']:.1f} BPM, {len(song['kind'])} bars, drops at bars {song['drops']}")
    # pacing demos (redone when the song or its first preset changes)
    fx = data / "fx"
    key = {"file": fpath, "start": (song.get("presets") or [{"start": 0}])[0]["start"], "bpm": song["grid"]["bpm"]}
    jobs = _pace_jobs(data, song, full)
    fresh = (_read_json(fx / "pace.json", {}) or {}) == key and all((fx / n).exists() for n, _ in jobs)
    if not jobs:
        pr.tick(3, "song: no loops yet, pacing demos skipped")
    elif not fresh:
        for i, (name, args) in enumerate(jobs, 1):
            _ffmpeg(args, fx / name)
            pr.tick(3, f"song: pacing demo {i}/{len(jobs)}")
        _write_json(fx / "pace.json", key)
    _set_master_song(data, fpath, path.stem)
    pr.end_step("song", f"song ready: {path.name}")
    return song


def run_song(project_dir, path, progress=print) -> dict:
    """Use `path` as the reel's song: audio/full.mp3, song.json, hits.json,
    pacing demos, master music.file. The song file itself is only read."""
    data, footage, _ = project_paths(project_dir)
    with _run_lock:
        pr = _Progress(data, progress, ["song"])
        try:
            song = _song_steps(data, Path(path), pr)
        except Exception as e:
            pr.finish(str(e) or type(e).__name__)
            raise
        pr.finish()
        return song


def run_setup(project_dir, steps=None, progress=print, quick: bool = False) -> dict:
    """Run the setup steps in order (all by default; song only if a song is set).
    Returns the final setup.json state."""
    data, footage, _ = project_paths(project_dir)
    if steps is None:
        steps = list(STEPS)
    elif isinstance(steps, str):
        steps = [s.strip() for s in steps.split(",") if s.strip()]
    bad = [s for s in steps if s not in STEPS]
    if bad:
        raise ValueError(f"unknown setup step(s) {bad}; steps are {', '.join(STEPS)}")
    steps = [s for s in STEPS if s in steps]
    with _run_lock:
        pr = _Progress(data, progress, steps, quick)
        try:
            for s in steps:
                if s == "scan":
                    step_scan(data, footage, pr)
                elif s == "analyse":
                    step_analyse(data, footage, pr, quick=quick)
                elif s == "loops":
                    step_loops(data, footage, pr)
                elif s == "demos":
                    step_demos(data, pr)
                elif s == "song":
                    song = _song_file(data)
                    if song:
                        _song_steps(data, Path(song), pr)
                    else:
                        pr.say("no song chosen yet: song step skipped")
        except Exception as e:
            pr.finish(str(e) or type(e).__name__)
            raise
        pr.finish()
        return pr.s


def main(argv=None) -> int:
    import argparse
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_worker"]:
        return _worker_main()
    ap = argparse.ArgumentParser(prog="reelmaker.studio_setup", description="set up a Studio project")
    ap.add_argument("project", type=Path, help="the project folder")
    ap.add_argument("--steps", help=f"comma-separated, from {','.join(STEPS)} (default all)")
    ap.add_argument("--quick", action="store_true", help="no analysis: windows at 1/3 and 2/3")
    ap.add_argument("--song", type=Path, help="use this song (runs the song step)")
    a = ap.parse_args(argv)
    try:
        if a.song:
            run_song(a.project, a.song)
        if a.steps or not a.song:
            run_setup(a.project, a.steps, quick=a.quick)
    except (ValueError, RuntimeError, ffutil.FFError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
