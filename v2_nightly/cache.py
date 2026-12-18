"""Cache invalidation — the single source of truth.

Any component that writes to the DB bumps `meta.data_version`. Any component
that refreshes the NAV snapshot bumps `meta.worker_last_success`. cache_epoch()
hashes those plus the newest NAV file mtime into a short string.

Every @st.cache_data function in the app takes `_epoch: str` as its first
argument and is called as `fn(cache_epoch())`. When the epoch changes, the
next call recomputes; when it doesn't, the cache returns instantly.

Why this fixes the "worked perfectly, now broken" bug:
  • The old code keyed caches on `_v: int` from data_manager.current(), which
    only changed on user uploads. Background NAV updates didn't bump it, so
    30-min TTLs served stale data for half an hour after every NAV refresh.
  • cache_epoch() includes nav file mtime and worker_last_success, so the
    moment either changes, every cache below it invalidates within one
    render cycle. No TTL delay.

The TTLs on @st.cache_data are now just a memory bound. The invalidation
happens via epoch, not via expiry.
"""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from db import get_conn
from db.paths import NAV_DIR

log = logging.getLogger(__name__)


def _read_meta(conn, key: str) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row and row[0] is not None else ""


def _nav_fingerprint() -> str:
    """Latest NAV file size+mtime. Changes the moment a new snapshot lands."""
    if not NAV_DIR.exists():
        return "nav:none"
    files = list(NAV_DIR.glob("*.txt"))
    if not files:
        return "nav:empty"
    newest = max(files, key=lambda f: f.stat().st_mtime)
    st = newest.stat()
    return f"nav:{newest.name}:{st.st_size}:{int(st.st_mtime)}"


def cache_epoch() -> str:
    """Compute the current epoch. Cheap (~1ms): two SELECTs and one file stat.

    Called at the top of every page render. Do NOT cache this function —
    its entire job is to reflect the current state.
    """
    with get_conn() as conn:
        data_version = _read_meta(conn, "data_version")
        worker_ts = _read_meta(conn, "worker_last_success")

    nav_fp = _nav_fingerprint()
    raw = f"db:{data_version}|worker:{worker_ts}|{nav_fp}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def status() -> dict:
    """Diagnostic info for the Admin page.

    Screenshot this when a user reports "wrong numbers". If `epoch` is
    correct but numbers are stale, the bug is in the caller not passing
    _epoch. If `nav_fingerprint` is old, the worker didn't run. If
    `data_version` is 0, no ingest has ever succeeded.
    """
    with get_conn() as conn:
        data_version = _read_meta(conn, "data_version")
        worker_ts = _read_meta(conn, "worker_last_success")

    nav_fp = _nav_fingerprint()
    raw = f"db:{data_version}|worker:{worker_ts}|{nav_fp}"

    nav_files = list(NAV_DIR.glob("*.txt")) if NAV_DIR.exists() else []
    newest_nav = (
        max(nav_files, key=lambda f: f.stat().st_mtime).name
        if nav_files else None
    )

    return {
        "epoch": hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16],
        "data_version": data_version or "0",
        "worker_last_success": worker_ts or "(never)",
        "nav_file_count": len(nav_files),
        "newest_nav_file": newest_nav,
        "nav_fingerprint": nav_fp,
    }