"""
mf_calc.py - shared portfolio math for the MF app and importers.

Computes two numbers from the transactions table:

  units      Units currently held. Sum of signed units: purchases add,
             redemptions subtract. If a file gives unsigned units, the
             txn_type string decides the sign.

  invested   Cost basis of the units currently held (average-cost).
             * purchase adds the amount (or units * nav if amount is 0)
             * redemption removes cost in proportion to units sold:
                 invested *= units_after / units_before

             This is the "Invested" figure a portfolio view shows.

  gross      Sum of all purchase amounts ever, never reduced by
             redemptions. Use this if you want "total money put in"
             (for XIRR / cash-flow display) instead of cost basis.

Both a pure function (works on a list of rows) and DB helpers (query
transactions directly) are provided. The pure function has no DB
dependency, so it can be used anywhere.
"""
from decimal import Decimal, InvalidOperation
import re

ZERO = Decimal("0")

# Transaction types that add units / put money in.
# Normalised: lowercase, punctuation stripped. So "PURCHASE_SIP",
# "Purchase SIP" and "SIP-PURCHASE" all match "purchasesip".
PURCHASE_TYPES = frozenset({
    "purchase", "purchasesip", "sip", "sips", "sipurchase",
    "switchin", "switchini", "switchin1",
    "dividendreinvest", "dividendreinvestment", "divreinvest",
    "reinvest", "bonus", "bonusunits",
})

# Transaction types that remove units / take money out.
REDEMPTION_TYPES = frozenset({
    "redemption", "redemptionstp", "redeem",
    "switchout", "switchouto", "switchout1",
    "stpout", "withdrawal",
})


def _norm(txn_type):
    return re.sub(r"[^a-z0-9]+", "", str(txn_type or "").lower())


def is_purchase(txn_type):
    return _norm(txn_type) in PURCHASE_TYPES


def is_redemption(txn_type):
    return _norm(txn_type) in REDEMPTION_TYPES


def _dec(v):
    """Parse a number from a CSV cell, DB Decimal, or None."""
    if v is None or v == "":
        return ZERO
    if isinstance(v, Decimal):
        return v
    try:
        return Decimal(str(v).replace(",", "").strip())
    except InvalidOperation:
        return ZERO


def signed_units(units, txn_type):
    """Units with direction: purchase positive, redemption negative.

    Trust a negative value from the source if present - some CAMS
    exports already sign redemption rows. Otherwise use txn_type.
    """
    u = _dec(units)
    if u < 0:
        return u
    if is_redemption(txn_type) and u > 0:
        return -u
    return u


def position(rows):
    """Compute position from an iterable of transaction dicts.

    Each row needs: txn_type, units, amount, nav.
    Pass rows in chronological order (trade_date, then trxn_no) -
    average-cost basis depends on order.

    Returns {'units', 'invested', 'gross'} as Decimal.
    """
    units = ZERO
    invested = ZERO
    gross = ZERO
    for r in rows:
        u = signed_units(r.get("units"), r.get("txn_type"))
        if u == 0:
            continue
        amt = _dec(r.get("amount"))
        if amt == 0:
            amt = abs(u) * _dec(r.get("nav"))
        if u > 0:
            units += u
            invested += amt
            gross += amt
        else:
            before = units
            units += u
            if before > 0:
                # average-cost reduction; if units went negative due to a
                # data error, zero cost rather than flipping its sign.
                invested = invested * (units / before) if units > 0 else ZERO
    return {"units": units, "invested": invested, "gross": gross}


def position_for(cur, folio_id, product_code=None):
    """Position for one folio, or for one scheme within it.

    cur          psycopg cursor
    folio_id     folios.folio_id
    product_code optional; when given, restrict to one scheme
    """
    if product_code is not None:
        cur.execute(
            """SELECT txn_type, units, nav, amount FROM transactions
               WHERE folio_id = %s AND product_code = %s
               ORDER BY trade_date, trxn_no""",
            (folio_id, product_code))
    else:
        cur.execute(
            """SELECT txn_type, units, nav, amount FROM transactions
               WHERE folio_id = %s
               ORDER BY trade_date, trxn_no""",
            (folio_id,))
    rows = [{"txn_type": r[0], "units": r[1], "nav": r[2], "amount": r[3]}
            for r in cur.fetchall()]
    return position(rows)


def positions_by_scheme(cur, folio_id):
    """{product_code: {units, invested, gross}} for a folio."""
    cur.execute(
        """SELECT product_code, txn_type, units, nav, amount
           FROM transactions
           WHERE folio_id = %s
           ORDER BY product_code, trade_date, trxn_no""",
        (folio_id,))
    grouped = {}
    for code, ttype, u, nav, amt in cur.fetchall():
        grouped.setdefault(code, []).append(
            {"txn_type": ttype, "units": u, "nav": nav, "amount": amt})
    return {code: position(rows) for code, rows in grouped.items()}