"""
AMFI NAV importer, on-demand fetcher, and comparison helpers.

    python import_nav.py                 # fetch today's NAV (live), ingest, save snapshot
    python import_nav.py FILE            # ingest a saved file
    python import_nav.py 2026-12-26      # ensure a specific date is in DB

Needs DATABASE_URL. Only Regular Plan rows are kept when the file has a plan column.

Pure Python — no Streamlit dependency. Cache at the call site if needed
(wrap fetch_nav_by_isin, fetch_amc_by_isin, load_nav_dataframe with
st.cache_data or functools.lru_cache in the app layer).

WRITE PATH
  fetch_nav_for_date(date_iso)          disk → DB → live (today) → history
  sync_today_live(force=False)          worker: refresh today's NAV per 15:00/23:00 cutoff
  sync_previous_day(force=False)        worker: ensure previous business day is in DB
  backfill_days(n=5)                    catch-up N business days
  ensure_startup_navs(days_back=7)      app-startup: fill comparison baselines

READ PATH
  get_nav_or_previous(isin, as_of)      single ISIN, walk-back
  get_latest_navs_for_isins(isins, as_of)   bulk, one query — preferred for UI tables
  get_nav_for_date(isin, date_iso)      exact date, None if not published
  fetch_nav_by_isin(isin)               single ISIN (uncached — cache at call site)
  fetch_amc_by_isin(isin)               fund house name
  load_nav_dataframe()                  latest-date full map as DataFrame
  get_previous_nav_date()               last date before today
  load_previous_nav_map()               {isin: nav} for previous date

COMPARISON
  get_or_fetch_nav_for_date(date_iso)   ensure + full map for exact date
  fetch_and_get_navs(isins, target_iso) ensure + per-ISIN (nav, date)
  resolve_common_baseline(isins, target) walk back to ≥50%-overlap common date

DIAGNOSTICS
  get_snapshot_status()                 DB freshness summary
  diagnose_previous_day_coverage(cur, prev)   overlap stats
"""

import logging
import os
import sys
from datetime import datetime, timedelta, time
from decimal import Decimal, InvalidOperation
from typing import Optional

import psycopg
import requests

log = logging.getLogger(__name__)

URL = "https://portal.amfiindia.com/spages/NAVAll.txt"
HISTORY_URL = "https://portal.amfiindia.com/DownloadNAVHistoryReport_Po.aspx"
NAV_TEXT_DIR = os.environ.get("NAV_TEXT_DIR", "nav_data")

_AMFI_SESSION = requests.Session()
_AMFI_SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/plain,text/html,application/xhtml+xml,*/*",
    "Referer": "https://www.amfiindia.com/",
})

_NAV_REDOWNLOAD_CUTOFFS = [time(15, 0), time(23, 0)]
_MIN_ACCEPTABLE_ISIN_COUNT = 3000


def _looks_like_amfi_format(text: str) -> bool:
    """False if response is a captcha/HTML error page rather than AMFI data."""
    if not text or not text.strip():
        return False
    lowered = text.lower()
    if "<html" in lowered or "captcha" in lowered:
        return False
    return "scheme code" in lowered and ";" in text


# ══════════════════════════════════════════════════════════════
# PARSER
# ══════════════════════════════════════════════════════════════
def parse(text):
    """
    Parse AMFI NAV text (live or history), columns read from header.

    Yields (scheme_code, isins, scheme_name, fund_house, category,
            plan, option, nav, date) per Regular-Plan row.
    """
    house = "Unknown"
    category = ""
    cols, n = None, 0
    for line in text.splitlines():
        line = line.strip().lstrip("\ufeff")
        if not line:
            continue
        if ";" not in line:
            if line.lower().endswith("mutual fund"):
                house = line[:-len("mutual fund")].strip()
            elif "(" in line and ")" in line:
                category = line
            continue
        p = [x.strip() for x in line.split(";")]
        if p[0].lower() == "scheme code":
            cols, n = {}, len(p)
            for i, h in enumerate(p):
                h = h.lower()
                if h.startswith("scheme name"): cols["name"] = i
                elif h.startswith("plan"): cols["plan"] = i
                elif h.startswith("option"): cols["option"] = i
                elif "reinvest" in h: cols["isin_r"] = i
                elif h.startswith("isin"): cols["isin_p"] = i
                elif h.startswith("net asset value"): cols["nav"] = i
                elif h == "date": cols["date"] = i
            continue
        if not cols or len(p) != n or not p[0].isdigit():
            continue
        plan = p[cols["plan"]] if "plan" in cols else "Unknown"
        option = p[cols["option"]] if "option" in cols else "Unknown"
        # Skip only explicit Direct Plan rows. Keep Regular Plan AND
        # blank-plan rows — AMFI sometimes leaves the plan field empty
        # (e.g. older Motilal Oswal schemes), but they're still regular.
        if "plan" in cols and plan.lower().startswith("direct"):
            continue
        try:
            nav = Decimal(p[cols["nav"]])
            date = datetime.strptime(p[cols["date"]], "%d-%b-%Y").date()
        except (InvalidOperation, ValueError):
            continue
        if not nav.is_finite() or nav <= 0:
            continue
        isins = [i.upper() if i not in ("", "-") else None
                 for i in (p[cols["isin_p"]], p[cols["isin_r"]])]
        yield int(p[0]), isins, p[cols["name"]], house, category, plan, option, nav, date


# ══════════════════════════════════════════════════════════════
# DISK SNAPSHOT
# ══════════════════════════════════════════════════════════════
def _snapshot_path(date_iso: str) -> str:
    return os.path.join(NAV_TEXT_DIR, f"nav_{date_iso}.txt")


def _file_date_from_text(text: str) -> Optional[str]:
    for line in text.splitlines():
        if ";" not in line:
            continue
        p = line.strip().split(";")
        if len(p) < 6 or p[0].strip() == "Scheme Code":
            continue
        try:
            return datetime.strptime(p[-1].strip(), "%d-%b-%Y").strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _save_snapshot(text: str, date_iso: str, source: str) -> str:
    os.makedirs(NAV_TEXT_DIR, exist_ok=True)
    path = _snapshot_path(date_iso)
    if os.path.exists(path):
        try:
            existing_rows = sum(1 for _ in parse(open(path, encoding="utf-8").read()))
            new_rows = sum(1 for _ in parse(text))
        except Exception:
            existing_rows = new_rows = 0
        if existing_rows > new_rows:
            log.warning("[NAV-SAVE] Refusing to overwrite richer %s "
                        "(existing=%d, new=%d, source=%s)",
                        path, existing_rows, new_rows, source)
            return path
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    log.info("[NAV-SAVE] Wrote %s (%s)", path, source)
    return path


# ══════════════════════════════════════════════════════════════
# INGEST
# ══════════════════════════════════════════════════════════════
def _ingest_nav_text(text: str, source: str) -> int:
    rows = list(parse(text))
    if not rows:
        raise ValueError(f"No NAV rows in {source}")
    plan_dates = {(r[0], r[8]) for r in rows if r[5] != "Unknown"}
    rows = [r for r in rows if r[5] != "Unknown" or (r[0], r[8]) not in plan_dates]

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE nav_schemes ADD COLUMN IF NOT EXISTS category TEXT")
        for code, isins, name, house, category, plan, option, nav, date in rows:
            cur.execute("""INSERT INTO nav_schemes
                    (scheme_code, scheme_name, fund_house, category)
                VALUES (%s,%s,%s,%s) ON CONFLICT (scheme_code)
                DO UPDATE SET scheme_name=EXCLUDED.scheme_name,
                              fund_house=EXCLUDED.fund_house,
                              category=EXCLUDED.category""",
                (code, name, house, category or None))
            cur.execute("""INSERT INTO nav_options
                    (scheme_code, plan, option_name, isin_payout, isin_reinvest)
                VALUES (%s,%s,%s,%s,%s) ON CONFLICT (scheme_code, plan, option_name)
                DO UPDATE SET isin_payout=EXCLUDED.isin_payout,
                              isin_reinvest=EXCLUDED.isin_reinvest
                RETURNING id""", (code, plan, option, *isins))
            option_id = cur.fetchone()[0]
            cur.execute("""INSERT INTO nav_history (nav_option_id, nav_value, nav_date)
                VALUES (%s,%s,%s) ON CONFLICT (nav_option_id, nav_date)
                DO UPDATE SET nav_value=EXCLUDED.nav_value""",
                (option_id, nav, date))
            for isin in filter(None, isins):
                cur.execute("""INSERT INTO schemes (isin, name) VALUES (%s,%s)
                    ON CONFLICT (isin) DO UPDATE SET isin=EXCLUDED.isin
                    RETURNING scheme_id""", (isin, name))
                cur.execute("""INSERT INTO nav (scheme_id, nav_date, nav)
                    VALUES (%s,%s,%s) ON CONFLICT (scheme_id, nav_date)
                    DO UPDATE SET nav=EXCLUDED.nav""",
                    (cur.fetchone()[0], date, nav))
        cur.execute(
            "INSERT INTO import_log (report, file_name, rows_in, rows_failed) "
            "VALUES ('nav',%s,%s,0)", (source, len(rows)))
    return len(rows)


# ══════════════════════════════════════════════════════════════
# NETWORK
# ══════════════════════════════════════════════════════════════
def _fetch_live(timeout: int = 60) -> str:
    r = requests.get(URL, timeout=timeout)
    r.raise_for_status()
    return r.text


def _normalize_history_text(text: str) -> str:
    lines = []
    for line in text.splitlines():
        if ";" not in line:
            lines.append(line)
            continue
        p = [x.strip() for x in line.split(";")]
        if p[0] == "Scheme Code":
            lines.append("Scheme Code;ISIN Div Payout/ ISIN Growth;"
                         "ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date")
            continue
        if len(p) == 8:
            sc, sn, ip, ir, nav, _, _, dt = p
            lines.append(f"{sc};{ip};{ir};{sn};{nav};{dt}")
        elif len(p) == 10:
            sc, sn, _, _, ip, ir, nav, _, _, dt = p
            lines.append(f"{sc};{ip};{ir};{sn};{nav};{dt}")
        else:
            lines.append(line)
    return "\n".join(lines)


def _fetch_history(date_iso: str, timeout: int = 30) -> dict:
    d = datetime.strptime(date_iso, "%Y-%m-%d").date()
    amfi_date = d.strftime("%d-%b-%Y")

    r = _AMFI_SESSION.get(
        HISTORY_URL,
        params={"tp": 1, "frmdt": amfi_date, "todt": amfi_date},
        timeout=timeout,
    )
    r.raise_for_status()
    text = r.text

    if not _looks_like_amfi_format(text):
        snippet = text.strip()[:200].replace("\n", " ")
        raise ValueError(
            f"blocked_or_invalid_response for {date_iso}: "
            f"status={r.status_code} snippet={snippet!r}")

    actual = _file_date_from_text(text)
    if actual is None:
        snippet = text.strip()[:200].replace("\n", " ")
        raise ValueError(f"no_date_in_response for {date_iso}: snippet={snippet!r}")

    return {"text": text, "requested_date": date_iso, "actual_date": actual}


# ══════════════════════════════════════════════════════════════
# WRITE PATH — ensure a date is in DB
# ══════════════════════════════════════════════════════════════
def fetch_nav_for_date(date_iso: str, timeout: int = 60) -> dict:
    """
    Make sure NAV data for `date_iso` is in the DB.

    Order: disk snapshot → DB → live (today) → history endpoint.
    On success → save disk snapshot → ingest to DB.

    Returns {ok, source, rows, date, path}. `date` is the actual NAV date
    from the file (may differ from date_iso on weekends/holidays).
    """
    date_iso = date_iso[:10]
    os.makedirs(NAV_TEXT_DIR, exist_ok=True)

    path = _snapshot_path(date_iso)
    if os.path.exists(path):
        text = open(path, encoding="utf-8").read()
        actual = _file_date_from_text(text) or date_iso
        try:
            n = _ingest_nav_text(text, source=f"disk:{os.path.basename(path)}")
            return {"ok": True, "source": "disk", "rows": n, "date": actual, "path": path}
        except Exception as e:
            log.exception("[NAV-FETCH] Disk ingest failed for %s: %s", path, e)
    # 2. DB — only short-circuit if we also have the disk snapshot.
    #    Rows for a date can leak in from another file's mixed dates
    #    (AMFI files aren't strictly one-date-only), leaving a partial
    #    date in DB with no snapshot. In that case fall through to fetch
    #    so we get a proper snapshot and fuller coverage.
    had_db_rows = 0
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        row = conn.execute(
            "SELECT count(*) FROM nav_history WHERE nav_date = %s", (date_iso,)
        ).fetchone()
    if row and row[0] > 0:
        existing_path = _snapshot_path(date_iso)
        if os.path.exists(existing_path):
            return {"ok": True, "source": "db", "rows": row[0],
                    "date": date_iso, "path": existing_path}
        had_db_rows = row[0]
        log.info(
            "[NAV-FETCH] DB has %d rows for %s but no disk snapshot — "
            "fetching to build one", had_db_rows, date_iso,
        )

    today = datetime.now().strftime("%Y-%m-%d")
    if date_iso == today:
        try:
            text = _fetch_live(timeout=timeout)
            actual = _file_date_from_text(text)
            if actual:
                saved = _save_snapshot(text, actual, source="live")
                n = _ingest_nav_text(text, source=f"live:{actual}")
                return {"ok": True, "source": "live", "rows": n, "date": actual, "path": saved}
        except Exception as e:
            log.warning("[NAV-FETCH] Live fetch failed for %s: %s — trying history",
                        date_iso, e)

    try:
        resp = _fetch_history(date_iso, timeout=timeout)
        text = resp["text"]
        actual = resp["actual_date"]
        saved = _save_snapshot(text, actual, source=f"history:{date_iso}")
        n = _ingest_nav_text(text, source=f"history:{date_iso}")
        return {
            "ok": True, "source": "history", "rows": n,
            "date": actual, "requested": date_iso, "path": saved,
        }
    except ValueError as e:
        log.error("[NAV-FETCH] History fetch rejected for %s: %s", date_iso, e)
        return {"ok": False, "source": "history", "rows": 0,
                "date": None, "path": None, "reason": str(e)}
    except Exception as e:
        log.warning("[NAV-FETCH] History fetch failed for %s: %s", date_iso, e)

    # If a fetch attempt failed but DB already had rows for this date,
    # still report success from DB (never lose the data we have).
    if had_db_rows:
        return {"ok": True, "source": "db", "rows": had_db_rows,
                "date": date_iso, "path": None}
    return {"ok": False, "source": None, "rows": 0, "date": None, "path": None}


def import_nav(path=None, url=None):
    """
    Entry point for `python import_nav.py [FILE|YYYY-MM-DD]`:
      no args      → fetch today's NAV
      FILE arg     → ingest that file
      YYYY-MM-DD   → fetch_nav_for_date(that date)
    """
    if path and len(path) == 10 and path[4] == "-":
        return fetch_nav_for_date(path)["rows"]
    if path:
        text = open(path, encoding="utf-8-sig").read()
        actual = _file_date_from_text(text)
        if actual:
            _save_snapshot(text, actual, source=f"file:{os.path.basename(path)}")
        return _ingest_nav_text(text, source=os.path.basename(path))
    return fetch_nav_for_date(datetime.now().strftime("%Y-%m-%d"))["rows"]


# ══════════════════════════════════════════════════════════════
# READ PATH — most recent NAV at/before a date
# ══════════════════════════════════════════════════════════════
def _db_nav_or_previous(isin: str, as_of_iso: str) -> Optional[tuple[float, str]]:
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        row = conn.execute("""
            SELECT nh.nav_value, nh.nav_date
            FROM nav_history nh
            WHERE nh.nav_option_id IN (
                SELECT id FROM nav_options
                WHERE isin_payout = %s OR isin_reinvest = %s
            )
              AND nh.nav_date <= %s
            ORDER BY nh.nav_date DESC
            LIMIT 1
        """, (isin, isin, as_of_iso)).fetchone()
    return (float(row[0]), str(row[1])) if row else None


def get_nav_or_previous(isin: str, as_of_iso: Optional[str] = None,
                        auto_fetch: bool = False,
                        max_fetch_lookback: int = 3) -> Optional[tuple[float, str]]:
    """
    Most recent NAV for `isin` at or before `as_of_iso` (default: today).
    Returns (nav, nav_date_iso) or None. Pure DB — no network unless
    auto_fetch=True.
    """
    isin = (isin or "").strip().upper()
    if not isin:
        return None
    as_of = as_of_iso or datetime.now().strftime("%Y-%m-%d")

    result = _db_nav_or_previous(isin, as_of)
    if result or not auto_fetch:
        return result

    fetch_nav_for_date(as_of)
    result = _db_nav_or_previous(isin, as_of)
    if result:
        return result

    d = datetime.strptime(as_of, "%Y-%m-%d").date()
    for _ in range(max_fetch_lookback):
        d = d - timedelta(days=1)
        while d.weekday() >= 5:
            d = d - timedelta(days=1)
        iso = d.strftime("%Y-%m-%d")
        fetch_nav_for_date(iso)
        result = _db_nav_or_previous(isin, iso)
        if result:
            return result
    return None


def get_latest_navs_for_isins(isins, as_of_iso: Optional[str] = None,
                              auto_fetch: bool = False) -> dict[str, tuple[float, str]]:
    """
    Bulk — returns {isin: (nav, nav_date_iso)} for the most recent date
    <= as_of where each ISIN has a NAV. One SQL query for the whole
    portfolio — preferred for UI tables over per-ISIN lookups.
    """
    isins_upper = sorted({str(i).strip().upper() for i in isins if i and str(i).strip()})
    if not isins_upper:
        return {}
    as_of = as_of_iso or datetime.now().strftime("%Y-%m-%d")

    if auto_fetch:
        fetch_nav_for_date(as_of)

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        rows = conn.execute("""
            SELECT DISTINCT ON (isin) isin, nav_value, nav_date
            FROM (
                SELECT no.isin_payout AS isin, nh.nav_value, nh.nav_date
                FROM nav_history nh JOIN nav_options no ON no.id = nh.nav_option_id
                WHERE nh.nav_date <= %s AND no.isin_payout = ANY(%s)
                UNION ALL
                SELECT no.isin_reinvest, nh.nav_value, nh.nav_date
                FROM nav_history nh JOIN nav_options no ON no.id = nh.nav_option_id
                WHERE nh.nav_date <= %s AND no.isin_reinvest = ANY(%s)
            ) u
            ORDER BY isin, nav_date DESC
        """, (as_of, isins_upper, as_of, isins_upper)).fetchall()
    return {isin: (float(nav), str(date)) for isin, nav, date in rows}


def get_nav_for_date(isin: str, date_iso: str) -> Optional[float]:
    """Exact-date NAV — None if that ISIN did not publish on date_iso."""
    isin = (isin or "").strip().upper()
    if not isin:
        return None
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        row = conn.execute("""
            SELECT nh.nav_value
            FROM nav_history nh
            WHERE nh.nav_option_id IN (
                SELECT id FROM nav_options
                WHERE isin_payout = %s OR isin_reinvest = %s
            )
              AND nh.nav_date = %s
            LIMIT 1
        """, (isin, isin, date_iso)).fetchone()
    return float(row[0]) if row else None


# ══════════════════════════════════════════════════════════════
# COMPARISON HELPERS
# ══════════════════════════════════════════════════════════════
def get_nav_for_date_from_db(target_iso: str) -> dict[str, float]:
    """Return {isin: nav_value} for `target_iso` from nav_history."""
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        rows = conn.execute("""
            SELECT no.isin_payout, no.isin_reinvest, nh.nav_value
            FROM nav_history nh
            JOIN nav_options no ON nh.nav_option_id = no.id
            WHERE nh.nav_date = %s
        """, (target_iso,)).fetchall()
    out: dict[str, float] = {}
    for isin_p, isin_r, nav in rows:
        v = float(nav)
        if v <= 0:
            continue
        for isin in (isin_p, isin_r):
            if isin and str(isin).strip() and str(isin) != "-":
                out[str(isin).strip().upper()] = v
    return out


def get_or_fetch_nav_for_date(target_iso: str, timeout: int = 30) -> dict[str, float]:
    """
    Ensure `target_iso` is in DB, then return full {isin: nav_value} map
    for that exact date. Use for 1-day / 7-day comparison widgets —
    every ISIN compared against the same date.
    """
    fetch_nav_for_date(target_iso, timeout=timeout)
    return get_nav_for_date_from_db(target_iso)


def fetch_and_get_navs(isins, target_iso: Optional[str] = None,
                       timeout: int = 30) -> dict[str, tuple[float, str]]:
    """
    Ensure target_iso is in DB, then return per-ISIN walk-back (nav, date).
    Each ISIN may land on a different date. Use for portfolio valuation.
    """
    iso = target_iso or datetime.now().strftime("%Y-%m-%d")
    fetch_nav_for_date(iso, timeout=timeout)
    return get_latest_navs_for_isins(isins, as_of_iso=iso)


def resolve_common_baseline(isins, target_iso: str,
                            min_overlap_pct: float = 0.5,
                            max_lookback: int = 10) -> tuple[Optional[str], dict]:
    """
    Walk back from target_iso (skipping weekends) until >= min_overlap_pct
    of `isins` have a NAV on that exact date. Return (chosen_date,
    {isin: (nav, date)}).
    """
    isins_u = {str(i).strip().upper() for i in isins if i and str(i).strip()}
    if not isins_u:
        return None, {}
    needed = max(1, int(len(isins_u) * min_overlap_pct))

    d = datetime.strptime(target_iso, "%Y-%m-%d").date()
    for _ in range(max_lookback):
        iso = d.strftime("%Y-%m-%d")
        m = get_or_fetch_nav_for_date(iso)
        hits = {isin: (v, iso) for isin, v in m.items() if isin in isins_u}
        if len(hits) >= needed:
            return iso, hits
        d = d - timedelta(days=1)
        while d.weekday() >= 5:
            d = d - timedelta(days=1)
    return None, {}


def ensure_startup_navs(days_back: int = 7, timeout: int = 30) -> dict:
    """
    Called once on app startup. Fills yesterday and N-days-ago baselines
    via history endpoint if missing.
    """
    now = datetime.now()
    results = {}
    for label, delta in (("yesterday", 1), (f"{days_back}_days_ago", days_back)):
        iso = (now - timedelta(days=delta)).strftime("%Y-%m-%d")
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            cnt = conn.execute(
                "SELECT count(*) FROM nav_history WHERE nav_date = %s", (iso,)
            ).fetchone()[0]
        if cnt > 0:
            results[label] = {"ok": True, "ran": False, "date": iso,
                              "rows": cnt, "reason": f"already have {iso}"}
            continue
        results[label] = fetch_nav_for_date(iso, timeout=timeout)
    return results


# ══════════════════════════════════════════════════════════════
# APP-FACING API (uncached — cache at call site if needed)
# ══════════════════════════════════════════════════════════════
def get_last_business_day(from_date=None):
    """Most recent business day BEFORE from_date. Weekend-only rollback."""
    from_date = from_date or datetime.now().date()
    candidate = from_date - timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return candidate


def fetch_nav_by_isin(isin: str) -> Optional[tuple[float, str]]:
    """
    Most recent NAV for `isin` (per-ISIN walk-back).
    Uncached — for UI tables, prefer get_latest_navs_for_isins (bulk).
    If you need per-ISIN caching, wrap at call site:
        fetch_nav_by_isin = st.cache_data(ttl=3600)(fetch_nav_by_isin)
    or
        from functools import lru_cache
        fetch_nav_by_isin = lru_cache(maxsize=4096)(fetch_nav_by_isin)
    """
    return get_nav_or_previous(isin)


def fetch_amc_by_isin(isin: str) -> str:
    """Fund house name for an ISIN (via nav_schemes.fund_house)."""
    isin = (isin or "").strip().upper()
    if not isin:
        return ""
    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            row = conn.execute("""
                SELECT ns.fund_house
                FROM nav_options no
                JOIN nav_schemes ns ON ns.scheme_code = no.scheme_code
                WHERE no.isin_payout = %s OR no.isin_reinvest = %s
                LIMIT 1
            """, (isin, isin)).fetchone()
        return (row[0] or "") if row else ""
    except Exception:
        log.exception("[NAV-LOOKUP] fetch_amc_by_isin failed for %s", isin)
        return ""


def load_nav_dataframe():
    """Latest-date full map as DataFrame.
    Columns: isin, scheme_code, isin_payout, scheme_name, amc_name,
             category, nav, nav_date.
    """
    import pandas as pd
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        rows = conn.execute("""
            SELECT no.isin_payout AS isin, ns.scheme_code, no.isin_payout,
                   ns.scheme_name, ns.fund_house AS amc_name, ns.category,
                   nh.nav_value AS nav, nh.nav_date
            FROM nav_history nh
            JOIN nav_options no ON no.id = nh.nav_option_id
            JOIN nav_schemes ns ON ns.scheme_code = no.scheme_code
            WHERE nh.nav_date = (SELECT max(nav_date) FROM nav_history)
              AND no.isin_payout IS NOT NULL
        """).fetchall()
    return pd.DataFrame(rows, columns=[
        "isin", "scheme_code", "isin_payout", "scheme_name",
        "amc_name", "category", "nav", "nav_date",
    ])


def get_previous_nav_date() -> Optional[str]:
    """Most recent nav_date strictly before today."""
    today = datetime.now().strftime("%Y-%m-%d")
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        row = conn.execute(
            "SELECT max(nav_date) FROM nav_history WHERE nav_date < %s", (today,)
        ).fetchone()
    return str(row[0]) if row and row[0] else None


def load_previous_nav_map() -> dict[str, float]:
    """{isin: nav_float} for the most recent date strictly before today."""
    prev = get_previous_nav_date()
    if not prev:
        return {}
    return get_nav_for_date_from_db(prev)


# ══════════════════════════════════════════════════════════════
# ADMIN / DIAGNOSTICS
# ══════════════════════════════════════════════════════════════
def get_snapshot_status() -> dict:
    """DB-side freshness summary."""
    today = datetime.now().strftime("%Y-%m-%d")
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        row = conn.execute("""
            SELECT (SELECT max(nav_date) FROM nav_history)                     AS latest,
                   (SELECT count(*) FROM nav_history
                     WHERE nav_date = (SELECT max(nav_date) FROM nav_history)) AS latest_rows,
                   (SELECT count(*) FROM nav_history)                          AS total_rows,
                   (SELECT count(DISTINCT nav_date) FROM nav_history)          AS distinct_dates
        """).fetchone()
    latest = str(row[0]) if row[0] else None
    return {
        "has_today": latest == today,
        "latest_date": latest,
        "latest_rows": row[1] or 0,
        "total_rows": row[2] or 0,
        "distinct_dates": row[3] or 0,
    }


def diagnose_previous_day_coverage(current_iso: str, previous_iso: str) -> dict:
    """Overlap stats between two dates."""
    cur_map = get_nav_for_date_from_db(current_iso)
    prev_map = get_nav_for_date_from_db(previous_iso)
    cur_isins, prev_isins = set(cur_map.keys()), set(prev_map.keys())
    return {
        "current_date": current_iso,
        "previous_date": previous_iso,
        "today_count": len(cur_map),
        "prev_count": len(prev_map),
        "overlap": len(cur_isins & prev_isins),
        "missing_from_prev": len(cur_isins - prev_isins),
        "missing_isins_sample": sorted(cur_isins - prev_isins)[:10],
        "prev_is_partial": 0 < len(prev_map) < _MIN_ACCEPTABLE_ISIN_COUNT,
        "has_db_fallback": bool(prev_map),
    }


# ══════════════════════════════════════════════════════════════
# WORKER-FACING SYNC FUNCTIONS
# ══════════════════════════════════════════════════════════════
def _last_cutoff_passed(now: datetime) -> Optional[time]:
    passed = [t for t in _NAV_REDOWNLOAD_CUTOFFS if now.time() >= t]
    return max(passed) if passed else None


def _last_live_fetch_time(date_iso: str) -> Optional[datetime]:
    path = _snapshot_path(date_iso)
    if os.path.exists(path):
        return datetime.fromtimestamp(os.path.getmtime(path))
    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            row = conn.execute(
                "SELECT max(at) FROM import_log WHERE report = 'nav' AND at::date = %s",
                (date_iso,)
            ).fetchone()
        if row and row[0]:
            return row[0]
    except Exception:
        log.exception("[NAV-FETCH] import_log lookup failed")
    return None


def sync_today_live(force: bool = False, timeout: int = 60) -> dict:
    """
    Refresh today's NAVAll.txt if stale for the current publish cycle.
    Cutoffs: 15:00 (domestic), 23:00 (foreign).
    """
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")

    if not force:
        last_fetch = _last_live_fetch_time(today)
        if last_fetch is not None:
            cutoff = _last_cutoff_passed(now)
            if cutoff is None:
                return {"ok": True, "ran": False,
                        "reason": "before first cutoff, file is current"}
            if last_fetch >= datetime.combine(now.date(), cutoff):
                return {"ok": True, "ran": False,
                        "reason": f"already fresh past {cutoff}"}

    try:
        text = _fetch_live(timeout=timeout)
        actual = _file_date_from_text(text)
        if not actual:
            return {"ok": False, "ran": True, "reason": "no date in live file"}
        saved = _save_snapshot(text, actual, source="live")
        n = _ingest_nav_text(text, source=f"live:{actual}")
        log.info("[NAV-LIVE] fetched %s: %d rows, saved %s", actual, n, saved)
        return {"ok": True, "ran": True, "rows": n, "date": actual, "path": saved}
    except Exception as e:
        log.exception("[NAV-LIVE] fetch failed")
        return {"ok": False, "ran": True, "reason": str(e)}


def sync_previous_day(force: bool = False, timeout: int = 60,
                      max_lookback: int = 10) -> dict:
    """
    Ensure the previous business day's NAV is in DB.
    Reads max(nav_date), computes previous weekend-skipping business day,
    fetches via history endpoint if absent. Walks back up to
    `max_lookback` business days if a fetch fails.
    """
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        row = conn.execute("SELECT max(nav_date) FROM nav_history").fetchone()
    if not row or row[0] is None:
        return {"ok": False, "ran": False,
                "reason": "no NAV data in DB yet — run sync_today_live() first"}

    latest = row[0]
    target = latest - timedelta(days=1)
    while target.weekday() >= 5:
        target -= timedelta(days=1)

    for _ in range(max_lookback):
        iso = target.strftime("%Y-%m-%d")
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            cnt = conn.execute(
                "SELECT count(*) FROM nav_history WHERE nav_date = %s", (iso,)
            ).fetchone()[0]
        if cnt > 0 and not force:
            return {"ok": True, "ran": False,
                    "reason": f"already have {iso} ({cnt} rows)", "date": iso}

        result = fetch_nav_for_date(iso, timeout=timeout)
        if result.get("ok"):
            return {**result, "ran": True, "requested": iso}

        log.warning("[NAV-PREV] %s fetch failed (%s) — trying earlier date",
                    iso, result.get("reason"))
        target -= timedelta(days=1)
        while target.weekday() >= 5:
            target -= timedelta(days=1)

    return {"ok": False, "ran": True,
            "reason": f"no business day fetched within {max_lookback} attempts"}


def backfill_days(n: int = 5, timeout: int = 60) -> dict:
    """Walk back N business days, fetching each that's missing from DB."""
    results = []
    d = datetime.now().date()
    for _ in range(n):
        d = d - timedelta(days=1)
        while d.weekday() >= 5:
            d = d - timedelta(days=1)
        iso = d.strftime("%Y-%m-%d")
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            cnt = conn.execute(
                "SELECT count(*) FROM nav_history WHERE nav_date = %s", (iso,)
            ).fetchone()[0]
        if cnt > 0:
            results.append({"date": iso, "skipped": True, "rows": cnt})
            continue
        r = fetch_nav_for_date(iso, timeout=timeout)
        results.append({"date": iso, **r})
    return {"ok": all(r.get("ok", True) for r in results), "results": results}


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    print(f"NAV rows imported: {import_nav(arg)}")