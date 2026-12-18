"""db package — paths, connections, schema. One import: `from db import get_conn, init_db`."""
from .paths import (
    PROJECT_ROOT, DB_PATH, DATA_VERSION_FILE,
    WORKER_STAMP_FILE, WORKER_DEBOUNCE_FILE, WORKER_LOCK, WORKER_LOG,
    BSE_SCHEME_DIR,
)
from .connection import get_conn, get_shared_read_conn
from .migrations import (
    init_db,
    ensure_family_tables,
    ensure_monthly_brokerage_schema,
    ensure_sub_broker_tables,
    ensure_recon_schema,
)

__all__ = [
    "PROJECT_ROOT", "DB_PATH", "DATA_VERSION_FILE",
    "WORKER_STAMP_FILE", "WORKER_DEBOUNCE_FILE", "WORKER_LOCK", "WORKER_LOG",
    "BSE_SCHEME_DIR",
    "get_conn", "get_shared_read_conn", "init_db",
    "ensure_family_tables", "ensure_monthly_brokerage_schema",
    "ensure_sub_broker_tables", "ensure_recon_schema",
]