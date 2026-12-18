"""Schema migrations. Versioned, idempotent, forward-only.

Pattern for future migrations:
  1. Bump SCHEMA_VERSION
  2. Add a `_migrate_vN(conn)` function below
  3. Append (N, _migrate_vN) to MIGRATIONS list

`apply_migrations()` walks the list, applies anything newer than
schema_version, records the version. Safe to call on every connection
open — the common case is one SELECT that returns immediately.

Why not CREATE TABLE IF NOT EXISTS everywhere? Because that never adds
new columns to an existing table. When a future migration adds a column
to canonical_txn, `_ensure_column()` handles it via ALTER TABLE. That is
the whole reason this module exists.
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA_FILE = Path(__file__).resolve().parent / "schema.sql"
SCHEMA_VERSION = 1

# ── Helpers ─────────────────────────────────────────────────────────────────

def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    """Add a column if it doesn't exist. SQLite has no ADD COLUMN IF NOT EXISTS,
    so we probe table_info first. `ddl` is the full column definition
    (e.g. "TEXT DEFAULT ''")."""
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        log.info("migration: ALTER TABLE %s ADD COLUMN %s", table, column)
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


# ── Migration functions ─────────────────────────────────────────────────────
# Each takes an open connection and does its DDL. They must be idempotent —
# a crash mid-migration must be safe to retry.

def _migrate_v1(conn: sqlite3.Connection) -> None:
    """Bootstrap: full schema from schema.sql. No prior state assumed."""
    if not SCHEMA_FILE.exists():
        raise FileNotFoundError(f"schema.sql not found at {SCHEMA_FILE}")
    conn.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))


# ── Registry ────────────────────────────────────────────────────────────────
MIGRATIONS = [
    (1, _migrate_v1),
]


# ── Driver ──────────────────────────────────────────────────────────────────

def apply_migrations(conn: sqlite3.Connection) -> bool:
    """Apply any migrations newer than the recorded schema_version.

    Returns True if migrations were applied, False if already current.
    Safe to call on every connection open.
    """
    # Bootstrap schema_version itself — not part of schema.sql so that
    # even a v1 database has it before schema.sql runs.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_version (
            version    INTEGER PRIMARY KEY,
            applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    current = row[0] if row and row[0] is not None else 0

    if current >= SCHEMA_VERSION:
        return False

    applied_any = False
    for version, fn in MIGRATIONS:
        if version <= current:
            continue
        log.info("migration: applying v%d", version)
        fn(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_version (version) VALUES (?)",
            (version,),
        )
        conn.commit()
        applied_any = True

    log.info("migration: schema now at v%d", SCHEMA_VERSION)
    return applied_any