# Refactor: split into `db/` and `ingest/`

## What moved where

| Old location | New location |
| --- | --- |
| `init_db.py` — DB_PATH, get_conn, get_shared_read_conn | `db/paths.py`, `db/connection.py` |
| `init_db.py` — executescript schema | `db/schema.sql` + `db/migrations.py::init_db()` |
| `init_db.py` — WAL pragmas | `db/connection.py::_connect()` |
| `data_manager.py` — bump/current, raw_val/raw_num, _clean_cols, _read_csv_auto, _batch_id, date fns, credentials, _cflex, format_* | `ingest/common.py` |
| `data_manager.py` — 5 CAMS parsers + `_execute_cams_import` | `ingest/cams.py` |
| `data_manager.py` — 5 KFin parsers + `_execute_kfin_import` | `ingest/kfin.py` |
| `data_manager.py` — 3 BSE parsers + `_COL_MAP`/`_resolve_columns`/`_build_nominee` | `ingest/bse.py` |
| `data_manager.py` + `nav_data_ingestion.py` — NAV ingestion | `ingest/amfi_nav.py` (the duplicated `_parse_nav_text`/`_insert_nav_rows` in data_manager were dropped; one canonical implementation) |
| `cams_mailback_sync.py` — IMAP sync (sync_once, RTA_CONFIG, download/extract, parse_pending_files, ...) | `ingest/mailback.py` |
| ad-hoc `CREATE TABLE` in app.py / aum_recon.py / background_worker.py | appended to `db/schema.sql` (admin_settings, client_family*, monthly_brokerage, sub_broker*, txn_overrides + views) |

## What stays behind

- `data_manager.py` — keep ONLY `render_data_manager()` (the Streamlit UI). Change its imports to:
`from ingest.cams import ...` etc. (see generated file headers for exact names).
- `cams_mailback_sync.py` — keep ONLY email sending + `render_settings_ui()`. Import sync logic
from `ingest.mailback` (see that file's docstring for the exact import block).
- `init_db.py` / `nav_data_ingestion.py` — delete after the cutover.

## Import changes in existing files

```python
# app.py / aum_recon.py / xirr.py / etc.
- from init_db import init_db, get_conn
+ from db import init_db, get_conn            # get_shared_read_conn also from db

# background_worker.py
- from data_manager import bump as _bump_data_version
+ from ingest.common import bump as _bump_data_version

# aum_recon.py
- def ensure_schema() ...                     # txn_overrides + views now in schema.sql
+ from db import ensure_recon_schema          # or just call init_db()

# app.py — the runtime table creates can all be deleted; init_db() now covers:
#   admin_settings, client_family(+member), monthly_brokerage(+unique index),
#   sub_brokers(+clients+payouts+indexes), txn_overrides, v_*_txn_active views
```

## One behavior note

`db/paths.py` resolves `DB_PATH` relative to the project root (the folder
containing `db/`) instead of the CWD-relative `"mfd_local.db"`. Same file,
but immune to being launched from a different working directory. Override
with `MFD_DB_PATH` env var if needed.