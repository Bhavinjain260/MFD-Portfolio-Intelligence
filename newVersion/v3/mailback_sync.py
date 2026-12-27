#!/usr/bin/env python3
"""
mailback_sync.py — Gmail IMAP auto-downloader for CAMS + KFinTech (Karvy)
mailback reports, importing each file via the pure-python importers.

    python mailback_sync.py once              one sync cycle
    python mailback_sync.py loop 7200        poll Gmail every 2 hours
    python mailback_sync.py pending          list files waiting to be imported
    python mailback_sync.py status           last sync time + folder counts

Pipeline for each unread mailback email:
  detect the RTA by sender → extract the report code (subject first, then
  body) → skip "no data" mails → extract the download URL → GET the zip
  (TLS fallback for mailback3.camsonline.com) → extract with pyzipper into
  MAILBACK_DIR/<rta>/<report>/ → import via import_cams / import_kfin →
  move the file to done/.

All importer writes are upserts, so re-importing a file is safe. A file
whose import failed stays in its folder and is retried next cycle.

Environment:
  DATABASE_URL     postgres URL — credential store and the importers
  MAILBACK_DIR     base folder (default: mailback_sync)
  CAMS_CA_BUNDLE   PEM bundle for the CAMS host with the broken chain

Credentials live in the sync_credentials table (see init_db.py):
  mailback_imap_user, mailback_imap_app_password,
  cams_mailback_zip_password, kfintech_mailback_zip_password,
  mailback_poll_enabled, mailback_last_sync_at.
Failures are appended to <MAILBACK_DIR>/failures.jsonl and logged.

Dropped from the old module on purpose (not part of downloading): the
Streamlit settings UI and the report-email sending helpers.

Third-party deps, imported lazily so `pending`/`status` work without them:
  pyzipper (AES zips), requests (download), psycopg (credentials + importers).
"""
import email
import imaplib
import io
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime
from email.header import decode_header
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("mailback_sync")

# ══════════════════════════════════════════════════════════════
# CONFIG — CAMS & KFinTech RTAs
# ══════════════════════════════════════════════════════════════
IMAP_HOST = "imap.gmail.com"
IMAP_TIMEOUT = 30

BASE_DIR = Path(os.environ.get("MAILBACK_DIR", "mailback_sync"))

RTA_CONFIG = {
    "CAMS": {
        "sender": "donotreply@camsonline.com",
        # IMAP-level subject filter. Gmail IMAP SUBJECT search matches whole
        # words, not substrings, so "WBR" does NOT match "WBR2." / "WBR9.".
        # No IMAP subject filter: CAMS subjects are filtered in Python
        # (the WBR check in sync_once()).
        "subject_filter": None,
        "reports": ["WBR2", "WBR9", "WBR49", "WBR77", "WBR4"],
        "aliases": {},
        "password_key": "cams_mailback_zip_password",
    },
    "KFinTech": {
        "sender": "distributorcare@kfintech.com",
        # No IMAP subject filter: KFinTech subjects vary ("Subscribed ..." vs
        # "Transaction Feeds Report for Ref.No:..."). Emails without a
        # recognisable report code are marked read in sync_once().
        "subject_filter": None,
        "reports": [
            "MFSD201", "MFSD211", "MFSD205", "MFSD243", "MFSD203",
            "MFSD307", "MFSD313", "MFSD311",
        ],
        "aliases": {
            "MFSD307": "MFSD201",
            "MFSD313": "MFSD243",
            "MFSD311": "MFSD211",
        },
        "password_key": "kfintech_mailback_zip_password",
    },
}

# canonical report codes each importer accepts (REPORTS keys are lowercase)
CAMS_REPORTS = {"wbr2", "wbr9", "wbr49", "wbr77", "wbr4"}
KFIN_REPORTS = {"mfsd201", "mfsd211", "mfsd205", "mfsd243", "mfsd203"}

# CAMS mailback hosts known to serve an incomplete TLS chain. Only these
# get the verify=False fallback (in _safe_get), and only after a verified
# request has failed; every other host stays fully verified. Remove from
# this set once CAMS fixes their certificate chain.
TLS_FALLBACK_HOSTS = {
    "mailback3.camsonline.com",
}

# PEM file = certifi bundle + CAMS intermediate cert.
CAMS_CA_BUNDLE = os.environ.get("CAMS_CA_BUNDLE")


class DownloadError(Exception):
    """HTTP/network failure while fetching a mailback zip."""

    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


# ══════════════════════════════════════════════════════════════
# FAILURE LOG (replaces the old sync_failure_log module)
# ══════════════════════════════════════════════════════════════
def record_failure(stage, rta="", report="", msg="", context=None):
    """Append one failure record to failures.jsonl (and the log)."""
    rec = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "source": "mailback",
        "stage": stage,
        "rta": rta,
        "report": report,
        "msg": str(msg)[:500],
    }
    if context:
        rec["context"] = {k: str(v)[:200] for k, v in context.items()}
    log.error("[MAILBACK-FAIL] %s/%s %s-%s: %s",
              rec["stage"], rec["source"], rta, report, rec["msg"])
    try:
        BASE_DIR.mkdir(parents=True, exist_ok=True)
        with open(BASE_DIR / "failures.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("[MAILBACK-FAIL] could not append to failures.jsonl")


# ══════════════════════════════════════════════════════════════
# CREDENTIALS (sync_credentials table, see init_db.py)
# ══════════════════════════════════════════════════════════════
def get_credential(key, default=None):
    import psycopg
    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            row = conn.execute(
                "SELECT value FROM sync_credentials WHERE key = %s", (key,)
            ).fetchone()
    except psycopg.UndefinedTable:
        log.error("[CRED] sync_credentials table missing — run init_db.py")
        return default
    return row[0] if row else default


def set_credential(key, value):
    import psycopg
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute("""INSERT INTO sync_credentials (key, value, updated_at)
            VALUES (%s,%s,now()) ON CONFLICT (key) DO UPDATE
            SET value=EXCLUDED.value, updated_at=now()""", (key, value))


def get_credentials() -> dict:
    return {
        "imap_user": get_credential("mailback_imap_user"),
        "imap_app_password": get_credential("mailback_imap_app_password"),
        "cams_zip_password": get_credential("cams_mailback_zip_password"),
        "kfintech_zip_password": get_credential("kfintech_mailback_zip_password"),
    }


def save_credentials(imap_user=None, imap_app_password=None,
                     cams_zip_password=None, kfintech_zip_password=None):
    if imap_user:
        set_credential("mailback_imap_user", imap_user.strip())
    if imap_app_password:
        set_credential("mailback_imap_app_password", imap_app_password.strip())
    if cams_zip_password:
        set_credential("cams_mailback_zip_password", cams_zip_password.strip())
    if kfintech_zip_password:
        set_credential("kfintech_mailback_zip_password", kfintech_zip_password.strip())


def credentials_configured() -> bool:
    c = get_credentials()
    return bool(
        c["imap_user"] and c["imap_app_password"] and
        (c["cams_zip_password"] or c["kfintech_zip_password"])
    )


def is_polling_enabled() -> bool:
    return get_credential("mailback_poll_enabled", "1") == "1"


def set_polling_enabled(enabled: bool) -> None:
    set_credential("mailback_poll_enabled", "1" if enabled else "0")


# ══════════════════════════════════════════════════════════════
# EMAIL PARSING
# ══════════════════════════════════════════════════════════════
def _decode_subject(raw_subject) -> str:
    parts = decode_header(raw_subject or "")
    out = ""
    for text, enc in parts:
        if isinstance(text, bytes):
            try:
                out += text.decode(enc or "utf-8", errors="replace")
            except (LookupError, UnicodeDecodeError):
                # decode_header() can emit bogus charset names like
                # 'unknown-8bit' or 'x-unknown', which raise LookupError
                # (not UnicodeDecodeError) and are NOT silenced by
                # errors="replace". Fall back to UTF-8.
                out += text.decode("utf-8", errors="replace")
        else:
            out += text
    return out


def _safe_decode(payload: bytes, charset) -> str:
    """Decode bytes, falling back through UTF-8 then latin-1 when the
    declared charset is missing or unknown (e.g. 'unknown-8bit')."""
    if not payload:
        return ""
    for enc in (charset, "utf-8", "latin-1"):
        if not enc:
            continue
        try:
            return payload.decode(enc, errors="replace")
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("utf-8", errors="replace")


def _get_body_text(msg) -> str:
    if msg.is_multipart():
        html_part = None
        text_part = None
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/html" and html_part is None:
                html_part = part
            elif ctype == "text/plain" and text_part is None:
                text_part = part
        chosen = html_part or text_part
        if chosen:
            payload = chosen.get_payload(decode=True)
            charset = chosen.get_content_charset()
            return _safe_decode(payload, charset)
        return ""
    payload = msg.get_payload(decode=True)
    charset = msg.get_content_charset()
    return _safe_decode(payload, charset)


def _detect_rta(sender: str):
    """Detect which RTA based on sender email."""
    sender_lower = (sender or "").lower()
    for rta, config in RTA_CONFIG.items():
        if config["sender"].lower() in sender_lower:
            return rta
    return None


def _is_no_data(body: str) -> bool:
    """
    True if the email body indicates there's nothing to download for
    this report cycle — KFinTech sends a "no changes" email rather
    than skipping, so we catch these and mark them read without
    attempting a download.

    Patterns observed from KFinTech/CAMS mailback emails:
      - "No data available" / "No records found"
      - "No transactions during this period" / "No new transactions"
      - "There are no records to report" / "Nil report"
    """
    if not body:
        return True
    lowered = body.lower()
    patterns = [
        r"no\s+data\s+available",
        r"no\s+data",
        r"no\s+records?\s+found",
        r"no\s+records?\s+to\s+report",
        r"no\s+transactions?\s+during\s+this\s+period",
        r"no\s+new\s+transactions?",
        r"no\s+transactions?",
        r"nil\s+report",
        r"there\s+are\s+no\s+records",
        r"there\s+is\s+no\s+data",
    ]
    return any(re.search(p, lowered) for p in patterns)


# ══════════════════════════════════════════════════════════════
# IMAP CONNECTION MANAGEMENT (with retry)
# ══════════════════════════════════════════════════════════════
def _get_imap_connection():
    """Create fresh IMAP connection with timeout."""
    creds = get_credentials()
    imap = imaplib.IMAP4_SSL(IMAP_HOST, timeout=IMAP_TIMEOUT)
    imap.login(creds["imap_user"], creds["imap_app_password"])
    imap.select("INBOX")
    return imap


def _fetch_email_safe(imap, mid: bytes, max_retries: int = 2):
    """Fetch single email with retry on socket errors."""
    for attempt in range(max_retries):
        try:
            status, msg_data = imap.fetch(mid, "(BODY.PEEK[])")
            if status == "OK":
                return True, msg_data[0][1]
            return False, None
        except (imaplib.IMAP4.abort, OSError, EOFError, BrokenPipeError) as e:
            log.warning("[IMAP-FETCH] Attempt %d/%d failed: %s",
                        attempt + 1, max_retries, type(e).__name__)
            if attempt < max_retries - 1:
                time.sleep(0.5)
    return False, None


def _search_safe(imap, query: str, max_retries: int = 2):
    """Search with retry on socket errors."""
    for attempt in range(max_retries):
        try:
            status, data = imap.search(None, query)
            if status == "OK":
                return True, data[0].split()
            return False, []
        except (imaplib.IMAP4.abort, OSError, EOFError, BrokenPipeError) as e:
            log.warning("[IMAP-SEARCH] Attempt %d/%d failed: %s",
                        attempt + 1, max_retries, type(e).__name__)
            if attempt < max_retries - 1:
                time.sleep(0.5)
    return False, []


def _mark_seen_safe(imap, mid: bytes, rta: str = "", report: str = "",
                    subject: str = "", max_retries: int = 3) -> bool:
    """
    Mark an email as read (\\Seen). Retries a few times because IMAP
    connections do occasionally drop mid-loop. Records a failure if
    every attempt fails, so a stuck-in-unread-forever email shows up
    in failures.jsonl instead of silently looping.

    Returns True on success, False if all attempts failed.
    """
    for attempt in range(max_retries):
        try:
            status, _ = imap.store(mid, "+FLAGS", "\\Seen")
            if status == "OK":
                return True
            log.warning("[IMAP-MARK-SEEN] attempt %d/%d: unexpected status %r for %s",
                        attempt + 1, max_retries, status, mid.decode(errors="replace"))
        except (imaplib.IMAP4.abort, OSError, EOFError, BrokenPipeError) as e:
            log.warning("[IMAP-MARK-SEEN] attempt %d/%d socket error for %s: %s",
                        attempt + 1, max_retries, mid.decode(errors="replace"),
                        type(e).__name__)
            if attempt < max_retries - 1:
                time.sleep(0.5)
        except Exception as e:
            log.warning("[IMAP-MARK-SEEN] attempt %d/%d unexpected error for %s: %s",
                        attempt + 1, max_retries, mid.decode(errors="replace"), e)

    log.error("[IMAP-MARK-SEEN] Could not mark %s as read after %d attempts (subject: %r)",
              mid.decode(errors="replace"), max_retries, subject[:100])
    record_failure(stage="mark_seen", rta=rta, report=report,
                   msg=f"Failed to mark email as read after {max_retries} attempts: {subject[:200]}",
                   context={"msg_id": mid.decode(errors="replace")})
    return False


# ══════════════════════════════════════════════════════════════
# DOWNLOAD + EXTRACT
# ══════════════════════════════════════════════════════════════
def _safe_get(url: str, rta: str, report_code: str, timeout: int = 60):
    """
    GET with verified TLS. If verification fails and the host is listed
    in TLS_FALLBACK_HOSTS, retry without verification and log the
    downgrade to failures.jsonl so it stays visible.
    """
    import requests
    import urllib3
    import warnings

    host = urlparse(url).netloc.lower()
    verify = CAMS_CA_BUNDLE if (CAMS_CA_BUNDLE and host in TLS_FALLBACK_HOSTS) else True
    try:
        resp = requests.get(url, timeout=timeout, verify=verify)
        resp.raise_for_status()
        return resp
    except requests.exceptions.SSLError as ssl_err:
        if host not in TLS_FALLBACK_HOSTS:
            raise
        log.warning("[%s-%s] TLS verify failed for %s (%s) — retrying with verify=False",
                    rta, report_code, host, ssl_err)
        record_failure(stage="tls", rta=rta, report=report_code,
                       msg=f"TLS verification failed for {host}; retried with verify=False",
                       context={"url": url, "error": str(ssl_err)})
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
            resp = requests.get(url, timeout=timeout, verify=False)
        resp.raise_for_status()
        return resp
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        raise DownloadError(str(e), status=status) from e
    except requests.exceptions.RequestException as e:
        raise DownloadError(f"network error: {e}") from e


def _download_and_extract(url: str, rta: str, report_code: str,
                          zip_password: str) -> list:
    """
    Download zip, extract into MAILBACK_DIR/<rta>/<report>/, return the
    extracted file paths.

    Returns an empty list if the ZIP has zero entries — that's a
    legitimate "no data" report, not an error. Callers treat an empty
    return as a no-op, not a failure.
    """
    import pyzipper

    log.info("[%s-%s] Downloading %s", rta, report_code, url)
    try:
        resp = _safe_get(url, rta, report_code)
    except Exception as e:
        record_failure(stage="fetch", rta=rta, report=report_code,
                       msg=f"Download failed: {e}", context={"url": url})
        raise

    out_dir = BASE_DIR / rta.lower() / report_code.lower()
    out_dir.mkdir(parents=True, exist_ok=True)

    saved_files = []
    try:
        with pyzipper.AESZipFile(io.BytesIO(resp.content)) as zf:
            zf.setpassword(zip_password.encode())
            names = zf.namelist()
            if not names:
                log.info("[%s-%s] ZIP is empty (0 entries) — nothing to import",
                         rta, report_code)
                return []
            for name in names:
                data = zf.read(name)
                # Path(name).name flattens directory entries from the zip,
                # so a crafted ../ entry can't escape the report folder.
                out_path = out_dir / Path(name).name
                out_path.write_bytes(data)
                saved_files.append(str(out_path))
                log.info("[%s-%s] Extracted %s (%d bytes)",
                         rta, report_code, out_path.name, len(data))
    except RuntimeError as e:
        log.error("[%s-%s] Zip extraction failed (bad password?): %s",
                  rta, report_code, e)
        record_failure(stage="extract", rta=rta, report=report_code,
                       msg=f"Zip extraction failed (bad password?): {e}",
                       context={"url": url})
        raise
    except Exception as e:
        log.error("[%s-%s] Zip extract error: %s", rta, report_code, e)
        record_failure(stage="extract", rta=rta, report=report_code,
                       msg=f"Zip extract error: {e}", context={"url": url})
        raise

    return saved_files


# ══════════════════════════════════════════════════════════════
# IMPORT (replaces the old dm.parse_* calls)
# ══════════════════════════════════════════════════════════════
def _run_importer(report_code: str, path: str) -> dict:
    """Call the pure-python importer for one report code / file."""
    code = report_code.lower()
    if code in CAMS_REPORTS:
        from import_cams import run as cams_run
        total, errors, ignored = cams_run(code, path)
    elif code in KFIN_REPORTS:
        from import_cams import run as cams_run
        from import_kfin import REPORTS as kfin_reports
        from import_kfin import read_rows as kfin_read_rows
        from import_kfin import rename as kfin_rename
        total, errors, ignored = cams_run(code, path, reports=kfin_reports,
                                          rename=kfin_rename, reader=kfin_read_rows)
    else:
        raise ValueError(f"no importer mapped for {report_code}")
    return {"rows": total, "failed": len(errors), "ignored": ignored}


def _move_to_done(path: Path) -> Path:
    done_dir = path.parent / "done"
    done_dir.mkdir(parents=True, exist_ok=True)
    dest = done_dir / path.name
    if dest.exists():
        dest = done_dir / f"{path.stem}_{int(time.time())}{path.suffix}"
    path.rename(dest)
    return dest


def _import_file(path_str: str, rta: str, report_code: str) -> dict:
    """
    Import one extracted file into the DB. On success: move to done/.

    Zero-row files (header-only) are a successful no-op — they move to
    done/ so they don't get retried every run.
    """
    path = Path(path_str)
    try:
        res = _run_importer(report_code, str(path))
    except SystemExit as e:
        # importers raise SystemExit("Not a WBR file: column X not found")
        msg = str(e) or "file does not match the report type"
        record_failure(stage="import", rta=rta, report=report_code,
                       msg=msg, context={"file": path.name})
        return {"path": path_str, "ok": False, "msg": msg}
    except Exception as e:
        log.exception("[%s-%s] Import failed for %s", rta, report_code, path.name)
        record_failure(stage="import", rta=rta, report=report_code,
                       msg=f"Exception during import: {e}", context={"file": path.name})
        return {"path": path_str, "ok": False, "msg": f"Exception: {e}"}

    if res["rows"] == 0:
        dest = _move_to_done(path)
        log.info("[%s-%s] %s contains 0 data rows — moved to done (no-op)",
                 rta, report_code, path.name)
        return {"path": str(dest), "ok": True,
                "msg": "empty (0 rows) — ignored", **res}

    if res["failed"] >= res["rows"]:
        # every row failed — wrong password, delimiter or encoding.
        # Keep the file in the pending folder so the next cycle retries it.
        msg = f"{res['failed']}/{res['rows']} rows failed"
        record_failure(stage="import", rta=rta, report=report_code,
                       msg=msg, context={"file": path.name})
        return {"path": path_str, "ok": False, "msg": msg}

    dest = _move_to_done(path)
    log.info("[%s-%s] Imported %s: %d rows, %d row errors — moved to %s",
             rta, report_code, path.name, res["rows"], res["failed"], dest)
    return {"path": str(dest), "ok": True,
            "msg": f"{res['rows']} rows, {res['failed']} row errors", **res}


def _iter_pending():
    """Yield (rta, report_code, path) for every file not yet in done/."""
    for rta in RTA_CONFIG:
        rta_dir = BASE_DIR / rta.lower()
        if not rta_dir.exists():
            continue
        for report_dir in sorted(rta_dir.iterdir()):
            if not report_dir.is_dir() or report_dir.name == "done":
                continue
            for f in sorted(report_dir.iterdir()):
                if f.is_file():
                    yield rta, report_dir.name.upper(), f


def parse_pending_files() -> dict:
    """Scan all RTA folders for unimported files, import + move each."""
    results = {"parsed": [], "failed": []}
    for rta, report_code, f in _iter_pending():
        res = _import_file(str(f), rta, report_code)
        res["rta"] = rta
        res["report"] = report_code
        res["file"] = f.name
        (results["parsed"] if res["ok"] else results["failed"]).append(res)
    return results


def get_pending_counts() -> dict:
    """Files sitting in folders (not yet imported)."""
    counts = {rta: 0 for rta in RTA_CONFIG}
    for rta, _report, _f in _iter_pending():
        counts[rta] = counts.get(rta, 0) + 1
    return counts


def get_done_counts() -> dict:
    """Files successfully imported into the DB."""
    counts = {}
    for rta in RTA_CONFIG:
        done_count = 0
        for report_code in RTA_CONFIG[rta]["reports"]:
            done_dir = BASE_DIR / rta.lower() / report_code.lower() / "done"
            if done_dir.exists():
                done_count += sum(1 for f in done_dir.iterdir() if f.is_file())
        counts[rta] = done_count
    return counts


# ══════════════════════════════════════════════════════════════
# REPORT CODE EXTRACTION
# ══════════════════════════════════════════════════════════════
def _extract_report_code(subject: str, body: str, rta: str):
    """Extract report code from subject first, then fall back to body."""
    reports = RTA_CONFIG[rta]["reports"]
    for code in reports:
        if re.search(rf"\b{code}\b", subject, re.I):
            return code
    for code in reports:
        if re.search(rf"\b{code}\b", body, re.I):
            return code
    return None


def _resolve_report_code(rta: str, code: str) -> str:
    """Resolve alias report codes (e.g. MFSD307) to canonical (MFSD201)."""
    aliases = RTA_CONFIG[rta].get("aliases", {})
    return aliases.get(code, code)


def _extract_download_url(body: str):
    """Extract download URL from email body."""
    # Pattern 1: Direct .zip URL (CAMS and some KFinTech)
    m = re.search(r'https?://[^\s"<>]+\.zip(?:\?[^\s"<>]*)?', body, re.I)
    if m:
        return m.group(0).rstrip('"\'<>);,')
    # Pattern 2: KFinTech scdelivery redirect URLs
    m = re.search(r'https?://scdelivery\.kfintech\.com/c/\?u=[^\s"<>]+', body, re.I)
    if m:
        return m.group(0).rstrip('"\'<>);,')
    # Pattern 3: Generic KFinTech mfs links (fallback)
    m = re.search(r'https?://mfs\.kfintech\.com/[^\s"<>]+', body, re.I)
    if m:
        return m.group(0).rstrip('"\'<>);,')
    return None


def _request_id(subject: str):
    m = re.search(r"(?:Request\s*Id|Ref\.?\s*No\.?)\s*:\s*(\w+)", subject, re.I)
    return m.group(1) if m else None


# ══════════════════════════════════════════════════════════════
# MAIN SYNC (with reconnect on socket errors)
# ══════════════════════════════════════════════════════════════
def sync_once() -> dict:
    """
    One sync run with IMAP error recovery:
    1. Check Gmail for unread mailback emails from BOTH RTAs
    2. Download + extract each zip
    3. Import each file into the DB
    4. Move successful imports to done/
    """
    creds = get_credentials()
    if not creds["imap_user"] or not creds["imap_app_password"]:
        raise RuntimeError("IMAP user / app password not set "
                           "(sync_credentials: mailback_imap_user / mailback_imap_app_password)")

    results = {
        "checked": 0,
        "no_data": [],
        "errors": [],
        "downloaded": [],
        "imported": [],
        "import_failed": [],
        "retry": [],
    }
    done_ids = set()
    retry_404 = []

    imap = None
    try:
        imap = _get_imap_connection()
        log.info("[IMAP] Connected")

        for rta, config in RTA_CONFIG.items():
            zip_password = creds.get(f"{rta.lower()}_zip_password")
            if not zip_password:
                log.info("[%s] Password not configured, skipping", rta)
                continue

            sender = config["sender"]
            if config.get("subject_filter"):
                query = f'(UNSEEN FROM "{sender}" SUBJECT "{config["subject_filter"]}")'
            else:
                query = f'(UNSEEN FROM "{sender}")'

            # Search with reconnect on error
            try:
                ok, msg_ids = _search_safe(imap, query)
            except (imaplib.IMAP4.abort, OSError, EOFError):
                log.warning("[%s] Search failed, reconnecting...", rta)
                try:
                    imap.close()
                except Exception:
                    pass
                imap = _get_imap_connection()
                ok, msg_ids = _search_safe(imap, query)

            if not ok:
                results["errors"].append(f"{rta}: IMAP search failed")
                continue

            log.info("[%s] Found %d unread mailback emails", rta, len(msg_ids))

            for mid in msg_ids:
                results["checked"] += 1

                # Fetch with retry, reconnect if needed
                ok, msg_data = _fetch_email_safe(imap, mid)
                if not ok:
                    log.warning("[%s] Fetch failed for %s, reconnecting...",
                                rta, mid.decode(errors="replace"))
                    try:
                        imap.close()
                    except Exception:
                        pass
                    imap = _get_imap_connection()
                    results["errors"].append(
                        f"{rta}-{mid.decode(errors='replace')}: fetch failed after retry")
                    continue

                msg = email.message_from_bytes(msg_data)
                subject = _decode_subject(msg.get("Subject"))

                # CAMS: no IMAP-level subject filter, so skip non-report mails
                # here (receipts, OTPs). Left unread on purpose.
                if rta == "CAMS" and not re.match(r"\s*WBR\d+", subject or ""):
                    log.info("[CAMS] Skipping non-WBR email: %s", (subject or "")[:80])
                    continue

                body = _get_body_text(msg)
                log.info("[%s] Processing email: %s", rta, (subject or "")[:100])

                report_code = _extract_report_code(subject or "", body, rta)
                if not report_code:
                    # Not one of our report emails. Mark seen so we don't
                    # re-scan it every cycle (which would happen indefinitely
                    # otherwise, since there's no report code to match).
                    log.info("[%s] Skipping non-report email (marking read): %s",
                             rta, (subject or "")[:80])
                    _mark_seen_safe(imap, mid, rta=rta, subject=subject or "")
                    continue

                report_code = _resolve_report_code(rta, report_code)
                log.info("[%s-%s] Report code resolved", rta, report_code)

                if _is_no_data(body):
                    log.info("[%s-%s] No data — marking read, skipping",
                             rta, report_code)
                    results["no_data"].append(f"{rta}: {subject}")
                    _mark_seen_safe(imap, mid, rta=rta, report=report_code,
                                    subject=subject or "")
                    continue

                url = _extract_download_url(body)
                if not url:
                    # KFinTech sends "no update" emails where the report
                    # title is in the subject but the body contains no
                    # download link. This is a normal empty report, not an
                    # error. Mark as no_data AND mark seen so we don't
                    # re-scan it next cycle.
                    log.info("[%s-%s] No download URL — treating as empty report, marking read",
                             rta, report_code)
                    results["no_data"].append(f"{rta}: {subject}")
                    _mark_seen_safe(imap, mid, rta=rta, report=report_code,
                                    subject=subject or "")
                    continue

                log.info("[%s-%s] Download URL found", rta, report_code)

                try:
                    saved = _download_and_extract(url, rta, report_code, zip_password)
                except Exception as e:
                    status = getattr(e, "status", None)
                    if status == 404:
                        log.warning("[%s-%s] 404 (not ready/stale) — will retry: %s",
                                    rta, report_code, (subject or "")[:80])
                        results["retry"].append(f"{rta}: {subject}")
                        retry_404.append((rta, mid, report_code, subject,
                                          _request_id(subject or "")))
                    else:
                        results["errors"].append(f"{rta}: {subject} — {e}")
                        log.exception("[%s-%s] Download/extract failed",
                                       rta, report_code)
                    # Left UNREAD so the next cycle retries it.
                    continue

                # Download succeeded — mark the email as read now, so even
                # if importing later fails, we don't re-download the same
                # zip every cycle. Failures land in failures.jsonl.
                _mark_seen_safe(imap, mid, rta=rta, report=report_code,
                                subject=subject or "")

                rid = _request_id(subject or "")
                if rid:
                    done_ids.add(rid)

                # Empty ZIP → treat as no_data, not as a download
                if not saved:
                    results["no_data"].append(f"{rta}: {subject}")
                    continue

                results["downloaded"].append({
                    "rta": rta,
                    "report": report_code,
                    "subject": subject,
                    "files": saved,
                })

                for path_str in saved:
                    res = _import_file(path_str, rta, report_code)
                    res["rta"] = rta
                    res["report"] = report_code
                    res["file"] = Path(path_str).name
                    (results["imported"] if res["ok"]
                     else results["import_failed"]).append(res)

        # ── Close 404'd emails whose request already downloaded via another host ──
        still_retry = []
        for rta_, mid_, code_, subj_, rid_ in retry_404:
            if rid_ and rid_ in done_ids:
                log.info("[%s-%s] 404 duplicate of downloaded %s — marking read",
                         rta_, code_, rid_)
                _mark_seen_safe(imap, mid_, rta=rta_, report=code_,
                                subject=subj_ or "")
            else:
                still_retry.append(subj_)
        results["retry"] = [f"{r}" for r in results["retry"]
                            if any(s in r for s in still_retry)]

        # ── Sweep files left in pending folders ──
        leftover = parse_pending_files()
        results["imported"].extend(leftover["parsed"])
        results["import_failed"].extend(leftover["failed"])

    except Exception as e:
        log.exception("[MAILBACK-SYNC] Fatal error")
        record_failure(stage="fatal", msg=f"Fatal error during sync: {e}")
        results["errors"].append(f"Fatal: {e}")
    finally:
        if imap:
            try:
                imap.close()
                imap.logout()
            except Exception:
                pass

    set_credential("mailback_last_sync_at",
                   datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return results


# ══════════════════════════════════════════════════════════════
# BACKGROUND SYNC (stdlib threading, no Streamlit)
# ══════════════════════════════════════════════════════════════
_sync_status = {
    "running": False,
    "done": False,
    "ok": False,
    "msg": "",
    "result": None,
    "started_at": None,
    "finished_at": None,
}


def get_sync_status() -> dict:
    """Copy of current sync status — safe for any UI/display layer."""
    return _sync_status.copy()


def _sync_worker():
    _sync_status.update(running=True, done=False,
                        started_at=datetime.now().isoformat())
    try:
        result = sync_once()
        msg = (f"Downloaded {len(result['downloaded'])} | "
               f"Imported {len(result['imported'])} | "
               f"Failed {len(result['import_failed'])} | "
               f"No data {len(result['no_data'])}")
        _sync_status.update(running=False, done=True, ok=True,
                            result=result, msg=msg,
                            finished_at=datetime.now().isoformat())
        log.info("[MAILBACK-SYNC] %s", msg)
    except Exception as e:
        log.exception("[MAILBACK-SYNC] Sync failed")
        _sync_status.update(running=False, done=True, ok=False, msg=str(e),
                            finished_at=datetime.now().isoformat())


def start_background_sync() -> None:
    """Start one sync in a background thread (non-blocking)."""
    if _sync_status["running"]:
        log.info("[MAILBACK-SYNC] Already running, skipping")
        return
    _sync_status.update(running=True, done=False, ok=False, msg="",
                        result=None, started_at=None, finished_at=None)
    threading.Thread(target=_sync_worker, daemon=True).start()
    log.info("[MAILBACK-SYNC] Started background sync thread")


def should_auto_sync() -> bool:
    """Only if credentials are set and we haven't synced today."""
    if not credentials_configured():
        return False
    last = get_credential("mailback_last_sync_at")
    return not (last and last.startswith(datetime.now().strftime("%Y-%m-%d")))


def poll_loop(interval_seconds: int = 7200) -> None:
    """Foreground polling loop — run as `python mailback_sync.py loop`."""
    log.info("[MAILBACK-POLL] Polling every %ss", interval_seconds)
    while True:
        try:
            if is_polling_enabled() and credentials_configured() and not _sync_status["running"]:
                log.info("[MAILBACK-POLL] Checking for new mailback files...")
                result = sync_once()
                log.info("[MAILBACK-POLL] %d downloaded, %d imported, %d failed",
                         len(result["downloaded"]), len(result["imported"]),
                         len(result["import_failed"]))
        except Exception:
            log.exception("[MAILBACK-POLL] Poll cycle failed")
        time.sleep(interval_seconds)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s | %(levelname)s | %(message)s")
    if len(sys.argv) < 2 or sys.argv[1] not in ("once", "loop", "pending", "status"):
        raise SystemExit(__doc__)
    cmd = sys.argv[1]
    if cmd == "once":
        r = sync_once()
        print(f"checked {r['checked']} | downloaded {len(r['downloaded'])} | "
              f"imported {len(r['imported'])} | failed {len(r['import_failed'])} | "
              f"no data {len(r['no_data'])} | retry {len(r['retry'])} | "
              f"errors {len(r['errors'])}")
        for e in r["errors"][:20]:
            print(f"error: {e}")
        for f in r["import_failed"][:20]:
            print(f"import failed: {f['rta']}-{f['report']} {f['file']}: {f['msg']}")
    elif cmd == "loop":
        poll_loop(int(sys.argv[2]) if len(sys.argv) > 2 else 7200)
    elif cmd == "pending":
        for rta, report, f in _iter_pending():
            print(f"{rta}-{report}: {f}")
        counts = get_pending_counts()
        for rta, n in counts.items():
            print(f"{rta}: {n} pending")
    elif cmd == "status":
        print("last sync:", get_credential("mailback_last_sync_at") or "never")
        print("pending:", get_pending_counts())
        print("done:", get_done_counts())
