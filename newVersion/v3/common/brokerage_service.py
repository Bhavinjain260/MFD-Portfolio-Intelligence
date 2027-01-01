"""
Brokerage service — pure Python, Postgres-backed.

Reads cams_wbr77_brokerage and kfin_mfsd205_brokerage. Rows are
filtered by client via folios.client_id (using folio_id FK filled by
link_all()). No Streamlit dependency.
"""
from __future__ import annotations

import os
from collections import defaultdict
from typing import Optional

import psycopg
from psycopg.rows import dict_row


def _conn():
    return psycopg.connect(os.environ["DATABASE_URL"])


# ══════════════════════════════════════════════════════════════
# INTERNAL — fetch normalized rows from both RTAs
# ══════════════════════════════════════════════════════════════
def _fetch(client_id: Optional[int] = None,
           month: Optional[str] = None) -> list[dict]:
    params: list = []
    cams_where = ""
    kfin_where = ""

    if client_id is not None:
        cams_where = " AND f.client_id = %s "
        kfin_where = " AND f.client_id = %s "
        params = [client_id]

    cams_sql = f"""
        SELECT
            'CAMS' AS rta,
            b.folio_id,
            COALESCE(f.folio_no, b.folio_no) AS folio_no,
            COALESCE(f.amc_code, '') AS amc_code,
            b.inv_name AS investor_name,
            b.scheme_code,
            COALESCE(NULLIF(TRIM(s.name), ''), b.scheme_code) AS scheme_name,
            b.trxn_no AS txn_no,
            b.plot_amount AS txn_amount,
            b.brkage_rate AS brokerage_pct,
            b.brkage_amt AS brokerage_amount,
            b.brkage_type AS brokerage_type,
            b.proc_date,
            COALESCE(NULLIF(TRIM(b.brokerage_accrual_month), ''),
                     LEFT(b.proc_date, 7)) AS month_key,
            b.brok_code,
            b.sub_brk_arn AS sub_broker
        FROM cams_wbr77_brokerage b
        LEFT JOIN folios f ON f.folio_id = b.folio_id
        LEFT JOIN scheme_codes sc ON sc.rta = 'CAMS' AND sc.code = b.scheme_code
        LEFT JOIN schemes s ON s.scheme_id = sc.scheme_id
        WHERE 1=1 {cams_where}
    """

    kfin_sql = f"""
        SELECT
            'KFIN' AS rta,
            b.folio_id,
            COALESCE(f.folio_no, b.account_number) AS folio_no,
            COALESCE(f.amc_code, '') AS amc_code,
            b.investor_name,
            b.scheme_code,
            COALESCE(NULLIF(TRIM(b.fund_description), ''),
                     NULLIF(TRIM(b.scheme), ''),
                     b.scheme_code) AS scheme_name,
            b.transaction_number AS txn_no,
            b.amount AS txn_amount,
            b.percentage AS brokerage_pct,
            b.brokerage AS brokerage_amount,
            b.brokerage_type,
            b.process_date AS proc_date,
            LEFT(b.process_date, 7) AS month_key,
            '' AS brok_code,
            b.sub_broker
        FROM kfin_mfsd205_brokerage b
        LEFT JOIN folios f ON f.folio_id = b.folio_id
        WHERE 1=1 {kfin_where}
    """

    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(cams_sql, params)
        cams_rows = cur.fetchall()
        cur.execute(kfin_sql, params)
        kfin_rows = cur.fetchall()

    all_rows = []
    for r in cams_rows + kfin_rows:
        d = dict(r)
        pd_val = d.get("proc_date")
        if pd_val is not None and hasattr(pd_val, "strftime"):
            d["proc_date"] = pd_val.strftime("%Y-%m-%d")
        mk = d.get("month_key")
        if mk is not None:
            d["month_key"] = str(mk)[:7]
        all_rows.append(d)

    if month:
        all_rows = [r for r in all_rows if r.get("month_key") == month]

    all_rows.sort(key=lambda r: r.get("proc_date") or "", reverse=True)
    return all_rows


def _summarize(rows: list[dict]) -> dict:
    cams = [r for r in rows if r["rta"] == "CAMS"]
    kfin = [r for r in rows if r["rta"] == "KFIN"]
    months = sorted({r["month_key"] for r in rows if r.get("month_key")},
                    reverse=True)
    return {
        "total_brokerage": sum(float(r.get("brokerage_amount") or 0) for r in rows),
        "txn_count": len(rows),
        "cams_brokerage": sum(float(r.get("brokerage_amount") or 0) for r in cams),
        "cams_count": len(cams),
        "kfin_brokerage": sum(float(r.get("brokerage_amount") or 0) for r in kfin),
        "kfin_count": len(kfin),
        "month_count": len(months),
        "latest_month": months[0] if months else None,
        "unique_folios": len({r.get("folio_no") for r in rows if r.get("folio_no")}),
    }


# ══════════════════════════════════════════════════════════════
# PUBLIC API
# ══════════════════════════════════════════════════════════════
def get_client_brokerage(client_id: int, month: Optional[str] = None) -> list[dict]:
    """All brokerage rows for a client (CAMS + KFIN)."""
    return _fetch(client_id=client_id, month=month)


def get_firm_brokerage(month: Optional[str] = None) -> list[dict]:
    """All brokerage rows across the firm."""
    return _fetch(client_id=None, month=month)


def get_client_brokerage_summary(client_id: int) -> dict:
    return _summarize(_fetch(client_id=client_id))


def get_firm_brokerage_summary() -> dict:
    return _summarize(_fetch())


def get_available_brokerage_months(client_id: Optional[int] = None) -> list[str]:
    """Distinct YYYY-MM month keys, newest first."""
    rows = _fetch(client_id=client_id)
    return sorted({r["month_key"] for r in rows if r.get("month_key")},
                  reverse=True)


def get_brokerage_by_month(client_id: Optional[int] = None) -> list[dict]:
    rows = _fetch(client_id=client_id)
    monthly = defaultdict(lambda: {"brokerage_amount": 0.0, "txn_count": 0})
    for r in rows:
        mk = r.get("month_key")
        if not mk:
            continue
        monthly[mk]["brokerage_amount"] += float(r.get("brokerage_amount") or 0)
        monthly[mk]["txn_count"] += 1
    return sorted(
        [{"month": mk, **v} for mk, v in monthly.items()],
        key=lambda x: x["month"], reverse=True,
    )


def get_brokerage_by_rta(client_id: Optional[int] = None) -> list[dict]:
    rows = _fetch(client_id=client_id)
    agg = defaultdict(lambda: {"brokerage_amount": 0.0, "txn_count": 0})
    for r in rows:
        agg[r["rta"]]["brokerage_amount"] += float(r.get("brokerage_amount") or 0)
        agg[r["rta"]]["txn_count"] += 1
    return [{"rta": k, **v} for k, v in agg.items()]


def get_brokerage_by_amc(client_id: Optional[int] = None, top: int = 20) -> list[dict]:
    """Group by (RTA, folio amc_code) — raw short code, e.g. 'CAMS / G'."""
    rows = _fetch(client_id=client_id)
    agg = defaultdict(lambda: {"brokerage_amount": 0.0, "txn_count": 0})
    for r in rows:
        key = (r["rta"], r.get("amc_code") or "Unknown")
        agg[key]["brokerage_amount"] += float(r.get("brokerage_amount") or 0)
        agg[key]["txn_count"] += 1
    result = [{"rta": k[0], "amc_code": k[1], **v} for k, v in agg.items()]
    result.sort(key=lambda x: x["brokerage_amount"], reverse=True)
    return result[:top]


def get_brokerage_by_client(top: int = 20, month: Optional[str] = None) -> list[dict]:
    """Top clients (by investor_name + folio_no) by brokerage."""
    rows = _fetch(client_id=None, month=month)
    agg = defaultdict(lambda: {"brokerage_amount": 0.0, "txn_count": 0})
    for r in rows:
        key = (r.get("investor_name") or "Unknown", r.get("folio_no") or "")
        agg[key]["brokerage_amount"] += float(r.get("brokerage_amount") or 0)
        agg[key]["txn_count"] += 1
    result = [{"investor_name": k[0], "folio_no": k[1], **v}
              for k, v in agg.items()]
    result.sort(key=lambda x: x["brokerage_amount"], reverse=True)
    return result[:top]