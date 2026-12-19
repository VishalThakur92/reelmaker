"""Thin wrappers around ffmpeg/ffprobe. Everything else in reelmaker goes through here."""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".mts", ".3gp"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"}
PLAIN_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp"}
from .decode import CONVERT_EXTS as _CONVERT_EXTS  # noqa: E402
IMAGE_EXTS = PLAIN_IMAGE_EXTS | _CONVERT_EXTS
MEDIA_EXTS = VIDEO_EXTS | IMAGE_EXTS


def is_image(path) -> bool:
    from pathlib import Path as _P
    return _P(path).suffix.lower() in IMAGE_EXTS


class FFError(RuntimeError):
    pass


def run(args: list[str], *, capture: bool = True,
        cwd: str | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        args,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE,
        cwd=cwd,
        check=False,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-25:]
        raise FFError("\n".join([" ".join(args[:3]) + " ... failed:", *tail]))
    return proc


def check_tools() -> None:
    for exe in (FFMPEG, FFPROBE):
        if shutil.which(exe) is None and not Path(exe).exists():
            raise FFError(f"{exe} not found on PATH. Install ffmpeg and retry.")


@dataclass
class MediaInfo:
    path: Path
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    rotation: int = 0
    color_transfer: str = ""
    color_primaries: str = ""
    pix_fmt: str = ""
    color_space: str = ""       # the YUV matrix tag (ffprobe color_space)

    @property
    def is_hdr(self) -> bool:
        """True for PQ or HLG footage, which must be tone mapped before anything
        else looks at it. Phones shoot HLG by default, so this is common.
        Decided by the transfer alone: SDR footage in BT.2020 primaries (bt709
        transfer) was tone mapped too and came out 36% darker (see is_wide_sdr)."""
        return self.color_transfer in ("smpte2084", "arib-std-b67")

    @property
    def is_wide_sdr(self) -> bool:
        """SDR footage in BT.2020 primaries: needs a gamut conversion to BT.709,
        but no tone curve."""
        return self.color_primaries == "bt2020" and not self.is_hdr

    @property
    def aspect(self) -> float:
        return self.width / self.height if self.height else 1.0

    @property
    def is_vertical(self) -> bool:
        return self.aspect < 1.0


def _fraction(text: str) -> float:
    if not text:
        return 0.0
    if "/" in text:
        num, _, den = text.partition("/")
        try:
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        except ValueError:
            return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


_PROBE_CACHE: dict[tuple, "MediaInfo"] = {}


def probe(path: str | Path) -> MediaInfo:
    """Read stream geometry and duration. Honours display rotation metadata.

    Memoised: the render graph asks about every segment's source, and spawning
    an ffprobe per segment costs more than the decoding does.
    """
    path = Path(path)
    try:
        st = path.stat()
        key = (str(path.resolve()), st.st_size, int(st.st_mtime))
    except OSError:
        key = (str(path), 0, 0)
    hit = _PROBE_CACHE.get(key)
    if hit is not None:
        return hit
    out = run([
        FFPROBE, "-v", "error", "-print_format", "json",
        "-show_streams", "-show_format", str(path),
    ]).stdout
    data = json.loads(out)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise FFError(f"{path.name}: no video stream")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)

    rotation = 0
    for sd in video.get("side_data_list", []) or []:
        if "rotation" in sd:
            try:
                rotation = int(round(float(sd["rotation"]))) % 360
            except (TypeError, ValueError):
                rotation = 0
    tag_rot = (video.get("tags") or {}).get("rotate")
    if not rotation and tag_rot:
        try:
            rotation = int(float(tag_rot)) % 360
        except ValueError:
            rotation = 0
    if not rotation and path.suffix.lower() in PLAIN_IMAGE_EXTS:
        # ffmpeg applies a photo's EXIF orientation when it decodes it, but
        # ffprobe reports the stored size: a portrait photo tagged 6 or 8 was
        # cropped as if it were landscape.
        try:
            from PIL import Image
            with Image.open(path) as im:
                if im.getexif().get(0x0112) in (5, 6, 7, 8):
                    rotation = 90
        except Exception:
            pass
    if rotation in (90, 270):
        width, height = height, width

    fps = _fraction(video.get("avg_frame_rate") or "") or _fraction(video.get("r_frame_rate") or "") or 30.0

    duration = 0.0
    for candidate in (video.get("duration"), (data.get("format") or {}).get("duration")):
        try:
            duration = float(candidate)
            if duration > 0:
                break
        except (TypeError, ValueError):
            continue
    if duration <= 0:
        # Container lied; count frames the slow but certain way.
        res = run([
            FFPROBE, "-v", "error", "-select_streams", "v:0",
            "-count_frames", "-show_entries", "stream=nb_read_frames",
            "-print_format", "csv=p=0", str(path),
        ]).stdout.decode().strip()
        try:
            duration = int(res) / fps
        except ValueError:
            duration = 0.0

    info = MediaInfo(path, duration, width, height, fps, has_audio, rotation,
                     str(video.get("color_transfer") or ""),
                     str(video.get("color_primaries") or ""),
                     str(video.get("pix_fmt") or ""),
                     str(video.get("color_space") or ""))
    _PROBE_CACHE[key] = info
    return info


def probe_audio_duration(path: str | Path) -> float:
    out = run([
        FFPROBE, "-v", "error", "-show_entries", "format=duration",
        "-print_format", "csv=p=0", str(path),
    ]).stdout.decode().strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def gray_frames(path: str | Path, fps: float, width: int, height: int) -> np.ndarray:
    """Decode the whole clip as a small grayscale cube: (frames, height, width), float32 0..1."""
    args = [
        FFMPEG, "-v", "error", "-i", str(path),
        "-an", "-sn", "-dn",
        "-vf", f"fps={fps},scale={width}:{height}:flags=bilinear,format=gray",
        "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ]
    raw = run(args).stdout
    frame_bytes = width * height
    count = len(raw) // frame_bytes
    if count == 0:
        return np.zeros((0, height, width), dtype=np.float32)
    buf = np.frombuffer(raw[: count * frame_bytes], dtype=np.uint8)
    return (buf.reshape(count, height, width).astype(np.float32) / 255.0)


def pcm_mono(path: str | Path, sample_rate: int = 22050, start: float = 0.0,
             duration: float | None = None) -> np.ndarray:
    """Decode audio to mono float32 at sample_rate. Empty array when there is no audio."""
    args = [FFMPEG, "-v", "error"]
    if start:
        args += ["-ss", f"{start:.3f}"]
    args += ["-i", str(path)]
    if duration:
        args += ["-t", f"{duration:.3f}"]
    args += ["-vn", "-ac", "1", "-ar", str(sample_rate), "-f", "f32le", "-"]
    try:
        raw = run(args).stdout
    except FFError:
        return np.zeros(0, dtype=np.float32)
    if not raw:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw, dtype=np.float32).copy()


def collect_media(inputs: list[str], exts: set[str]) -> list[Path]:
    """Expand files, directories and globs into a sorted list of media paths."""
    found: list[Path] = []
    for item in inputs:
        p = Path(item)
        if p.is_dir():
            found += [c for c in sorted(p.rglob("*")) if c.suffix.lower() in exts and c.is_file()]
        elif p.is_file():
            found.append(p)
        else:
            import glob as _glob    # Path().glob rejects absolute patterns
            matches = sorted(Path(m) for m in _glob.glob(item, recursive=True))
            found += [m for m in matches if m.is_file() and m.suffix.lower() in exts]
    seen: set[Path] = set()
    unique: list[Path] = []
    for f in found:
        rp = f.resolve()
        if rp not in seen:
            seen.add(rp)
            unique.append(f)
    return unique
