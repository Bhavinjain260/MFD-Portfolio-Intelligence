"""
db/connection.py — the ONLY places a sqlite connection is opened.

  get_conn()            short-lived, autocommit/rollback context manager (writes)
  get_shared_read_conn  one long-lived WAL connection for read-only queries
"""
import logging
import sqlite3

from . import paths

log = logging.getLogger(__name__)


def _connect(timeout: float = 30.0) -> sqlite3.Connection:
    conn = sqlite3.connect(paths.DB_PATH, check_same_thread=False, timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


class _ConnCtx:
    """Context manager: commit on clean exit, rollback on exception."""

    def __enter__(self):
        self._conn = _connect()
        return self._conn

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self._conn.close()
        return False


def get_conn() -> _ConnCtx:
    """Use as `with get_conn() as conn:` — never returns a raw connection."""
    return _ConnCtx()


_shared_read_conn: sqlite3.Connection | None = None


def get_shared_read_conn() -> sqlite3.Connection:
    """Single long-lived read connection (WAL mode). Survives across calls;
    safe under Streamlit's threading because WAL readers never block writers."""
    global _shared_read_conn
    if _shared_read_conn is None:
        _shared_read_conn = _connect()
        _shared_read_conn.execute("PRAGMA journal_mode = WAL")
        _shared_read_conn.execute("PRAGMA synchronous = NORMAL")
    return _shared_read_conn