"""Single connection factory. Every SQLite access goes through get_conn().

Rules enforced here:
  • WAL mode on every connection (persistent per-DB, set once by migrations
    effectively, but re-applied on open because PRAGMA is cheap and the DB
    might have been created before WAL was enabled).
  • busy_timeout=5000 on every connection — SQLite does NOT re-apply this
    on retry, so it must be set at open time, before any write.
  • synchronous=NORMAL — safe with WAL, much faster than FULL.
  • foreign_keys=ON — required for ON DELETE CASCADE on family members.
  • Migrations run on first connection in this process. Subsequent
    connections skip (module-level flag).

Usage:
    from db import get_conn

    with get_conn() as conn:
        rows = conn.execute("SELECT ...").fetchall()
        df = pd.read_sql("SELECT ...", conn)
        conn.execute("INSERT ...")   # committed on context exit

Readonly mode (for parallel-run validation against a prod DB):
    with get_conn(readonly=True) as conn:
        ...
"""
from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager

from .migrations import apply_migrations
from .paths import DB_PATH, ensure_dirs

log = logging.getLogger(__name__)

# Module-level flag — migrations run on the first connection in this process.
# If schema_version is stale (another process migrated), it's still fine —
# apply_migrations() is idempotent and skips.
_migrations_applied = False


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    """Per-connection PRAGMAs. Cheap, must run before any statement."""
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")


@contextmanager
def get_conn(readonly: bool = False):
    """Open a connection, apply PRAGMAs, ensure migrations, yield.

    Commits on clean exit, rolls back on exception.

    readonly=True opens via file: URI in mode=ro — used for parallel-run
    validation. Writes raise sqlite3.OperationalError.
    """
    global _migrations_applied

    ensure_dirs()

    if readonly:
        uri = f"file:{DB_PATH}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
    else:
        conn = sqlite3.connect(DB_PATH)

    try:
        _apply_pragmas(conn)

        if not readonly and not _migrations_applied:
            apply_migrations(conn)
            _migrations_applied = True

        yield conn
        if not readonly:
            conn.commit()
    except Exception:
        if not readonly:
            conn.rollback()
        raise
    finally:
        conn.close()


# ── CLI sanity check ────────────────────────────────────────────────────────
# `python -m db.connection` prints the DB path and schema version. Useful
# for verifying that cron and Streamlit resolve the same file.

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with get_conn() as conn:
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        count = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
        ).fetchone()[0]
        print(f"DB path:         {DB_PATH}")
        print(f"DB exists:       {DB_PATH.exists()}")
        print(f"Schema version:  {version}")
        print(f"Tables:          {count}")