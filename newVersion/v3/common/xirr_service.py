"""
XIRR service — Postgres-backed, pure Python.

Uses v_transactions_signed (handles CAMS R1→negate, KFIN signed-at-source).
Matches Excel's XIRR(values, dates, 0.01)*100.
"""
from __future__ import annotations

import logging
import os
from datetime import date
from typing import Optional

import psycopg
from psycopg.rows import dict_row
from scipy.optimize import newton, brentq

log = logging.getLogger(__name__)


def _conn():
    return psycopg.connect(os.environ["DATABASE_URL"])


def calculate_xirr(dates, amounts, guess: float = 0.01):
    """XIRR solver — matches Excel's =XIRR(values, dates, guess)."""
    norm_dates = [
        d.date() if hasattr(d, "date") and callable(getattr(d, "date", None)) else d
        for d in dates
    ]

    pairs = sorted(zip(norm_dates, amounts), key=lambda x: x[0])
    dates = [p[0] for p in pairs]
    amounts = [float(p[1]) for p in pairs]

    if len(dates) < 2:
        return None

    ref = dates[0]

    def npv(rate):
        if rate <= -1.0:
            return float("inf")
        return sum(
            cf / ((1.0 + rate) ** ((d - ref).days / 365.0))
            for d, cf in zip(dates, amounts)
        )

    try:
        return newton(npv, guess, tol=1e-12, maxiter=200)
    except Exception:
        pass
    try:
        return brentq(npv, -0.9999, 10.0, xtol=1e-12, maxiter=200)
    except Exception:
        return None


def _rows_to_cash_flows(rows: list[dict]):
    dates, amounts = [], []
    for r in rows:
        su = r.get("signed_units")
        amt = abs(float(r.get("amount") or 0))
        d = r.get("trade_date")
        if su is None or d is None or amt == 0:
            continue
        if su > 0:
            dates.append(d)
            amounts.append(-amt)
        elif su < 0:
            dates.append(d)
            amounts.append(amt)
    return dates, amounts


def compute_folio_scheme_xirr(
    folio_id: int,
    scheme_id: int,
    current_value: float,
    as_of_date: Optional[date] = None,
    verbose: bool = False,
) -> dict:
    as_of = as_of_date or date.today()

    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT trade_date, signed_units, amount, txn_type, trxn_no
            FROM v_transactions_signed
            WHERE folio_id = %s AND scheme_id = %s AND trade_date <= %s
            ORDER BY trade_date, txn_id
        """, (folio_id, scheme_id, as_of))
        rows = cur.fetchall()

    if not rows:
        return {"xirr": None, "xirr_pct": None, "cash_flows": []}

    dates, amounts = _rows_to_cash_flows(rows)

    if current_value and current_value > 0:
        dates.append(as_of)
        amounts.append(abs(float(current_value)))

    if len(dates) < 2:
        return {"xirr": None, "xirr_pct": None, "cash_flows": []}

    xirr = calculate_xirr(dates, amounts)
    xirr_pct = round(xirr * 100, 4) if xirr is not None else None

    cash_flows = [{"date": d.strftime("%Y-%m-%d"), "amount": a}
                  for d, a in zip(dates, amounts)]
    return {"xirr": xirr, "xirr_pct": xirr_pct, "cash_flows": cash_flows}


def compute_scheme_xirr(
    client_id: int,
    scheme_id: int,
    as_of_date: Optional[date] = None,
) -> dict:
    as_of = as_of_date or date.today()

    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT trade_date, signed_units, amount
            FROM v_transactions_signed
            WHERE client_id = %s AND scheme_id = %s AND trade_date <= %s
            ORDER BY trade_date, txn_id
        """, (client_id, scheme_id, as_of))
        rows = cur.fetchall()

        cur.execute("""
            SELECT COALESCE(SUM(current_value), 0) AS current_value
            FROM v_client_holdings
            WHERE client_id = %s AND scheme_id = %s
        """, (client_id, scheme_id))
        cv_row = cur.fetchone()

    current_value = float(cv_row["current_value"]) if cv_row else 0.0

    if not rows:
        return {"xirr": None, "xirr_pct": None, "cash_flows": []}

    dates, amounts = _rows_to_cash_flows(rows)

    if current_value > 0:
        dates.append(as_of)
        amounts.append(abs(current_value))

    if len(dates) < 2:
        return {"xirr": None, "xirr_pct": None, "cash_flows": []}

    xirr = calculate_xirr(dates, amounts)
    xirr_pct = round(xirr * 100, 4) if xirr is not None else None

    cash_flows = [{"date": d.strftime("%Y-%m-%d"), "amount": a}
                  for d, a in zip(dates, amounts)]
    return {"xirr": xirr, "xirr_pct": xirr_pct, "cash_flows": cash_flows}


def compute_client_xirr(
    client_id: int,
    as_of_date: Optional[date] = None,
) -> dict:
    as_of = as_of_date or date.today()

    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT trade_date, signed_units, amount
            FROM v_transactions_signed
            WHERE client_id = %s AND trade_date <= %s
            ORDER BY trade_date, txn_id
        """, (client_id, as_of))
        rows = cur.fetchall()

        cur.execute("""
            SELECT COALESCE(SUM(current_value), 0) AS total_value
            FROM v_client_holdings
            WHERE client_id = %s
        """, (client_id,))
        total_row = cur.fetchone()

    total_value = float(total_row["total_value"]) if total_row else 0.0

    if not rows or total_value <= 0:
        return {"xirr": None, "xirr_pct": None, "cash_flows": []}

    dates, amounts = _rows_to_cash_flows(rows)

    dates.append(as_of)
    amounts.append(abs(total_value))

    if len(dates) < 2:
        return {"xirr": None, "xirr_pct": None, "cash_flows": []}

    xirr = calculate_xirr(dates, amounts)
    xirr_pct = round(xirr * 100, 2) if xirr is not None else None

    cash_flows = [{"date": d.strftime("%Y-%m-%d"), "amount": a}
                  for d, a in zip(dates, amounts)]
    return {"xirr": xirr, "xirr_pct": xirr_pct, "cash_flows": cash_flows}