"""On-disk cache of clip analysis, keyed by path + size + mtime + analysis options."""
from __future__ import annotations

import hashlib
import pickle
from pathlib import Path

CACHE_DIR = Path.home() / ".cache" / "reelmaker"
# Bump when ClipAnalysis changes shape, so stale pickles are ignored.
CACHE_VERSION = "4"   # 3: camera roll on vertical footage measured in source pixels (was ~3x too weak)
                      # 4: exposure stats for the base correction; HDR measured through libplacebo


def _key(path: Path, options: str = "") -> str:
    # `options` names the analysis settings that differ from the defaults
    # (stabilisation, cut sensitivity, faces, tone mapping, RAW decode). It is
    # empty for a default run, so caches written before it existed still hit.
    st = path.stat()
    raw = f"{CACHE_VERSION}|{path.resolve()}|{st.st_size}|{int(st.st_mtime)}"
    if options:
        raw += f"|{options}"
    return hashlib.sha1(raw.encode()).hexdigest()


def load(path: Path, options: str = ""):
    try:
        f = CACHE_DIR / f"{_key(path, options)}.pkl"
        if f.exists():
            a = pickle.loads(f.read_bytes())
            # wide-gamut SDR analysed before it was measured in BT.709: stale
            # (pickles from then lack the field; only these clips re-analyse)
            info = getattr(a, "info", None)
            if info is not None and info.is_wide_sdr and not a.__dict__.get("gamut_709", False):
                return None
            return a
    except Exception:
        return None
    return None


def save(path: Path, value, options: str = "") -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (CACHE_DIR / f"{_key(path, options)}.pkl").write_bytes(pickle.dumps(value))
    except Exception:
        pass


def clear() -> int:
    if not CACHE_DIR.exists():
        return 0
    n = 0
    for f in CACHE_DIR.glob("*.pkl"):
        f.unlink()
        n += 1
    return n
