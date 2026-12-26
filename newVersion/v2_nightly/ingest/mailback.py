"""
ingest/mailback.py — Gmail IMAP mailback auto-sync (CAMS + KFinTech).

Polls the configured Gmail inbox for unread mailback report emails,
downloads the protected ZIPs, extracts them, parses them into the DB via
the ingest.cams / ingest.kfin parsers, and moves processed files to done/.

This module is the SYNC half of the old cams_mailback_sync.py. The other
half (Gmail credential UI, report-email sending, render_settings_ui)
stays in cams_mailback_sync.py, which should now do:

    from ingest.mailback import (
        sync_once, start_background_sync, get_sync_status,
        credentials_configured, get_credentials, save_credentials,
        is_polling_enabled, set_polling_enabled,
        parse_pending_files, get_pending_counts, get_done_counts,
    )
    from ingest.common import get_credential   # was dm.get_credential
"""
import imaplib
import email
import logging
import os
import re
import time
import threading
import io
from pathlib import Path
from email.header import decode_header
from datetime import datetime

import pyzipper
import requests
import urllib3
import warnings
from urllib.parse import urlparse

import sync_failure_log as sflog
from ingest.common import get_credential, set_credential
from ingest.cams import (
    parse_cams_wbr2_transaction,
    parse_cams_wbr9_folio,
    parse_cams_wbr49_sip,
    parse_cams_wbr77_brokerage,
    parse_cams_wbr4_aum,
)
from ingest.kfin import (
    parse_kfin_mfsd201_transaction,
    parse_kfin_mfsd211_folio,
    parse_kfin_mfsd205_brokerage,
    parse_kfin_mfsd243_sip,
    parse_kfin_mfsd203_aum,
)

log = logging.getLogger("mailback_sync")


IMAP_HOST = "imap.gmail.com"


IMAP_TIMEOUT = 30


IMAP_KEEPALIVE_INTERVAL = 300


RTA_CONFIG = {
    "CAMS": {
        "sender": "donotreply@camsonline.com",
        # IMAP-level subject filter. Gmail IMAP SUBJECT search matches whole
        # words, not substrings, so "WBR" does NOT match "WBR2." / "WBR9.".
        # None = no IMAP subject filter; CAMS subjects are filtered in
        # Python instead (see the WBR check in sync_once()).
        "subject_filter": None,
        "reports": ["WBR2", "WBR9", "WBR49", "WBR77", "WBR4"],
        "parsers": {
            "WBR2": parse_cams_wbr2_transaction,
            "WBR9": parse_cams_wbr9_folio,
            "WBR49": parse_cams_wbr49_sip,
            "WBR77": parse_cams_wbr77_brokerage,
            "WBR4": parse_cams_wbr4_aum,
        },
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
        "parsers": {
            "MFSD201": parse_kfin_mfsd201_transaction,
            "MFSD211": parse_kfin_mfsd211_folio,
            "MFSD205": parse_kfin_mfsd205_brokerage,
            "MFSD243": parse_kfin_mfsd243_sip,
            "MFSD203": parse_kfin_mfsd203_aum,
        },
        "aliases": {
            "MFSD307": "MFSD201",
            "MFSD313": "MFSD243",
            "MFSD311": "MFSD211",
        },
        "password_key": "kfintech_mailback_zip_password",
    },
}


REPORT_CODES = []


BASE_DIR = Path("mailback_sync")


TLS_FALLBACK_HOSTS = {
    "mailback3.camsonline.com",
}


CAMS_CA_BUNDLE = os.environ.get("CAMS_CA_BUNDLE")


def get_sync_status() -> dict:
    """Return copy of current sync status — safe for UI display."""
    return _sync_status.copy()


def _reset_sync_status():
    _sync_status.update({
        "running": False,
        "done": False,
        "ok": False,
        "msg": "",
        "result": None,
        "started_at": None,
        "finished_at": None,
    })


def _set_sync_status(**kwargs):
    _sync_status.update(kwargs)


_sync_status = {
    "running": False,
    "done": False,
    "ok": False,
    "msg": "",
    "result": None,
    "started_at": None,
    "finished_at": None,
}


POLL_ENABLED_KEY = "mailback_poll_enabled"


def is_polling_enabled() -> bool:
    return get_credential(POLL_ENABLED_KEY, "1") == "1"


def set_polling_enabled(enabled: bool) -> None:
    set_credential(POLL_ENABLED_KEY, "1" if enabled else "0")


def get_credentials() -> dict:
    return {
        "imap_user": get_credential("mailback_imap_user"),
        "imap_app_password": get_credential("mailback_imap_app_password"),
        "cams_zip_password": get_credential("cams_mailback_zip_password"),
        "kfintech_zip_password": get_credential("kfintech_mailback_zip_password"),
    }


def save_credentials(imap_user: str, imap_app_password: str, cams_zip_password: str, kfintech_zip_password: str) -> None:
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


def _safe_decode(payload: bytes, charset: str | None) -> str:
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
    else:
        payload = msg.get_payload(decode=True)
        charset = msg.get_content_charset()
        return _safe_decode(payload, charset)


def _detect_rta(sender: str) -> str | None:
    """Detect which RTA based on sender email."""
    sender_lower = sender.lower()
    for rta, config in RTA_CONFIG.items():
        if config["sender"].lower() in sender_lower:
            return rta
    return None


def _is_no_data(body: str) -> bool:
    """
    True if the email body indicates there's nothing to download for
    this report cycle — KFinTech sends a "no changes" email rather
    than skipping, so we need to catch these and mark them read
    without attempting a download.

    Patterns observed from KFinTech/CAMS mailback emails:
      - "No data available"
      - "No records found"
      - "No transactions during this period"
      - "No new transactions"
      - "There are no records to report"
      - "Nil report"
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


def _get_imap_connection():
    """Create fresh IMAP connection with timeout."""
    creds = get_credentials()
    imap = imaplib.IMAP4_SSL(IMAP_HOST, timeout=IMAP_TIMEOUT)
    imap.login(creds["imap_user"], creds["imap_app_password"])
    imap.select("INBOX")
    return imap


def _fetch_email_safe(imap, mid: bytes, max_retries: int = 2) -> tuple[bool, bytes | None]:
    """Fetch single email with retry on socket errors."""
    for attempt in range(max_retries):
        try:
            status, msg_data = imap.fetch(mid, "(BODY.PEEK[])")
            if status == "OK":
                return True, msg_data[0][1]
            return False, None
        except (imaplib.IMAP4.abort, OSError, EOFError, BrokenPipeError) as e:
            log.warning("[IMAP-FETCH] Attempt %d/%d failed: %s", attempt + 1, max_retries, type(e).__name__)
            if attempt < max_retries - 1:
                time.sleep(0.5)
                try:
                    imap.noop()
                except:
                    raise
            else:
                return False, None
    return False, None


def _search_safe(imap, query: str, max_retries: int = 2) -> tuple[bool, list]:
    """Search with retry on socket errors."""
    for attempt in range(max_retries):
        try:
            status, data = imap.search(None, query)
            if status == "OK":
                return True, data[0].split()
            return False, []
        except (imaplib.IMAP4.abort, OSError, EOFError, BrokenPipeError) as e:
            log.warning("[IMAP-SEARCH] Attempt %d/%d failed: %s", attempt + 1, max_retries, type(e).__name__)
            if attempt < max_retries - 1:
                time.sleep(0.5)
                try:
                    imap.noop()
                except:
                    raise
            else:
                return False, []
    return False, []


def _mark_seen_safe(
    imap,
    mid: bytes,
    rta: str = "",
    report: str = "",
    subject: str = "",
    max_retries: int = 3,
) -> bool:
    """
    Mark an email as read (\\Seen). Retries a few times because IMAP
    connections do occasionally drop mid-loop. Logs a failure record if
    every attempt fails, so a stuck-in-unread-forever email shows up in
    the Admin > Sync Failures panel instead of silently looping.

    Returns True on success, False if all attempts failed.
    """
    for attempt in range(max_retries):
        try:
            status, _ = imap.store(mid, "+FLAGS", "\\Seen")
            if status == "OK":
                return True
            log.warning(
                "[IMAP-MARK-SEEN] attempt %d/%d: unexpected status %r for %s",
                attempt + 1, max_retries, status, mid.decode(errors="replace"),
            )
        except (imaplib.IMAP4.abort, OSError, EOFError, BrokenPipeError) as e:
            log.warning(
                "[IMAP-MARK-SEEN] attempt %d/%d socket error for %s: %s",
                attempt + 1, max_retries, mid.decode(errors="replace"), type(e).__name__,
            )
            if attempt < max_retries - 1:
                time.sleep(0.5)
                try:
                    imap.noop()
                except Exception:
                    # noop() itself failed — bail and let the caller retry next cycle
                    pass
        except Exception as e:
            log.warning(
                "[IMAP-MARK-SEEN] attempt %d/%d unexpected error for %s: %s",
                attempt + 1, max_retries, mid.decode(errors="replace"), e,
            )

    # Every attempt failed — record it so it's visible in the Admin panel.
    log.error(
        "[IMAP-MARK-SEEN] Could not mark %s as read after %d attempts (subject: %r)",
        mid.decode(errors="replace"), max_retries, subject[:100],
    )
    sflog.record_failure(
        source="mailback", stage="mark_seen",
        rta=rta, report=report,
        msg=f"Failed to mark email as read after {max_retries} attempts: {subject[:200]}",
        context={"msg_id": mid.decode(errors="replace")},
    )
    return False


def _safe_get(url: str, rta: str, report_code: str, timeout: int = 60) -> requests.Response:
    """
    GET with verified TLS. If verification fails and the host is listed
    in TLS_FALLBACK_HOSTS, retry without verification and log the
    downgrade to sync_failures so it stays visible in the Admin panel.
    """
    host = urlparse(url).netloc.lower()

    verify = CAMS_CA_BUNDLE if (CAMS_CA_BUNDLE and host in TLS_FALLBACK_HOSTS) else True
    try:
        resp = requests.get(url, timeout=timeout, verify=verify)
        resp.raise_for_status()
        return resp
    except requests.exceptions.SSLError as ssl_err:
        if host not in TLS_FALLBACK_HOSTS:
            raise
        log.warning(
            "[%s-%s] TLS verify failed for %s (%s) — retrying with verify=False",
            rta, report_code, host, ssl_err,
        )
        sflog.record_failure(
            source="mailback", stage="tls",
            rta=rta, report=report_code,
            msg=f"TLS verification failed for {host}; retried with verify=False",
            context={"url": url, "error": str(ssl_err)},
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
            resp = requests.get(url, timeout=timeout, verify=False)
        resp.raise_for_status()
        return resp


def _download_and_extract(url: str, rta: str, report_code: str, zip_password: str) -> list[str]:
    """
    Download zip, extract, return list of file paths.

    Returns an empty list if the ZIP has zero entries — that's a
    legitimate "no data" report, not an error. Callers should treat
    an empty return as a no-op, not a failure.
    """
    log.info("[%s-%s] Downloading %s", rta, report_code, url)

    try:
        resp = _safe_get(url, rta, report_code)
    except Exception as e:
        sflog.record_failure(
            source="mailback", stage="fetch",
            rta=rta, report=report_code,
            msg=f"Download failed: {e}",
            context={"url": url},
        )
        raise

    out_dir = BASE_DIR / rta.lower() / report_code.lower()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "done").mkdir(parents=True, exist_ok=True)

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
                out_path = out_dir / Path(name).name
                out_path.write_bytes(data)
                saved_files.append(str(out_path))
                log.info("[%s-%s] Extracted %s (%d bytes)", rta, report_code, out_path.name, len(data))
    except RuntimeError as e:
        log.error("[%s-%s] Zip extraction failed (bad password?): %s", rta, report_code, e)
        sflog.record_failure(
            source="mailback", stage="extract",
            rta=rta, report=report_code,
            msg=f"Zip extraction failed (bad password?): {e}",
            context={"url": url},
        )
        raise
    except Exception as e:
        log.error("[%s-%s] Zip extract error: %s", rta, report_code, e)
        sflog.record_failure(
            source="mailback", stage="extract",
            rta=rta, report=report_code,
            msg=f"Zip extract error: {e}",
            context={"url": url},
        )
        raise

    return saved_files


def _parse_and_move(path_str: str, rta: str, report_code: str) -> dict:
    """
    Parse one extracted file into the DB. On success: move to done/.

    Zero-row files (header-only) are considered a successful no-op —
    they get moved to done/ so they don't get retried every run, and
    are logged at INFO rather than WARNING.
    """
    path = Path(path_str)
    rta_config = RTA_CONFIG[rta]
    parser = rta_config["parsers"].get(report_code)

    if parser is None:
        sflog.record_failure(
            source="mailback", stage="parse",
            rta=rta, report=report_code, file=path.name,
            msg=f"No parser mapped for {rta}-{report_code}",
        )
        return {"path": path_str, "ok": False, "msg": f"No parser mapped for {rta}-{report_code}"}

    try:
        with open(path, "rb") as f:
            ok, msg, _preview = parser(f, replace=False)
    except Exception as e:
        log.exception("[%s-%s] Parse failed for %s", rta, report_code, path.name)
        sflog.record_failure(
            source="mailback", stage="parse",
            rta=rta, report=report_code, file=path.name,
            msg=f"Exception during parse: {e}",
        )
        return {"path": path_str, "ok": False, "msg": f"Exception: {e}"}

    # Empty data is not an error — treat as a successful no-op.
    if not ok and "0 rows found" in str(msg):
        log.info("[%s-%s] %s contains 0 data rows — moving to done (no-op)",
                 rta, report_code, path.name)
        done_dir = path.parent / "done"
        done_dir.mkdir(parents=True, exist_ok=True)
        dest = done_dir / path.name
        if dest.exists():
            dest = done_dir / f"{path.stem}_{int(time.time())}{path.suffix}"
        path.rename(dest)
        return {"path": str(dest), "ok": True, "msg": "empty (0 rows) — ignored"}

    if not ok:
        log.warning("[%s-%s] Parser returned error: %s", rta, report_code, msg)
        sflog.record_failure(
            source="mailback", stage="db_insert",
            rta=rta, report=report_code, file=path.name,
            msg=str(msg),
        )
        return {"path": path_str, "ok": False, "msg": msg}

    done_dir = path.parent / "done"
    done_dir.mkdir(parents=True, exist_ok=True)
    dest = done_dir / path.name
    if dest.exists():
        dest = done_dir / f"{path.stem}_{int(time.time())}{path.suffix}"
    path.rename(dest)
    log.info("[%s-%s] Parsed and moved to %s", rta, report_code, dest)
    return {"path": str(dest), "ok": True, "msg": msg}


def parse_pending_files() -> dict:
    """Scan all RTA folders for unparsed files, parse + move each."""
    results = {"parsed": [], "failed": []}
    for rta in RTA_CONFIG.keys():
        rta_dir = BASE_DIR / rta.lower()
        if not rta_dir.exists():
            continue
        for report_dir in rta_dir.iterdir():
            if not report_dir.is_dir() or report_dir.name == "done":
                continue
            report_code = report_dir.name.upper()
            for f in sorted(report_dir.iterdir()):
                if not f.is_file():
                    continue
                res = _parse_and_move(str(f), rta, report_code)
                res["rta"] = rta
                res["report"] = report_code
                res["file"] = f.name
                (results["parsed"] if res["ok"] else results["failed"]).append(res)
    return results


def get_pending_counts() -> dict:
    """Files sitting in folders (not yet parsed)."""
    counts = {}
    for rta in RTA_CONFIG.keys():
        rta_dir = BASE_DIR / rta.lower()
        if not rta_dir.exists():
            counts[rta] = 0
            continue
        count = 0
        for report_dir in rta_dir.iterdir():
            if report_dir.is_dir() and report_dir.name != "done":
                count += sum(1 for f in report_dir.iterdir() if f.is_file())
        counts[rta] = count
    return counts


def get_done_counts() -> dict:
    """Files successfully imported into DB."""
    counts = {}
    for rta in RTA_CONFIG.keys():
        done_count = 0
        for report_code in RTA_CONFIG[rta]["reports"]:
            done_dir = BASE_DIR / rta.lower() / report_code.lower() / "done"
            done_count += len(list(done_dir.glob("*"))) if done_dir.exists() else 0
        counts[rta] = done_count
    return counts


def _extract_report_code(subject: str, body: str, rta: str) -> str | None:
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
    """Resolve alias report codes (e.g. MFSD307) to canonical codes (e.g. MFSD201)."""
    aliases = RTA_CONFIG[rta].get("aliases", {})
    return aliases.get(code, code)


def _extract_download_url(body: str) -> str | None:
    """Extract download URL from email body."""
    # Pattern 1: Direct .zip URL (CAMS and some KFinTech)
    m = re.search(r'https?://[^\s"<>]+\.zip(?:\?[^\s"<>]*)?', body, re.I)
    if m:
        url = m.group(0).rstrip('"\'<>);,')
        return url

    # Pattern 2: KFinTech scdelivery redirect URLs 
    m = re.search(r'https?://scdelivery\.kfintech\.com/c/\?u=[^\s"<>]+', body, re.I)
    if m:
        url = m.group(0).rstrip('"\'<>);,')
        return url

    # Pattern 3: Generic KFinTech mfs links (fallback)
    m = re.search(r'https?://mfs\.kfintech\.com/[^\s"<>]+', body, re.I)
    if m:
        url = m.group(0).rstrip('"\'<>);,')
        return url

    return None


def _request_id(subject: str) -> str | None:
    m = re.search(r"(?:Request\s*Id|Ref\.?\s*No\.?)\s*:\s*(\w+)", subject, re.I)
    return m.group(1) if m else None


def sync_once() -> dict:
    """
    One sync run with IMAP error recovery:
    1. Check Gmail for unread mailback emails from BOTH RTAs
    2. Download + extract each zip
    3. Auto-parse each file into DB
    4. Move successful imports to done/
    """
    creds = get_credentials()
    if not creds["imap_user"] or not creds["imap_app_password"]:
        raise RuntimeError("IMAP user / app password not set.")

    results = {
        "checked": 0,
        "no_data": [],
        "errors": [],
        "fetch_skipped": [],
        "downloaded": [],
        "parsed": [],
        "parse_failed": [],
        "retry": [],
    }
    done_ids: set[str] = set()
    retry_404: list = []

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
                except:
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
                    log.warning("[%s] Fetch failed for %s, reconnecting...", rta, mid.decode())
                    try:
                        imap.close()
                    except:
                        pass
                    imap = _get_imap_connection()
                    results["errors"].append(f"{rta}-{mid.decode()}: fetch failed after retry")
                    continue

                msg = email.message_from_bytes(msg_data)
                subject = _decode_subject(msg.get("Subject"))

                # CAMS: no IMAP-level subject filter, so skip non-report mails
                # here (receipts, OTPs). Left unread on purpose.
                if rta == "CAMS" and not re.match(r"\s*WBR\d+", subject):
                    log.info("[CAMS] Skipping non-WBR email: %s", subject[:80])
                    continue

                body = _get_body_text(msg)

                log.info("[%s] Processing email: %s", rta, subject[:100])

                report_code = _extract_report_code(subject, body, rta)
                if not report_code:
                    # Not one of our report emails. Mark seen so we don't
                    # re-scan it every cycle (which would happen indefinitely
                    # otherwise, since there's no report code to match).
                    log.info("[%s] Skipping non-report email (marking read): %s",
                             rta, subject[:80])
                    _mark_seen_safe(imap, mid, rta=rta, subject=subject)
                    continue

                report_code = _resolve_report_code(rta, report_code)
                log.info("[%s-%s] Report code resolved", rta, report_code)

                if _is_no_data(body):
                    log.info("[%s-%s] No data — marking read, skipping", rta, report_code)
                    results["no_data"].append(f"{rta}: {subject}")
                    _mark_seen_safe(imap, mid, rta=rta, report=report_code, subject=subject)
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
                    _mark_seen_safe(imap, mid, rta=rta, report=report_code, subject=subject)
                    continue

                log.info("[%s-%s] Download URL found", rta, report_code)

                try:
                    saved = _download_and_extract(url, rta, report_code, zip_password)
                except Exception as e:
                    is_404 = (
                        isinstance(e, requests.exceptions.HTTPError)
                        and e.response is not None
                        and e.response.status_code == 404
                    )
                    if is_404:
                        log.warning("[%s-%s] 404 (not ready/stale) — will retry: %s",
                                    rta, report_code, subject[:80])
                        results["retry"].append(f"{rta}: {subject}")
                        retry_404.append((rta, mid, report_code, subject, _request_id(subject)))
                    else:
                        results["errors"].append(f"{rta}: {subject} — {e}")
                        log.exception("[%s-%s] Download/extract failed", rta, report_code)
                    # Left UNREAD so the next cycle retries it.
                    continue

                # Download succeeded — mark the email as read now, so even
                # if parsing later fails, we don't re-download the same zip
                # every cycle. Failures are captured in sync_failures.log.
                _mark_seen_safe(imap, mid, rta=rta, report=report_code, subject=subject)

                rid = _request_id(subject)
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
                    "files": saved
                })

                for path_str in saved:
                    res = _parse_and_move(path_str, rta, report_code)
                    res["rta"] = rta
                    res["report"] = report_code
                    res["file"] = Path(path_str).name
                    (results["parsed"] if res["ok"] else results["parse_failed"]).append(res)

        # ── Close 404'd emails whose request already downloaded via another host ──
        still_retry = []
        for rta_, mid_, code_, subj_, rid_ in retry_404:
            if rid_ and rid_ in done_ids:
                log.info("[%s-%s] 404 duplicate of downloaded %s — marking read",
                         rta_, code_, rid_)
                _mark_seen_safe(imap, mid_, rta=rta_, report=code_, subject=subj_)
            else:
                still_retry.append(subj_)
        results["retry"] = [f"{r}" for r in results["retry"]
                            if any(s in r for s in still_retry)]

        # ── Sweep pending files ──
        leftover = parse_pending_files()
        results["parsed"].extend(leftover["parsed"])
        results["parse_failed"].extend(leftover["failed"])

    except Exception as e:
        log.exception("[MAILBACK-SYNC] Fatal error")
        sflog.record_failure(
            source="mailback", stage="unknown",
            msg=f"Fatal error during sync: {e}",
        )
        results["errors"].append(f"Fatal: {e}")
    finally:
        if imap:
            try:
                imap.close()
                imap.logout()
            except:
                pass

    set_credential("mailback_last_sync_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return results


def _sync_worker():
    """Background thread worker."""
    _set_sync_status(
        running=True,
        done=False,
        started_at=datetime.now().isoformat()
    )
    try:
        result = sync_once()
        msg = (
            f"Downloaded {len(result['downloaded'])} | "
            f"Imported {len(result['parsed'])} | "
            f"Failed {len(result['parse_failed'])} | "
            f"No data {len(result['no_data'])}"
        )
        _set_sync_status(
            running=False,
            done=True,
            ok=True,
            result=result,
            msg=msg,
            finished_at=datetime.now().isoformat()
        )
        log.info("[MAILBACK-SYNC] %s", msg)
    except Exception as e:
        log.exception("[MAILBACK-SYNC] Sync failed")
        _set_sync_status(
            running=False,
            done=True,
            ok=False,
            msg=str(e),
            finished_at=datetime.now().isoformat()
        )


def start_background_sync() -> None:
    """Start sync in background thread (non-blocking)."""
    if _sync_status["running"]:
        log.info("[MAILBACK-SYNC] Already running, skipping")
        return
    _reset_sync_status()
    t = threading.Thread(target=_sync_worker, daemon=True)
    t.start()
    log.info("[MAILBACK-SYNC] Started background sync thread")


def should_auto_sync() -> bool:
    """Only if credentials are set and haven't synced today."""
    if not credentials_configured():
        return False
    last = get_credential("mailback_last_sync_at")
    today = datetime.now().strftime("%Y-%m-%d")
    return not (last and last.startswith(today))