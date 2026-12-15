"""HEIC/HEIF and camera RAW support.

ffmpeg cannot read these, so they are decoded in Python and written out as a
high-quality intermediate that the rest of the pipeline treats as an ordinary
photo. Conversions are cached on disk, keyed by path + size + mtime, so a second
run over the same folder costs nothing.

Nothing here is required: if the optional decoders are missing, those files are
skipped with an install hint and every other format still works.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np

RAW_EXTS = {
    ".dng", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".sr2", ".srf",
    ".raf", ".orf", ".rw2", ".pef", ".srw", ".raw", ".rwl", ".3fr", ".fff",
    ".iiq", ".mos", ".mrw", ".x3f", ".kdc", ".dcr", ".erf", ".mef", ".dcs",
}
HEIF_EXTS = {".heic", ".heif", ".hif", ".avif"}
CONVERT_EXTS = RAW_EXTS | HEIF_EXTS

CACHE_DIR = Path.home() / ".cache" / "reelmaker" / "converted"
MAX_EDGE = 4096          # plenty for a 1080x1920 crop, and far faster than full size
JPEG_QUALITY = 96

_heif_registered = False


class DecodeError(RuntimeError):
    pass


def is_raw(path) -> bool:
    return Path(path).suffix.lower() in RAW_EXTS


def is_heif(path) -> bool:
    return Path(path).suffix.lower() in HEIF_EXTS


def needs_conversion(path) -> bool:
    return Path(path).suffix.lower() in CONVERT_EXTS


def _register_heif() -> bool:
    global _heif_registered
    if _heif_registered:
        return True
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
        try:
            pillow_heif.register_avif_opener()
        except Exception:
            pass
        _heif_registered = True
        return True
    except Exception:
        return False


def raw_available() -> bool:
    try:
        import rawpy  # noqa: F401
        return True
    except Exception:
        return False


def heif_available() -> bool:
    return _register_heif()


def available_for(path) -> bool:
    if is_raw(path):
        return raw_available()
    if is_heif(path):
        return heif_available()
    return True


def install_hint(path) -> str:
    if is_raw(path):
        return "RAW support needs rawpy: pip install rawpy"
    if is_heif(path):
        return "HEIC/HEIF support needs pillow-heif: pip install pillow-heif"
    return ""


@dataclass
class RawOptions:
    auto_bright: bool = False     # keep the exposure as shot; see note below
    camera_wb: bool = True
    max_edge: int = MAX_EDGE


def _cache_path(path: Path, opts: RawOptions) -> Path:
    st = path.stat()
    key = (f"{path.resolve()}|{st.st_size}|{int(st.st_mtime)}"
           f"|{opts.auto_bright}|{opts.camera_wb}|{opts.max_edge}|{JPEG_QUALITY}")
    digest = hashlib.sha1(key.encode()).hexdigest()[:20]
    return CACHE_DIR / f"{path.stem}_{digest}.jpg"


def _decode_raw(path: Path, opts: RawOptions) -> np.ndarray:
    try:
        import rawpy
    except Exception as e:
        raise DecodeError(install_hint(path)) from e
    try:
        with rawpy.imread(str(path)) as raw:
            # no_auto_bright keeps the photographer's exposure, which is what the
            # golden/blue/night classifier reads. Auto-brightening would flatten
            # every scene to the same mid-grey and make that judgement meaningless.
            return raw.postprocess(
                use_camera_wb=opts.camera_wb,
                use_auto_wb=not opts.camera_wb,
                no_auto_bright=not opts.auto_bright,
                output_bps=8,
                gamma=(2.222, 4.5),
            )
    except Exception as e:
        raise DecodeError(f"{path.name}: could not decode RAW ({e})") from e


def _decode_heif(path: Path):
    if not _register_heif():
        raise DecodeError(install_hint(path))
    from PIL import Image, ImageOps
    try:
        im = Image.open(path)
        im = ImageOps.exif_transpose(im)   # phones lean on the orientation tag
        return im.convert("RGB")
    except Exception as e:
        raise DecodeError(f"{path.name}: could not decode HEIF ({e})") from e


def ensure_renderable(path, *, opts: RawOptions | None = None,
                      verbose: bool = False) -> Path:
    """Return a path ffmpeg can read, converting and caching when it cannot."""
    path = Path(path)
    if not needs_conversion(path):
        return path
    opts = opts or RawOptions()
    out = _cache_path(path, opts)
    if out.exists() and out.stat().st_size > 0:
        return out

    from PIL import Image
    if is_raw(path):
        im = Image.fromarray(_decode_raw(path, opts))
    else:
        im = _decode_heif(path)

    w, h = im.size
    longest = max(w, h)
    if longest > opts.max_edge:
        scale = opts.max_edge / longest
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))),
                       Image.LANCZOS)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".part.jpg")
    im.save(tmp, "JPEG", quality=JPEG_QUALITY, subsampling=0, optimize=True)
    tmp.replace(out)
    if verbose:
        print(f"    converted {path.name} -> {im.size[0]}x{im.size[1]} cache")
    return out


def clear_converted() -> int:
    if not CACHE_DIR.exists():
        return 0
    n = 0
    for f in list(CACHE_DIR.glob("*.jpg")):
        try:
            f.unlink()
            n += 1
        except OSError:
            pass
    return n


# --------------------------------------------------------------------------
# Metadata straight from the original file (never from the converted copy)
# --------------------------------------------------------------------------

def _ratio(v) -> float:
    try:
        return float(v.num) / float(v.den or 1)
    except AttributeError:
        return float(v)


def read_exif(path) -> tuple[float, float | None, float | None]:
    """(epoch seconds, lat, lon) read from a RAW or HEIF file. Zeros when unknown."""
    import datetime as dt
    path = Path(path)

    if is_heif(path) and _register_heif():
        from PIL import Image, ExifTags
        try:
            with Image.open(path) as im:
                exif = im.getexif()
                tags = {ExifTags.TAGS.get(k, k): v for k, v in exif.items()}
                when = 0.0
                for key in ("DateTimeOriginal", "DateTimeDigitized", "DateTime"):
                    if tags.get(key):
                        try:
                            when = dt.datetime.strptime(
                                str(tags[key]), "%Y:%m:%d %H:%M:%S").timestamp()
                            break
                        except ValueError:
                            continue
                lat = lon = None
                try:
                    gps = exif.get_ifd(0x8825)
                except Exception:
                    gps = None
                if gps and 2 in gps and 4 in gps:
                    def deg(v):
                        d_, m_, s_ = [float(x) for x in v]
                        return d_ + m_ / 60 + s_ / 3600
                    lat = deg(gps[2]) * (-1 if str(gps.get(1, "N")).upper().startswith("S") else 1)
                    lon = deg(gps[4]) * (-1 if str(gps.get(3, "E")).upper().startswith("W") else 1)
                return when, lat, lon
        except Exception:
            return 0.0, None, None

    # RAW: a TIFF-derived container exifread understands without decoding pixels.
    try:
        import exifread
    except Exception:
        return 0.0, None, None
    try:
        with open(path, "rb") as fh:
            tags = exifread.process_file(fh, details=False)
    except Exception:
        return 0.0, None, None
    if not tags:
        return 0.0, None, None

    when = 0.0
    for key in ("EXIF DateTimeOriginal", "EXIF DateTimeDigitized", "Image DateTime"):
        if key in tags:
            try:
                when = dt.datetime.strptime(str(tags[key]), "%Y:%m:%d %H:%M:%S").timestamp()
                break
            except ValueError:
                continue

    lat = lon = None
    try:
        if "GPS GPSLatitude" in tags and "GPS GPSLongitude" in tags:
            def deg(tag):
                vals = tag.values
                return _ratio(vals[0]) + _ratio(vals[1]) / 60 + _ratio(vals[2]) / 3600
            lat = deg(tags["GPS GPSLatitude"])
            lon = deg(tags["GPS GPSLongitude"])
            if str(tags.get("GPS GPSLatitudeRef", "N")).upper().startswith("S"):
                lat = -lat
            if str(tags.get("GPS GPSLongitudeRef", "E")).upper().startswith("W"):
                lon = -lon
    except Exception:
        lat = lon = None
    return when, lat, lon
