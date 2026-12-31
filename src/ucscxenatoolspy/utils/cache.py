"""File-based caching utilities for UCSC Xena query results."""

from __future__ import annotations

import hashlib
import json
import os
import pickle
import tempfile
import time
from pathlib import Path
from typing import Any


def get_cache_dir() -> Path:
    """Return the cache directory path.

    Configurable via UCSCXENA_CACHE_DIR environment variable.
    Defaults to ~/.cache/ucscxenatoolspy.
    """
    env_dir = os.environ.get("UCSCXENA_CACHE_DIR")
    if env_dir:
        cache_dir = Path(env_dir)
    else:
        cache_dir = Path.home() / ".cache" / "ucscxenatoolspy"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def make_cache_key(identifier: str, dataset: str, host: str, **kwargs: Any) -> str:
    """Generate a cache key from query parameters.

    Mirrors R's digest::digest(list(id, dataset, host, ...)).
    """
    return make_key(identifier, dataset, host, **kwargs)


def make_key(*args: Any, **kwargs: Any) -> str:
    """Generate a generic MD5 cache key from any arguments.

    Useful for caching results beyond molecule_value queries (e.g. xena_query URLs).
    """
    payload = json.dumps({"args": args, "kwargs": kwargs}, sort_keys=True)
    return hashlib.md5(payload.encode()).hexdigest()


def read_cache(key: str) -> Any | None:
    """Read cached data by key. Returns None on miss or corruption."""
    path = get_cache_dir() / f"{key}.pkl"
    if not path.exists():
        return None
    try:
        with open(path, "rb") as f:
            return pickle.load(f)
    except Exception:
        return None


def _unlink_quietly(path: str | Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def write_cache(key: str, data: Any) -> None:
    """Atomically write data to cache. Silently ignores failures."""
    cache_dir = get_cache_dir()
    path = cache_dir / f"{key}.pkl"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=cache_dir,
            prefix=f".{key}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            pickle.dump(data, tmp_file)
            tmp_file.flush()
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            _unlink_quietly(tmp_path)


def read_json_cache(
    namespace: str,
    key: str,
    *,
    max_age_seconds: float | None = None,
) -> Any | None:
    """Read a namespaced JSON cache entry, returning None on miss, expiry, or corruption."""
    path = get_cache_dir() / namespace / f"{key}.json"
    if not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return None
    if not isinstance(payload, dict) or "data" not in payload:
        return None
    if max_age_seconds is not None:
        cached_at = payload.get("cached_at")
        if (
            max_age_seconds <= 0
            or isinstance(cached_at, bool)
            or not isinstance(cached_at, (int, float))
            or (time.time() - float(cached_at)) >= max_age_seconds
        ):
            return None
    return payload.get("data")


def write_json_cache(namespace: str, key: str, data: Any) -> None:
    """Atomically write a namespaced JSON cache entry. Silently ignores failures."""
    tmp_path: str | None = None
    try:
        ns_dir = get_cache_dir() / namespace
        ns_dir.mkdir(parents=True, exist_ok=True)
        path = ns_dir / f"{key}.json"
        envelope = {"cached_at": time.time(), "data": data}
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=ns_dir,
            prefix=f".{key}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            json.dump(envelope, tmp_file)
            tmp_file.flush()
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            _unlink_quietly(tmp_path)


def clear_json_cache(namespace: str) -> None:
    """Remove ``*.json`` and ``.*.tmp`` files inside a cache namespace directory."""
    try:
        ns_dir = get_cache_dir() / namespace
    except Exception:
        return
    if not ns_dir.is_dir():
        return
    for entry in ns_dir.iterdir():
        if entry.is_file() and (
            entry.suffix == ".json"
            or (entry.name.startswith(".") and entry.suffix == ".tmp")
        ):
            _unlink_quietly(entry)
