"""On-disk cache of clip analysis, keyed by path + size + mtime."""
from __future__ import annotations

import hashlib
import pickle
from pathlib import Path

CACHE_DIR = Path.home() / ".cache" / "reelmaker"
# Bump when ClipAnalysis changes shape, so stale pickles are ignored.
CACHE_VERSION = "2"


def _key(path: Path) -> str:
    st = path.stat()
    raw = f"{CACHE_VERSION}|{path.resolve()}|{st.st_size}|{int(st.st_mtime)}".encode()
    return hashlib.sha1(raw).hexdigest()


def load(path: Path):
    try:
        f = CACHE_DIR / f"{_key(path)}.pkl"
        if f.exists():
            return pickle.loads(f.read_bytes())
    except Exception:
        return None
    return None


def save(path: Path, value) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (CACHE_DIR / f"{_key(path)}.pkl").write_bytes(pickle.dumps(value))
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
