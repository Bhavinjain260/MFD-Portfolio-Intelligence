"""
db/paths.py — every filesystem location in one place.

All paths are env-overridable; defaults resolve relative to the project
root (the directory that contains the db/ package).
"""
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# ── SQLite ──
DB_PATH = os.environ.get("MFD_DB_PATH", str(PROJECT_ROOT / "mfd_local.db"))

# ── data_version counter (cross-process cache-bust signal) ──
DATA_VERSION_FILE = Path(os.environ.get(
    "DATA_VERSION_FILE", str(PROJECT_ROOT / ".data_version")))

# ── background worker ──
WORKER_STAMP_FILE    = os.environ.get("WORKER_STAMP_FILE",
                                      str(PROJECT_ROOT / ".worker_run_stamp"))
WORKER_DEBOUNCE_FILE = os.environ.get("WORKER_DEBOUNCE_FILE",
                                      str(PROJECT_ROOT / ".worker_catchup_debounce"))
WORKER_LOCK = os.environ.get("WORKER_LOCK", "/tmp/background_worker.lock")
WORKER_LOG  = os.environ.get("WORKER_LOG",  str(PROJECT_ROOT / "background_worker.log"))

# ── BSE scheme master downloads ──
BSE_SCHEME_DIR = os.environ.get(
    "BSE_SCHEME_DIR", "Reports/Bse/scheme_master_auto_download")