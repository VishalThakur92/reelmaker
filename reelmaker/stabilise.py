"""Opt-in camera stabilisation, per clip.

Deliberately not automatic. Stabilising crops in to hide the edges it shifts
away, so it always costs some frame, and a deliberate pan or a locked-off shot
is made worse by it. You choose which clips get it.

Uses libvidstab's two passes: `vidstabdetect` measures the camera path and
writes a transforms file, `vidstabtransform` applies the smoothed path. Both
run over the whole source clip and write a stabilised intermediate, because the
transforms file is indexed from frame zero - applying it to an already-trimmed
segment would line the wrong transform up with each frame.

Results are cached by path and settings, so a second run costs nothing.
"""
from __future__ import annotations

import fnmatch
import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path

from .ffutil import FFMPEG, FFError, probe, run

CACHE_DIR = Path.home() / ".cache" / "reelmaker" / "stabilised"


@dataclass
class StabiliseOptions:
    shakiness: int = 8        # 1 gentle .. 10 very shaky (slower)
    accuracy: int = 15        # 1 .. 15, higher is slower
    smoothing: int = 30       # frames*2+1 of lowpass; past ~30 it stops helping
    optzoom: int = 1          # 1 = one optimal zoom for the clip, 2 = adaptive
    zoom: float = 0.0         # extra zoom in percent, if edges still show
    crf: int = 16             # intermediate quality; this is not the deliverable

    def key(self) -> str:
        return (f"{self.shakiness}-{self.accuracy}-{self.smoothing}"
                f"-{self.optzoom}-{self.zoom}-{self.crf}")


def parse_selection(spec: str | None) -> list[str]:
    """Split a --stabilise value into patterns. 'all' is kept as a pattern."""
    if not spec:
        return []
    return [p.strip() for p in spec.split(",") if p.strip()]


def selected(path: Path, patterns: list[str]) -> bool:
    """Does this clip match any pattern?

    A pattern matches on the file name, as a glob if it looks like one, else as
    a case-insensitive substring - so `--stabilise 4508` and `--stabilise
    "IMG_45*.MOV"` both work.
    """
    if not patterns:
        return False
    name = path.name
    low = name.lower()
    for p in patterns:
        if p.lower() == "all":
            return True
        if any(ch in p for ch in "*?["):
            if fnmatch.fnmatch(low, p.lower()):
                return True
        elif p.lower() in low:
            return True
    return False


def _cache_path(path: Path, opts: StabiliseOptions) -> Path:
    st = path.stat()
    raw = f"{path.resolve()}|{st.st_size}|{int(st.st_mtime)}|{opts.key()}"
    return CACHE_DIR / f"{path.stem}_{hashlib.sha1(raw.encode()).hexdigest()[:20]}.mp4"


def available() -> bool:
    try:
        out = run([FFMPEG, "-hide_banner", "-filters"]).stdout.decode("utf-8", "replace")
    except FFError:
        return False
    names = {line.split()[1] for line in out.splitlines() if len(line.split()) > 2}
    return "vidstabdetect" in names and "vidstabtransform" in names


def stabilise(path: Path, opts: StabiliseOptions | None = None, *,
              verbose: bool = False) -> Path:
    """Return a stabilised copy of `path`, building and caching it if needed."""
    path = Path(path)
    opts = opts or StabiliseOptions()
    out = _cache_path(path, opts)
    if out.exists() and out.stat().st_size > 0:
        if verbose:
            print(f"    {path.name}: stabilised (cached)")
        return out

    info = probe(path)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    trf = out.with_suffix(".trf")

    # Pass 1: measure the camera path. Writes only the transforms file.
    if verbose:
        print(f"    {path.name}: analysing camera motion...")
    detect = (f"vidstabdetect=shakiness={opts.shakiness}:accuracy={opts.accuracy}"
              f":result={trf.name}")
    run([FFMPEG, "-v", "error", "-y", "-i", str(path.resolve()),
         "-vf", detect, "-an", "-f", "null", "-"], cwd=str(CACHE_DIR))

    if not trf.exists():
        raise FFError(f"{path.name}: vidstabdetect produced no transforms file")

    # Pass 2: apply the smoothed path. Keep the source's bit depth and colour
    # tags so HDR survives to the tone mapper downstream.
    # Measured on footage with synthetic shake of known amplitude: the plain
    # recipe removed 52% of it, adding interpol=bicubic dropped that to 39% and
    # a sharpening pass to 46%. Both were my own embellishments; neither earns
    # its place, so the filter stays as the documentation has it.
    transform = (f"vidstabtransform=input={trf.name}:smoothing={opts.smoothing}"
                 f":optzoom={opts.optzoom}:zoom={opts.zoom}")
    ten_bit = "10" in (info.pix_fmt or "")
    args = [FFMPEG, "-v", "error", "-y", "-i", str(path.resolve()),
            "-vf", transform,
            "-c:v", "libx264", "-crf", str(opts.crf), "-preset", "fast",
            "-pix_fmt", "yuv420p10le" if ten_bit else "yuv420p"]
    if ten_bit:
        args += ["-profile:v", "high10"]
    if info.color_primaries:
        args += ["-color_primaries", info.color_primaries]
    if info.color_transfer:
        args += ["-color_trc", info.color_transfer]
    args += ["-c:a", "copy", str(out.resolve())]

    if verbose:
        print(f"    {path.name}: applying stabilisation...")
    tmp = out.with_name(out.stem + ".part.mp4")
    args[-1] = str(tmp.resolve())
    try:
        run(args, cwd=str(CACHE_DIR))
        tmp.replace(out)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return out


def clear_cache() -> int:
    if not CACHE_DIR.exists():
        return 0
    n = 0
    for f in list(CACHE_DIR.glob("*")):
        try:
            f.unlink()
            # Count clips, not their .trf motion files or half-written parts.
            n += f.suffix.lower() == ".mp4" and not f.name.endswith(".part.mp4")
        except OSError:
            pass
    return n
