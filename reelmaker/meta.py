"""Capture time, GPS and location grouping.

Everything here is read from local files only - no reverse-geocoding service is
called, so your footage and its coordinates never leave the machine. Location
names come from your folder names, or from --places, or fall back to numbering.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

from . import decode
from .ffutil import FFPROBE, run

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp"} | decode.CONVERT_EXTS

_TIME_IN_NAME = re.compile(
    r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})[-_ ]?(\d{2})?[-_:]?(\d{2})?[-_:]?(\d{2})?"
)


@dataclass
class Meta:
    path: Path
    capture_time: float = 0.0          # epoch seconds, 0 = unknown
    lat: float | None = None
    lon: float | None = None
    source: str = "mtime"              # exif | container | name | mtime

    @property
    def has_gps(self) -> bool:
        return self.lat is not None and self.lon is not None


def _from_name(path: Path, *, need_time: bool = False) -> float:
    """Timestamp embedded in a filename (camera apps, WhatsApp, screen
    recorders). With need_time, only a full date *and* time of day counts."""
    m = _TIME_IN_NAME.search(path.stem)
    if not m:
        return 0.0
    y, mo, d, h, mi, s = m.groups()
    if need_time and not (h and mi and s):
        return 0.0
    try:
        return dt.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0),
                           int(s or 0)).timestamp()
    except ValueError:
        return 0.0


def _exif(path: Path) -> tuple[float, float | None, float | None]:
    try:
        from PIL import Image, ExifTags
    except Exception:
        return 0.0, None, None
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            if not exif:
                return 0.0, None, None
            tags = {ExifTags.TAGS.get(k, k): v for k, v in exif.items()}
            when = 0.0
            for key in ("DateTimeOriginal", "DateTimeDigitized", "DateTime"):
                raw = tags.get(key)
                if raw:
                    try:
                        when = dt.datetime.strptime(str(raw), "%Y:%m:%d %H:%M:%S").timestamp()
                        break
                    except ValueError:
                        continue
            lat = lon = None
            try:
                gps = exif.get_ifd(0x8825)
            except Exception:
                gps = None
            if gps:
                def deg(v):
                    d_, m_, s_ = [float(x) for x in v]
                    return d_ + m_ / 60 + s_ / 3600
                if 2 in gps and 4 in gps:
                    lat = deg(gps[2]) * (-1 if str(gps.get(1, "N")).upper().startswith("S") else 1)
                    lon = deg(gps[4]) * (-1 if str(gps.get(3, "E")).upper().startswith("W") else 1)
            return when, lat, lon
    except Exception:
        return 0.0, None, None


_ISO6709 = re.compile(r"([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)")

# Order matters. Apple's own tag is written once, at capture, with the local
# UTC offset. creation_time is rewritten whenever the file is re-exported
# (shared, AirDropped "most compatible", downloaded from iCloud), so on those
# copies it records the export date, not when the clip was shot.
_TIME_TAGS = ("com.apple.quicktime.creationdate", "creation_time", "date")
_GPS_TAGS = ("com.apple.quicktime.location.iso6709", "location", "location-eng")


def _parse_time(raw: str) -> float:
    txt = str(raw).strip().replace("Z", "+00:00")
    # fromisoformat wants +05:30; Apple writes +0530.
    txt = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", txt)
    try:
        return dt.datetime.fromisoformat(txt).timestamp()
    except ValueError:
        return 0.0


def _container_meta(path: Path) -> tuple[float, float | None, float | None, str]:
    """Capture time, GPS and the tag the time came from, from a video
    container's metadata."""
    try:
        out = run([FFPROBE, "-v", "error", "-print_format", "json",
                   "-show_entries", "format_tags", str(path)]).stdout
        tags = (json.loads(out).get("format") or {}).get("tags") or {}
    except Exception:
        return 0.0, None, None, ""
    tags = {str(k).lower(): v for k, v in tags.items()}
    when, used = 0.0, ""
    for key in _TIME_TAGS:
        if tags.get(key):
            when = _parse_time(tags[key])
            if when:
                used = key
                break
    lat = lon = None
    for key in _GPS_TAGS:
        m = _ISO6709.match(str(tags.get(key) or "").strip())
        if m:
            lat, lon = float(m.group(1)), float(m.group(2))
            if abs(lat) <= 90 and abs(lon) <= 180 and (lat, lon) != (0.0, 0.0):
                break
            lat = lon = None
    return when, lat, lon, used


def read_meta(path: str | Path) -> Meta:
    path = Path(path)
    is_image = path.suffix.lower() in IMAGE_EXTS
    if decode.needs_conversion(path):
        # RAW and HEIF carry their own metadata; read the original, never the copy.
        when, lat, lon = decode.read_exif(path)
    elif is_image:
        when, lat, lon = _exif(path)
    else:
        when, lat, lon = 0.0, None, None
    source = "exif" if when else ""
    if not when and not is_image:
        when, clat, clon, tag = _container_meta(path)
        if lat is None:
            lat, lon = clat, clon
        source = "container" if when else ""
        if tag == "creation_time":
            # A generic creation_time is the export date on re-shared files.
            # A full timestamp in the name was written at capture; when the
            # two disagree by more than a day, the name is the one to trust.
            named = _from_name(path, need_time=True)
            if named and abs(named - when) > 86400:
                when, source = named, "name"
    if not when:
        when = _from_name(path)
        source = "name" if when else ""
    if not when:
        try:
            when = path.stat().st_mtime
        except OSError:
            when = 0.0
        source = "mtime"
    return Meta(path, when, lat, lon, source or "mtime")


def _haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    r = 6371.0
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp = p2 - p1
    dl = math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def _prettify(name: str) -> str:
    name = re.sub(r"^[\d\W_]+", "", name)
    name = re.sub(r"[_-]+", " ", name).strip()
    return name.title() if name and name.islower() else (name or "")


def group_places(metas: list[Meta], root: Path | None, *, names: list[str] | None = None,
                 gap_hours: float = 8.0, radius_km: float = 25.0) -> dict[Path, str]:
    """Assign every file a location label.

    Folder names win when the footage is organised in subfolders, because that is
    what you actually called the place. Otherwise cluster by GPS, then by time gap.
    """
    if not metas:
        return {}

    # 1. Subfolder names.
    if root is not None:
        rel_parents = {}
        for m in metas:
            try:
                rel = m.path.resolve().relative_to(root.resolve())
            except ValueError:
                rel = Path(m.path.name)
            rel_parents[m.path] = rel.parts[0] if len(rel.parts) > 1 else ""
        distinct = {v for v in rel_parents.values() if v}
        if distinct and all(rel_parents[m.path] for m in metas) and len(distinct) > 1:
            pretty = {v: (_prettify(v) or v) for v in distinct}
            if names:
                # --places overrides the folder names, in order of travel.
                travel = list(dict.fromkeys(
                    rel_parents[m.path] for m in sorted(metas, key=lambda m: m.capture_time)))
                for pos, v in enumerate(travel[:len(names)]):
                    pretty[v] = names[pos].strip()
            return {p: pretty[v] for p, v in rel_parents.items()}

    ordered = sorted(metas, key=lambda m: m.capture_time)

    # 2. GPS clusters.
    if all(m.has_gps for m in ordered):
        labels: dict[Path, int] = {}
        centres: list[tuple[float, float]] = []
        for m in ordered:
            here = (m.lat, m.lon)
            hit = next((i for i, c in enumerate(centres)
                        if _haversine_km(c, here) <= radius_km), None)
            if hit is None:
                centres.append(here)
                hit = len(centres) - 1
            labels[m.path] = hit
    else:
        # 3. Time gaps.
        labels = {}
        idx = 0
        prev = None
        for m in ordered:
            if prev is not None and m.capture_time - prev > gap_hours * 3600:
                idx += 1
            labels[m.path] = idx
            prev = m.capture_time

    order: list[int] = []
    for m in ordered:
        if labels[m.path] not in order:
            order.append(labels[m.path])
    naming = {}
    for pos, key in enumerate(order):
        if names and pos < len(names):
            naming[key] = names[pos].strip()
        else:
            naming[key] = f"Stop {pos + 1}" if len(order) > 1 else ""
    return {p: naming[k] for p, k in labels.items()}
