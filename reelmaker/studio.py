"""Studio: serve a project's browser consoles and keep one master file.

    python -m reelmaker.studio serve <project/picker>   # open the consoles
    python -m reelmaker.studio build <master.json>      # render what the master describes

The consoles (clip picker, music and storyboard, transitions, shot console) are
static pages in the project's picker folder. Each has a Save button that posts
its own section to /api/master; the server merges it into master.json next to
the pages and keeps a timestamped copy of the previous version in history/.

`build` turns the master's shot list into a --shots file and runs reelmaker
with the master's music settings, so a saved master is enough to rebuild a reel.
"""
from __future__ import annotations

import argparse
import atexit
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

MASTER = "master.json"
SECTIONS = ("picks", "music", "transitions", "shots", "post")


# One lock for every read and write of master.json. The server handles requests on
# threads: without it, parallel saves lost sections, shared one temp file (which once
# left master.json unreadable, so no later save could succeed), and a save could fail
# with "Access is denied" while another thread was reading the file (Windows).
_master_lock = threading.RLock()


def load_master(root: Path) -> dict:
    p = root / MASTER
    with _master_lock:
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    return {"version": 1}


HISTORY_KEEP = 500        # newest copies kept in history/ (about 30 KB each)


def _history_copy(root: Path, p: Path) -> Path:
    """Keep the version being replaced. Names are unique and sort in save order, so
    several saves within one second (a multi-section Save, or a save plus the automatic
    reel fix) each keep theirs."""
    hist = root / "history"
    hist.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dst = hist / f"master_{stamp}.json"
    n = 1
    while dst.exists():
        n += 1
        dst = hist / f"master_{stamp}_{n:03d}.json"
    shutil.copy2(p, dst)
    return dst


def _prune_history(root: Path) -> None:
    """Keep the newest HISTORY_KEEP copies, by name: names carry the save time and
    sort in save order, while file times follow the copied master (copy2), which
    may be old. Run only after a save has succeeded."""
    names = sorted((root / "history").glob("master_*.json"), key=lambda f: f.name)
    for f in names[:-HISTORY_KEEP]:
        try:
            f.unlink()
        except OSError:
            pass


def _replace(src: Path, dst: Path) -> None:
    """os.replace, retried briefly: on Windows another program (an editor, a sync
    client, a virus scanner) holding master.json open makes it fail for a moment."""
    for i in range(40):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == 39:
                raise
            time.sleep(0.05)


def reel_name(sh: dict) -> str:
    """The reel's name, which becomes file and folder names: never a path."""
    name = sh.get("name") or "studio"
    if not isinstance(name, str) or not re.fullmatch(r"\w[\w .\-]*", name) or ".." in name or name != name.strip():
        raise SystemExit(f"reel name {name!r} may only use letters, digits, spaces, '-', '_' and '.'")
    return name


def _picks_state(m: dict) -> dict:
    """The picker's marks {clip id: 'love'|'ok'|...}; {} if missing or malformed."""
    try:
        st = json.loads(((m.get("picks") or {}).get("state") or {}).get("picks") or "{}")
    except (ValueError, TypeError, AttributeError):
        return {}
    return st if isinstance(st, dict) else {}


def _check_payload(section: str, payload) -> None:
    if not isinstance(payload, dict) or not payload:
        raise ValueError(f"the {section} section must be a non-empty JSON object")
    state = payload.get("state")
    if state is not None and not isinstance(state, dict):
        raise ValueError(f"{section}.state must be an object")
    if section == "picks" and state and state.get("picks") is not None:
        try:
            ok = isinstance(state["picks"], str) and isinstance(json.loads(state["picks"]), dict)
        except ValueError:
            ok = False
        if not ok:
            raise ValueError("picks.state.picks must be a JSON object in a string")
    if section == "post":
        if state and state.get("post_state") is not None:
            try:
                ok = isinstance(state["post_state"], str) and isinstance(json.loads(state["post_state"]), dict)
            except ValueError:
                ok = False
            if not ok:
                raise ValueError("post.state.post_state must be a JSON object in a string")
        hook = payload.get("hook")
        if hook is not None:
            if not isinstance(hook, dict) or not isinstance(hook.get("text", ""), str):
                raise ValueError("post.hook must be {on, text, dur}")
            if len(hook.get("text", "")) > 120:
                raise ValueError("the hook text is too long for the screen (120 characters at most)")
    if section == "shots":
        if payload.get("shots") is not None and not (isinstance(payload["shots"], list)
                                                     and all(isinstance(s, dict) and s.get("file") for s in payload["shots"])):
            raise ValueError("shots.shots must be a list of shots, each with a file")
        num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        for i, s in enumerate(payload.get("shots") or [], 1):
            if not (num(s.get("in")) and s["in"] >= 0 and num(s.get("dur")) and s["dur"] > 0):
                raise ValueError(f"shot {i}: 'in' and 'dur' must be numbers (in >= 0, dur > 0)")
            if s.get("speed") is not None and not (num(s["speed"]) and s["speed"] > 0):
                raise ValueError(f"shot {i}: speed must be a number above 0")
        try:
            reel_name(payload)
        except SystemExit as e:
            raise ValueError(str(e))


def save_section(root: Path, section: str, payload: dict) -> dict:
    if section not in SECTIONS:
        raise ValueError(f"unknown section {section!r}")
    _check_payload(section, payload)      # before the history copy: a rejected save leaves no trace
    with _master_lock:
        master = load_master(root)
        p = root / MASTER
        backup = _history_copy(root, p) if p.exists() else None
        payload = dict(payload)
        payload["saved"] = time.strftime("%Y-%m-%d %H:%M:%S")
        # A unique id per save. "saved" is to the second, so the automatic reel fix that
        # follows a save in the same second looked unchanged to the consoles.
        payload["rev"] = f"{time.time_ns():x}"
        master[section] = payload
        master["updated"] = payload["saved"]
        fd, tmp = tempfile.mkstemp(prefix="master_", suffix=".tmp", dir=str(root))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(master, indent=1, ensure_ascii=False))
            _replace(Path(tmp), p)
            _prune_history(root)
        except BaseException:
            for f in (tmp, backup):          # a failed save changes nothing, history included
                try:
                    if f:
                        os.unlink(f)
                except OSError:
                    pass
            raise
        return master


def picked_clips(root: Path) -> list[dict]:
    """The clips marked Love or Maybe in the picker, one entry per file, from the
    picker's catalogue (clips.json). Every console's clip list comes from here, so
    a change of picks reaches all of them."""
    cat = root / "clips.json"
    if not cat.exists():
        return []
    items = json.loads(cat.read_text(encoding="utf-8"))
    m = load_master(root)
    st = _picks_state(m)
    by_file: dict[str, dict] = {}
    for it in items:
        mark = st.get(str(it["id"]))
        if mark not in ("love", "ok"):
            continue
        f = it["file"]
        d = by_file.setdefault(f, dict(file=f, proxy="proxy/" + f.rsplit(".", 1)[0] + ".mp4", dur=it["dur"],
                                       vertical=it["vertical"], hdr=it.get("hdr", False), light=it.get("light", ""),
                                       subject=it.get("subject", ""), ids=[], windows=[], previews=[], love=False))
        d["ids"].append(it["id"]); d["windows"].append([it["start"], it["end"]]); d["previews"].append(it.get("clip"))
        d["love"] = d["love"] or mark == "love"
    return sorted(by_file.values(), key=lambda d: (not d["love"], d["ids"][0]))


_proxy_lock = threading.Lock()
# stem -> (source path, size, mtime, reason) of a proxy that could not be made, so a
# bad clip is not re-run through ffmpeg on every request; a changed source retries
_proxy_failed: dict[str, tuple] = {}


def _footage_dir(root: Path) -> Path | None:
    """The project's footage folder: the shot list's, else the master's top level,
    else the newest saved copy that names one (so proxies still work while the
    master has no shot list)."""
    m = load_master(root)
    src = (m.get("shots") or {}).get("source") or m.get("source")
    if not src:
        for h in sorted((root / "history").glob("master_*.json"), key=lambda f: f.name, reverse=True):
            try:
                hm = json.loads(h.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            src = (hm.get("shots") or {}).get("source") or hm.get("source")
            if src:
                break
    return Path(src) if src else None


def proxy_error(stem: str) -> str | None:
    """Why the proxy for this clip could not be made, if it failed."""
    f = _proxy_failed.get(stem)
    return f[3] if f else None


def make_proxy(root: Path, stem: str) -> Path | None:
    """A light H.264 copy of a source clip for the browser, made the first time it is asked for."""
    out = root / "proxy" / f"{stem}.mp4"
    if out.exists():
        return out
    src_dir = _footage_dir(root)
    # by name, not glob: names such as 'IMG_1 (1)' or 'a[1]' are not patterns
    cands = [p for p in src_dir.iterdir() if p.stem == stem and p.is_file()] if src_dir and src_dir.is_dir() else []
    if not cands:
        _proxy_failed[stem] = (None, 0, 0, "no source clip for " + stem
                               + ("" if src_dir else " (the master names no footage folder)"))
        return None
    st = cands[0].stat()
    sig = (str(cands[0]), st.st_size, st.st_mtime)
    if _proxy_failed.get(stem, (None,))[:3] == sig:
        return None
    cat = root / "clips.json"
    meta = None
    if cat.exists():
        try:
            meta = next((i for i in json.loads(cat.read_text(encoding="utf-8")) if i.get("file") == cands[0].name), None)
        except (OSError, ValueError):
            meta = None
    from . import vfx
    if meta is not None:
        hdr = bool(meta.get("hdr"))
    else:                                   # not in the catalogue: ask the file
        from . import ffutil
        try:
            hdr = ffutil.probe(cands[0]).is_hdr
        except Exception:
            hdr = False
    # short side 540 and the picture's own aspect (ffmpeg has already applied the display rotation)
    vf = (vfx.tonemap_filters("hable") if hdr else []) + \
         ["scale='if(gt(iw,ih),-2,540)':'if(gt(iw,ih),540,-2)'", "fps=30", "format=yuv420p"]
    out.parent.mkdir(exist_ok=True)
    tmp = out.with_suffix(".part.mp4")
    with _proxy_lock:
        if out.exists():
            return out
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(cands[0]), "-an", "-vf", ",".join(vf),
                            "-c:v", "libx264", "-crf", "27", "-preset", "veryfast", "-g", "10",
                            "-movflags", "+faststart", str(tmp)], capture_output=True)
        if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
            tmp.unlink(missing_ok=True)
            why = (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["ffmpeg failed"])[-1]
            _proxy_failed[stem] = sig + (f"could not prepare {cands[0].name}: {why[:200]}",)
            print(f"proxy {cands[0].name}: {why}", file=sys.stderr)
            return None
        os.replace(tmp, out)
    _proxy_failed.pop(stem, None)
    return out


def reconcile_reel(root: Path) -> list[str]:
    """Keep the reel to clips that are still picked.

    A shot whose clip has been un-picked gets a picked clip that the reel does not
    use yet - loved ones first, then the same kind of scene and orientation - with
    the shot's timing, transition and ramp kept. Returns what changed, in words."""
    with _master_lock:                    # the check and the save must see the same master
        return _reconcile_reel(root)


def _reconcile_reel(root: Path) -> list[str]:
    m = load_master(root)
    sh = m.get("shots")
    cat_p = root / "clips.json"
    if not sh or not sh.get("shots") or not cat_p.exists():
        return []
    cat = json.loads(cat_p.read_text(encoding="utf-8"))
    st = _picks_state(m)
    picked = [i for i in cat if st.get(str(i["id"])) in ("love", "ok")]
    pfiles = {i["file"] for i in picked}
    shots = sh["shots"]
    if not pfiles:                                    # the reel is kept, but say so
        gone = sorted({x["file"] for x in shots})
        return [f"no clips are picked now; the reel still uses {len(gone)} clip{'s' if len(gone) != 1 else ''} "
                "that are no longer picked"] if gone else []
    by_file = {i["file"]: i for i in cat}
    used = {x["file"] for x in shots}
    changes = []
    for n, x in enumerate(shots, 1):
        if x["file"] in pfiles:
            continue
        old = by_file.get(x["file"], {})
        span = float(x["dur"]) * float(x.get("speed") or 1)
        # a ramp's source span moves with its hit, so leave it some room
        need = span * (1.5 if x.get("ramp") else 1.0) + 0.1
        free = [i for i in picked if i["file"] not in used]
        if not free:
            changes.append(f"shot {n}: {x['file']} is no longer picked, but every picked clip is already in the reel")
            continue
        fit = [i for i in free if float(i.get("dur") or 0) >= need]
        if not fit:
            changes.append(f"shot {n}: {x['file']} is no longer picked, but no unused picked clip is long enough "
                           f"({span:.1f} s); the shot is unchanged")
            continue
        def rank(i):
            return (st.get(str(i["id"])) != "love", i.get("cat") != old.get("cat"),
                    i.get("vertical") != old.get("vertical"), -i["id"])
        new = sorted(fit, key=rank)[0]
        mid = (new["start"] + new["end"]) / 2
        x_in = max(0.0, min(new["dur"] - span - 0.05, mid - span / 2))
        changes.append(f"shot {n}: {x['file']} was un-picked, so it now uses #{new['id']} {new['file']}")
        x.update(file=new["file"], **{"in": round(x_in, 3)}, x=None if new.get("vertical") else 0.5,
                 scale=None, y=None, note=f"auto: replaced {x['file']} (no longer picked)")
        used.add(new["file"])
    if changes and any("now uses" in c for c in changes):
        body = {k: v for k, v in sh.items() if k not in ("saved",)}
        # Change only the shots in the consoles' saved reel; everything else in it (the
        # reel-wide look above all) is kept. Rebuilding it from shots and music alone
        # dropped the look, and the next Save from any console then erased it.
        state = dict(sh.get("state") or {})
        try:
            reel = json.loads(state.get("shots_state") or "{}")
            if not isinstance(reel, dict):
                reel = {}
        except ValueError:
            reel = {}
        reel["shots"] = shots
        if "music" not in reel and sh.get("music") is not None:
            reel["music"] = sh.get("music")
        if "look" not in reel and sh.get("look"):
            reel["look"] = sh.get("look")
        state["shots_state"] = json.dumps(reel)
        body["state"] = state
        save_section(root, "shots", body)
    return changes


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop a process and everything it started (on Windows, killing the parent leaves ffmpeg running)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()


_look_lock = threading.Lock()


LOOK_REPORT_VERSION = 3   # 2: glow_damp and bloom for the preview; no blur on ramps; 3: Studio builds have no filters


def look_auto(root: Path) -> tuple[int, dict]:
    """Each shot's automatic grade and the style's look defaults (see LOOK_FORMAT).
    Building it needs the edit plan (cached clip analysis), so it is cached per
    saved shot list."""
    m = load_master(root)
    sh = m.get("shots") or {}
    if not sh.get("shots"):
        return 404, {"error": "no shot list in the master yet"}
    key = hashlib.sha1(json.dumps([LOOK_REPORT_VERSION, sh.get("shots"), sh.get("look"), sh.get("style")], sort_keys=True)
                       .encode("utf-8")).hexdigest()[:16]
    cache = root / "look_auto.json"
    with _look_lock:
        try:
            c = json.loads(cache.read_text(encoding="utf-8"))
            if c.get("key") == key:
                return 200, c["report"]
        except (OSError, ValueError, KeyError):
            pass
        out = root / "look_auto.tmp.json"
        # its own shot list, and no pruning of the shared links folder: a render or an
        # export may be using (or about to use) a link this master no longer wants
        fd, shots_txt = tempfile.mkstemp(prefix="look_shots_", suffix=".txt")
        os.close(fd)
        try:
            cmd, cwd, _ = prepare_build(root / MASTER, root / "_look_report.mp4", None, False,
                                        ["-q", "--look-report", str(out)], m=m, shots_txt=Path(shots_txt), prune=False)
        except SystemExit as e:
            os.unlink(shots_txt)
            return 400, {"error": str(e)}
        try:
            r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
        finally:
            os.unlink(shots_txt)
        if r.returncode != 0 or not out.exists():
            return 500, {"error": (r.stderr or r.stdout)[-400:]}
        report = json.loads(out.read_text(encoding="utf-8"))
        out.unlink(missing_ok=True)
        cache.write_text(json.dumps({"key": key, "report": report}), encoding="utf-8")
        return 200, report


# What the Render and Export buttons can make. Instagram's published Reels spec
# (Graph API): H.264/HEVC, 4:2:0, closed GOP, 23-60 fps, width <= 1920, VBR
# <= 25 Mbps; its creators blog recommends 2K and 60 fps for the best playback.
IG_BEST = ["--size", "1440x2560", "--fps", "60", "--bitrate", "23", "--maxrate", "25", "--two-pass",
           "--preset", "slow", "--audio-bitrate", "192k"]
# Measured against a near-lossless 2K60 reference (VMAF avg / worst 1% of frames):
#   1-pass 20 Mbps 94.1 / 65.9; 2-pass 20 Mbps 94.7 / 84.2; 2-pass 25 Mbps 96.2 / 85.2;
#   HEVC 2-pass 20 Mbps 96.8 / 89.9 (but ~7x slower to encode).
#   Shipped presets via the Studio: H.264 95.5 / 85.1, HEVC 97.1 / 90.2 (416 s).
PROFILES = {
    "preview": dict(kind="render", label="Quick preview", args=["--preview"], out="{name}_preview.mp4"),
    "best": dict(kind="render", label="Best quality (Instagram 2K, 60 fps)", args=IG_BEST, out="{name}.mp4"),
    "instagram_best": dict(kind="export", label="Instagram best: 1440x2560, 60 fps, H.264 2-pass, 23 Mbps (VBV 25)",
                           args=IG_BEST, out="exports/{name}_instagram_2k60.mp4"),
    "instagram_best_hevc": dict(kind="export", label="Instagram best (HEVC): 1440x2560, 60 fps, HEVC 2-pass, 23 Mbps (VBV 25)",
                                args=IG_BEST + ["--codec", "hevc"], out="exports/{name}_instagram_2k60_hevc.mp4"),
    # No song in the file: add it from Instagram's music library when posting, so it is licensed
    # there and cannot be muted for copyright. "--no-music" is read by prepare_build.
    "instagram_best_nomusic": dict(kind="export", label="Instagram best, no music: 1440x2560, 60 fps, H.264 2-pass, 23 Mbps (VBV 25)",
                                   args=IG_BEST + ["--no-music"], out="exports/{name}_instagram_2k60_nomusic.mp4"),
    "instagram_standard": dict(kind="export", label="Instagram standard: 1080x1920, 30 fps, 2-pass, 14 Mbps (VBV 16)",
                               args=["--fps", "30", "--bitrate", "14", "--maxrate", "16", "--two-pass",
                                     "--preset", "slow", "--audio-bitrate", "192k"],
                               out="exports/{name}_instagram_1080p30.mp4"),
    "master_4k": dict(kind="export", label="4K master: 2160x3840, 60 fps, 2-pass, 60 Mbps",
                      args=["--size", "2160x3840", "--fps", "60", "--bitrate", "60", "--two-pass", "--preset", "medium",
                            "--audio-bitrate", "320k"], out="exports/{name}_4k60_master.mp4"),
    "phone": dict(kind="export", label="Phone copy: 1080x1920, 30 fps, 2-pass, 8 Mbps",
                  args=["--fps", "30", "--bitrate", "8", "--two-pass", "--preset", "medium", "--audio-bitrate", "160k"],
                  out="exports/{name}_phone.mp4"),
}


def custom_profile(c: dict) -> dict:
    """An export made from the Custom options in the Export pop-up. Everything is
    checked here, so a bad value is a 400 now rather than a failure after rendering."""
    if not isinstance(c, dict):
        raise ValueError("custom export options must be an object")

    def num(key, default, what):
        v = c.get(key, default)
        if isinstance(v, bool) or not isinstance(v, (int, float, str)):
            raise ValueError(f"{what} must be a number")
        try:
            f = float(v)
        except ValueError:
            raise ValueError(f"{what} must be a number")
        if not math.isfinite(f):
            raise ValueError(f"{what} must be a number")
        return f

    w, h, fps = num("width", 1080, "width"), num("height", 1920, "height"), num("fps", 30, "frame rate")
    if fps not in (24, 25, 30, 50, 60):
        raise ValueError("frame rate must be 24, 25, 30, 50 or 60")
    if w != int(w) or h != int(h) or not (360 <= w <= 4320 and 640 <= h <= 7680):
        raise ValueError("size out of range (width 360-4320, height 640-7680)")
    w, h, fps = int(w), int(h), int(fps)
    if w % 2 or h % 2:
        raise ValueError("width and height must be even numbers")
    mbps = num("mbps", 20, "bitrate")
    if not 2 <= mbps <= 150:
        raise ValueError("bitrate must be 2-150 Mbps")
    codec = c.get("codec") or "h264"
    if codec not in ("h264", "hevc"):
        raise ValueError("codec must be h264 or hevc")
    kbps = num("audio_kbps", 192, "audio bitrate")
    if kbps != int(kbps) or not 64 <= kbps <= 320:
        raise ValueError("audio bitrate must be 64-320 kbps")
    kbps = int(kbps)
    return dict(kind="export", label=f"Custom: {w}x{h}, {fps} fps, {mbps:g} Mbps, {codec.upper()}, audio {kbps} kbps",
                args=["--size", f"{w}x{h}", "--fps", str(fps), "--bitrate", f"{mbps:g}", "--two-pass", "--codec", codec,
                      "--preset", "slow", "--audio-bitrate", f"{kbps}k"],
                out=f"exports/{{name}}_custom_{w}x{h}_{fps}fps_{codec}_{mbps:g}mbps_a{kbps}.mp4")


class Renderer:
    """Runs renders and exports in the background, one at a time.

    A new render replaces a render that is queued or running (only the latest
    matters); exports queue behind it and are never cancelled by a render. Each
    job renders the master as it was when its button was pressed, writes to a
    temporary file and replaces its output only when complete."""

    def __init__(self, root: Path):
        self.root = root
        self.lock = threading.Lock()
        self.queue: list[dict] = []
        self.current: dict | None = None
        self.proc: subprocess.Popen | None = None      # the current job's process; None until it starts
        self.thread: threading.Thread | None = None
        self.cancelled = False
        self.superseded = False
        self.status = {"state": "idle", "version": 0, "message": "", "started": None,
                       "finished": None, "seconds": None, "last_seconds": None, "file": None}
        self.latest = None
        self.latest_label = None
        self._clean_stale()
        for prof in ("best", "preview"):                 # the most recent render is the one to watch
            out = self._path(PROFILES[prof])
            if out and out.exists() and (self.latest is None or out.stat().st_mtime > self.latest.stat().st_mtime):
                self.latest, self.latest_label = out, PROFILES[prof]["label"]
        if self.latest:
            self.status.update(state="done", version=int(self.latest.stat().st_mtime), file="/render/latest.mp4",
                               finished=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.latest.stat().st_mtime)),
                               message="last render", label=self.latest_label)
        atexit.register(self._stop)

    def _stop(self) -> None:
        """The Studio is closing: its render must not run on unseen."""
        p = self.proc
        if p is not None:
            kill_tree(p)

    def _clean_stale(self) -> None:
        """What a Studio killed mid-render left behind: half-written outputs, two-pass
        logs, graph files and the progress file. A file an orphaned render still has
        open cannot be deleted (Windows) and is left alone."""
        out = self.root.parent / "studio_out"
        for d in (out, out / "exports"):
            if not d.is_dir():
                continue
            for pat in ("*.rendering*.mp4", "_2pass_*", "x265_2pass.log*", "tmp*.txt", "_ramp_audio_*"):
                for f in d.glob(pat):
                    try:
                        f.unlink()
                    except OSError:
                        pass
        try:
            self.progress_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _path(self, prof: dict, m: dict | None = None) -> Path | None:
        sh = (load_master(self.root) if m is None else m).get("shots") or {}
        if not sh:
            return None
        try:
            name = reel_name(sh)
        except SystemExit:
            return None
        return self.root.parent / "studio_out" / prof["out"].format(name=name)

    def _out_path(self) -> Path | None:                 # kept for callers that want the watchable reel
        return self.latest or self._path(PROFILES["best"])

    def schedule(self, why: str, prof: dict | None = None) -> str | None:
        """Queue a job for the master as it is now. Returns a note if nothing was queued.
        Raises SystemExit (no shot list, bad name) or ValueError (unreadable master)."""
        prof = prof or PROFILES["best"]
        m = load_master(self.root)                        # the reel the button was pressed on
        sh = m.get("shots") or {}
        if not sh.get("shots"):
            raise SystemExit("no shot list in the master yet: open the Shot console and press Save")
        out = self.root.parent / "studio_out" / prof["out"].format(name=reel_name(sh))
        job = dict(prof, why=why, queued_at=time.time(), master=m, out_path=out, updated=m.get("updated") or "")
        with self.lock:
            if prof["kind"] == "render":
                self.queue = [j for j in self.queue if j["kind"] != "render"]
                self.queue.insert(0, job)                 # renders go first; a newer one replaces older
                if self.current and self.current["kind"] == "render" and not self.cancelled:
                    if self.proc is None:                 # about to start: it will not
                        self.superseded = True
                    elif self.proc.poll() is None:
                        self.superseded = True
                        kill_tree(self.proc)
            else:
                active = self.queue + ([self.current] if self.current and not self.cancelled else [])
                if any(j["kind"] == "export" and j["out_path"] == out and j["master"] == m for j in active):
                    return f"already queued: {job['label']} of this same reel"
                self.queue.append(job)
            if not self.current:
                self.status.update(state="queued", message=why, label=job["label"], kind=job["kind"])
            if not self.thread or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()
        return None

    def cancel(self, kind: str | None = None) -> dict:
        """Stop the job that is running and drop what is queued - only renders or only
        exports when kind is given. Finished files stay as they were. The status
        changes only if something was stopped; the reply says what."""
        with self.lock:
            cur, stop = self.current, None
            if cur and not self.cancelled and (kind is None or cur["kind"] == kind):
                if self.proc is None:                     # between the queue and its start: it will not start
                    stop = cur
                elif self.proc.poll() is None:
                    stop = cur
                    kill_tree(self.proc)
                # else it has finished and is being put in place: too late, and nothing is lost
            if stop:
                self.cancelled = True
            dropped = [j for j in self.queue if kind is None or j["kind"] == kind]
            self.queue = [j for j in self.queue if j not in dropped]
            if not stop and not dropped:
                return dict(cancelled=False, message="nothing to cancel")
            what = stop or dropped[0]
            parts = [f"{what['kind']} cancelled"] if stop else []
            n_r = sum(j["kind"] == "render" for j in dropped)
            n_x = len(dropped) - n_r
            if n_x:
                parts.append(f"{n_x} queued export{'s' if n_x > 1 else ''} dropped")
            if n_r and not (stop and stop["kind"] == "render"):
                parts.append("queued render dropped")
            msg = "; ".join(parts)
            if cur and not stop and not self.cancelled:   # a scoped cancel left the running job alone: it keeps its status
                self.status.update(message=msg)
            elif self.queue:                              # the rest still runs (a scoped cancel)
                self.status.update(state="queued", message=msg, label=self.queue[0]["label"], kind=self.queue[0]["kind"])
            else:
                prev = self.latest is not None and self.latest.exists()
                self.status.update(state="done" if prev else "idle", message=msg,
                                   file="/render/latest.mp4" if prev else None, label=self.latest_label, kind=what["kind"])
            return dict(cancelled=True, message=msg, stopped=stop["label"] if stop else None,
                        kind=what["kind"], dropped=[j["label"] for j in dropped])

    def _run(self) -> None:
        try:
            self._loop()
        except Exception as e:                        # never leave the status stuck on "rendering"
            self.status.update(state="error", message=f"render failed: {e}")
            with self.lock:
                self.current = None

    def _publish(self, tmp: Path, out: Path, unique: bool = False) -> Path:
        """Put the finished file in place. On Windows a file that is being played
        (Watch reel streams it) cannot be replaced, so retry, and if it stays locked
        keep the new file under its own name. An export never replaces an earlier one
        (unique): the same preset twice, or after an edit, gets a dated name."""
        out.parent.mkdir(parents=True, exist_ok=True)
        if unique and out.exists():
            stamp, n = time.strftime("%Y%m%d_%H%M%S"), 1
            alt = out.with_name(f"{out.stem}_{stamp}{out.suffix}")
            while alt.exists():
                n += 1
                alt = out.with_name(f"{out.stem}_{stamp}_{n}{out.suffix}")
            os.replace(tmp, alt)
            return alt
        for _ in range(20):
            try:
                os.replace(tmp, out)
                return out
            except PermissionError:
                time.sleep(0.5)
        alt = out.with_name(f"{out.stem}_{time.strftime('%H%M%S')}{out.suffix}")
        os.replace(tmp, alt)
        return alt

    def _clean_after(self, made: Path, t0: float) -> None:
        """Remove what a killed or failed render left: its output, filter graphs and
        two-pass logs next to it, and its half-rendered shots in the shot cache. Only
        files from this job's time on; a file still open elsewhere cannot be deleted."""
        for _ in range(20):                           # the file can stay locked for a moment after the kill
            try:
                made.unlink(missing_ok=True)
                break
            except PermissionError:
                time.sleep(0.25)
        cache = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache") / "reelmaker" / "shots"
        for d, pats in ((made.parent, ("tmp*.txt", "_2pass_*", "x265_2pass.log*", "_ramp_audio_*")),
                        (cache, ("*.part.mkv", "tmp*.txt"))):
            for pat in pats:
                for f in d.glob(pat):
                    try:
                        if f.stat().st_mtime >= t0 - 1:
                            f.unlink()
                    except OSError:
                        pass

    def _loop(self) -> None:
        time.sleep(1.0)
        while True:
            with self.lock:
                if not self.queue:
                    self.current = None
                    return
                job = self.queue.pop(0)
                self.current = job
                self.proc = None
                self.cancelled = False
                self.superseded = False
            try:                                      # one job's failure must not strand the queue
                self._job(job)
            except (Exception, SystemExit) as e:
                with self.lock:
                    if not self.cancelled:
                        self.status.update(state="error", kind=job["kind"],
                                           message=("render" if job["kind"] == "render" else "export") + f" failed: {e}")

    def _job(self, job: dict) -> None:
        out = job["out_path"]
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.stem + ".rendering.mp4")
        # --preview names its file *_preview itself
        made = tmp.with_name(tmp.stem + "_preview" + tmp.suffix) if "--preview" in job["args"] else tmp
        cmd, cwd, _ = prepare_build(self.root / MASTER, tmp, None, False, ["-q"] + job["args"], m=job["master"])
        t0 = time.time()
        log = self.root / "render.log"
        env = dict(os.environ, REELMAKER_PROGRESS=str(self.progress_file))
        with open(log, "w", encoding="utf-8") as lf:
            with self.lock:                           # a cancel before this point means it never starts
                if self.cancelled or self.superseded:
                    return                            # cancel() set the status; a superseding render is queued
                self.status.update(state="rendering", started=time.strftime("%H:%M:%S"), seconds=None,
                                   label=job["label"], kind=job["kind"], message=job["why"])
                self.progress_file.unlink(missing_ok=True)
                self.t_start = time.time()
                self._shown = None
                self.proc = subprocess.Popen(cmd, cwd=cwd, stdout=lf, stderr=subprocess.STDOUT, env=env)
            rc = self.proc.wait()
        self._learn()
        with self.lock:
            superseded, cancelled = self.superseded, self.cancelled
        if cancelled or superseded:
            self._clean_after(made, t0)
            return
        if rc == 0 and made.exists():
            final = self._publish(made, out, unique=job["kind"] == "export")
            secs = round(time.time() - t0)
            if job["kind"] == "render":
                self.latest, self.latest_label = final, job["label"]
                self.status.update(state="done", version=int(time.time()), file="/render/latest.mp4",
                                   finished=time.strftime("%Y-%m-%d %H:%M:%S"), seconds=secs, last_seconds=secs,
                                   label=job["label"], kind="render",
                                   message="rendered from the master saved " + job["updated"])
            else:
                self.last_export = dict(path=str(final), label=job["label"], seconds=secs,
                                        size_mb=round(final.stat().st_size / 1e6, 1),
                                        finished=time.strftime("%H:%M:%S"))
                self.status.update(state="exported", seconds=secs, kind="export", label=job["label"],
                                   export=self.last_export, version=int(time.time()),
                                   file="/render/latest.mp4" if self.latest else None,
                                   message=f"exported {final.name} from the master saved {job['updated']}")
        else:
            self._clean_after(made, t0)
            tail = log.read_text(encoding="utf-8", errors="replace")[-600:] if log.exists() else ""
            self.status.update(state="error", kind=job["kind"],
                               message=("render" if job["kind"] == "render" else "export") + " failed: "
                               + (tail.strip().splitlines()[-1] if tail.strip() else f"exit code {rc}"))

    def exports(self) -> list[dict]:
        d = (self.root.parent / "studio_out" / "exports")
        if not d.exists():
            return []
        files = sorted((f for f in d.glob("*.mp4") if ".rendering" not in f.name),
                       key=lambda f: f.stat().st_mtime, reverse=True)
        return [dict(name=f.name, path=str(f), size_mb=round(f.stat().st_size / 1e6, 1),
                     made=time.strftime("%Y-%m-%d %H:%M", time.localtime(f.stat().st_mtime))) for f in files[:20]]

    # ---- time remaining ----------------------------------------------------
    @property
    def progress_file(self) -> Path:
        return self.root / "render_progress.json"

    def _read_progress(self) -> dict:
        try:
            return json.loads(self.progress_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _learn(self) -> None:
        """Remember how fast the last render's phases went, for the next estimate."""
        p = self._read_progress()
        if p.get("stage") == "join" and p.get("out_seconds") and p.get("reel_seconds"):
            took = time.time() - p["stage_started"]
            self.rates = getattr(self, "rates", {})
            self.rates["join_per_reel_second"] = took / max(1.0, p["reel_seconds"])
            self.rates["prepare_seconds"] = max(0.0, (getattr(self, "shots_started", None) or p["stage_started"]) - self.t_start)

    def eta(self) -> dict:
        """Seconds left, measured from the speed of the current render; None if unknown yet."""
        rates = getattr(self, "rates", {})
        join_rate = rates.get("join_per_reel_second", 1.15)    # measured: 27.5 s for a 24 s reel
        now = time.time()
        p = self._read_progress()
        stage = p.get("stage")
        reel = float(p.get("reel_seconds") or 0)
        if stage == "shots":
            self.shots_started = p.get("stage_started")
            workers = max(1, int(p.get("workers") or 1))
            fin = p.get("finished") or []                      # [seconds taken, shot length, cost]
            typical = sorted(f[0] for f in fin)[len(fin) // 2] if fin else None   # a finished shot's time
            run_left = []
            for r in p.get("running") or []:
                spent = now - r["started"]
                if r["written"] > 0.15:                        # the shot's own measured speed
                    run_left.append(spent * (r["length"] - r["written"]) / r["written"])
                elif typical is not None:
                    run_left.append(max(1.0, typical - spent))
            queued = p.get("queued") or []
            if typical is None and (queued or not run_left):
                total_left = None                              # nothing measured yet
            else:
                q = (typical or 0.0) * len(queued)
                # shots run side by side: bounded below by the longest running one
                total_left = max(max(run_left, default=0.0), (sum(run_left) + q) / workers)
            if total_left is not None:
                total_left += reel * join_rate
            return dict(stage="shots", shots_done=p.get("shots_done"), shots_total=p.get("shots_total"),
                        seconds_left=total_left)
        if stage == "join":
            t = now - p["stage_started"]
            out = float(p.get("out_seconds") or 0)
            # Speed is measured from ffmpeg's first output, so its start-up (opening every
            # shot file) is not mistaken for slow encoding; until there is enough of it,
            # the last render's join speed is trusted more.
            prior_left = max(0.0, reel * join_rate - t)
            fa, fs = p.get("first_at"), p.get("first_seconds")
            if fa and out - (fs or 0) > 0.3 and now - fa > 0.5 and reel > 0:
                speed = (out - fs) / (now - fa)                 # reel seconds per second
                measured_left = (reel - out) / speed
                w = min(1.0, (out / reel) / 0.25)
                total = t + (1 - w) * prior_left + w * measured_left
            else:
                total = t + prior_left
            left = max(0.0, total - t)
            return dict(stage="join", percent_joined=round(100 * out / reel) if reel else None, seconds_left=left)
        return dict(stage="preparing", seconds_left=None)

    def smoothed(self, raw: float | None) -> float | None:
        """The countdown shown: follows the estimate, but one noisy reading cannot
        make it leap - it may rise at most 15% per check and otherwise eases in."""
        now = time.time()
        prev = getattr(self, "_shown", None)
        if raw is None:
            return None if prev is None else max(0.0, prev[0] - (now - prev[1]))
        if prev is None or now - prev[1] > 30:
            shown = raw
        else:
            last = max(0.0, prev[0] - (now - prev[1]))       # where the countdown would be by now
            shown = min(raw, last * 1.15 + 2) if raw > last else 0.6 * raw + 0.4 * last
        self._shown = (shown, now)
        return shown

    def info(self) -> dict:
        d = dict(self.status)
        d["queued"] = [j["label"] for j in self.queue]
        d["watch_label"] = self.latest_label
        if d["state"] == "rendering":
            d["elapsed"] = round(time.time() - getattr(self, "t_start", time.time()))
            e = self.eta()
            e["seconds_left"] = self.smoothed(e.get("seconds_left"))
            d.update(e)
            if d.get("seconds_left") is not None:
                d["seconds_left"] = round(d["seconds_left"])
        return d


class Handler(SimpleHTTPRequestHandler):
    """Static files with byte ranges (so video and audio seek exactly) plus the master API."""

    root: Path = Path(".")

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(self.root), **kw)

    def log_message(self, fmt, *args):          # keep the console quiet
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _json(self, code: int, obj) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _foreign(self) -> bool:
        """A request that is not from this Studio's own pages: another web site (its
        Origin) or a DNS-rebinding name for 127.0.0.1 (its Host). Browsers send
        Origin with every POST, so no page elsewhere can save or start renders."""
        port = self.server.server_address[1]
        own = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host, origin = self.headers.get("Host"), self.headers.get("Origin")
        return (host is not None and host.strip().lower() not in own) or \
               (origin is not None and origin.strip().lower() not in {"http://" + h for h in own})

    def _guarded(self, fn) -> None:
        """Every request gets an answer: an error is a JSON 500, never a dropped connection.
        A client that hangs up (a video seek cancels its range request) is normal."""
        if self._foreign():
            return self._json(403, {"error": "requests from other web pages are not accepted"})
        try:
            fn()
        except ConnectionError:
            pass
        except Exception as e:
            try:
                self._json(500, {"error": f"{type(e).__name__}: {e}"})
            except OSError:
                pass

    def do_GET(self):
        self._guarded(self._get)

    def do_POST(self):
        self._guarded(self._post)

    def do_HEAD(self):
        if self.path.split("?")[0] != "/render/latest.mp4":
            return self._guarded(super().do_HEAD)
        if self._foreign():
            return self._json(403, {"error": "requests from other web pages are not accepted"})
        out = getattr(self.renderer, "latest", None) or self.renderer._out_path()
        self.send_response(200 if out and out.exists() else 404)
        if out and out.exists():
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(out.stat().st_size))
        self.end_headers()

    def _range(self, size: int):
        """The bytes a Range header asks for: (first, last), None for the whole file,
        or False when it cannot be satisfied (416)."""
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if not m or not (m.group(1) or m.group(2)):
            return None
        if m.group(1):
            a = int(m.group(1))
            b = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        else:
            n = int(m.group(2))
            a, b = max(0, size - n), size - 1
            if n == 0:
                return False
        return (a, b) if a <= b and a < size else False

    def _send_bytes(self, path: Path, ctype: str) -> None:
        """A file, or the part of it a Range header asks for."""
        size = path.stat().st_size
        r = self._range(size)
        if r is False:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        a, b = r or (0, size - 1)
        self.send_response(206 if r else 200)
        if r:
            self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(b - a + 1))
        self.end_headers()
        with open(path, "rb") as fh:
            fh.seek(a)
            left = b - a + 1
            while left > 0:
                chunk = fh.read(min(1 << 16, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except ConnectionError:               # the player moved on (a seek); normal
                    return
                left -= len(chunk)

    def _get(self):
        route = self.path.split("?")[0]
        if route == "/api/master":
            try:
                return self._json(200, load_master(self.root))
            except ValueError as e:
                return self._json(500, {"error": f"master.json is unreadable: {e}"})
        if route == "/api/clips":
            return self._json(200, picked_clips(self.root))
        if route == "/api/render":
            return self._json(200, self.renderer.info())
        if route == "/api/exports":
            return self._json(200, {"exports": self.renderer.exports(),
                                    "presets": {k: v["label"] for k, v in PROFILES.items()}})
        if route == "/api/look_auto":
            return self._json(*look_auto(self.root))
        if route == "/api/luts":
            return self._json(200, {"looks": [dict(f, url=f"/luts/{f['id']}.cube") for f in FILM_LOOKS],
                                    "credit": "Film looks from t3mujinpack by Joao Almeida (MIT License)"})
        m_lut = re.match(r"^/luts/(\w+)\.cube$", route)
        if m_lut and m_lut.group(1) in FILM_IDS:
            data = (LUT_DIR / f"{m_lut.group(1)}.cube").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return
        if route == "/render/latest.mp4":
            out = getattr(self.renderer, "latest", None) or self.renderer._out_path()
            if not out or not out.exists():
                return self._json(404, {"error": "no render yet"})
            self.path = "/" + os.path.relpath(out, self.root).replace(os.sep, "/")
            if self.path.startswith("/.."):               # the output lives outside the picker folder
                return self._send_bytes(out, "video/mp4")
        # any clip name without a path in it ('IMG_1 (1)' arrives as IMG_1%20(1))
        pm = re.match(r"^/proxy/([^/\\:]+)\.mp4$", unquote(route))
        if pm and not pm.group(1).startswith(".") and not (self.root / "proxy" / f"{pm.group(1)}.mp4").exists():
            if make_proxy(self.root, pm.group(1)) is None:
                why = proxy_error(pm.group(1)) or "no source clip for " + pm.group(1)
                return self._json(404 if why.startswith("no source") else 422, {"error": why})
        path = Path(self.translate_path(self.path))
        if self.headers.get("Range") and path.is_file():
            return self._send_bytes(path, mimetypes.guess_type(str(path))[0] or "application/octet-stream")
        return super().do_GET()

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
        if not isinstance(body, dict):
            raise ValueError("the request body must be a JSON object")
        return body

    def _post(self):
        route = self.path.split("?")[0]
        try:
            body = self._body()
        except ValueError as e:
            return self._json(400, {"error": f"bad request: {e}"})
        if route in ("/api/render", "/api/export"):
            if route == "/api/render":
                p = body.get("profile", "best")
                prof = PROFILES.get(p) if isinstance(p, str) else None
                if not prof or prof["kind"] != "render":
                    return self._json(400, {"error": "unknown render profile"})
            else:
                p = body.get("preset", "")
                try:
                    prof = custom_profile(body.get("custom") or {}) if p == "custom" \
                        else PROFILES.get(p) if isinstance(p, str) else None
                except (ValueError, TypeError) as e:
                    return self._json(400, {"error": str(e)})
                if not prof or prof["kind"] != "export":
                    return self._json(400, {"error": "unknown export preset"})
            try:
                note = self.renderer.schedule("Render pressed" if route == "/api/render" else "Export pressed", prof)
            except SystemExit as e:
                return self._json(400, {"error": str(e)})
            except ValueError as e:
                return self._json(400, {"error": f"master.json is unreadable: {e}"})
            return self._json(200, dict(self.renderer.info(), **({"note": note} if note else {})))
        if route == "/api/reveal":
            # open Explorer at a file the Studio made, and nothing else
            p = body.get("path")
            try:
                target = Path(p).resolve() if isinstance(p, str) and p else None
                allowed = (self.root.parent / "studio_out").resolve()
                ok = target is not None and target.is_relative_to(allowed) and target.is_file()
            except (OSError, ValueError):
                ok = False
            if not ok:
                return self._json(400, {"error": "not a Studio output"})
            if os.name == "nt":
                subprocess.Popen(["explorer", "/select,", str(target)])
            return self._json(200, {"ok": True})
        if route == "/api/render/cancel":
            kind = body.get("kind")                    # optional: only "render" or only "export" jobs
            if kind not in (None, "render", "export"):
                return self._json(400, {"error": "kind must be render or export"})
            summary = self.renderer.cancel(kind)
            return self._json(200, dict(self.renderer.info(), cancel=summary))
        m = re.match(r"^/api/master/(\w+)$", route)
        if not m:
            return self._json(404, {"error": "not found"})
        try:
            sec = m.group(1)
            master = save_section(self.root, sec, body)
            changes = reconcile_reel(self.root) if sec in ("picks", "shots") else []
            return self._json(200, {"ok": True, "saved": master[sec]["saved"], "rev": master[sec]["rev"],
                                    "file": str(self.root / MASTER),
                                    "changes": changes, "render": self.renderer.info()})
        except Exception as e:                     # report, never crash the server
            return self._json(400, {"error": str(e)})


class StudioServer(ThreadingHTTPServer):
    """One Studio per port. HTTPServer's address reuse lets a second process bind a
    port that is in use on Windows (two Studios then split the requests and render
    over each other); exclusive use makes the second fail, so it says 'already running'."""

    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        allow_reuse_address = False

        def server_bind(self):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], ConnectionError):   # a client hung up: normal for video
            return
        super().handle_error(request, client_address)


def serve(root: Path, port: int, open_browser: bool) -> None:
    Handler.root = root.resolve()
    try:
        httpd = StudioServer(("127.0.0.1", port), Handler)
    except OSError:
        url = f"http://127.0.0.1:{port}/"
        print(f"Studio already running at {url}")
        if open_browser:
            webbrowser.open(url)
        return
    Handler.renderer = Renderer(Handler.root)       # after the bind: a second Studio must not touch the first's files
    url = f"http://127.0.0.1:{port}/"
    print(f"Studio: {url}  (serving {Handler.root})")
    print(f"Master file: {Handler.root / MASTER}")
    print("Close this window to stop the Studio.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------------------
# build: master.json -> --shots file -> reelmaker
# ---------------------------------------------------------------------------

# control characters plus everything else str.splitlines() breaks a line at (\x85 NEL, U+2028/9)
_BREAKS = r"[\x00-\x1f\x7f\x85\u2028\u2029]"


def _shot_file(name: str) -> str:
    """A clip name as the shot list writes it: quoted when it has spaces or '#'."""
    if '"' in name or re.search(_BREAKS, name):
        raise SystemExit(f"clip name {name!r} cannot go in a shot list (quote or control character): rename the file")
    return f'"{name}"' if re.search(r"[\s#]", name) else name


def shot_lines(shots: list[dict]) -> list[str]:
    out = []
    for i, s in enumerate(shots, 1):
        opts = []
        if s.get("x") is not None:
            opts.append(f"x={float(s['x']):.3f}")
        if s.get("scale") not in (None, 1, 1.0) or s.get("y") is not None:
            opts.append(f"scale={float(s.get('scale') or 1):.3f}")
        if s.get("y") is not None:
            opts.append(f"y={float(s['y']):.3f}")
        if s.get("zoom") is False:
            opts.append("zoom=off")
        if s.get("speed") not in (None, 1, 1.0):
            opts.append(f"speed={float(s['speed']):.3f}")
        if s.get("trans") and s["trans"] != "cut" and i > 1:
            opts.append(f"trans={s['trans']}")
        if s.get("ramp"):
            r = s["ramp"]
            opts.append(f"ramp={r['preset']}" + (f"@{float(r['hit']):.3f}" if r.get("hit") is not None else ""))
        if s.get("reverse") is True:
            opts.append("reverse=on")
        fx = s.get("fx") or {}
        # Filters were removed from the Studio: fx.enabled, grade and custom are
        # ignored (old masters may still hold them). Film look per clip:
        # false = off, {name, value} = this clip's own look, absent = the reel's.
        lut = fx.get("lut")
        if lut is False:
            opts.append("lut=off")
        elif isinstance(lut, dict) and isinstance(lut.get("name"), str) and lut["name"] in FILM_IDS:
            try:
                v = float(lut.get("value", 1.0))
            except (TypeError, ValueError):
                v = 1.0
            v = max(0.0, min(1.0, v)) if v == v and abs(v) != float("inf") else 1.0
            opts.append(f"lut={lut['name']}@{v:.3f}")
        if fx.get("motion_blur") in ("auto", "light", "off"):
            opts.append(f"blur={fx['motion_blur']}")
        if any(re.search(r"[\s#\"]", o) for o in opts):
            raise SystemExit(f"shot {i}: a value has a space or '#' in it: {' '.join(opts)}")
        # a note stays one comment line: a line break in it would start a new shot
        note = re.sub(_BREAKS + "+", " ", str(s["note"])).strip() if s.get("note") else ""
        out.append(f"{_shot_file(s['file']):24} {float(s['in']):7.3f} {float(s['dur']):.4f} {' '.join(opts)}".rstrip()
                   + f"   # {i}" + (f" {note}" if note else ""))
    return out


def build(master_path: Path, out: Path | None, source: Path | None, dry: bool, extra: list[str]) -> int:
    cmd, cwd, _ = prepare_build(master_path, out, source, dry, extra)
    print("run:", " ".join(f'"{c}"' if " " in c else c for c in cmd))
    try:
        return subprocess.call(cmd, cwd=cwd)
    finally:
        if dry:                                         # the dry run's own shot list
            Path(cmd[cmd.index("--shots") + 1]).unlink(missing_ok=True)


def _same(a: Path, b: Path) -> bool:
    try:
        return a.exists() and os.path.samefile(a, b)
    except OSError:
        return False


def _link(src: Path, dst: Path) -> None:
    """Hard-link a clip into the inputs folder (no copy of the media). A link to an
    older file of the same name (the clip was replaced in the footage folder) is renewed."""
    if dst.exists():
        if _same(dst, src):
            return
        try:
            dst.unlink()
        except OSError as e:
            raise SystemExit(f"{src.name} was replaced in the footage folder, but the old copy is in use "
                             f"({e.strerror}); try again when the current render or export has finished")
    try:
        os.link(src, dst)
    except FileExistsError:                             # linked at this moment by another job
        if not _same(dst, src):
            raise SystemExit(f"could not link {src.name}: {dst} is in the way")
    except OSError as e:
        raise SystemExit(f"could not link {src.name} into {dst.parent}: {e.strerror or e}")


# Film looks offered in the Look console: LUTs bundled in reelmaker/luts (MIT,
# from t3mujinpack; see its README for sources and measurements). Default
# strengths keep bright skies from clipping on real footage.
LUT_DIR = Path(__file__).resolve().parent / "luts"
FILM_LOOKS = [
    {"id": "velvia_50", "title": "Velvia", "desc": "Deep blue skies, rich greens", "strength": 0.70},
    {"id": "kodachrome_64", "title": "Kodachrome", "desc": "Rich, slightly moody colour", "strength": 1.00},
    {"id": "astia_100f", "title": "Astia", "desc": "Soft, gentle colour", "strength": 1.00},
    {"id": "provia_100f", "title": "Provia", "desc": "Clean, true to life", "strength": 0.50},
    {"id": "portra_400", "title": "Portra", "desc": "Warm and airy", "strength": 0.50},
]
FILM_IDS = {f["id"] for f in FILM_LOOKS}


def hook_args(post: dict | None) -> list[str]:
    """The Post console's on-screen hook text: post.hook = {on, text, dur}, burned
    into the opening of the reel (captions style "hook")."""
    hook = (post or {}).get("hook") if isinstance(post, dict) else None
    if not isinstance(hook, dict) or hook.get("on") is not True:
        return []
    # the caption font has no emoji: drop them rather than burn in empty boxes
    text = re.sub("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]", "", str(hook.get("text") or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    try:
        dur = float(hook.get("dur", 2.2))
    except (TypeError, ValueError):
        dur = 2.2
    dur = min(5.0, max(0.8, dur)) if dur == dur else 2.2
    return ["--hook", text[:120], "--hook-dur", f"{dur:.2f}"]


def film_look_args(look: dict | None) -> list[str]:
    """CLI arguments for the reel's film look: look.film = {on, name, value}."""
    film = (look or {}).get("film") or {}
    name = film.get("name") if isinstance(film, dict) else None
    if not isinstance(name, str) or name not in FILM_IDS or film.get("on") is False:
        return []                      # unknown or malformed (hand-edited) names are ignored
    try:
        v = float(film.get("value", 1.0))
    except (TypeError, ValueError):
        v = 1.0
    v = max(0.0, min(1.0, v)) if v == v else 1.0
    if v <= 0.005:
        return []
    return ["--lut", str(LUT_DIR / f"{film['name']}.cube"), "--lut-strength", f"{v:.3f}"]


def prepare_build(master_path: Path, out: Path | None, source: Path | None, dry: bool,
                  extra: list[str], m: dict | None = None, shots_txt: Path | None = None,
                  prune: bool = True) -> tuple[list[str], str, Path]:
    """Write the --shots file, link the clips, and return (command, cwd, output path).

    m: the master to build (a job's snapshot) instead of reading master_path.
    shots_txt: where to write the shot list (default <name>_shots.txt by the master).
    prune: drop links to clips the reel no longer uses. A dry run changes nothing on
    disk: its shot list is a temp file (build() removes it) and clips that are not
    linked yet are read from the footage folder."""
    master_path = master_path.resolve()
    if m is None:
        try:
            m = json.loads(master_path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise SystemExit(f"{master_path} is unreadable: {e}")
    sh = m.get("shots")
    if not sh or not sh.get("shots"):
        raise SystemExit("master has no shot list yet: open the Shot console and press Save")
    root = master_path.parent
    proj = root.parent
    name = reel_name(sh)
    srcv = source or sh.get("source") or m.get("source")
    if not srcv:                                        # Path('') would be the current folder
        raise SystemExit("the master names no footage folder (pass --source)")
    src = Path(srcv)
    if not src.is_dir():
        raise SystemExit(f"footage folder not found: {src!s} (pass --source)")
    wanted: list[str] = []
    for n, s in enumerate(sh["shots"], 1):
        f = s.get("file")
        if not isinstance(f, str) or not f or f != Path(f).name or f in (".", ".."):
            raise SystemExit(f"shot {n}: {f!r} is not a clip file name")
        if not (src / f).is_file():
            raise SystemExit(f"shot {n}: {f} is not in the footage folder {src}")
        if f not in wanted:
            wanted.append(f)
    text = "# built from master.json by reelmaker.studio\n" + "\n".join(shot_lines(sh["shots"])) + "\n"
    inputs = proj / "inputs" / f"studio_{name}"
    out = out or (proj / "studio_out" / f"{name}.mp4")
    if dry:
        fd, t = tempfile.mkstemp(prefix=f"{name}_shots_", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        shots_txt = Path(t)
        ins = [str(inputs / f) if _same(inputs / f, src / f) else str(src / f) for f in wanted]
    else:
        shots_txt = shots_txt or root / f"{name}_shots.txt"
        shots_txt.write_text(text, encoding="utf-8")
        inputs.mkdir(parents=True, exist_ok=True)
        if prune:
            for f in inputs.iterdir():                 # drop links to clips no longer used
                if f.name not in wanted:
                    try:
                        f.unlink()
                    except OSError:                    # open in a running job (Windows): harmless, next time
                        pass
        for f in wanted:
            _link(src / f, inputs / f)
        ins = [str(inputs)]
        out.parent.mkdir(parents=True, exist_ok=True)
    mu = sh.get("music") or {}
    punch = sh.get("punch") or "off"
    if punch == "off" and "punch" in ((m.get("transitions") or {}).get("motion") or []):
        punch = "on"                                    # 'Punch-in on beats' in the transitions console
    cmd = [sys.executable, "-m", "reelmaker", *ins, "--shots", str(shots_txt),
           "-s", sh.get("style") or "vlog", "--no-transitions", "--no-place-cards",
           "--comp-zoom", str(sh.get("comp_zoom") or 1.0), "--punch", punch, "-o", str(out)]
    no_music = "--no-music" in extra                   # export for adding the song in Instagram
    extra = [a for a in extra if a != "--no-music"]
    if mu.get("file") and not no_music:
        cmd += ["-m", mu["file"], "--music-start", f"{float(mu.get('start', 0)):.3f}",
                "--music-fade-out", f"{float(mu.get('fade_out', 0.3)):.2f}"]
    cmd += ["--keep-audio"] if sh.get("keep_audio") else ["--no-keep-audio"]
    # No filters (removed from the Studio): only motion blur passes through.
    look = sh.get("look") or {}
    no_filters = {"enabled": False, "auto_grade": False}
    if look.get("motion_blur") in ("auto", "light", "off"):
        no_filters["motion_blur"] = look["motion_blur"]
    cmd += ["--look", json.dumps(no_filters, separators=(",", ":"))]
    cmd += film_look_args(look)
    cmd += hook_args(m.get("post"))
    if dry:
        cmd.append("--dry-run")
    cmd += extra
    return cmd, str(Path(__file__).resolve().parent.parent), out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="reelmaker.studio")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="open the browser consoles for a project")
    s.add_argument("root", type=Path, help="the project's picker folder")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-browser", action="store_true")
    b = sub.add_parser("build", help="render the reel a master file describes")
    b.add_argument("master", type=Path)
    b.add_argument("-o", "--output", type=Path)
    b.add_argument("--source", type=Path, help="folder with the original footage")
    b.add_argument("--dry-run", action="store_true")
    a, extra = ap.parse_known_args(argv)
    if a.cmd == "serve":
        serve(a.root, a.port, not a.no_browser)
        return 0
    return build(a.master, a.output, a.source, a.dry_run, extra)


if __name__ == "__main__":
    raise SystemExit(main())
