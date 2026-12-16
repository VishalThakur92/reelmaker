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
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MASTER = "master.json"
SECTIONS = ("picks", "music", "transitions", "shots")


def load_master(root: Path) -> dict:
    p = root / MASTER
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"version": 1}


def save_section(root: Path, section: str, payload: dict) -> dict:
    if section not in SECTIONS:
        raise ValueError(f"unknown section {section!r}")
    master = load_master(root)
    p = root / MASTER
    if p.exists():
        hist = root / "history"
        hist.mkdir(exist_ok=True)
        shutil.copy2(p, hist / f"master_{time.strftime('%Y%m%d_%H%M%S')}.json")
    payload = dict(payload)
    payload["saved"] = time.strftime("%Y-%m-%d %H:%M:%S")
    master[section] = payload
    master["updated"] = payload["saved"]
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(master, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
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
        body["state"] = {"shots_state": json.dumps({"shots": shots, "music": sh.get("music")})}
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


class Renderer:
    """Renders the reel in the background when the Render button is pressed.

    Pressing Render again while one is running restarts it from the latest
    master. The finished reel replaces the previous one only when it is complete."""

    def __init__(self, root: Path):
        self.root = root
        self.lock = threading.Lock()
        self.pending = False
        self.proc: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self.status = {"state": "idle", "version": 0, "message": "", "started": None,
                       "finished": None, "seconds": None, "last_seconds": None, "file": None}
        out = self._out_path()
        if out and out.exists():
            self.status.update(state="done", version=int(out.stat().st_mtime), file="/render/latest.mp4",
                               finished=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(out.stat().st_mtime)),
                               message="last render")

    def _out_path(self) -> Path | None:
        sh = load_master(self.root).get("shots") or {}
        return self.root.parent / "studio_out" / f"{sh.get('name') or 'studio'}.mp4" if sh else None

    def schedule(self, why: str) -> None:
        with self.lock:
            self.pending = True
            self.status.update(state="queued", message=why)
            if self.proc and self.proc.poll() is None:
                kill_tree(self.proc)                      # a newer master supersedes this render
            if not self.thread or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()

    def cancel(self) -> None:
        """Stop the render that is queued or running; the previous reel stays as it was."""
        with self.lock:
            self.pending = False
            self.cancelled = True
            if self.proc and self.proc.poll() is None:
                kill_tree(self.proc)
        out = self._out_path()
        prev = out.exists() if out else False
        self.status.update(state="done" if prev else "idle", message="render cancelled",
                           file="/render/latest.mp4" if prev else None)

    def _run(self) -> None:
        while True:
            time.sleep(2.0)                           # let a burst of saves settle
            with self.lock:
                if not self.pending:
                    return
                self.pending = False
                self.cancelled = False
            out = self._out_path()
            if not out:
                self.status.update(state="error", message="no shot list in the master yet")
                return
            tmp = out.with_name(out.stem + ".rendering.mp4")
            try:
                cmd, cwd, _ = prepare_build(self.root / MASTER, tmp, None, False, ["-q"])
            except SystemExit as e:
                self.status.update(state="error", message=str(e))
                continue
            t0 = time.time()
            self.status.update(state="rendering", started=time.strftime("%H:%M:%S"), seconds=None)
            log = self.root / "render.log"
            with open(log, "w", encoding="utf-8") as lf:
                with self.lock:
                    self.proc = subprocess.Popen(cmd, cwd=cwd, stdout=lf, stderr=subprocess.STDOUT)
                rc = self.proc.wait()
            with self.lock:
                superseded = self.pending
                cancelled = getattr(self, "cancelled", False)
            if cancelled:
                for _ in range(20):                       # the file can stay locked for a moment after the kill
                    try:
                        tmp.unlink(missing_ok=True)
                        break
                    except PermissionError:
                        time.sleep(0.25)
                for f in tmp.parent.glob("tmp*.txt"):      # the killed render's filter graph
                    try:
                        if f.stat().st_mtime >= t0 - 1:
                            f.unlink()
                    except OSError:
                        pass
                continue                              # cancel() already set the status
            if superseded:
                continue                              # killed for a newer request: go again
            if rc == 0 and tmp.exists():
                os.replace(tmp, out)
                secs = round(time.time() - t0)
                self.status.update(state="done", version=int(time.time()), file="/render/latest.mp4",
                                   finished=time.strftime("%Y-%m-%d %H:%M:%S"), seconds=secs, last_seconds=secs,
                                   message="rendered from the master saved " + (load_master(self.root).get("updated") or ""))
            else:
                tail = log.read_text(encoding="utf-8", errors="replace")[-600:] if log.exists() else ""
                self.status.update(state="error", message="render failed: " + tail.strip().splitlines()[-1:][0]
                                   if tail.strip() else "render failed")

    def info(self) -> dict:
        d = dict(self.status)
        if d["state"] == "rendering" and self.status.get("started"):
            d["elapsed"] = None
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
        if route == "/render/latest.mp4":
            out = self.renderer._out_path()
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
        if self.path == "/api/render":
            self.renderer.schedule("Render pressed")
            return self._json(200, self.renderer.info())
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
            return self._json(200, {"ok": True, "saved": master[sec]["saved"], "file": str(self.root / MASTER),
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
