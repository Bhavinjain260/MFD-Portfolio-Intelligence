"""
Pure-Python uploader — dispatches an uploaded file to the right importer.

Importers are idempotent — re-running a file upserts existing rows and
re-links. No Streamlit dependency here.

Functions:
  detect_report(path)               → (module, report) from file headers
  upload_file(path, report_hint)    → dispatch, run importer, return result
  upload_bytes(data, filename)      → convenience for Streamlit UploadedFile
  list_supported_reports()          → dropdown options for the UI
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Optional


# ══════════════════════════════════════════════════════════════
# SUPPORTED REPORTS — for the UI dropdown
# ══════════════════════════════════════════════════════════════
def list_supported_reports() -> list[dict]:
    return [
        # BSE
        {"group": "BSE", "key": "bse:scheme", "module": "import_bse", "report": "scheme",
         "label": "BSE Scheme Master"},
        {"group": "BSE", "key": "bse:client", "module": "import_bse", "report": "client",
         "label": "BSE Client Master (UCC)"},
        {"group": "BSE", "key": "bse:sip",    "module": "import_bse", "report": "sip",
         "label": "BSE SIP Master"},
        # CAMS
        {"group": "CAMS", "key": "cams:wbr9",  "module": "import_cams", "report": "wbr9",
         "label": "CAMS Folio Master (wbr9)"},
        {"group": "CAMS", "key": "cams:wbr2",  "module": "import_cams", "report": "wbr2",
         "label": "CAMS Transactions (wbr2)"},
        {"group": "CAMS", "key": "cams:wbr49", "module": "import_cams", "report": "wbr49",
         "label": "CAMS SIP (wbr49)"},
        {"group": "CAMS", "key": "cams:wbr77", "module": "import_cams", "report": "wbr77",
         "label": "CAMS Brokerage (wbr77)"},
        {"group": "CAMS", "key": "cams:wbr4",  "module": "import_cams", "report": "wbr4",
         "label": "CAMS AUM (wbr4)"},
        # KFIN
        {"group": "KFIN", "key": "kfin:mfsd211", "module": "import_kfin", "report": "mfsd211",
         "label": "KFin Folio Master (mfsd211)"},
        {"group": "KFIN", "key": "kfin:mfsd201", "module": "import_kfin", "report": "mfsd201",
         "label": "KFin Transactions (mfsd201)"},
        {"group": "KFIN", "key": "kfin:mfsd243", "module": "import_kfin", "report": "mfsd243",
         "label": "KFin SIP (mfsd243)"},
        {"group": "KFIN", "key": "kfin:mfsd205", "module": "import_kfin", "report": "mfsd205",
         "label": "KFin Brokerage (mfsd205)"},
        {"group": "KFIN", "key": "kfin:mfsd203", "module": "import_kfin", "report": "mfsd203",
         "label": "KFin AUM (mfsd203)"},
        # NAV
        {"group": "NAV", "key": "nav:file", "module": "import_nav", "report": "nav",
         "label": "AMFI NAVAll.txt"},
    ]


# ══════════════════════════════════════════════════════════════
# DETECTION — content-based
# ══════════════════════════════════════════════════════════════
def _read_headers(path: str) -> Optional[str]:
    """Return the header row as a semicolon-joined UPPERCASE string."""
    try:
        if path.lower().endswith((".xlsx", ".xls")):
            import pandas as pd
            df = pd.read_excel(path, nrows=1, dtype=str)
            return ";".join(str(c) for c in df.columns).upper()
        with open(path, "rb") as f:
            raw = f.read(8192)
        if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            text = raw.decode("utf-16", errors="replace")
        else:
            text = raw.decode("utf-8-sig", errors="replace")
        first = next((l.strip() for l in text.splitlines() if l.strip()), "")
        return first.upper()
    except Exception:
        return None


def detect_report(path: str) -> Optional[tuple[str, str]]:
    """Detect (module_name, report_key) from file headers. None if no match."""
    headers = _read_headers(path)
    if not headers:
        return None

    # NAV (live or history)
    if "ISIN DIV PAYOUT" in headers and "SCHEME CODE" in headers:
        return ("import_nav", "nav")

    # CAMS
    if "FOLIOCHK" in headers and "TRXNNO" in headers:
        return ("import_cams", "wbr2")
    if "FOLIOCHK" in headers and "RUPEE_BAL" in headers:
        return ("import_cams", "wbr9")
    if "AUTO_TRNO" in headers and "AUTO_AMOUNT" in headers:
        return ("import_cams", "wbr49")
    if "TRXN_NO" in headers and "BROKERAGE_ACRUAL_MONTH" in headers:
        return ("import_cams", "wbr77")
    if "FOLIOCHK" in headers and "REP_DATE" in headers and "CLOS_BAL" in headers:
        return ("import_cams", "wbr4")

    # KFIN
    if "TD_ACNO" in headers and "TD_TRNO" in headers:
        return ("import_kfin", "mfsd201")
    if "FOLIO" in headers and "INVESTOR_NAME" in headers and "PAN_NUMBER" in headers:
        return ("import_kfin", "mfsd211")
    if "REG_SLNO" in headers and "SCHEME" in headers:
        return ("import_kfin", "mfsd243")
    if "FOLIO_NUMBER" in headers and "SCHEME_CODE" in headers:
        return ("import_kfin", "mfsd203")
    if ("TRANSACTION_NUMBER" in headers and "ACCOUNT_NUMBER" in headers
            and "PERCENTAGE" in headers):
        return ("import_kfin", "mfsd205")

    # BSE
    if "SCHEME CODE" in headers and "CHANNEL PARTNER CODE" in headers:
        return ("import_bse", "scheme")
    if "CLIENT_CODE" in headers and "PRIMARY_HOLDER_PAN" in headers:
        return ("import_bse", "client")
    if "XSIP REGN NO" in headers or "XSIP_REGN_NO" in headers:
        return ("import_bse", "sip")

    return None


# ══════════════════════════════════════════════════════════════
# UPLOAD — dispatch
# ══════════════════════════════════════════════════════════════
def upload_file(file_path: str, report_hint: Optional[str] = None) -> dict:
    """
    Import a file. Returns:
      {ok, report, module, rows, errors, ignored, error_msg}
    """
    detected = (_hint_to_detection(report_hint) if report_hint
                else detect_report(file_path))

    if not detected:
        return {"ok": False, "report": None, "module": None,
                "error_msg": "Could not detect report type. "
                             "Pass report_hint='cams:wbr2' etc."}

    module_name, report = detected

    try:
        if module_name == "import_bse":
            from import_bse import import_bse
            total, errors, ignored = import_bse(report, file_path)

        elif module_name == "import_cams":
            from import_cams import run as cams_run
            total, errors, ignored = cams_run(report, file_path)

        elif module_name == "import_kfin":
            from import_kfin import (run as kfin_run, REPORTS as KFIN_REPORTS,
                                     rename as kfin_rename,
                                     read_rows as kfin_read_rows)
            total, errors, ignored = kfin_run(
                report, file_path,
                reports=KFIN_REPORTS, rename=kfin_rename,
                reader=kfin_read_rows,
            )

        elif module_name == "import_nav":
            from import_nav import import_nav as nav_import
            total = nav_import(file_path)
            errors, ignored = [], []

        else:
            return {"ok": False, "report": report, "module": module_name,
                    "error_msg": f"Unknown module {module_name}"}

        # Invalidate Streamlit caches via data_version bump
        try:
            import data_manager
            data_manager.bump()
        except Exception:
            pass

        return {"ok": True, "report": report, "module": module_name,
                "rows": total, "errors": errors, "ignored": ignored}

    except SystemExit as e:
        return {"ok": False, "report": report, "module": module_name,
                "error_msg": str(e)}
    except Exception as e:
        return {"ok": False, "report": report, "module": module_name,
                "error_msg": f"{type(e).__name__}: {e}"}


def upload_bytes(data: bytes, filename: str,
                 report_hint: Optional[str] = None) -> dict:
    """Convenience wrapper for Streamlit UploadedFile."""
    suffix = Path(filename).suffix or ".txt"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(data)
        tmp_path = tmp.name
    try:
        return upload_file(tmp_path, report_hint=report_hint)
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


def _hint_to_detection(hint: str) -> Optional[tuple[str, str]]:
    """Convert 'cams:wbr2' or 'mfsd211' → (module, report)."""
    h = hint.strip().lower()
    if ":" in h:
        group, report = h.split(":", 1)
        if group == "bse":  return ("import_bse", report)
        if group == "cams": return ("import_cams", report)
        if group == "kfin": return ("import_kfin", report)
        if group == "nav":  return ("import_nav", "nav")
    if h in ("client", "sip", "scheme"):            return ("import_bse", h)
    if h in ("wbr9", "wbr2", "wbr49", "wbr77", "wbr4"):   return ("import_cams", h)
    if h in ("mfsd211", "mfsd201", "mfsd243",
             "mfsd205", "mfsd203"):                 return ("import_kfin", h)
    if h == "nav":                                  return ("import_nav", "nav")
    return None

#
# def relink_all() -> dict:
#     """Run link_all() directly — no file, no data version bump side effects."""
#     import os
#     import psycopg
#     from import_cams import link_all
#     try:
#         with psycopg.connect(os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
#             link_all(cur)
#         return {"ok": True, "msg": "link_all completed"}
#     except Exception as e:
#         return {"ok": False, "msg": f"{type(e).__name__}: {e}"}

# ══════════════════════════════════════════════════════════════
# RE-LINK — run link_all without re-uploading any file
# ══════════════════════════════════════════════════════════════
def relink_all() -> dict:
    """
    Run import_cams.link_all() directly — fills missing scheme_id /
    client_id / folio_id / cross-RTA SIP links on existing rows.
    Useful after uploading files out of order, or to re-run linking
    after a rule change without re-importing anything.

    Returns {ok: bool, msg: str}.
    """
    import os
    try:
        import psycopg
        from import_cams import link_all
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
            link_all(cur)
        return {"ok": True, "msg": "link_all completed — linking refreshed"}
    except Exception as e:
        return {"ok": False, "msg": f"{type(e).__name__}: {e}"}