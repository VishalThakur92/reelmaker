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
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MASTER = "master.json"
SECTIONS = ("picks", "music", "transitions", "shots")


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


def save_section(root: Path, section: str, payload: dict) -> dict:
    if section not in SECTIONS:
        raise ValueError(f"unknown section {section!r}")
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
    try:
        st = json.loads(((m.get("picks") or {}).get("state") or {}).get("picks") or "{}")
    except ValueError:
        st = {}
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


def make_proxy(root: Path, stem: str) -> Path | None:
    """A light H.264 copy of a source clip for the browser, made the first time it is asked for."""
    out = root / "proxy" / f"{stem}.mp4"
    if out.exists():
        return out
    m = load_master(root)
    src_dir = Path((m.get("shots") or {}).get("source") or m.get("source") or "")
    cands = [p for p in src_dir.glob(stem + ".*")] if src_dir.is_dir() else []
    if not cands:
        return None
    cat = root / "clips.json"
    meta = {}
    if cat.exists():
        meta = next((i for i in json.loads(cat.read_text(encoding="utf-8")) if i["file"] == cands[0].name), {})
    from . import vfx
    vf = (vfx.tonemap_filters("hable") if meta.get("hdr") else []) + \
         ["scale=540:960" if meta.get("vertical") else "scale=960:540", "fps=30", "format=yuv420p"]
    out.parent.mkdir(exist_ok=True)
    tmp = out.with_suffix(".part.mp4")
    with _proxy_lock:
        if out.exists():
            return out
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(cands[0]), "-an", "-vf", ",".join(vf),
                            "-c:v", "libx264", "-crf", "27", "-preset", "veryfast", "-g", "10",
                            "-movflags", "+faststart", str(tmp)], capture_output=True)
        if r.returncode != 0:
            return None
        os.replace(tmp, out)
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
    try:
        st = json.loads(((m.get("picks") or {}).get("state") or {}).get("picks") or "{}")
    except ValueError:
        return []
    picked = [i for i in cat if st.get(str(i["id"])) in ("love", "ok")]
    pfiles = {i["file"] for i in picked}
    if not pfiles:
        return []
    by_file = {i["file"]: i for i in cat}
    shots = sh["shots"]
    used = {x["file"] for x in shots}
    changes = []
    for n, x in enumerate(shots, 1):
        if x["file"] in pfiles:
            continue
        old = by_file.get(x["file"], {})
        free = [i for i in picked if i["file"] not in used]
        if not free:
            changes.append(f"shot {n}: {x['file']} is no longer picked, but every picked clip is already in the reel")
            continue
        def rank(i):
            return (st.get(str(i["id"])) != "love", i.get("cat") != old.get("cat"),
                    i.get("vertical") != old.get("vertical"), -i["id"])
        new = sorted(free, key=rank)[0]
        span = float(x["dur"]) * float(x.get("speed") or 1)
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


LOOK_REPORT_VERSION = 2   # 2: glow_damp and bloom for the preview; no blur on ramps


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
        try:
            cmd, cwd, _ = prepare_build(root / MASTER, root / "_look_report.mp4", None, False,
                                        ["-q", "--look-report", str(out)])
        except SystemExit as e:
            return 400, {"error": str(e)}
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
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
    """An export made from the Custom options in the Export pop-up."""
    w, h = int(c.get("width", 1080)), int(c.get("height", 1920))
    fps = int(c.get("fps", 30))
    if fps not in (24, 25, 30, 50, 60):
        raise ValueError("frame rate must be 24, 25, 30, 50 or 60")
    if not (360 <= w <= 4320 and 640 <= h <= 7680):
        raise ValueError("size out of range")
    mbps = float(c.get("mbps", 20))
    codec = "hevc" if c.get("codec") == "hevc" else "h264"
    audio = f"{int(c.get('audio_kbps', 192))}k"
    return dict(kind="export", label=f"Custom: {w}x{h}, {fps} fps, {mbps:g} Mbps, {codec.upper()}",
                args=["--size", f"{w}x{h}", "--fps", str(fps), "--bitrate", f"{mbps:g}", "--two-pass", "--codec", codec,
                      "--preset", "slow", "--audio-bitrate", audio],
                out=f"exports/{{name}}_custom_{w}x{h}_{fps}fps_{codec}.mp4")


class Renderer:
    """Runs renders and exports in the background, one at a time.

    A new render replaces a render that is queued or running (only the latest
    matters); exports queue behind it and are never cancelled by a render. Each
    job writes to a temporary file and replaces its output only when complete."""

    def __init__(self, root: Path):
        self.root = root
        self.lock = threading.Lock()
        self.queue: list[dict] = []
        self.current: dict | None = None
        self.proc: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self.cancelled = False
        self.status = {"state": "idle", "version": 0, "message": "", "started": None,
                       "finished": None, "seconds": None, "last_seconds": None, "file": None}
        self.latest = None
        self.latest_label = None
        for prof in ("best", "preview"):                 # the most recent render is the one to watch
            out = self._path(PROFILES[prof])
            if out and out.exists() and (self.latest is None or out.stat().st_mtime > self.latest.stat().st_mtime):
                self.latest, self.latest_label = out, PROFILES[prof]["label"]
        if self.latest:
            self.status.update(state="done", version=int(self.latest.stat().st_mtime), file="/render/latest.mp4",
                               finished=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.latest.stat().st_mtime)),
                               message="last render", label=self.latest_label)

    def _name(self) -> str | None:
        sh = load_master(self.root).get("shots") or {}
        return (sh.get("name") or "studio") if sh else None

    def _path(self, prof: dict) -> Path | None:
        name = self._name()
        return self.root.parent / "studio_out" / prof["out"].format(name=name) if name else None

    def _out_path(self) -> Path | None:                 # kept for callers that want the watchable reel
        return self.latest or self._path(PROFILES["best"])

    def schedule(self, why: str, prof: dict | None = None) -> None:
        prof = prof or PROFILES["best"]
        job = dict(prof, why=why, queued_at=time.time())
        with self.lock:
            if prof["kind"] == "render":
                self.queue = [j for j in self.queue if j["kind"] != "render"]
                self.queue.insert(0, job)                 # renders go first; a newer one replaces older
                if self.current and self.current["kind"] == "render" and self.proc and self.proc.poll() is None:
                    self.superseded = True
                    kill_tree(self.proc)
            else:
                self.queue.append(job)
            if not self.current:
                self.status.update(state="queued", message=why, label=job["label"], kind=job["kind"])
            if not self.thread or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()

    def cancel(self) -> None:
        """Stop the job that is running and everything queued; finished files stay as they were."""
        with self.lock:
            self.queue = []
            self.cancelled = True
            if self.proc and self.proc.poll() is None:
                kill_tree(self.proc)
        prev = self.latest is not None and self.latest.exists()
        self.status.update(state="done" if prev else "idle", message="render cancelled",
                           file="/render/latest.mp4" if prev else None, label=self.latest_label, kind="render")

    def _run(self) -> None:
        try:
            self._loop()
        except Exception as e:                        # never leave the status stuck on "rendering"
            self.status.update(state="error", message=f"render failed: {e}")
            with self.lock:
                self.current = None

    def _publish(self, tmp: Path, out: Path) -> Path:
        """Put the finished file in place. On Windows a file that is being played
        (Watch reel streams it) cannot be replaced, so retry, and if it stays locked
        keep the new file under its own name."""
        out.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(20):
            try:
                os.replace(tmp, out)
                return out
            except PermissionError:
                time.sleep(0.5)
        alt = out.with_name(f"{out.stem}_{time.strftime('%H%M%S')}{out.suffix}")
        os.replace(tmp, alt)
        return alt

    def _loop(self) -> None:
        time.sleep(1.0)
        while True:
            with self.lock:
                if not self.queue:
                    self.current = None
                    return
                job = self.queue.pop(0)
                self.current = job
                self.cancelled = False
                self.superseded = False
            out = self._path(job)
            if not out:
                self.status.update(state="error", message="no shot list in the master yet")
                continue
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(out.stem + ".rendering.mp4")
            # --preview names its file *_preview itself
            made = tmp.with_name(tmp.stem + "_preview" + tmp.suffix) if "--preview" in job["args"] else tmp
            try:
                cmd, cwd, _ = prepare_build(self.root / MASTER, tmp, None, False, ["-q"] + job["args"])
            except SystemExit as e:
                self.status.update(state="error", message=str(e))
                continue
            t0 = time.time()
            self.status.update(state="rendering", started=time.strftime("%H:%M:%S"), seconds=None,
                               label=job["label"], kind=job["kind"], message=job["why"])
            log = self.root / "render.log"
            self.progress_file.unlink(missing_ok=True)
            self.t_start = time.time()
            self._shown = None
            env = dict(os.environ, REELMAKER_PROGRESS=str(self.progress_file))
            with open(log, "w", encoding="utf-8") as lf:
                with self.lock:
                    self.proc = subprocess.Popen(cmd, cwd=cwd, stdout=lf, stderr=subprocess.STDOUT, env=env)
                rc = self.proc.wait()
            self._learn()
            with self.lock:
                superseded, cancelled = self.superseded, self.cancelled
            if cancelled or superseded:
                for _ in range(20):                       # the file can stay locked for a moment after the kill
                    try:
                        made.unlink(missing_ok=True)
                        break
                    except PermissionError:
                        time.sleep(0.25)
                for f in made.parent.glob("tmp*.txt"):     # the killed render's filter graph
                    try:
                        if f.stat().st_mtime >= t0 - 1:
                            f.unlink()
                    except OSError:
                        pass
                continue                              # cancel() set the status; a superseding render is queued
            if rc == 0 and made.exists():
                final = self._publish(made, out)
                secs = round(time.time() - t0)
                if job["kind"] == "render":
                    self.latest, self.latest_label = final, job["label"]
                    self.status.update(state="done", version=int(time.time()), file="/render/latest.mp4",
                                       finished=time.strftime("%Y-%m-%d %H:%M:%S"), seconds=secs, last_seconds=secs,
                                       label=job["label"], kind="render",
                                       message="rendered from the master saved " + (load_master(self.root).get("updated") or ""))
                else:
                    self.last_export = dict(path=str(final), label=job["label"], seconds=secs,
                                            size_mb=round(final.stat().st_size / 1e6, 1),
                                            finished=time.strftime("%H:%M:%S"))
                    self.status.update(state="exported", seconds=secs, kind="export", label=job["label"],
                                       export=self.last_export, version=int(time.time()),
                                       file="/render/latest.mp4" if self.latest else None,
                                       message=f"exported {final.name}")
            else:
                tail = log.read_text(encoding="utf-8", errors="replace")[-600:] if log.exists() else ""
                self.status.update(state="error", message="render failed: " + tail.strip().splitlines()[-1:][0]
                                   if tail.strip() else "render failed")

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

    def do_GET(self):
        route = self.path.split("?")[0]
        if route == "/api/master":
            return self._json(200, load_master(self.root))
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
                return self._send_file(out)
        pm = re.match(r"^/proxy/([\w.\-]+)\.mp4$", route)
        if pm and not (self.root / "proxy" / f"{pm.group(1)}.mp4").exists():
            if make_proxy(self.root, pm.group(1)) is None:
                return self._json(404, {"error": "no source clip for " + pm.group(1)})
        rng = self.headers.get("Range")
        path = Path(self.translate_path(self.path))
        if rng and path.is_file():
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            size = path.stat().st_size
            if m:
                a = int(m.group(1)) if m.group(1) else max(0, size - int(m.group(2) or 0))
                b = int(m.group(2)) if m.group(1) and m.group(2) else size - 1
                b = min(b, size - 1)
                if a > b:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Type", mimetypes.guess_type(str(path))[0] or "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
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
                        except (BrokenPipeError, ConnectionResetError):
                            return
                        left -= len(chunk)
                return
        return super().do_GET()

    def _send_file(self, path: Path):
        """Serve a file outside the picker folder (the rendered reel), with byte ranges."""
        size = path.stat().st_size
        rng = self.headers.get("Range")
        a, b = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
        if m and (m.group(1) or m.group(2)):
            a = int(m.group(1)) if m.group(1) else max(0, size - int(m.group(2)))
            b = min(int(m.group(2)), size - 1) if m.group(1) and m.group(2) else size - 1
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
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
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def do_POST(self):
        if self.path in ("/api/render", "/api/export", "/api/reveal"):
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            except ValueError:
                return self._json(400, {"error": "bad request"})
            if self.path == "/api/render":
                prof = PROFILES.get(body.get("profile", "best"))
                if not prof or prof["kind"] != "render":
                    return self._json(400, {"error": "unknown render profile"})
                self.renderer.schedule("Render pressed", prof)
                return self._json(200, self.renderer.info())
            if self.path == "/api/export":
                try:
                    prof = custom_profile(body.get("custom") or {}) if body.get("preset") == "custom" \
                        else PROFILES.get(body.get("preset", ""))
                except (ValueError, TypeError) as e:
                    return self._json(400, {"error": str(e)})
                if not prof or prof["kind"] != "export":
                    return self._json(400, {"error": "unknown export preset"})
                self.renderer.schedule("Export pressed", prof)
                return self._json(200, self.renderer.info())
            # reveal: open Explorer at a file the Studio made, and nothing else
            target = Path(body.get("path", "")).resolve()
            allowed = (self.root.parent / "studio_out").resolve()
            if not str(target).startswith(str(allowed)) or not target.exists():
                return self._json(400, {"error": "not a Studio output"})
            if os.name == "nt":
                subprocess.Popen(["explorer", "/select,", str(target)])
            return self._json(200, {"ok": True})
        if self.path == "/api/render/cancel":
            self.renderer.cancel()
            return self._json(200, self.renderer.info())
        m = re.match(r"^/api/master/(\w+)$", self.path)
        if not m:
            return self._json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
            sec = m.group(1)
            master = save_section(self.root, sec, payload)
            changes = reconcile_reel(self.root) if sec in ("picks", "shots") else []
            return self._json(200, {"ok": True, "saved": master[sec]["saved"], "rev": master[sec]["rev"],
                                    "file": str(self.root / MASTER),
                                    "changes": changes, "render": self.renderer.info()})
        except Exception as e:                     # report, never crash the server
            return self._json(400, {"error": str(e)})


def serve(root: Path, port: int, open_browser: bool) -> None:
    Handler.root = root.resolve()
    Handler.renderer = Renderer(Handler.root)
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        url = f"http://127.0.0.1:{port}/"
        print(f"Studio already running at {url}")
        if open_browser:
            webbrowser.open(url)
        return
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
        fx = s.get("fx") or {}
        if fx.get("enabled") is False:
            opts.append("fx=off")
        if fx.get("grade") in ("off", "custom"):
            opts.append(f"grade={fx['grade']}")
            if fx["grade"] == "custom":
                c = fx.get("custom") or {}
                for key, name in (("gsat", "saturation"), ("gcon", "contrast"), ("gwarm", "warmth"), ("gbri", "brightness")):
                    if c.get(name) is not None:
                        opts.append(f"{key}={float(c[name]):.3f}")
        if fx.get("motion_blur") in ("auto", "light", "off"):
            opts.append(f"blur={fx['motion_blur']}")
        out.append(f"{s['file']:24} {float(s['in']):7.3f} {float(s['dur']):.4f} {' '.join(opts)}".rstrip()
                   + f"   # {i}" + (f" {s['note']}" if s.get("note") else ""))
    return out


def build(master_path: Path, out: Path | None, source: Path | None, dry: bool, extra: list[str]) -> int:
    cmd, cwd, _ = prepare_build(master_path, out, source, dry, extra)
    print("run:", " ".join(f'"{c}"' if " " in c else c for c in cmd))
    return subprocess.call(cmd, cwd=cwd)


def prepare_build(master_path: Path, out: Path | None, source: Path | None, dry: bool,
                  extra: list[str]) -> tuple[list[str], str, Path]:
    """Write the --shots file, link the clips, and return (command, cwd, output path)."""
    master_path = master_path.resolve()
    m = json.loads(master_path.read_text(encoding="utf-8"))
    sh = m.get("shots")
    if not sh or not sh.get("shots"):
        raise SystemExit("master has no shot list yet: open the Shot console and press Save")
    root = master_path.parent
    proj = root.parent
    src = Path(source or sh.get("source") or m.get("source") or "")
    if not src.is_dir():
        raise SystemExit(f"footage folder not found: {src!s} (pass --source)")
    name = sh.get("name") or "studio"
    shots_txt = root / f"{name}_shots.txt"
    shots_txt.write_text("# built from master.json by reelmaker.studio\n" + "\n".join(shot_lines(sh["shots"])) + "\n",
                         encoding="utf-8")
    inputs = proj / "inputs" / f"studio_{name}"
    inputs.mkdir(parents=True, exist_ok=True)
    wanted = {s["file"] for s in sh["shots"]}
    for f in inputs.iterdir():                         # drop links to clips no longer used
        if f.name not in wanted:
            f.unlink()
    for f in wanted:
        dst = inputs / f
        if not dst.exists():
            os.link(src / f, dst)                       # hard link: no copy of the media
    mu = sh.get("music") or {}
    out = out or (proj / "studio_out" / f"{name}.mp4")
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "reelmaker", str(inputs), "--shots", str(shots_txt),
           "-s", sh.get("style", "vlog"), "--no-transitions", "--no-place-cards",
           "--comp-zoom", str(sh.get("comp_zoom", 1.0)), "--punch", sh.get("punch", "off"), "-o", str(out)]
    if mu.get("file"):
        cmd += ["-m", mu["file"], "--music-start", f"{float(mu.get('start', 0)):.3f}",
                "--music-fade-out", f"{float(mu.get('fade_out', 0.3)):.2f}"]
    cmd += ["--keep-audio"] if sh.get("keep_audio") else ["--no-keep-audio"]
    if sh.get("look"):
        cmd += ["--look", json.dumps(sh["look"], separators=(",", ":"))]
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
