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
        if self.path.split("?")[0] == "/api/master":
            return self._json(200, load_master(self.root))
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

    def do_POST(self):
        m = re.match(r"^/api/master/(\w+)$", self.path)
        if not m:
            return self._json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
            master = save_section(self.root, m.group(1), payload)
            return self._json(200, {"ok": True, "saved": master[m.group(1)]["saved"], "file": str(self.root / MASTER)})
        except Exception as e:                     # report, never crash the server
            return self._json(400, {"error": str(e)})


def serve(root: Path, port: int, open_browser: bool) -> None:
    Handler.root = root.resolve()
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
    print("shots:", shots_txt)
    print("run:", " ".join(f'"{c}"' if " " in c else c for c in cmd))
    return subprocess.call(cmd, cwd=str(Path(__file__).resolve().parent.parent))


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
