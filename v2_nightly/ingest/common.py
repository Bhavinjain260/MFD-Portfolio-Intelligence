"""
ingest/common.py — shared upload/parse helpers + the cross-process
data-version counter (bump/current).

Moved verbatim from data_manager.py. Nothing here touches Streamlit, so
both app.py and background_worker.py can import it.
"""
import csv
import io
import logging
import re
import threading
from datetime import datetime

import pandas as pd

from db import paths
from db.connection import get_conn
import sync_failure_log as sflog

log = logging.getLogger(__name__)

# ── data_version state (file-backed, cross-process) ──
_lock = threading.Lock()
_VERSION_FILE = paths.DATA_VERSION_FILE


def bump() -> int:
    """Increment the persisted version counter. Returns the new value.

    Safe to call from any process (UI, worker, cron). The file write is
    the cross-process signal — app.py reads it via current() on every
    rerun and clears its caches when it changes.
    """
    with _lock:
        try:
            current_val = int(_VERSION_FILE.read_text().strip() or "0")
        except Exception:
            current_val = 0
        new_val = current_val + 1
        try:
            _VERSION_FILE.write_text(str(new_val))
        except Exception:
            # File write failed — still return a distinct value so
            # in-process callers that compare the return see a change.
            pass
        return new_val


def current() -> int:
    """Read the persisted version. Returns 0 if the file is missing."""
    try:
        return int(_VERSION_FILE.read_text().strip() or "0")
    except Exception:
        return 0


def _cams_date_to_iso(raw) -> str | None:
    """
    CAMS traddate looks like '8/17/2026  12:00:00 AM' (M/D/YYYY, two spaces,
    time suffix). Returns 'YYYY-MM-DD' or None on failure.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() in ("nan", "none"):
        return None
    # Strip the time portion (everything after the first run of spaces)
    date_part = re.split(r"\s+", s, maxsplit=1)[0]
    # Now date_part is like "8/17/2026" — parse as M/D/YYYY
    try:
        dt = datetime.strptime(date_part, "%m/%d/%Y")
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return None


def _kfin_date_to_iso(raw) -> str | None:
    """
    KFin td_trdt looks like '17/08/2026' (DD/MM/YYYY).
    Returns 'YYYY-MM-DD' or None on failure.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() in ("nan", "none"):
        return None
    try:
        dt = datetime.strptime(s, "%d/%m/%Y")
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return None


def raw_val(val) -> str:
    """Extract value EXACTLY as it appears in the file. Handles NaN/None safely."""
    if val is None: return ""
    try:
        if pd.isna(val): return ""
    except (TypeError, ValueError):
        pass
    return str(val).strip()


def raw_num(val, default=0.0) -> float:
    """Convert value to float for REAL columns. Handles Indian formats & currency symbols."""
    if val is None: return default
    try:
        if pd.isna(val): return default
    except (TypeError, ValueError):
        pass

    s = str(val).strip()

    # Remove common prefixes/suffixes
    s = s.replace("₹", "").replace("Rs", "").replace("RS", "").replace("rs", "")
    s = s.replace("INR", "").replace("inr", "")
    s = s.replace("Dr", "").replace("CR", "").replace("Cr", "").replace("dr", "").replace("cr", "")
    s = s.replace('"', "").replace("'", "").replace(",", "").replace(" ", "")
    s = s.strip()

    if not s or s == "-": return default

    # Handle parentheses for negative: (123.45) = -123.45
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]

    try:
        return float(s)
    except (ValueError, TypeError):
        return default


def format_aum(val) -> str:
    """UI Helper to display AUM nicely."""
    try:
        amount = float(val)
        if amount >= 1_00_00_000:
            return f"Rs {amount / 1_00_00_000:.2f} Cr"
        elif amount >= 1_00_000:
            return f"Rs {amount / 1_00_000:.2f} L"
        else:
            return f"Rs {amount:,.0f}"
    except (TypeError, ValueError):
        return "Rs -"


def format_currency(val, decimals: int = 2) -> str:
    """UI Helper to display currency nicely."""
    try:
        return f"Rs {float(val):,.{decimals}f}"
    except (TypeError, ValueError):
        return "Rs -"


def format_brokerage(val) -> str:
    """UI Helper to display brokerage precisely."""
    try:
        amount = float(val)
        formatted = f"{amount:.8f}".rstrip("0").rstrip(".")
        return f"Rs {formatted}"
    except (TypeError, ValueError):
        return "Rs -"


def _batch_id(prefix: str, name: str = "") -> str:
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    return f"{prefix}_{name}_{ts}" if name else f"{prefix}_{ts}"


def _clean_cols(df: pd.DataFrame) -> pd.DataFrame:
    df.columns = [
        re.sub(r"[^A-Z0-9]+", "_", c.strip().replace("\u200b", "").replace("\ufeff", "")
               .replace("\u00a0", "").strip("'\"").upper()).strip("_")
        for c in df.columns
    ]
    return df


def _read_quoted_tsv(file) -> pd.DataFrame | None:
    """Single-quoted CSV/TSV (every text field wrapped in '...', commas/tabs may sit
    inside fields). Uses quotechar="'" so columns never shift."""
    import csv, io
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            file.seek(0)
            raw = file.read()
            text = raw.decode(enc) if isinstance(raw, bytes) else raw
        except Exception:
            continue
        first = text.lstrip().split("\n", 1)[0]
        if not first.startswith("'"):
            return None
        sep = "\t" if first.count("\t") > first.count(",") else ","
        rows = [r for r in csv.reader(io.StringIO(text, newline=""), delimiter=sep, quotechar="'")
                if any(c.strip() for c in r)]
        if not rows:
            return None
        hdr, n = [c.strip() for c in rows[0]], len(rows[0])
        data = [(r + [""] * n)[:n] for r in rows[1:]]
        if n > 5:
            return pd.DataFrame(data, columns=hdr, dtype=str)
    return None


def _read_csv_auto(file) -> pd.DataFrame | None:
    """
    Tolerant CSV/TSV reader for RTA mailback files.

    Tries multiple encodings + explicit separators, then falls back to
    pandas' Python-engine separator sniffing.
    """
    ENCODINGS = ("utf-8-sig", "utf-16", "latin-1", "utf-8")

    # Pass 0: single-quoted TSV (tabs inside fields)
    try:
        df = _read_quoted_tsv(file)
        if df is not None:
            return df
    except Exception:
        pass

    # Pass 1: explicit separators
    for encoding in ENCODINGS:
        for sep in ("\t", ",", ";"):
            try:
                file.seek(0)
                df = pd.read_csv(
                    file, sep=sep, dtype=str, quotechar='"',
                    encoding=encoding, encoding_errors="replace",
                    skip_blank_lines=True, on_bad_lines="skip",
                )
                if len(df.columns) > 5:
                    return df
            except Exception:
                continue

    # Pass 2: let pandas sniff the separator
    for encoding in ENCODINGS:
        try:
            file.seek(0)
            df = pd.read_csv(
                file, sep=None, engine="python", dtype=str,
                encoding=encoding, encoding_errors="replace",
                skip_blank_lines=True, on_bad_lines="skip",
            )
            if len(df.columns) > 5:
                return df
        except Exception:
            continue

    return None


def _count_before_after(conn, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _inserted_dupes(before: int, conn, table: str, total: int) -> tuple[int, int]:
    after = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    inserted = after - before
    dupes = total - inserted
    return inserted, dupes


def get_credential(key: str, default: str = "") -> str:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT value FROM sync_credentials WHERE key = ?", (key,)
        ).fetchone()
    return row[0] if row else default


def set_credential(key: str, value: str) -> None:
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO sync_credentials (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
        """, (key, value))


def _cflex(columns, *base_names: str) -> str | None:
    cols = set(columns)
    variants = set()
    for base in base_names:
        variants.add(base)
        m = re.match(r"^([a-z]+)(\d)_(.+)$", base)
        if m:
            word, num, rest = m.groups()
            variants.update([f"{word}_{num}_{rest}", f"{word}{num}{rest}", f"{word}_{rest}_{num}", f"{rest}_{num}",
                             f"{word}_{num}{rest}"])
        m2 = re.match(r"^(bank)(\d)_(.+)$", base)
        if m2:
            _, num, rest = m2.groups()
            variants.update([f"bank_{rest}_{num}", f"{rest}_{num}", f"bank{num}_{rest}"])
    for v in variants:
        if v in cols: return v
    return None