"""
db/migrations.py — schema bootstrap.

init_db() executes db/schema.sql, which is now the single source of truth
for EVERY table in the app (base RTA tables, NAV tables, family, sub-broker,
monthly_brokerage, admin_settings, txn_overrides and the v_*_txn_active
views). It is fully idempotent — safe to call on every app start.

The ensure_*() shims below exist only so older call sites
(app.py, aum_recon.py, background_worker.py) keep working unchanged;
each one is just init_db() because the schema is consolidated.
"""
import logging
from pathlib import Path

from .connection import get_conn

log = logging.getLogger(__name__)

SCHEMA_SQL = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(SCHEMA_SQL)


# ── backward-compatible shims (all no-ops beyond init_db) ──
def ensure_family_tables() -> None:
    init_db()


def ensure_monthly_brokerage_schema() -> None:
    init_db()


def ensure_sub_broker_tables() -> None:
    init_db()


def ensure_recon_schema() -> None:
    """Replaces aum_recon.ensure_schema() — txn_overrides + views live in schema.sql."""
    init_db()