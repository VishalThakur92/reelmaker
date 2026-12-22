"""Studio: serve the browser consoles for a reel project and keep one master file.

    python -m reelmaker.studio new <footage folder>     # make a project, set it up, open it
    python -m reelmaker.studio serve [project]          # open the Studio (Projects page without one)
    python -m reelmaker.studio setup <project>          # run the setup steps in this terminal
    python -m reelmaker.studio build <master.json>      # render what the master describes

The consoles (clip picker, music and storyboard, transitions, shot console, look,
post) are the pages in reelmaker/studio_web. They are the same for every project;
everything else the pages ask for (clips.json, clips/, proxy/, fx/, audio/ ...)
comes from the ACTIVE project's data folder (project.json "data", "picker" for
the first projects). Each console's Save posts its own section to /api/master;
the server merges it into master.json in the data folder and keeps a timestamped
copy of the previous version in history/.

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
import posixpath
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, unquote, urlparse

MASTER = "master.json"
SECTIONS = ("picks", "music", "transitions", "shots", "post")
# photos as the engine sees them (ffutil.IMAGE_EXTS): no in-point, speed, ramp or reverse
STILL_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".heic", ".heif", ".hif", ".avif",
              ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raf", ".orf", ".rw2", ".pef", ".srw"}
KB_MOVES = ("in", "out", "left", "right")      # edit.KB_MOVES


def is_still(f) -> bool:
    """Is this shot or catalogue file a photo? (by extension, as the engine decides)"""
    return isinstance(f, str) and Path(f).suffix.lower() in STILL_EXTS


# An empty slot of the reel ("Delete from reel" on the Music page): a shot dict
# {"gap": true, "in": 0, "dur": d[, "trans": t]} with no file. It keeps its place, its
# length and the transition into it; the build writes it as the shot list's black slot
# (edit.GAP_NAME), which renders pure black with the music going on. STUDIO.isGap.
def is_gap(s) -> bool:
    return isinstance(s, dict) and s.get("gap") is True


# Orientation fix of a clip (the shot list's turn=/flip=): clockwise quarter turns
# after ffmpeg's own autorotation, then an optional left-right mirror. A clip has one
# orientation (the engine analyses it turned). Where it comes from, per file: any shot
# of the reel that carries "turn"/"flip" (the Shots page's Rotate/Mirror), else the
# catalogue entry (clips.json "turn"/"flip", e.g. written by a reviewing agent).
TURNS = (0, 90, 180, 270)


def orient_of(d) -> tuple[int, bool]:
    """(turn, flip) from a catalogue entry or a shot dict: turn 0/90/180/270
    (anything else is 0), flip true or "h"."""
    d = d if isinstance(d, dict) else {}
    t = d.get("turn")
    t = int(t) % 360 if isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t) \
        and float(t) == int(t) else 0
    return (t if t in TURNS else 0), d.get("flip") in (True, "h", "H")


def has_orient(d) -> bool:
    return isinstance(d, dict) and ("turn" in d or "flip" in d)


def file_orients(catalogue, shots) -> dict[str, tuple[int, bool]]:
    """Each file's orientation: its first shot that sets one, else its first catalogue
    entry. Files with neither are left out (no fix). STUDIO.orientOf is the same rule."""
    out: dict[str, tuple[int, bool]] = {}
    for s in shots or []:
        if has_orient(s) and isinstance(s.get("file"), str):
            out.setdefault(s["file"], orient_of(s))
    for e in catalogue or []:
        if isinstance(e, dict) and isinstance(e.get("file"), str) and has_orient(e):
            out.setdefault(e["file"], orient_of(e))
    return out


def orient_tag(o) -> str:
    """The proxy-name suffix of an orientation: "" for none, else "@t270", "@h", "@t90h"."""
    t, f = o or (0, False)
    return "" if not (t or f) else "@" + (f"t{t}" if t else "") + ("h" if f else "")


_TAG_RE = re.compile(r"^(.+)@(t(?:90|180|270))?(h)?$")


def _unturn(x, y, o):
    """turn_point backwards: a point of the picture turned by o, on the upright one."""
    t, f = o
    if f:
        x = 1.0 - x
    for _ in range((t % 360) // 90):
        x, y = y, 1.0 - x
    return x, y


def remap_xy(x, y, a, b):
    """A shot's crop centre (x, y) set on the picture turned by orientation a, on the
    picture turned by b (both (turn, flip); studio_setup.turn_point says how a point
    moves). None stays None (automatic framing). A window placed by x alone (y None:
    full height) keeps its place under a mirror; a turn sends it back to automatic
    framing, as the Shots page's Rotate does. STUDIO.remapXY is the same rule."""
    from . import studio_setup as su
    a, b = tuple(a or (0, False)), tuple(b or (0, False))
    if a == b or x is None:
        return x, y
    if y is None:
        if a[0] % 360 != b[0] % 360:
            return None, None
        return (round(1.0 - float(x), 3) if a[1] != b[1] else x), None
    ux, uy = _unturn(float(x), float(y), a)
    nx, ny = su.turn_point(ux, uy, *b)
    return round(nx, 3), round(ny, 3)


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
                                                     and all(isinstance(s, dict) and (s.get("file") or is_gap(s))
                                                             for s in payload["shots"])):
            raise ValueError("shots.shots must be a list of shots, each with a file (or an empty slot, gap: true)")
        num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        for i, s in enumerate(payload.get("shots") or [], 1):
            if is_gap(s):
                # an empty slot: a length, and no clip (a file here would be ambiguous)
                if s.get("file") is not None:
                    raise ValueError(f"shot {i}: an empty slot (gap) has no file")
                if not (num(s.get("dur")) and s["dur"] > 0) or (s.get("in") is not None and not (num(s["in"]) and s["in"] >= 0)):
                    raise ValueError(f"shot {i}: an empty slot needs 'dur' > 0 (and 'in', if given, >= 0)")
                continue
            if not (num(s.get("in")) and s["in"] >= 0 and num(s.get("dur")) and s["dur"] > 0):
                raise ValueError(f"shot {i}: 'in' and 'dur' must be numbers (in >= 0, dur > 0)")
            if s.get("speed") is not None and not (num(s["speed"]) and s["speed"] > 0):
                raise ValueError(f"shot {i}: speed must be a number above 0")
            if s.get("kb") is not None and s["kb"] not in KB_MOVES:
                raise ValueError(f"shot {i}: kb must be one of {', '.join(KB_MOVES)} (or absent)")
            if s.get("turn") is not None and (not num(s["turn"]) or s["turn"] not in TURNS):
                raise ValueError(f"shot {i}: turn must be 0, 90, 180 or 270 (clockwise degrees)")
            if s.get("flip") not in (None, True, False, "h"):
                raise ValueError(f"shot {i}: flip must be true, false or \"h\"")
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


def _stem(f: str) -> str:
    """A catalogue file minus its extension (an extension never spans a folder)."""
    return re.sub(r"\.[^./]+$", "", f)


def proxy_name(f: str, files, orient=(0, False)) -> str:
    """The browser copy of catalogue file f: proxy/<file minus extension>.mp4, or, when
    another file shares that stem (A.MOV and A.MP4 in one folder), proxy/<file>.mp4 so
    the two do not share one copy. A turned or mirrored clip adds its orient_tag
    (proxy/IMG_1@t270.mp4), so a change of orientation is a new copy.
    studio.js STUDIO.proxyOf is the same rule."""
    s = _stem(f).casefold()
    clash = any(g != f and _stem(g).casefold() == s for g in files)
    return "proxy/" + (f if clash else _stem(f)) + orient_tag(orient) + ".mp4"


def picked_clips(root: Path) -> list[dict]:
    """The clips marked Love or Maybe in the picker, one entry per file, from the
    picker's catalogue (clips.json). Every console's clip list comes from here, so
    a change of picks reaches all of them."""
    cat = root / "clips.json"
    if not cat.exists():
        return []
    items = json.loads(cat.read_text(encoding="utf-8"))
    files = {it["file"] for it in items}
    m = load_master(root)
    st = _picks_state(m)
    ors = file_orients(items, (m.get("shots") or {}).get("shots"))
    from . import studio_setup as su
    by_file: dict[str, dict] = {}
    for it in items:
        mark = st.get(str(it["id"]))
        if mark not in ("love", "ok"):
            continue
        f = it["file"]
        o = ors.get(f, (0, False))
        d = by_file.setdefault(f, dict(file=f, proxy=proxy_name(f, files, o), dur=it["dur"],
                                       vertical=it["vertical"] != bool(o[0] % 180), hdr=it.get("hdr", False), light=it.get("light", ""),
                                       subject=it.get("subject", ""), ids=[], windows=[], previews=[], love=False))
        if o != (0, False):
            d.update(turn=o[0], flip=o[1])
        if it.get("still"):
            # a photo: its window is the hold; crop and kenburns are how it is framed and moves
            # the catalogue's crop is on the upright picture; the pages place it on the turned one
            d.update(still=True, hold=float(it["end"]) - float(it["start"]),
                     crop=su.turned_crop(it["crop"], *o) if it.get("crop") else None, kenburns=it.get("kenburns"))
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


def _names_a_file(stem: str, files, src_dir: Path | None) -> bool:
    """Is this untagged proxy name a clip of its own: a catalogue file's proxy name, or
    a file of that stem in the footage folder? (make_proxy: a name such as "selfie@h"
    is then the file selfie@h.jpg, not selfie.jpg mirrored)"""
    if any(proxy_name(f, files) == f"proxy/{stem}.mp4" for f in files):
        return True
    *sub, base = stem.split("/")
    if not src_dir or any(p in ("", ".", "..") or p.startswith(".") for p in sub + [base]):
        return False
    where = src_dir.joinpath(*sub)
    return where.is_dir() and any(p.stem == base and p.is_file() for p in where.iterdir())


def make_proxy(root: Path, stem: str) -> Path | None:
    """A light H.264 copy of a source clip for the browser, made the first time it is asked for."""
    out = root / "proxy" / f"{stem}.mp4"
    if out.exists():
        return out
    tagged = stem
    orient = (0, False)
    src_dir = _footage_dir(root)
    # the catalogue file this proxy name stands for (proxy_name), so two clips sharing a
    # stem (A.MOV, A.MP4) each get their own copy
    try:
        files = [i["file"] for i in json.loads((root / "clips.json").read_text(encoding="utf-8"))
                 if isinstance(i, dict) and isinstance(i.get("file"), str)]
    except (OSError, ValueError):
        files = []
    mt = _TAG_RE.match(stem)
    if mt and (mt.group(2) or mt.group(3)) and not _names_a_file(stem, files, src_dir):
        # a turned or mirrored copy (orient_tag): the clip is the name before the @.
        # Only when the whole name is no clip of its own: "selfie@h.jpg" is a file.
        stem = mt.group(1)
        orient = (int(mt.group(2)[1:]) if mt.group(2) else 0, bool(mt.group(3)))
    # stem may name a clip one subfolder down ("day2/IMG_1"): the catalogue's file is
    # relative to the footage folder, and the pages ask for proxy/<file minus ext>.mp4
    *sub, base = stem.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in sub + [base]):
        _proxy_failed[tagged] = (None, 0, 0, "no source clip for " + stem)
        return None
    where = src_dir.joinpath(*sub) if src_dir else None
    hit = next((f for f in files if proxy_name(f, files) == f"proxy/{stem}.mp4"), None)
    if hit and src_dir and (src_dir / hit).is_file() and _inside(src_dir / hit, src_dir):
        cands = [src_dir / hit]
    else:
        # not in the catalogue: by name, not glob ('IMG_1 (1)' or 'a[1]' are not patterns)
        cands = [p for p in where.iterdir() if p.stem == base and p.is_file()] if where and where.is_dir() else []
    if not cands:
        _proxy_failed[tagged] = (None, 0, 0, "no source clip for " + stem
                               + ("" if src_dir else " (the master names no footage folder)"))
        return None
    st = cands[0].stat()
    sig = (str(cands[0]), st.st_size, st.st_mtime)
    if _proxy_failed.get(tagged, (None,))[:3] == sig:
        return None
    cat = root / "clips.json"
    meta = None
    if cat.exists():
        try:
            rel = "/".join(sub + [cands[0].name])
            meta = next((i for i in json.loads(cat.read_text(encoding="utf-8")) if i.get("file") == rel), None)
        except (OSError, ValueError):
            meta = None
    from . import vfx
    if (meta is not None and meta.get("still")) or (meta is None and is_still(cands[0].name)):
        return _still_proxy(cands[0], out, tagged, sig, orient)
    if meta is not None:
        hdr = bool(meta.get("hdr"))
    else:                                   # not in the catalogue: ask the file
        from . import ffutil
        try:
            hdr = ffutil.probe(cands[0]).is_hdr
        except Exception:
            hdr = False
    # short side 540 and the picture's own aspect (ffmpeg has already applied the display rotation)
    vf = vfx.orient_filters(*orient) + (vfx.tonemap_filters() if hdr else []) + \
         ["scale='if(gt(iw,ih),-2,540)':'if(gt(iw,ih),540,-2)'", "fps=30", "format=yuv420p"]
    out.parent.mkdir(parents=True, exist_ok=True)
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
            _proxy_failed[tagged] = sig + (f"could not prepare {cands[0].name}: {why[:200]}",)
            print(f"proxy {cands[0].name}: {why}", file=sys.stderr)
            return None
        os.replace(tmp, out)
    _proxy_failed.pop(tagged, None)
    return out


def _still_proxy(src: Path, out: Path, stem: str, sig: tuple, orient=(0, False)) -> Path | None:
    """A photo's browser copy: the upright picture (EXIF orientation applied, then
    the clip's turn/flip) as a still video, 540 on the short side, PROXY_STILL seconds
    long, so every page that seeks and crops a proxy video handles photos the same way."""
    from . import studio_setup as su
    from PIL import Image
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".part.mp4")
    with _proxy_lock:
        if out.exists():
            return out
        fd, png = tempfile.mkstemp(prefix="still_proxy_", suffix=".png")
        os.close(fd)
        try:
            im = su.orient_image(su.open_upright(src), *orient)
            k = 540 / min(im.size)
            im = im.resize((max(2, round(im.width * k / 2) * 2), max(2, round(im.height * k / 2) * 2)), Image.LANCZOS)
            im.save(png, "PNG", compress_level=1)
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-threads", "4", "-loop", "1", "-framerate", "30",
                                "-t", f"{su.PROXY_STILL:g}", "-i", png, "-an", "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
                                "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
                                "-c:v", "libx264", "-crf", "27", "-preset", "veryfast", "-tune", "stillimage",
                                "-g", "10", "-movflags", "+faststart", str(tmp)], capture_output=True)
            why = None if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0 else \
                (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["ffmpeg failed"])[-1]
        except Exception as e:              # Pillow cannot open it (no HEIF decoder, a damaged file)
            why = str(e).splitlines()[0] if str(e) else type(e).__name__
        finally:
            os.unlink(png)
        if why:
            tmp.unlink(missing_ok=True)
            _proxy_failed[stem] = sig + (f"could not prepare {src.name}: {why[:200]}",)
            print(f"proxy {src.name}: {why}", file=sys.stderr)
            return None
        os.replace(tmp, out)
    _proxy_failed.pop(stem, None)
    return out


def _ramp_of(x: dict, dur: float):
    """A shot's ramp as the build plays it (motion.Ramp), or None. shot_lines writes only
    preset@hit (with 3 decimals), so the default fast/slow speeds apply; a missing hit is
    put on a beat by the engine, and taken as 45% of the shot here (as STUDIO.srcSpan does)."""
    from .motion import RAMP_PRESETS, Ramp
    r = x.get("ramp")
    if not isinstance(r, dict) or r.get("preset") not in RAMP_PRESETS or is_still(x.get("file")):
        return None
    try:
        h = float(f"{float(r['hit']):.3f}") if r.get("hit") is not None else dur * 0.45
    except (TypeError, ValueError):
        h = dur * 0.45
    return Ramp(r["preset"], min(max(h, 0.0), dur))


def src_span(x: dict) -> float:
    """Source seconds a shot plays (= STUDIO.srcSpan): a ramped shot's ramp decides it
    (motion.keyframes + source_span; its speed is ignored), else duration x speed."""
    dur = float(f"{float(x.get('dur') or 0):.4f}")         # as shot_lines writes it
    ramp = _ramp_of(x, dur) if dur > 0 else None
    if ramp is None:
        return float(x.get("dur") or 0) * float(x.get("speed") or 1)
    from .motion import keyframes, source_span
    return source_span(keyframes(ramp, dur), dur)


def ramp_tail(shots: list[dict], i: int, style: str | None = None) -> float:
    """Source seconds a ramped shot must keep after its ramp for a blend into the next
    shot (= STUDIO.rampTail): half the longest blend edit._blend could make, at the ramp's
    last speed. The engine sizes that blend before the ramp, so it must be left free."""
    x = shots[i]
    dur = float(f"{float(x.get('dur') or 0):.4f}")
    ramp = _ramp_of(x, dur) if dur > 0 else None
    nxt = shots[i + 1] if i + 1 < len(shots) else None
    if ramp is None or not nxt or not _is_blend(nxt.get("trans")):
        return 0.0
    from .motion import keyframes
    from .styles import STYLES
    st = STYLES.get(style or "vlog") or STYLES["vlog"]
    half = min(st.xfade_dur or 0.25, 0.6 * dur, 0.6 * float(nxt.get("dur") or 0)) / 2
    return max(0.0, half) * keyframes(ramp, dur)[-1][1]


def _is_blend(t) -> bool:
    """A transition the engine plays as an overlap (vfx.XFADE), not a head effect on a cut."""
    from .vfx import HEAD_EFFECTS
    return isinstance(t, str) and bool(t) and t.lower() not in HEAD_EFFECTS


REGRID_TOL = 0.002     # s: a music start this close to song.json regrid["from"] is the old one


def set_music_start(root: Path, to: float, near: float | None = None) -> bool:
    """Put the reel's music start at `to` in every copy the master keeps (shots.music.start
    and its shots_state, music.start/end and its music_sec; end keeps the length). With
    `near`, only copies within REGRID_TOL of it move. Saves the sections that changed (a
    history copy each); returns whether any did."""
    to = round(float(to), 3)
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    hit = lambda v: near is None or (num(v) and abs(float(v) - near) < REGRID_TOL)

    def in_state(sec: dict, key: str, get) -> bool:
        st = sec.get("state")
        if not (isinstance(st, dict) and isinstance(st.get(key), str)):
            return False
        try:
            o = json.loads(st[key])
        except ValueError:
            return False
        d = get(o)
        if not isinstance(d, dict) or not hit(d.get("start")) or d.get("start") == to:
            return False
        d["start"] = to
        sec["state"] = dict(st, **{key: json.dumps(o)})
        return True

    with _master_lock:
        m = load_master(root)
        sh, mus = dict(m.get("shots") or {}), dict(m.get("music") or {})
        ch_sh = ch_mu = False
        if isinstance(sh.get("music"), dict) and hit(sh["music"].get("start")) and sh["music"].get("start") != to:
            sh["music"] = dict(sh["music"], start=to)
            ch_sh = True
        ch_sh = in_state(sh, "shots_state", lambda o: o.get("music") if isinstance(o, dict) else None) or ch_sh
        if num(mus.get("start")) and hit(mus["start"]) and mus["start"] != to:
            if isinstance(mus.get("end"), (int, float)):
                mus["end"] = round(to + (mus["end"] - mus["start"]), 3)
            mus["start"] = to
            ch_mu = True
        for key in ("music_sec", "mal4_sec"):
            ch_mu = in_state(mus, key, lambda o: o if isinstance(o, dict) else None) or ch_mu
        for name, sec, ch in (("shots", sh, ch_sh), ("music", mus, ch_mu)):
            if ch:
                save_section(root, name, {k: v for k, v in sec.items() if k not in ("saved", "rev")})
        return ch_sh or ch_mu


def follow_regrid(root: Path) -> list[str]:
    """After a save of the reel or the music section: a music start still at the place a
    regrid moved it from (song.json "regrid") came from edits made before the regrid (a
    browser that held them saved the old start back, or left the reel and the music section
    disagreeing). It follows the regrid, as the saved copies did. Returns what changed, in words."""
    song = _read_json(root / "audio" / "song.json")
    rg = song.get("regrid") if isinstance(song, dict) else None
    if not isinstance(rg, dict) or not all(isinstance(rg.get(k), (int, float)) for k in ("from", "to")):
        return []
    if not set_music_start(root, rg["to"], near=float(rg["from"])):
        return []
    return [f"the music start was {rg['from']:.3f} s, on the song's old beat grid: it moved to "
            f"{rg['to']:.3f} s, as the saved reel's did when the grid was remade, so the cuts stay on the bar"]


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
        gone = sorted({x["file"] for x in shots if not is_gap(x)})
        return [f"no clips are picked now; the reel still uses {len(gone)} clip{'s' if len(gone) != 1 else ''} "
                "that are no longer picked"] if gone else []
    by_file = {i["file"]: i for i in cat}
    used = {x["file"] for x in shots if not is_gap(x)}
    ors = file_orients(cat, shots)
    # portrait or landscape as the reel sees it: a quarter turn swaps the catalogue's
    vert = lambda i: bool(i.get("vertical")) != bool(ors.get(i.get("file"), (0, False))[0] % 180)
    changes = []
    for n, x in enumerate(shots, 1):
        if is_gap(x) or x["file"] in pfiles:          # an empty slot stays empty: only the user fills it
            continue
        old = by_file.get(x["file"], {})
        # what the shot plays of its clip: a ramp's real span, and room for a blend out of it
        span = src_span(x) + ramp_tail(shots, n - 1, sh.get("style"))
        need = span + 0.1
        free = [i for i in picked if i["file"] not in used]
        if not free:
            changes.append(f"shot {n}: {x['file']} is no longer picked, but every picked clip is already in the reel")
            continue
        fit = [i for i in free if i.get("still") or float(i.get("dur") or 0) >= need]
        if not fit:
            changes.append(f"shot {n}: {x['file']} is no longer picked, but no unused picked clip is long enough "
                           f"({span:.1f} s); the shot is unchanged")
            continue
        def rank(i):
            return (st.get(str(i["id"])) != "love", i.get("cat") != old.get("cat"),
                    vert(i) != vert(old), -i["id"])
        new = sorted(fit, key=rank)[0]
        changes.append(f"shot {n}: {x['file']} was un-picked, so it now uses #{new['id']} {new['file']}")
        note = f"auto: replaced {x['file']} (no longer picked)"
        x.pop("turn", None)                 # the old clip's orientation, not the new one's
        x.pop("flip", None)
        if new.get("still"):
            # an unused file: its orientation is its catalogue entry's
            x.update(still_shot(new, ors.get(new["file"], (0, False))), note=note)
        else:
            mid = (new["start"] + new["end"]) / 2
            x_in = max(0.0, min(new["dur"] - span - 0.05, mid - span / 2))
            x.update(file=new["file"], **{"in": round(x_in, 3)}, x=None if vert(new) else 0.5,
                     scale=None, y=None, note=note)
            x.pop("kb", None)
        used.add(new["file"])
    if changes and any("now uses" in c for c in changes):
        _save_shots(root, sh, shots)
    return changes


def _save_shots(root: Path, sh: dict, shots: list) -> None:
    """Save a changed shot list into the master's shots section and the consoles' saved reel."""
    body = {k: v for k, v in sh.items() if k not in ("saved",)}
    body["shots"] = shots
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


def set_orient(root: Path, file: str, turn: int = 0, flip: bool = False) -> list[str]:
    """Turn or mirror a clip: the one way to change a clip's orientation outside the
    Shots page (a reviewing agent, a script). Writes clips.json "turn"/"flip" on every
    entry of the file (dropped at 0 / false), and in the same step carries each shot of
    the file in the master onto the new picture (remap_xy from the orientation the reel
    had, file_orients), as the Shots page's Rotate/Mirror does; shots that carry their
    own turn/flip get the new one. The catalogue's photo crop needs nothing: it is kept
    on the upright picture (studio_setup.turned_crop). Returns what changed, in words."""
    if not (isinstance(turn, int) and not isinstance(turn, bool) and turn in TURNS):
        raise ValueError("turn must be 0, 90, 180 or 270 (clockwise degrees)")
    new = (turn, bool(flip))
    with _master_lock:
        cat_p = root / "clips.json"
        cat = json.loads(cat_p.read_text(encoding="utf-8"))
        if not any(isinstance(e, dict) and e.get("file") == file for e in cat):
            raise ValueError(f"{file} is not in the clip catalogue ({cat_p})")
        m = load_master(root)
        sh = m.get("shots") or {}
        shots = [dict(x) for x in sh.get("shots") or []]
        old = file_orients(cat, shots).get(file, (0, False))
        for e in cat:
            if isinstance(e, dict) and e.get("file") == file:
                e.pop("turn", None)
                e.pop("flip", None)
                if turn:
                    e["turn"] = turn
                if flip:
                    e["flip"] = "h"
        _write_json_atomic(cat_p, cat)
        mine = [x for x in shots if x.get("file") == file]
        own = any(has_orient(x) for x in mine)
        for x in mine:
            x["x"], x["y"] = remap_xy(x.get("x"), x.get("y"), old, new)
            if own:
                x["turn"], x["flip"] = new
        out = [f"{file}: " + (f"turned {turn}°" if turn else "not turned") + (", mirrored" if flip else "")
               + (f" (was {old[0]}°" + (", mirrored" if old[1] else "") + ")" if old != new else " (unchanged)")]
        if mine and old != new:
            _save_shots(root, sh, shots)
            out.append(f"{len(mine)} shot{'s' if len(mine) != 1 else ''} of it reframed on the new picture")
        return out


def still_scale(c: dict | None) -> float | None:
    """A photo crop's optional scale (1-4, the build's scale=): None at 1 or absent."""
    try:
        z = float((c or {}).get("scale") or 1.0)
    except (TypeError, ValueError):
        return None
    z = min(4.0, max(1.0, z))
    return round(z, 3) if z > 1.0005 else None


def still_shot(it: dict, orient=(0, False)) -> dict:
    """The shot keys a photo's catalogue entry sets: in 0, normal speed, no ramp or
    reverse, the crop as x/y (a placed 9:16 window) with its optional scale, and its
    Ken Burns move. A missing kenburns is "in", as in the catalogue default, the pages
    (STUDIO.asStill) and the preview loop; the automatic move is a Shots page choice.
    orient: the file's (turn, flip) in the reel (file_orients). The catalogue's crop is
    on the upright picture and a shot's x/y on the turned one, so it is mapped."""
    from . import studio_setup as su
    c = su.turned_crop(it.get("crop"), *orient) if it.get("crop") else {}
    kb = it.get("kenburns") or "in"
    d = {"file": it["file"], "in": 0.0, "speed": 1, "ramp": None, "reverse": False, "scale": still_scale(c),
         "x": round(float(c.get("x", 0.5)), 3), "y": round(float(c.get("y", 0.5)), 3)}
    if kb in KB_MOVES:
        d.update(kb=kb, zoom=True)
    elif kb in ("off", "none", False):
        d.update(kb=None, zoom=False)
    else:
        d.update(kb=None, zoom=True)
    return d


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop a process and everything it started (on Windows, killing the parent leaves ffmpeg running)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()


_look_lock = threading.Lock()


LOOK_REPORT_VERSION = 4   # 2: glow_damp and bloom for the preview; no blur on ramps; 3: Studio builds have no filters; 4: base correction fields


def look_auto(root: Path) -> tuple[int, dict]:
    """Each shot's automatic grade and the style's look defaults (see LOOK_FORMAT).
    Building it needs the edit plan (cached clip analysis), so it is cached per
    saved shot list."""
    m = load_master(root)
    sh = m.get("shots") or {}
    if not sh.get("shots"):
        return 200, None                          # no shot list yet (a new reel): nothing to report, not an error
    try:
        cat = json.loads((root / "clips.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cat = []
    # the catalogue's turn/flip reach the build's shot lines (shot_lines), so they are part of the key
    ors = sorted([f, list(o)] for f, o in file_orients(cat if isinstance(cat, list) else [], sh.get("shots")).items())
    key = hashlib.sha1(json.dumps([LOOK_REPORT_VERSION, sh.get("shots"), sh.get("look"), sh.get("style")]
                                  + ([ors] if ors else []), sort_keys=True)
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
            self.status.update(state="error", message=f"render failed: {e}", failed=uuid.uuid4().hex)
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
                        # "failed" names this failure: the pages show its reason once (studio.js pollRender)
                        self.status.update(state="error", kind=job["kind"], failed=uuid.uuid4().hex,
                                           message=("render" if job["kind"] == "render" else "export") + f" failed: {e}")

    def _job(self, job: dict) -> None:
        out = job["out_path"]
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.stem + ".rendering.mp4")
        # --preview names its file *_preview itself
        made = tmp.with_name(tmp.stem + "_preview" + tmp.suffix) if "--preview" in job["args"] else tmp
        log = self.root / "render.log"
        try:
            cmd, cwd, _ = prepare_build(self.root / MASTER, tmp, None, False, ["-q"] + job["args"], m=job["master"])
        except SystemExit as e:                       # refused before the engine started (ramp_problems, ...):
            try:                                      # the log says so, not the previous job's story
                log.write_text(f"{e}\n", encoding="utf-8")
            except OSError:
                pass
            raise
        t0 = time.time()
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
            self.status.update(state="error", kind=job["kind"], failed=uuid.uuid4().hex,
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


# ---------------------------------------------------------------------------
# Projects: the registry, the active project, setup jobs
# ---------------------------------------------------------------------------

# The console pages, the same for every project. They are always served from here,
# never from a data folder (Chandertal's picker/ still holds old copies).
WEB_DIR = Path(__file__).resolve().parent / "studio_web"
WEB_FILES = {"index.html", "picks.html", "storyboard.html", "transitions.html", "shots.html", "look.html",
             "post.html", "projects.html", "studio.js", "theme.js", "studio.css", "preview_fx.js", "beatboard.js",
             "LOOK_FORMAT.md"}
PROJECT = "project.json"
SETUP = "setup.json"
SONG_EXTS = {".mp3", ".m4a", ".wav", ".aac", ".flac"}
_NAME_RE = r"\w[\w .\-]*"
# names Windows keeps for devices, with or without an extension ('nul', 'com1.txt')
_RESERVED = re.compile(r"(con|prn|aux|nul|com[0-9\u00b9\u00b2\u00b3]|lpt[0-9\u00b9\u00b2\u00b3])(\..*)?", re.I)


def name_problem(name) -> str | None:
    """Why a reel name cannot be a project folder's name, or None if it can."""
    if not isinstance(name, str) or not re.fullmatch(_NAME_RE, name) or ".." in name or name != name.strip():
        return "the reel name may only use letters, digits, spaces, '-', '_' and '.'"
    if name.endswith("."):
        return "the reel name cannot end with '.' (Windows drops it from folder names)"
    if _RESERVED.fullmatch(name.strip()):
        return f"'{name}' is a name Windows keeps for itself: choose another name"
    return None


def default_name(folder: Path) -> str:
    """A reel name made from a footage folder's name: 'Trip (2024), Ladakh's' gives
    'Trip 2024 Ladakhs' (the characters a name cannot have are dropped)."""
    n = re.sub(r"[^\w .\-]+", "", folder.name)
    n = re.sub(r"\s+", " ", n).strip(" .-")
    n = re.sub(r"\.{2,}", ".", n)
    if n and _RESERVED.fullmatch(n):
        n += " reel"
    return n if n and not name_problem(n) else "Reel"


def registry_path() -> Path:
    """The list of known project folders (REELMAKER_REGISTRY overrides it, for tests)."""
    env = os.environ.get("REELMAKER_REGISTRY")
    return Path(env) if env else Path.home() / ".reelmaker" / "projects.json"


def default_parent() -> Path:
    """Where new reels go (REELMAKER_REELS overrides it)."""
    env = os.environ.get("REELMAKER_REELS")
    return Path(env) if env else Path.home() / "Documents" / "Reels"


_reg_lock = threading.Lock()


def load_registry() -> dict:
    try:
        reg = json.loads(registry_path().read_text(encoding="utf-8"))
        if isinstance(reg, dict) and isinstance(reg.get("projects"), list):
            reg["projects"] = [p for p in reg["projects"] if isinstance(p, dict) and p.get("path")]
            return reg
    except (OSError, ValueError):
        pass
    return {"projects": []}


def register_project(info: dict) -> None:
    """Remember a project folder (by its folder; a legacy one by its data folder) and when it was opened."""
    with _reg_lock:
        reg = load_registry()
        key = str(info["open_path"])
        reg["projects"] = [p for p in reg["projects"] if p.get("id") != info["id"] and
                           os.path.normcase(str(p.get("path"))) != os.path.normcase(key)]
        reg["projects"].insert(0, {"id": info["id"], "name": info["name"], "path": key,
                                   "opened": time.strftime("%Y-%m-%d %H:%M:%S")})
        p = registry_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="projects_", suffix=".tmp", dir=str(p.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(reg, indent=1, ensure_ascii=False))
        _replace(Path(tmp), p)


def _read_json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def locate(path, lenient: bool = False) -> dict:
    """What a path names: a project folder (with project.json), a data folder (with
    master.json; a legacy project such as Chandertal's picker/), a project folder whose
    picker/ or studio/ holds the master, or a master.json. Returns the project's info
    with "dir" (project folder) and "data" (data folder) as Paths. lenient: any folder
    is a data folder (`serve <folder>` has always served whatever it was given)."""
    p = Path(path).expanduser()
    try:
        p = p.resolve()
    except OSError:
        pass
    if p.is_file() and p.name in (MASTER, PROJECT):
        p = p.parent
    if not p.is_dir():
        raise ValueError(f"folder not found: {p}")
    pj = _read_json(p / PROJECT)
    if isinstance(pj, dict):
        data_name = pj.get("data") or "studio"
        if not isinstance(data_name, str) or data_name != Path(data_name).name or data_name in (".", ".."):
            raise ValueError(f"{p / PROJECT}: 'data' must be a folder name")
        proj, data, open_path = p, p / data_name, p
    elif (p / MASTER).is_file():
        proj, data, open_path = p.parent, p, p
        pj = _read_json(proj / PROJECT)
        if not (isinstance(pj, dict) and (pj.get("data") or "studio") == p.name):
            pj = None                               # the parent's project.json is about another folder
    else:
        sub = next((p / d for d in ("studio", "picker") if (p / d / MASTER).is_file()), None)
        if sub is not None:
            proj, data, open_path, pj = p, sub, sub, None
        elif lenient:
            proj, data, open_path, pj = p.parent, p, p, None
        else:
            raise ValueError(f"not a reel project: {p} (no project.json or master.json)")
    try:
        m = load_master(data) if (data / MASTER).is_file() else {}
    except ValueError:
        m = {}
    pj = pj if isinstance(pj, dict) else {}
    footage = pj.get("footage") or (m.get("shots") or {}).get("source") or m.get("source") or None
    pid = pj.get("id") or m.get("project") or "legacy-" + hashlib.sha1(
        os.path.normcase(str(data)).encode("utf-8")).hexdigest()[:12]
    name = pj.get("name") or (Path(footage).name if footage else "") or proj.name
    return {"id": str(pid), "name": str(name), "dir": proj, "data": data, "open_path": open_path,
            "footage": footage, "created": pj.get("created"), "legacy": not (proj / PROJECT).is_file() or pj == {},
            "photos": pj.get("photos") is True}       # no key (older project.json, legacy folder): videos only


_id_lock = threading.RLock()


def _write_json_atomic(p: Path, obj) -> None:
    fd, tmp = tempfile.mkstemp(prefix=p.stem + "_", suffix=".tmp", dir=str(p.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(obj, indent=1, ensure_ascii=False))
    _replace(Path(tmp), p)


def _reid(info: dict) -> None:
    """Give a project a new id. A copied project folder keeps its original's id in
    project.json and master.json, and then the two were one project to the Projects
    page (Open on one opened the other) and to the pages' browser storage."""
    old, new = info["id"], uuid.uuid4().hex
    pj = _read_json(info["dir"] / PROJECT)
    if isinstance(pj, dict) and pj.get("id") == old and (pj.get("data") or "studio") == info["data"].name:
        _write_json_atomic(info["dir"] / PROJECT, dict(pj, id=new))
    with _master_lock:
        mp = info["data"] / MASTER
        m = _read_json(mp) if mp.is_file() else None
        if isinstance(m, dict) and m.get("project") == old:
            _history_copy(info["data"], mp)
            _write_json_atomic(mp, dict(m, project=new))
    info["id"] = new
    with Studio.lock:
        if Studio.active is not None and Studio.active["data"] == info["data"]:
            Studio.active["id"] = new
    print(f"{info['dir']}: had the id of another project (a copied folder?); it now has its own", file=sys.stderr)


def _same_id_elsewhere(info: dict) -> bool:
    """Is info's id already a registered project's, in another folder that still has it?"""
    for p in load_registry()["projects"]:
        if p.get("id") != info["id"] or os.path.normcase(str(p["path"])) == os.path.normcase(str(info["open_path"])):
            continue
        try:
            other = locate(p["path"])
        except (ValueError, OSError):
            continue
        if other["id"] == info["id"] and other["data"] != info["data"]:
            return True
    return False


def project_public(info: dict) -> dict:
    """GET /api/project: the active project as the pages see it."""
    return {"id": info["id"], "name": info["name"], "path": str(info["dir"]), "footage": info["footage"],
            "data": info["data"].name, "data_path": str(info["data"]), "photos": info.get("photos") is True,
            "legacy": bool(info.get("legacy"))}


CODE_DIR = Path(__file__).resolve().parent.parent     # the checkout this Studio runs from
ICON_FILE = CODE_DIR / "launcher" / "reelmaker.ico"
STARTED = time.time()


def code_stamp(code_dir: Path = CODE_DIR) -> int:
    """The newest modification time (whole seconds) of the Studio's code: reelmaker/*.py and
    reelmaker/studio_web/*. launcher/studio_launcher.ps1 computes the same over the same files,
    so a Studio started before the code last changed (a pull, a merge) shows as out of date."""
    files = list((code_dir / "reelmaker").glob("*.py")) + list((code_dir / "reelmaker" / "studio_web").glob("*"))
    return int(max((f.stat().st_mtime for f in files if f.is_file()), default=0))


CODE_STAMP = code_stamp()


def about() -> dict:
    """What /api/about reports: the checkout and code stamp this Studio started with, and
    whether any project has a render, export or setup running (the launcher only restarts
    an out-of-date Studio when nothing is)."""
    with Studio.lock:
        datas = list(Studio.renderers) + list(Studio.jobs)
    busy = [b for d in datas for b in (Studio.busy(d), Studio.setup_running(d)) if b]
    return {"code_dir": str(CODE_DIR), "code_stamp": CODE_STAMP, "started": round(STARTED),
            "pid": os.getpid(), "busy": ", ".join(busy) or None}


class Studio:
    """The one Studio process: which project is active, one Renderer per data folder
    (made when first needed), and the setup jobs running in the background."""

    lock = threading.RLock()
    active: dict | None = None
    renderers: dict = {}
    jobs: dict = {}                 # data folder -> {"thread", "what", "error"}

    @classmethod
    def renderer_for(cls, data: Path) -> "Renderer":
        with cls.lock:
            r = cls.renderers.get(data)
            if r is None:
                r = cls.renderers[data] = Renderer(data)
            return r

    @classmethod
    def busy(cls, data: Path | None) -> str | None:
        """What is rendering or exporting in this project, if anything."""
        r = cls.renderers.get(data) if data else None
        if r is None:
            return None
        with r.lock:
            jobs = ([r.current] if r.current and not r.cancelled else []) + list(r.queue)
        if not jobs:
            return None
        return ", ".join(j["label"] for j in jobs)

    @classmethod
    def activate(cls, info: dict) -> None:
        with _id_lock:
            try:
                if _same_id_elsewhere(info):          # a copy of a known project: it gets its own id
                    _reid(info)
            except OSError as e:
                print(f"could not give {info['dir']} its own id: {e}", file=sys.stderr)
        with cls.lock:
            cls.active = info
        if (info["dir"] / PROJECT).is_file():         # only a project folder takes uploads
            clean_upload_parts(info["dir"])         # left by a Studio closed during an upload
        try:
            register_project(info)
        except OSError as e:                         # the registry is a convenience: never fatal
            print(f"could not update {registry_path()}: {e}", file=sys.stderr)

    @classmethod
    def setup_running(cls, data: Path) -> str | None:
        j = cls.jobs.get(data)
        return j["what"] if j and j["thread"].is_alive() else None


class SetupUnavailable(ValueError):
    """reelmaker.studio_setup is missing or broken."""


def _setup_module():
    """reelmaker.studio_setup, or SetupUnavailable saying why it cannot be used."""
    try:
        from . import studio_setup
    except Exception as e:                          # missing or broken: the Studio keeps running
        raise SetupUnavailable(f"project setup is not available ({type(e).__name__}: {e})")
    return studio_setup


def _write_setup(data: Path, **upd) -> None:
    st = _read_json(data / SETUP)
    st = st if isinstance(st, dict) else {}
    st.update(upd)
    try:
        data.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="setup_", suffix=".tmp", dir=str(data))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(st, indent=1, ensure_ascii=False))
        _replace(Path(tmp), data / SETUP)
    except OSError as e:
        print(f"could not write {data / SETUP}: {e}", file=sys.stderr)


def _quiet_progress(*a, **kw) -> None:
    """The setup steps write setup.json themselves; the server needs nothing more."""


def start_job(info: dict, what: str, fn_name: str, *args, **kw) -> None:
    """Run studio_setup.<fn_name>(project folder, *args) in a background thread. Raises
    ValueError if setup is unavailable and RuntimeError if a job already runs there."""
    mod = _setup_module()
    fn = getattr(mod, fn_name, None)
    if not callable(fn):
        raise SetupUnavailable(f"project setup is not available (studio_setup has no {fn_name})")
    data, proj = info["data"], info["dir"]
    with Studio.lock:
        running = Studio.setup_running(data)
        if running:
            raise RuntimeError(f"{running} is already running for this project")
        job = {"what": what, "error": None, "started": time.strftime("%Y-%m-%d %H:%M:%S")}

        def run():
            try:
                fn(proj, *args, progress=_quiet_progress, **kw)
            except BaseException as e:               # SystemExit too: never take the server down
                msg = f"{type(e).__name__}: {e}" if not isinstance(e, (ValueError, SystemExit)) else str(e)
                job["error"] = msg or type(e).__name__
                print(f"{what} failed for {proj}: {job['error']}", file=sys.stderr)
                _write_setup(data, state="error", error=job["error"], message=f"{what} failed: {job['error']}",
                             finished=time.strftime("%Y-%m-%d %H:%M:%S"))

        # which Studio runs it: after a restart, a "running" left by the old one is known to have stopped
        _write_setup(data, server_pid=os.getpid())
        job["thread"] = threading.Thread(target=run, daemon=True, name=f"setup {proj.name}")
        Studio.jobs[data] = job
        job["thread"].start()


def _pid_alive(pid) -> bool:
    """Is this process still running? (os.kill(pid, 0) would end it on Windows.)"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


SETUP_STALE = 15 * 60          # a "running" setup.json untouched this long, with no job here, has stopped
_grid_seen: dict = {}            # song.json path -> (mtime_ns, size, stale)


def song_grid_stale(data: Path) -> bool:
    """Is audio/song.json's beat grid from an older beat tracker (beats.BEATS_VERSION)?
    Such a grid is served until the song step runs again (a drifted grid looked
    'done' in the Studio); cached by the file's mtime and size."""
    f = data / "audio" / "song.json"
    try:
        stt = f.stat()
    except OSError:
        return False
    key = (stt.st_mtime_ns, stt.st_size)
    hit = _grid_seen.get(f)
    if hit and hit[:2] == key:
        return hit[2]
    try:
        from .beats import BEATS_VERSION
    except Exception:                               # numpy/scipy missing: nothing to compare
        return False
    song = _read_json(f)
    stale = isinstance(song, dict) and bool(song.get("grid")) and song.get("beats_version") != BEATS_VERSION
    _grid_seen[f] = key + (stale,)
    return stale


def refresh_stale_song(info: dict) -> bool:
    """Opening a project whose song grid is stale remakes it (the song step, in the
    background): the pages then show the setup running, and a music start snapped
    to the old grid moves with it (studio_setup._move_music_start). True if started."""
    data = info["data"]
    if Studio.setup_running(data) or not song_grid_stale(data):
        return False
    song = _read_json(data / "audio" / "song.json") or {}
    f = song_path(info["dir"], song.get("file"))
    if not (f and f.is_file()):
        return False
    try:
        start_job(info, "song analysis", "run_song", str(f.resolve()))
    except (ValueError, RuntimeError) as e:
        print(f"could not remake the beat grid of {info['dir']}: {e}", file=sys.stderr)
        return False
    print(f"{info['dir'].name}: the song's beat grid is from an older beat tracker; remaking it")
    return True


def setup_status(data: Path) -> dict:
    """setup.json, corrected by what this process knows: a job it runs, or one that died."""
    st = {"state": "idle", "step": None, "done": 0, "total": 0, "message": "", "started": None,
          "finished": None, "error": None}
    f = _read_json(data / SETUP)
    if isinstance(f, dict):
        st.update(f)
    job = Studio.jobs.get(data)
    alive = bool(job and job["thread"].is_alive())
    if alive and st.get("state") != "running":
        st.update(state="running", step="song" if job["what"] == "song analysis" else None,
                  message=f"{job['what']} starting", error=None, started=job["started"], finished=None)
    elif job and not alive and job.get("error") and st.get("state") != "error":
        st.update(state="error", error=job["error"], message=f"{job['what']} failed: {job['error']}")
    elif not alive and st.get("state") == "running":
        try:
            age = time.time() - (data / SETUP).stat().st_mtime
        except OSError:
            age = 0
        # the process that runs it (studio_setup writes "pid"; a server writes "server_pid" before
        # starting a job): this one with no live job, or one that has exited, has stopped
        owner = st.get("pid") or st.get("server_pid")
        gone = owner is not None and (owner == os.getpid() or not _pid_alive(owner))
        if job or gone or age > SETUP_STALE:
            st.update(state="error", error="setup stopped before it finished",
                      message="setup stopped before it finished (was the Studio closed?): run it again")
    # steps whose output an older reelmaker made: the song grid (beats_version)
    st["stale"] = ["song"] if song_grid_stale(data) else []
    return st


def project_status(info: dict) -> tuple[str, int]:
    """("ready" | "setting up" | "needs song" | "error", number of clips) for the Projects page."""
    data = info["data"]
    cat = _read_json(data / "clips.json")
    clips = len({i.get("file") for i in cat if isinstance(i, dict)}) if isinstance(cat, list) else 0
    st = setup_status(data) if (data / SETUP).exists() or data in Studio.jobs else {"state": "idle"}
    if st.get("state") == "running":
        return "setting up", clips
    if st.get("state") == "error":
        return "error", clips
    if not clips:                     # setup never ran (or ran in a Studio closed before it began)
        return "error", clips
    try:
        m = load_master(data)
    except ValueError:
        return "error", clips
    song = ((m.get("shots") or {}).get("music") or {}).get("file") or (m.get("music") or {}).get("file")
    if not song and not (data / "audio" / "song.json").is_file():
        return "needs song", clips
    f = song_path(info["dir"], song) if isinstance(song, str) else None
    if song and not (f and f.is_file()):            # moved or deleted: the build could not find it
        return "needs song", clips
    return "ready", clips


def known_projects() -> list[dict]:
    """Registered projects that still exist, plus any reel folder in the default parent."""
    seen, out = set(), []
    reg = load_registry()["projects"]
    paths = [(p["path"], p.get("opened")) for p in reg]
    try:
        paths += [(str(d), None) for d in sorted(default_parent().iterdir()) if (d / PROJECT).is_file()]
    except OSError:
        pass
    for path, opened in paths:
        try:
            info = locate(path)
        except (ValueError, OSError):
            continue
        key = os.path.normcase(str(info["data"]))
        if key in seen:
            continue
        seen.add(key)
        info["opened"] = opened
        out.append(info)
    # two folders with one id (a copied project): the later one (not the registered or
    # most recently opened one) gets its own
    ids = set()
    with _id_lock:
        for info in out:
            if info["id"] in ids:
                try:
                    _reid(info)
                except OSError as e:
                    print(f"could not give {info['dir']} its own id: {e}", file=sys.stderr)
            ids.add(info["id"])
    return out


def _thumb(info: dict) -> str | None:
    cat = _read_json(info["data"] / "clips.json")
    clip = next((i["clip"] for i in cat if isinstance(i, dict) and isinstance(i.get("clip"), str)), None) \
        if isinstance(cat, list) else None
    return f"/api/projects/thumb/{info['id']}.mp4" if clip and (info["data"] / clip).is_file() else None


def _has_videos(folder: Path, photos: bool = False) -> bool:
    """Any video (or, with photos, any photo) at the top level or one subfolder down
    (where setup looks)."""
    from .ffutil import VIDEO_EXTS
    exts = set(VIDEO_EXTS)
    if photos:
        try:
            exts |= set(_setup_module().PHOTO_EXTS)
        except SetupUnavailable:
            pass                                    # create_project reports it
    try:
        for c in folder.iterdir():
            if c.is_file() and c.suffix.lower() in exts:
                return True
        for d in folder.iterdir():
            if d.is_dir() and not d.name.startswith("."):
                if any(c.is_file() and c.suffix.lower() in exts for c in d.iterdir()):
                    return True
    except OSError:
        pass
    return False


def _inside(a: Path, b: Path) -> bool:
    try:
        return a.resolve().is_relative_to(b.resolve())
    except (OSError, ValueError):
        return False


def check_new(name, footage, parent=None, music=None, photos=False) -> tuple[str, Path, Path, Path | None]:
    """Validate a new reel: (name, footage, project folder, music). ValueError says what is wrong."""
    why = name_problem(name)
    if why:
        raise ValueError(why)
    if not isinstance(footage, str) or not footage.strip():
        raise ValueError("give the footage folder (paste its path from Explorer's address bar)")
    src = Path(footage.strip().strip('"')).expanduser()
    if not src.is_dir():
        raise ValueError(f"footage folder not found: {src}")
    if not _has_videos(src, photos):
        raise ValueError(f"no videos {'or photos ' if photos else ''}in {src} (or in its subfolders)")
    if parent is not None and not isinstance(parent, str):
        raise ValueError("parent must be a folder path")
    par = Path(parent.strip().strip('"')).expanduser() if parent and parent.strip() else default_parent()
    folder = par / name
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        raise ValueError(f"{folder} already exists and is not empty: choose another name")
    if _inside(folder, src):
        raise ValueError("the reel folder cannot be inside the footage folder (the footage is never written to)")
    mus = None
    if music:
        if not isinstance(music, str):
            raise ValueError("music must be a file path")
        mus = Path(music.strip().strip('"')).expanduser()
        if not mus.is_file() or mus.suffix.lower() not in SONG_EXTS:
            raise ValueError(f"not a song file: {mus} (mp3, m4a, wav, aac or flac)")
    return name, src.resolve(), folder, (mus.resolve() if mus else None)


def create_project(name, footage, parent=None, music=None, photos=True) -> dict:
    """Validate, then studio_setup.create_project; returns the new project's info.
    photos: catalogue the footage folder's photos too (project.json "photos")."""
    name, src, folder, mus = check_new(name, footage, parent, music, photos is not False)
    mod = _setup_module()
    try:
        made = mod.create_project(name, str(src), parent=str(folder.parent), music=str(mus) if mus else None,
                                  photos=photos is not False)
    except (ValueError, OSError, SystemExit) as e:
        raise ValueError(f"could not create the reel: {e}")
    return locate(made or folder)


# A song picked with the Music page's Browse button is uploaded into <project>/songs/ (never the data
# folder: /api/song refuses the Studio's own copies there) and analysed from there, so the master can
# name a file that stays put. Streamed to disk in 1 MB pieces; at most SONG_UPLOAD_MAX bytes. A song
# inside the project folder is named relative to it in the master (song_ref / song_path), so the
# project can be moved, renamed or copied. Only a project folder (with project.json) takes uploads.
SONGS_DIR = "songs"
SONG_UPLOAD_MAX = 300 * 1024 * 1024
SONG_UPLOAD_TIMEOUT = 60          # seconds with no bytes from the client: the upload stalled
_PART_STALE = 3600                # a .upload_*.part this old was left by a Studio that stopped mid-upload
_UPLOAD_CHUNK = 1 << 20
_upload_lock = threading.Lock()


def song_ref(proj, path) -> str:
    """How the master names a song: relative to the project folder when the file is inside it
    ('songs/Trip Song.mp3'), so moving or copying the project keeps the song; else absolute."""
    p = Path(path).expanduser().resolve()
    if proj:
        try:
            return p.relative_to(Path(proj).resolve()).as_posix()
        except ValueError:
            pass
    return p.as_posix()


def song_path(proj, f) -> Path | None:
    """The song file a master's music.file names: a relative name is under the project folder.
    An absolute .../songs/<name> that is gone while <project>/songs/<name> exists (a project
    moved or copied before songs were stored relative) is that file."""
    if not isinstance(f, str) or not f.strip():
        return None
    p = Path(f.strip()).expanduser()
    if not p.is_absolute():
        return Path(proj) / p if proj else p
    if proj and not p.exists() and p.parent.name.lower() == SONGS_DIR:
        alt = Path(proj) / SONGS_DIR / p.name
        if alt.is_file():
            return alt
    return p


def clean_upload_parts(project_dir: Path, age: float = _PART_STALE) -> int:
    """Delete songs/.upload_*.part files older than `age` seconds (left when the Studio stopped
    during an upload: the cleanup after a failed upload never ran). Returns how many went."""
    gone = 0
    try:
        parts = list((Path(project_dir) / SONGS_DIR).glob(".upload_*.part"))
    except OSError:
        return 0
    for p in parts:
        try:
            if time.time() - p.stat().st_mtime > age:
                p.unlink()
                gone += 1
        except OSError:
            pass                                    # in use by a running upload (Windows), or gone
    return gone


def song_upload_name(name) -> str:
    """A safe file name in songs/ for an uploaded song: the browser's base name (any folder part
    dropped, characters Windows refuses replaced, a device name prefixed), lower-case song suffix.
    ValueError when it is not a song file name."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("the file has no name")
    base = re.split(r"[\\/]", name)[-1]
    base = re.sub(r'[\x00-\x1f<>:"|?*]', "_", base).strip().rstrip(". ")
    stem, ext = os.path.splitext(base)
    if ext.lower() not in SONG_EXTS:
        raise ValueError(f"not a song file: {base or name} (mp3, m4a, wav, aac or flac)")
    stem = stem.strip(" .")[:120].rstrip(" .") or "song"
    if _RESERVED.fullmatch(stem):
        stem = "_" + stem
    return stem + ext.lower()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(_UPLOAD_CHUNK), b""):
            h.update(b)
    return h.hexdigest()


def _has_audio(path: Path) -> bool:
    """Does ffprobe find an audio stream in this file? (A renamed text file is refused here,
    not left in songs/ to fail the song step.)"""
    from .ffutil import FFPROBE
    try:
        r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "a", "-show_entries",
                            "stream=codec_type", "-of", "csv=p=0", str(path)],
                           capture_output=True, timeout=60,
                           creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and b"audio" in r.stdout


def store_song_upload(project_dir: Path, name: str, length: int, src, own: Path | None = None) -> tuple[Path, bool]:
    """Write `length` bytes from `src` (the request body) to <project>/songs/<name> and return
    (path, reused). The bytes go to a .part file first; a file of that name with the same
    content is reused, a different one is kept and this one becomes 'name (2).ext', so a song
    already in use is never replaced. ValueError for a short body, a file with no audio, or the
    same bytes as `own` (the Studio's re-encoded audio/full.mp3: Browse hides the path, so
    /api/song's 'not the Studio's own copy' check is made on the content). A read that times
    out raises TimeoutError."""
    safe = song_upload_name(name)
    if length <= 0:
        raise ValueError("the file is empty")
    if length > SONG_UPLOAD_MAX:
        raise ValueError(f"the file is over {SONG_UPLOAD_MAX // 2**20} MB")
    d = Path(project_dir) / SONGS_DIR
    d.mkdir(exist_ok=True)
    clean_upload_parts(project_dir)
    part = d / f".upload_{uuid.uuid4().hex}.part"
    h, left = hashlib.sha256(), length
    try:
        with open(part, "wb") as f:
            while left:
                b = src.read(min(_UPLOAD_CHUNK, left))
                if not b:
                    raise ValueError(f"the upload stopped after {length - left} of {length} bytes")
                h.update(b)
                f.write(b)
                left -= len(b)
        digest = h.hexdigest()
        try:
            same_as_own = own is not None and own.is_file() and own.stat().st_size == length \
                and _sha256(own) == digest
        except OSError:
            same_as_own = False
        if same_as_own:
            raise ValueError("that is the Studio's own copy of the song (audio/full.mp3): choose the original song file")
        if not _has_audio(part):
            raise ValueError(f"{safe} has no audio that ffprobe can read")
        stem, ext = os.path.splitext(safe)
        with _upload_lock:
            for i in range(1, 1000):
                cand = d / (safe if i == 1 else f"{stem} ({i}){ext}")
                if not _inside(cand, d) or cand.resolve().parent != d.resolve():
                    raise ValueError(f"bad file name: {name}")
                if not cand.exists():
                    os.replace(part, cand)
                    return cand, False
                if cand.is_file() and cand.stat().st_size == length and _sha256(cand) == digest:
                    return cand, True
        raise ValueError(f"too many songs named {safe} in {d}")
    finally:
        part.unlink(missing_ok=True)


def find_songs(info: dict) -> dict:
    """Songs the user can choose: in the footage folder (any depth), the project folder and
    its songs/ folder (songs uploaded with Browse)."""
    found, seen = [], set()

    def add(f: Path):
        k = os.path.normcase(str(f))
        if k in seen or len(found) >= 300:
            return
        seen.add(k)
        try:
            size = f.stat().st_size
        except OSError:
            return
        found.append({"path": str(f), "name": f.name, "size_mb": round(size / 1e6, 1)})

    if info["footage"] and Path(info["footage"]).is_dir():
        try:
            for f in sorted(Path(info["footage"]).rglob("*")):
                if f.suffix.lower() in SONG_EXTS and f.is_file():
                    add(f)
        except OSError:
            pass
    for folder in (info["dir"], info["dir"] / SONGS_DIR):
        try:
            for f in sorted(folder.iterdir()):
                if f.suffix.lower() in SONG_EXTS and f.is_file() and not f.name.startswith("."):
                    add(f)
        except OSError:
            pass
    data = info["data"]
    cur = None
    sj = _read_json(data / "audio" / "song.json")
    if isinstance(sj, dict) and sj.get("file"):
        cur = {"file": str(song_path(info["dir"], sj["file"])), "song": sj.get("song"), "duration": sj.get("duration"),
               "bpm": (sj.get("grid") or {}).get("bpm"), "analysed": True}
    else:
        try:
            m = load_master(data)
        except ValueError:
            m = {}
        f = ((m.get("shots") or {}).get("music") or {}).get("file") or (m.get("music") or {}).get("file")
        if isinstance(f, str) and f:
            cur = {"file": str(song_path(info["dir"], f)), "song": Path(f).stem, "analysed": False}
    return {"current": cur, "found": found}


class Handler(SimpleHTTPRequestHandler):
    """Static files with byte ranges (so video and audio seek exactly) plus the master API.

    Pages come from WEB_DIR; every other file and every /api route works on the
    active project's data folder (self.root), fixed for the length of one request."""

    def __init__(self, *a, **kw):
        act = Studio.active
        self.project = act
        self.root = act["data"] if act else None
        super().__init__(*a, directory=str(self.root or WEB_DIR), **kw)

    @property
    def renderer(self) -> "Renderer":
        return Studio.renderer_for(self.root)

    def log_message(self, fmt, *args):          # keep the console quiet
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        if self.project:                    # which project answered: a page open on another one stops (studio.js)
            self.send_header("X-Studio-Project", quote(str(self.project["id"]), safe=""))
        super().end_headers()

    def _json(self, code: int, obj) -> None:
        if getattr(self, "_unread", 0):                 # an upload answered before its body was read
            self._skip_body()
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
        # An upload's body is the file. Any answer given before all of it is read (refused, or a
        # failed copy) first reads and drops the rest (_json -> _skip_body): a browser that is
        # still sending when the server answers and closes gets a reset connection, not the answer.
        # (The server speaks HTTP/1.0, so every connection closes after one answer; with HTTP/1.1 an
        # unread body would also be read as the next request.)
        self._unread = 0
        if self.path.split("?")[0] == "/api/song/upload":
            try:
                self._unread = int(self.headers.get("Content-Length") or -1)
            except ValueError:
                self._unread = -1
        self._guarded(self._post)

    def _skip_body(self) -> None:
        """Read and drop what is left of an upload's body, in 1 MB pieces. A body of unknown
        length or over SONG_UPLOAD_MAX is not read (the client was told not to send it: the page
        checks the size first); a client that stops sending is given SONG_UPLOAD_TIMEOUT s."""
        n, self._unread = self._unread, 0
        self.close_connection = True
        if not 0 < n <= SONG_UPLOAD_MAX:
            return
        try:
            self.connection.settimeout(SONG_UPLOAD_TIMEOUT)
            while n > 0:
                b = self.rfile.read(min(_UPLOAD_CHUNK, n))
                if not b:
                    break
                n -= len(b)
        except OSError:
            pass

    def _upload_read(self, n: int) -> bytes:
        """The request body for store_song_upload, counting what is left (for _skip_body)."""
        b = self.rfile.read(n)
        self._unread -= len(b)
        return b

    def _page(self, route: str) -> bool | None:
        """Point a page request at WEB_DIR (True), redirect it (None), or leave it
        to the data folder (False). '/' is the hub, or Projects with no project open."""
        name = unquote(route).lstrip("/")
        if route == "/":
            name = "index.html" if self.root else "projects.html"
        if name not in WEB_FILES:
            # the name as Windows would open it in the data folder: any case, '.' and '..'
            # resolved, trailing dots and spaces dropped, an ':stream' suffix ignored. Such
            # a request must still get the page, never an old copy kept in the data folder.
            norm = posixpath.normpath("/" + name.replace("\\", "/")).lstrip("/")
            canon = norm.split(":")[0].rstrip(". ").casefold()
            name = next((w for w in WEB_FILES if w.casefold() == canon), None)
            if name is None:
                return False
        if name == "index.html" and self.root is None:
            self.send_response(302)
            self.send_header("Location", "/projects.html")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        if not (WEB_DIR / name).is_file():
            return False                              # not written yet: an old copy in the data folder, if any
        self.directory = str(WEB_DIR)
        self.path = "/" + name
        return True

    def _no_project(self, route: str) -> None:
        if route.startswith("/api/"):
            return self._json(409, {"error": "no project is open: open one on the Projects page"})
        return self._json(404, {"error": "no project is open"})

    def _head(self):
        route = self.path.split("?")[0]
        pg = self._page(route)
        if pg is None:
            return
        if not pg and self.root is None:
            return self._no_project(route)
        return super(Handler, self).do_HEAD()

    def do_HEAD(self):
        if self.path.split("?")[0] != "/render/latest.mp4":
            return self._guarded(self._head)
        if self._foreign():
            return self._json(403, {"error": "requests from other web pages are not accepted"})
        if self.root is None:
            return self._no_project("/render/latest.mp4")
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

    def _get_projects(self, route: str) -> bool:
        """The routes that work with or without an open project. True if answered."""
        if route == "/api/projects":
            act = self.project
            items = []
            for info in known_projects():
                status, n = project_status(info)
                items.append(dict(project_public(info), created=info.get("created"), opened=info.get("opened"),
                                  status=status, clips=n, thumb=_thumb(info), legacy=info.get("legacy", False),
                                  active=bool(act and info["data"] == act["data"])))
            self._json(200, {"active": act["id"] if act else None, "projects": items,
                             "default_parent": str(default_parent())})
            return True
        m_th = re.match(r"^/api/projects/thumb/([\w\-]+)\.mp4$", route)
        if m_th:
            info = next((i for i in known_projects() if i["id"] == m_th.group(1)), None)
            cat = _read_json(info["data"] / "clips.json") if info else None
            clip = next((i["clip"] for i in cat if isinstance(i, dict) and isinstance(i.get("clip"), str)), None) \
                if isinstance(cat, list) else None
            f = (info["data"] / clip) if clip else None
            if not f or not _inside(f, info["data"]) or not f.is_file():
                self._json(404, {"error": "no preview for this project"})
            else:
                self._send_bytes(f.resolve(), "video/mp4")
            return True
        if route == "/api/luts":
            self._json(200, {"looks": [dict(f, url=f"/luts/{f['id']}.cube") for f in FILM_LOOKS],
                             "credit": "Film looks from t3mujinpack by Joao Almeida (MIT License)"})
            return True
        m_lut = re.match(r"^/luts/(\w+)\.cube$", route)
        if m_lut and m_lut.group(1) in FILM_IDS:
            data = (LUT_DIR / f"{m_lut.group(1)}.cube").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return True
        return False

    def _get(self):
        route = self.path.split("?")[0]
        if route == "/favicon.ico":                 # the launcher's icon; none: say so quietly (a 404 is a console error)
            if ICON_FILE.is_file():
                self._send_bytes(ICON_FILE, "image/x-icon")
            else:
                self.send_response(204)
                self.end_headers()
            return
        if route == "/api/about":                   # for launcher/studio_launcher.ps1: is this the latest code, is it busy
            return self._json(200, about())
        if self._get_projects(route):
            return
        pg = self._page(route)
        if pg is None:
            return
        if pg:
            return super().do_GET()
        if self.root is None:
            return self._no_project(route)
        if route == "/api/project":
            return self._json(200, project_public(self.project))
        if route == "/api/setup":
            return self._json(200, setup_status(self.root))
        if route == "/api/songs":
            return self._json(200, find_songs(self.project))
        if route == "/api/files":                 # which media exist in clips/ fx/ proxy/ audio/ (asking for
            # each by HEAD logs a 404 in the console for every one setup has not made yet)
            sub = (parse_qs(urlparse(self.path).query).get("dir") or [""])[0]
            if sub not in ("clips", "fx", "proxy", "audio"):
                return self._json(400, {"error": "dir is one of clips, fx, proxy, audio"})
            d = self.root / sub
            files = sorted(p.relative_to(d).as_posix() for p in d.glob("**/*") if p.is_file()
                           and ".part" not in p.name and len(p.relative_to(d).parts) <= 2) if d.is_dir() else []
            return self._json(200, {"files": files})
        if route == "/api/song":                  # audio/song.json, or null before a song is chosen
            return self._json(200, _read_json(self.root / "audio" / "song.json"))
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
        if route == "/render/latest.mp4":
            out = getattr(self.renderer, "latest", None) or self.renderer._out_path()
            if not out or not out.exists():
                return self._json(404, {"error": "no render yet"})
            self.path = "/" + os.path.relpath(out, self.root).replace(os.sep, "/")
            if self.path.startswith("/.."):               # the output lives outside the picker folder
                return self._send_bytes(out, "video/mp4")
        # any clip name, at most one subfolder down ('IMG_1 (1)' arrives as IMG_1%20(1))
        pm = re.match(r"^/proxy/((?:[^/\\:]+/)?[^/\\:]+)\.mp4$", unquote(route))
        if pm and not any(s.startswith(".") for s in pm.group(1).split("/")) \
                and not (self.root / "proxy" / f"{pm.group(1)}.mp4").exists():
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
        upload = route == "/api/song/upload"         # its body is the file, not JSON
        if upload:
            body = {}                                # an early answer drops the body first (_json)
        else:
            try:
                body = self._body()
            except ValueError as e:
                return self._json(400, {"error": f"bad request: {e}"})
            if route in ("/api/projects/new", "/api/projects/open"):
                return self._post_project(route, body)
        if self.root is None:
            return self._no_project(route)
        # A page names the project it was loaded for. Another tab (or the command line) may
        # have opened another project since: its save would land in the wrong master.
        want = self.headers.get("X-Studio-Project")
        if want is not None and unquote(want) != str(self.project["id"]):
            return self._json(409, {"error": f"the Studio has another reel open now ({self.project['name']}); "
                                             "this page was showing a different one. Reload the page.",
                                    "project_changed": True})
        if upload:
            return self._song_upload()
        if route == "/api/setup/run":
            steps = body.get("steps")
            if steps is not None and not (isinstance(steps, list) and all(isinstance(s, str) for s in steps)):
                return self._json(400, {"error": "steps must be a list of step names"})
            try:
                known = getattr(_setup_module(), "STEPS", None)
            except SetupUnavailable:
                known = None                          # _start reports it
            if steps and known and any(s not in known for s in steps):
                return self._json(400, {"error": f"unknown setup step in {steps}; steps are {', '.join(known)}"})
            return self._start(lambda: start_job(self.project, "setup", "run_setup", steps=steps))
        if route == "/api/project/photos":
            # include or leave out the footage folder's photos; the catalogue follows at the
            # next setup run (the page offers to run it)
            on = body.get("on")
            if not isinstance(on, bool):
                return self._json(400, {"error": "on must be true or false"})
            if not (self.project["dir"] / PROJECT).is_file():
                return self._json(400, {"error": "this reel has no project.json (an older project): photos cannot be switched here (it stays videos only); make a new reel from its footage folder to include photos"})
            try:
                _setup_module().set_photos(self.project["dir"], on)
            except (ValueError, OSError) as e:
                return self._json(400, {"error": str(e)})
            except SetupUnavailable as e:
                return self._json(503, {"error": str(e)})
            self.project["photos"] = on
            return self._json(200, dict(project_public(self.project), ok=True))
        if route == "/api/song":
            p = body.get("path")
            f = Path(p.strip().strip('"')).expanduser() if isinstance(p, str) and p.strip() else None
            if f is None or not f.is_file() or f.suffix.lower() not in SONG_EXTS:
                return self._json(400, {"error": f"not a song file: {p} (mp3, m4a, wav, aac or flac)"})
            if _inside(f, self.root):
                return self._json(400, {"error": "choose the original song file, not the Studio's own copy"})
            return self._start(lambda: start_job(self.project, "song analysis", "run_song", str(f.resolve())))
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
            if sec in ("shots", "music"):
                changes += follow_regrid(self.root)
            return self._json(200, {"ok": True, "saved": master[sec]["saved"], "rev": master[sec]["rev"],
                                    "file": str(self.root / MASTER),
                                    "changes": changes, "render": self.renderer.info()})
        except Exception as e:                     # report, never crash the server
            return self._json(400, {"error": str(e)})

    def _song_upload(self) -> None:
        """POST /api/song/upload?name=<file name>, body = the file's bytes: keep it in
        <project>/songs/ and start the song step on it (as POST /api/song does). Everything
        that can be refused is checked before the body is read."""
        name = (parse_qs(urlparse(self.path).query).get("name") or [""])[0]
        try:
            song_upload_name(name)
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        n = self._unread
        if n < 0:
            return self._json(411, {"error": "the upload needs a Content-Length"})
        if n > SONG_UPLOAD_MAX:
            return self._json(413, {"error": f"the file is over {SONG_UPLOAD_MAX // 2**20} MB"})
        proj = self.project["dir"]
        # the song step must be able to run here: a project folder (an older data-folder-only
        # project's parent may be the footage folder, which is never written to)
        try:
            _, footage, _ = _setup_module().project_paths(proj)
        except SetupUnavailable as e:
            return self._json(503, {"error": str(e)})
        except ValueError as e:
            return self._json(400, {"error": f"songs cannot be added to this reel ({e}); "
                                             "make a new reel from its footage folder"})
        if not (proj / PROJECT).is_file() or _inside(proj / SONGS_DIR, footage):
            return self._json(400, {"error": "songs cannot be added to this reel: it has no project folder "
                                             "(an older project), and the footage folder is never written to; "
                                             "make a new reel from its footage folder"})
        busy = Studio.setup_running(self.root)
        if busy:
            return self._json(409, {"error": f"{busy} is running for this reel; try again when it finishes",
                                    "setup": setup_status(self.root)})
        try:
            self.connection.settimeout(SONG_UPLOAD_TIMEOUT)
            f, reused = store_song_upload(proj, name, n, SimpleNamespace(read=self._upload_read),
                                          own=self.root / "audio" / "full.mp3")
        except TimeoutError:
            self._unread = 0                             # nothing more will come: do not wait again
            return self._json(400, {"error": f"the upload stalled (no data for {SONG_UPLOAD_TIMEOUT} s)"})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except OSError as e:
            return self._json(500, {"error": f"could not keep the file: {e}"})
        kept = {"path": str(f), "name": f.name, "reused": reused}
        try:
            # a job started during the copy: the file is kept, and the page says to choose it later
            start_job(self.project, "song analysis", "run_song", str(f.resolve()))
        except RuntimeError as e:
            return self._json(409, dict(kept, error=str(e), setup=setup_status(self.root)))
        except ValueError as e:
            return self._json(503, dict(kept, error=str(e)))
        return self._json(200, dict(kept, ok=True, setup=setup_status(self.root)))

    def _start(self, go) -> None:
        """Start a setup job and answer with the setup state."""
        try:
            go()
        except RuntimeError as e:
            return self._json(409, {"error": str(e), "setup": setup_status(self.root)})
        except ValueError as e:
            return self._json(503, {"error": str(e)})
        return self._json(200, {"ok": True, "setup": setup_status(self.root)})

    def _post_project(self, route: str, body: dict) -> None:
        cur = self.project
        busy = Studio.busy(cur["data"]) if cur else None
        if route == "/api/projects/open":
            pid, path = body.get("id"), body.get("path")
            try:
                if isinstance(pid, str) and pid:
                    info = next((i for i in known_projects() if i["id"] == pid), None)
                    if info is None:
                        return self._json(404, {"error": f"no project with id {pid}"})
                elif isinstance(path, str) and path.strip():
                    info = locate(path.strip().strip('"'))
                else:
                    return self._json(400, {"error": "give the project's id or path"})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            if busy and info["data"] != cur["data"]:
                return self._json(409, {"error": f"{cur['name']} is still rendering ({busy}): "
                                                 "wait for it or cancel it first"})
            Studio.activate(info)
            refresh_stale_song(info)
            return self._json(200, dict(project_public(info), ok=True))
        # new
        if busy:
            return self._json(409, {"error": f"{cur['name']} is still rendering ({busy}): wait for it or cancel it first"})
        try:
            info = create_project(body.get("name"), body.get("footage"), body.get("parent"), body.get("music"),
                                  body.get("photos", True) is not False)
        except SetupUnavailable as e:
            return self._json(503, {"error": str(e)})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        Studio.activate(info)
        try:
            start_job(info, "setup", "run_setup")
        except (ValueError, RuntimeError) as e:
            return self._json(200, {"id": info["id"], "path": str(info["dir"]), "warning": f"setup did not start: {e}"})
        return self._json(200, {"id": info["id"], "path": str(info["dir"])})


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


def _bind(port: int) -> StudioServer | None:
    try:
        return StudioServer(("127.0.0.1", port), Handler)
    except OSError:
        return None


def _post_running(port: int, route: str, body: dict) -> tuple[int, dict]:
    """Ask the Studio already running on this port to do something (status, reply)."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(f"http://127.0.0.1:{port}{route}", data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8") or "{}")
        except ValueError:
            return e.code, {"error": e.reason}
    except (OSError, ValueError) as e:
        return 0, {"error": str(e)}


def _run_server(httpd: StudioServer, port: int, open_browser: bool) -> None:
    url = f"http://127.0.0.1:{port}/"
    act = Studio.active
    if act:
        print(f"Studio: {url}  (project {act['name']}: {act['dir']})")
        print(f"Master file: {act['data'] / MASTER}")
        Studio.renderer_for(act["data"])          # after the bind: a second Studio must not touch the first's files
    else:
        print(f"Studio: {url}  (Projects page)")
    print("Close this window to stop the Studio.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


def serve(root: Path | None, port: int, open_browser: bool) -> int:
    """Serve the Studio: root is a project folder, a data folder (Chandertal's picker/)
    or None for the Projects page. A Studio already on the port is asked to open it."""
    info = None
    if root is not None:
        try:
            info = locate(root, lenient=True)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    httpd = _bind(port)
    url = f"http://127.0.0.1:{port}/"
    if httpd is None:
        print(f"Studio already running at {url}")
        if info is not None:
            code, r = _post_running(port, "/api/projects/open", {"path": str(info["open_path"])})
            if code != 200:
                print(f"  it could not open {info['open_path']}: {r.get('error') or 'an older Studio; close it first'}")
        if open_browser:
            webbrowser.open(url)
        return 0
    if info is not None:
        Studio.activate(info)
        refresh_stale_song(info)
    _run_server(httpd, port, open_browser)
    return 0


def cmd_new(footage: Path, name: str | None, parent: Path | None, music: Path | None,
            port: int, open_browser: bool, photos: bool = True) -> int:
    """Make a reel project from a footage folder, then serve it while setup runs in the
    server (so the pages show its progress)."""
    name = name or default_name(footage.resolve())
    # absolute: a Studio already running elsewhere has its own working folder
    body = {"name": name, "footage": str(footage.resolve()), "parent": str(parent.resolve()) if parent else None,
            "music": str(music.resolve()) if music else None, "photos": photos}
    httpd = _bind(port)
    if httpd is None:                               # a Studio is open: it makes the project
        code, r = _post_running(port, "/api/projects/new", body)
        if code != 200:
            print(f"error: {r.get('error') or 'the running Studio is too old for this: close it and try again'}",
                  file=sys.stderr)
            return 1
        print(f"Reel project: {r['path']}\nSetting up in the Studio already running at http://127.0.0.1:{port}/")
        if open_browser:
            webbrowser.open(f"http://127.0.0.1:{port}/")
        return 0
    try:
        info = create_project(**body)
    except ValueError as e:
        httpd.server_close()
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"Reel project: {info['dir']}")
    Studio.activate(info)
    try:
        start_job(info, "setup", "run_setup")
    except (ValueError, RuntimeError) as e:
        print(f"setup did not start: {e}", file=sys.stderr)
    _run_server(httpd, port, open_browser)
    return 0


def cmd_setup(project: Path, steps: list[str] | None) -> int:
    """Run setup in this terminal (for scripts and Claude)."""
    try:
        info = locate(project)
        mod = _setup_module()
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    def progress(*a, **kw):
        bits = [str(x) for x in a if not isinstance(x, dict)]
        d = next((x for x in a if isinstance(x, dict)), None) or kw
        if d:
            bits.append(" ".join(f"{k}={v}" for k, v in d.items() if v not in (None, "")))
        print("  " + " ".join(bits), flush=True)

    try:
        mod.run_setup(info["dir"], steps=steps or None, progress=progress)
    except KeyboardInterrupt:
        print("setup stopped", file=sys.stderr)
        return 1
    except (Exception, SystemExit) as e:
        print(f"setup failed: {e}", file=sys.stderr)
        return 1
    st = setup_status(info["data"])
    print(f"setup {st.get('state')}: {st.get('message') or ''}".rstrip(": "))
    return 0 if st.get("state") != "error" else 1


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


def shot_lines(shots: list[dict], catalogue=None) -> list[str]:
    """The --shots lines of a reel. catalogue: clips.json, for the clips' orientation
    (turn=/flip=) where no shot of the file sets one (file_orients)."""
    out = []
    orients = file_orients(catalogue, shots)
    from .edit import GAP_NAME
    for i, s in enumerate(shots, 1):
        if is_gap(s):
            # an empty slot: black for its length; only the transition into it means anything
            t = s.get("trans")
            if t and t != "cut" and i > 1 and re.search(r"[\s#\"]", str(t)):
                raise SystemExit(f"shot {i}: a value has a space or '#' in it: trans={t}")
            out.append(f"{GAP_NAME:24} {0.0:7.3f} {float(s['dur']):.4f}"
                       + (f" trans={t}" if t and t != "cut" and i > 1 else "") + f"   # {i} empty slot (black)")
            continue
        opts = []
        still = is_still(s.get("file"))
        if still:
            # a photo has no in-point, speed, ramp or direction (the engine would ignore them
            # with a warning): only its crop, its hold and its Ken Burns move
            s = dict(s, **{"in": 0.0}, speed=None, ramp=None, reverse=None)
        if s.get("x") is not None:
            opts.append(f"x={float(s['x']):.3f}")
        if s.get("scale") not in (None, 1, 1.0) or s.get("y") is not None:
            opts.append(f"scale={float(s.get('scale') or 1):.3f}")
        if s.get("y") is not None:
            opts.append(f"y={float(s['y']):.3f}")
        if s.get("zoom") is False:
            opts.append("zoom=off")
        elif still and s.get("kb") in KB_MOVES:
            opts.append(f"kb={s['kb']}")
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
        # base correction per clip: off, and hand nudges (stops; log2 red/blue)
        if fx.get("base") is False:
            opts.append("base=off")
        for key, lim in (("exposure", 2.0), ("warmth", 1.0)):
            try:
                v = float(fx.get(key) or 0.0)
            except (TypeError, ValueError):
                v = 0.0
            if v == v and abs(v) >= 0.005 and abs(v) != float("inf"):
                opts.append(f"{key}={max(-lim, min(lim, v)):+.3f}")
        turn, flip = orients.get(s.get("file"), (0, False))   # one per file: the engine analyses it turned
        if turn:
            opts.append(f"turn={turn}")
        if flip:
            opts.append("flip=h")
        if any(re.search(r"[\s#\"]", o) for o in opts):
            raise SystemExit(f"shot {i}: a value has a space or '#' in it: {' '.join(opts)}")
        # a note stays one comment line: a line break in it would start a new shot
        note = re.sub(_BREAKS + "+", " ", str(s["note"])).strip() if s.get("note") else ""
        # the file's own name: the clips are linked flat into the inputs folder (see prepare_build)
        out.append(f"{_shot_file(s['file'].rsplit('/', 1)[-1]):24} {float(s['in']):7.3f} {float(s['dur']):.4f} {' '.join(opts)}".rstrip()
                   + f"   # {i}" + (f" {note}" if note else ""))
    return out


def ramp_problems(text: str, files: dict[str, Path], style: str, where: Path) -> list[str]:
    """Why the reel's speed ramps cannot be built, one line per ramped shot that does not fit
    its clip (empty when they all fit). text: the shot list (shot_lines); files: lowercase
    file name -> clip. It is the engine's own test (edit.ramp_shortfalls), run before the
    analysis, so a Studio build stops at once with the shot, the footage missing and the fix,
    instead of after a minute with a bare engine error. Clips that cannot be probed are left
    for the engine to check."""
    import contextlib
    import io
    from . import edit, ffutil, styles
    with contextlib.redirect_stderr(io.StringIO()):          # the engine prints its own warnings
        try:
            specs = edit.parse_shots(where, text=text)
        except SystemExit:
            return []                                        # a bad line: the engine says which
    want = set()
    for k, sp in enumerate(specs):
        if sp.ramp is not None:
            want.add(Path(sp.name).name.lower())
            if k + 1 < len(specs):                           # the blend into the next shot needs it too
                want.add(Path(specs[k + 1].name).name.lower())
    clips = {}
    for nm in want:
        p = files.get(nm)
        if p is None:
            continue
        if is_still(nm):
            clips[nm] = (10.0, True)
            continue
        try:
            d = ffutil.probe(p).duration
        except Exception:                                   # ffprobe missing or the file unreadable
            continue
        if d > 0:
            clips[nm] = (d, False)
    try:
        st = styles.get(style)
    except SystemExit:
        st = styles.get("vlog")
    out = []
    for r in edit.ramp_shortfalls(specs, clips, st):
        sp, n = r.spec, r.index + 1
        name = Path(sp.name).name
        d = sp.duration
        if sp.ramp.hit is not None:
            what = f"its {sp.ramp.preset} speed ramp (hit at {sp.ramp.hit:.2f} s) needs"
        else:     # the engine puts the hit on a beat, so the ramp must fit at the hit that needs the most
            what = (f"its {sp.ramp.preset} speed ramp has no hit set, so the build puts the hit on a beat "
                    f"{d * 0.25:.2f}-{d * 0.75:.2f} s into the shot; with the hit at {r.hit:.2f} s it needs")
        # rounded as the engine's own message rounds it (motion.resolve_ramps)
        gap = r.need + r.blend - r.room
        missing = f"{gap:.2f} s" if gap >= 0.005 else "less than 0.01 s"
        msg = (f"Shot {n} ({name}): {what} {r.need:.2f} s of the clip "
               f"from {sp.src_in:.3f} s" + (f", plus {r.blend:.2f} s for the blend into shot {n + 1}" if r.blend > 0.005 else "")
               + f", but {name} ends at {r.clip_dur:.2f} s: {missing} of footage is missing. ")
        set_hit = " or set its hit" if sp.ramp.hit is None else ""
        if r.shift is not None:
            # the shift is rounded up to 0.01 s, so its in-point is a little before the latest that fits
            msg += (f"Move the shot at least {r.shift:.2f} s earlier (start it at {round(sp.src_in - r.shift, 3):.3f} s "
                    f"or before){set_hit} in the Shot console, or remove the ramp.")
        else:
            msg += ("The clip is too short for this ramp even from its start: "
                    + ("set its hit in the Shot console, " if sp.ramp.hit is None else "")
                    + "remove the ramp, or put a longer clip in this shot.")
        out.append(msg)
    return out


def build(master_path: Path, out: Path | None, source: Path | None, dry: bool, extra: list[str]) -> int:
    cmd, cwd, _ = prepare_build(master_path, out, source, dry, extra)
    print("run:", " ".join(f'"{c}"' if " " in c else c for c in cmd))
    try:
        # the render's own output goes to the same place, in the same encoding (see _utf8_output)
        env = dict(os.environ) if "PYTHONIOENCODING" in os.environ else dict(os.environ, PYTHONIOENCODING="utf-8")
        return subprocess.call(cmd, cwd=cwd, env=env)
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
    # A shot's file is relative to the footage folder: a name, or "subfolder/name" (the
    # catalogue's form for clips one folder down). Clips are linked flat, by name.
    wanted: list[str] = []
    by_name: dict[str, str] = {}
    if all(is_gap(s) for s in sh["shots"]):
        raise SystemExit("every shot of the reel is empty: put a clip into at least one shot (Music page)")
    for n, s in enumerate(sh["shots"], 1):
        if is_gap(s):
            continue                                    # an empty slot: black, no clip to link
        f = s.get("file")
        parts = f.split("/") if isinstance(f, str) else []
        if not f or "\\" in f or ":" in f or any(p in ("", ".", "..") for p in parts) or len(parts) > 2:
            raise SystemExit(f"shot {n}: {f!r} is not a clip file name")
        if not (src / f).is_file():
            raise SystemExit(f"shot {n}: {f} is not in the footage folder {src}")
        other = by_name.setdefault(parts[-1].lower(), f)
        if other != f:
            raise SystemExit(f"shot {n}: {f} and {other} have the same file name; rename one of them")
        if f not in wanted:
            wanted.append(f)
    names = {f: f.rsplit("/", 1)[-1] for f in wanted}
    try:
        catalogue = json.loads((root / "clips.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        catalogue = []
    if not isinstance(catalogue, list):
        catalogue = []
    text = "# built from master.json by reelmaker.studio\n" + "\n".join(shot_lines(sh["shots"], catalogue)) + "\n"
    # before anything is linked, analysed or rendered: a ramp that does not fit its clip
    # would stop the engine only after the analysis (the edit itself is never changed here)
    problems = ramp_problems(text, {names[f].lower(): src / f for f in wanted}, sh.get("style") or "vlog",
                             root / f"{name}_shots.txt")
    if problems:
        raise SystemExit("\n".join(problems))
    inputs = proj / "inputs" / f"studio_{name}"
    out = out or (proj / "studio_out" / f"{name}.mp4")
    if dry:
        fd, t = tempfile.mkstemp(prefix=f"{name}_shots_", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        shots_txt = Path(t)
        ins = [str(inputs / names[f]) if _same(inputs / names[f], src / f) else str(src / f) for f in wanted]
    else:
        shots_txt = shots_txt or root / f"{name}_shots.txt"
        shots_txt.write_text(text, encoding="utf-8")
        inputs.mkdir(parents=True, exist_ok=True)
        if prune:
            keep = set(names.values())
            for f in inputs.iterdir():                 # drop links to clips no longer used
                if f.name not in keep:
                    try:
                        f.unlink()
                    except OSError:                    # open in a running job (Windows): harmless, next time
                        pass
        for f in wanted:
            _link(src / f, inputs / names[f])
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
    song = song_path(proj, mu.get("file"))             # a song inside the project is named relative to it
    if song and not no_music:
        cmd += ["-m", str(song), "--music-start", f"{float(mu.get('start', 0)):.3f}",
                "--music-fade-out", f"{float(mu.get('fade_out', 0.3)):.2f}"]
    cmd += ["--keep-audio"] if sh.get("keep_audio") else ["--no-keep-audio"]
    # No filters (removed from the Studio): only motion blur passes through.
    look = sh.get("look") or {}
    no_filters = {"enabled": False, "auto_grade": False}
    if look.get("motion_blur") in ("auto", "light", "off"):
        no_filters["motion_blur"] = look["motion_blur"]
    # finishing (see LOOK_FORMAT.md): base correction and highlight shoulder
    # switches, halation and bloom strengths; the renderer validates the values
    for k in ("base", "highlights", "halation", "bloom"):
        if k in look:
            no_filters[k] = look[k]
    cmd += ["--look", json.dumps(no_filters, separators=(",", ":"))]
    cmd += film_look_args(look)
    cmd += hook_args(m.get("post"))
    if dry:
        cmd.append("--dry-run")
    cmd += extra
    return cmd, str(Path(__file__).resolve().parent.parent), out


def _utf8_output() -> None:
    """Paths and reel names can hold any character. Printed to a pipe or file on Windows
    (cp1252), one outside that code page crashed the command after its work was done
    (`studio new` made the project, then exited 1). Pipes and files get UTF-8; a console
    already takes Unicode."""
    for s in (sys.stdout, sys.stderr):
        try:
            if not s.isatty() and (s.encoding or "").replace("-", "").lower() != "utf8":
                s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv=None) -> int:
    _utf8_output()
    ap = argparse.ArgumentParser(prog="reelmaker.studio")
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("new", help="make a reel project from a footage folder, set it up and open it")
    n.add_argument("footage", type=Path, help="the folder with the trip's videos (never written to)")
    n.add_argument("--name", help="the reel's name (default: the footage folder's name)")
    n.add_argument("--parent", type=Path, help=f"where the project folder goes (default: {default_parent()})")
    n.add_argument("--music", type=Path, help="the song (mp3, m4a, wav, aac, flac); can be chosen later")
    n.add_argument("--no-photos", action="store_true", help="catalogue the videos only (photos can be turned on later)")
    s = sub.add_parser("serve", help="open the Studio")
    s.add_argument("root", type=Path, nargs="?", default=None,
                   help="a project folder or data folder (e.g. Chandertal_reels/picker); none: the Projects page")
    st = sub.add_parser("setup", help="run a project's setup steps in this terminal")
    st.add_argument("project", type=Path)
    st.add_argument("--steps", nargs="+", help="only these steps (scan analyse loops demos song)")
    for p in (n, s):
        p.add_argument("--port", type=int, default=8765)
        p.add_argument("--no-browser", action="store_true")
    o = sub.add_parser("orient", help="turn or mirror a clip (clips.json and the reel's shots in one step)")
    o.add_argument("project", type=Path, help="a project folder, its data folder or its master.json")
    o.add_argument("file", help="the clip as clips.json names it (e.g. IMG_9841.MOV or day2/IMG_1.JPG)")
    o.add_argument("--turn", type=int, default=0, choices=TURNS, help="clockwise degrees (default 0)")
    o.add_argument("--flip", action="store_true", help="mirror left-right (after the turn)")
    b = sub.add_parser("build", help="render the reel a master file describes")
    b.add_argument("master", type=Path)
    b.add_argument("-o", "--output", type=Path)
    b.add_argument("--source", type=Path, help="folder with the original footage")
    b.add_argument("--dry-run", action="store_true")
    a, extra = ap.parse_known_args(argv)
    if a.cmd != "build" and extra:
        ap.error(f"unrecognized arguments: {' '.join(extra)}")
    if a.cmd == "serve":
        return serve(a.root, a.port, not a.no_browser)
    if a.cmd == "new":
        return cmd_new(a.footage, a.name, a.parent, a.music, a.port, not a.no_browser, not a.no_photos)
    if a.cmd == "setup":
        return cmd_setup(a.project, a.steps)
    if a.cmd == "orient":
        try:
            print("\n".join(set_orient(locate(a.project)["data"], a.file, a.turn, a.flip)))
        except (ValueError, OSError) as e:
            print(f"orient: {e}", file=sys.stderr)
            return 2
        return 0
    return build(a.master, a.output, a.source, a.dry_run, extra)


if __name__ == "__main__":
    raise SystemExit(main())
