"""Filesystem layout. The ONLY place paths are constructed.

Bug class this fixes: init_db.py used a relative "mfd_local.db" while
data_manager.py used dirname(__file__). Cron had a different cwd from
Streamlit, so the worker wrote to one DB while the app read another.

Rule: every DB path resolution goes through this module. Nothing else
in the codebase constructs a path to SQLite or to the data dirs.
"""
from __future__ import annotations

from pathlib import Path

# mfd/db/paths.py → mfd/
ROOT = Path(__file__).resolve().parent.parent

# Runtime data — gitignored, backed up separately
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "mfd.db"

# Sub-dirs
NAV_DIR = DATA_DIR / "nav_snapshots"
MAIL_DIR = DATA_DIR / "mail_attachments"

# Logs — also gitignored
LOGS_DIR = ROOT / "logs"


def ensure_dirs() -> None:
    """Create runtime directories if missing. Idempotent, cheap.

    Called from get_conn() so the first DB call in any process creates
    the layout. Cheap enough to call unconditionally.
    """
    for d in (DATA_DIR, NAV_DIR, MAIL_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)