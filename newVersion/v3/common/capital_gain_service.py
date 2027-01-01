# """
# Capital Gains service — FIFO cost-basis matching, LTCG/STCG, equity/debt tax.
#
# Postgres-backed, pure Python (no Streamlit).
# Uses v_transactions_signed (signed_units: + purchase / - redemption).
#
# Public API:
#   get_client_capital_gains(client_id, fy_label="All time", scheme_id=None, as_of_date=None) -> dict
#       returns {
#           "matches":  list[dict]   # one per matched buy/sell lot
#           "by_scheme": list[dict]  # aggregated by scheme
#           "summary":  dict         # gains, tax, counts
#       }
#   available_financial_years(client_id) -> list[str]   # e.g. ["2026-27", "2025-26", ..., "All time"]
# """
# from __future__ import annotations
#
# import os
# import re
# from dataclasses import dataclass
# from datetime import date, datetime
# from typing import Optional
#
# import pandas as pd
# import psycopg
# from psycopg.rows import dict_row
#
#
# # ══════════════════════════════════════════════════════════════
# # CONSTANTS / TAX RATES (editable)
# # ══════════════════════════════════════════════════════════════
# STCG_EQUITY_RATE = 0.20           # 20% (post Jul-2024 change; was 15%)
# LTCG_EQUITY_RATE = 0.125          # 12.5%
# LTCG_EQUITY_EXEMPTION = 125_000   # per FY, aggregate across all equity LTCG
# DEBT_SLAB_RATE = 0.30             # typical slab; caller can override in future
# EQUITY_HOLDING_DAYS = 365         # informational; real rule is calendar-month anniversary
#
#
# def _conn():
#     return psycopg.connect(os.environ["DATABASE_URL"])
#
#
# # ══════════════════════════════════════════════════════════════
# # DATA CLASSES
# # ══════════════════════════════════════════════════════════════
# @dataclass
# class Lot:
#     buy_date: date
#     rate: float
#     remaining_units: float
#
#
# @dataclass
# class Match:
#     buy_date: date
#     buy_rate: float
#     sell_date: date
#     sell_rate: float
#     units: float
#     holding_days: int
#
#     folio_id: Optional[int] = None
#     scheme_id: Optional[int] = None
#     scheme_name: str = ""
#     isin: str = ""
#     folio_no: str = ""
#     rta: str = ""
#     tax_category: str = "equity"
#     shortfall: bool = False
#
#     @property
#     def cost(self) -> float:
#         return self.units * self.buy_rate
#
#     @property
#     def proceeds(self) -> float:
#         return self.units * self.sell_rate
#
#     @property
#     def gain(self) -> float:
#         return self.proceeds - self.cost
#
#     @property
#     def is_ltcg(self) -> bool:
#         """Equity LTCG: holding > 12 calendar months (anniversary-based)."""
#         if self.shortfall:
#             return False
#         buy, sell = self.buy_date, self.sell_date
#         try:
#             anniversary = buy.replace(year=buy.year + 1)
#         except ValueError:  # Feb 29 → Mar 1 next year
#             anniversary = buy.replace(year=buy.year + 1, month=3, day=1)
#         return sell > anniversary
#
#
# # ══════════════════════════════════════════════════════════════
# # HELPERS
# # ══════════════════════════════════════════════════════════════
# def _parse_date(v) -> Optional[date]:
#     if v is None:
#         return None
#     if isinstance(v, datetime):
#         return v.date()
#     if isinstance(v, date):
#         return v
#     if isinstance(v, str):
#         s = v.strip()
#         if len(s) >= 10 and s[4] == "-" and s[7] == "-":
#             try:
#                 return datetime.strptime(s[:10], "%Y-%m-%d").date()
#             except ValueError:
#                 pass
#     try:
#         ts = pd.to_datetime(v, dayfirst=True, errors="coerce")
#         return ts.date() if pd.notna(ts) else None
#     except Exception:
#         return None
#
#
# def classify_tax_category(category: str = "", scheme_name: str = "") -> str:
#     """Return 'equity' or 'debt' from scheme name / AMFI category string."""
#     text = f"{category or ''} {scheme_name or ''}".lower()
#     if "hybrid" in text and "aggressive" not in text and "equity oriented" not in text:
#         return "debt"
#     equity_keywords = [
#         "equity", "large cap", "large & mid", "mid cap", "midcap", "small cap", "smallcap",
#         "flexi cap", "flexicap", "multi cap", "multicap", "focused", "elss", "value fund",
#         "contra fund", "dividend yield", "sectoral", "thematic",
#     ]
#     if any(k in text for k in equity_keywords):
#         return "equity"
#     return "debt"
#
#
# def _fy_range(fy_label: str) -> tuple[Optional[date], Optional[date]]:
#     """
#     Indian FY: 1-Apr to 31-Mar.
#     'All time' → (None, None).
#     '2025-26' → (date(2025,4,1), date(2026,3,31)).
#     """
#     if not fy_label or fy_label.strip().lower() == "all time":
#         return None, None
#     m = re.match(r"^(\d{4})[-/](\d{2,4})$", fy_label.strip())
#     if not m:
#         return None, None
#     start_year = int(m.group(1))
#     return date(start_year, 4, 1), date(start_year + 1, 3, 31)
#
#
# # ══════════════════════════════════════════════════════════════
# # FIFO ENGINE — operates on signed_units
# # ══════════════════════════════════════════════════════════════
# def _consume_fifo(lots: list[Lot], sell_units: float, sell_date: date,
#                   sell_rate: float, meta: Optional[dict] = None) -> list[Match]:
#     matches: list[Match] = []
#     meta = meta or {}
#     remaining = sell_units
#     for lot in lots:
#         if remaining <= 1e-9:
#             break
#         if lot.remaining_units <= 1e-9:
#             continue
#         take = min(lot.remaining_units, remaining)
#         m = Match(
#             buy_date=lot.buy_date, buy_rate=lot.rate,
#             sell_date=sell_date, sell_rate=sell_rate,
#             units=take,
#             holding_days=(sell_date - lot.buy_date).days,
#         )
#         for k, v in meta.items():
#             setattr(m, k, v)
#         matches.append(m)
#         lot.remaining_units -= take
#         remaining -= take
#
#     if remaining > 1e-6:
#         # sold more than known purchases — missing history. Flagged shortfall.
#         m = Match(
#             buy_date=sell_date, buy_rate=0.0,
#             sell_date=sell_date, sell_rate=sell_rate,
#             units=remaining, holding_days=0, shortfall=True,
#         )
#         for k, v in meta.items():
#             setattr(m, k, v)
#         matches.append(m)
#     return matches
#
#
# def _replay_group(df: pd.DataFrame, meta: dict) -> tuple[list[Lot], list[Match]]:
#     """
#     df columns: trade_date, signed_units, nav, amount (from v_transactions_signed).
#     Replays FIFO from earliest to latest. Returns (remaining_lots, realized_matches).
#     """
#     lots: list[Lot] = []
#     matches: list[Match] = []
#
#     df = df.sort_values(["trade_date", "txn_id"])
#     for _, row in df.iterrows():
#         d = _parse_date(row["trade_date"])
#         if d is None:
#             continue
#         su = float(row["signed_units"] or 0)
#         if abs(su) < 1e-9:
#             continue
#
#         nav = row.get("nav")
#         if nav is not None and not (isinstance(nav, float) and pd.isna(nav)):
#             rate = float(nav)
#         else:
#             amt = abs(float(row.get("amount") or 0))
#             rate = amt / abs(su) if su else 0.0
#
#         if su > 0:
#             lots.append(Lot(buy_date=d, rate=rate, remaining_units=su))
#         else:
#             matches.extend(_consume_fifo(lots, abs(su), d, rate, meta))
#
#     return lots, matches
#
#
# # ══════════════════════════════════════════════════════════════
# # TAX SUMMARY
# # ══════════════════════════════════════════════════════════════
# def _tax_for_matches_group(matches: list[Match], tax_category: str,
#                            slab_rate: float = DEBT_SLAB_RATE) -> dict:
#     """Apply tax rules to a list of matches all in the same tax category."""
#     stcg_gain = sum(m.gain for m in matches if not m.is_ltcg)
#     ltcg_gain = sum(m.gain for m in matches if m.is_ltcg)
#     total_gain = stcg_gain + ltcg_gain
#
#     if tax_category == "equity":
#         exemption_used = min(max(ltcg_gain, 0), LTCG_EQUITY_EXEMPTION)
#         ltcg_taxable = max(ltcg_gain - LTCG_EQUITY_EXEMPTION, 0)
#         stcg_tax = max(stcg_gain, 0) * STCG_EQUITY_RATE
#         ltcg_tax = ltcg_taxable * LTCG_EQUITY_RATE
#         total_tax = stcg_tax + ltcg_tax
#     else:  # debt / specified MF — slab
#         exemption_used = 0.0
#         ltcg_taxable = max(ltcg_gain, 0)
#         stcg_tax = max(stcg_gain, 0) * slab_rate
#         ltcg_tax = ltcg_taxable * slab_rate
#         total_tax = max(total_gain, 0) * slab_rate
#
#     return {
#         "stcg_gain": stcg_gain, "ltcg_gain": ltcg_gain, "total_gain": total_gain,
#         "stcg_tax": stcg_tax, "ltcg_tax": ltcg_tax, "total_tax": total_tax,
#         "exemption_used": exemption_used, "ltcg_taxable": ltcg_taxable,
#         "exemption_limit": LTCG_EQUITY_EXEMPTION,
#         "tax_category": tax_category,
#         "match_count": len(matches),
#     }
#
#
# def _combine_summaries(eq: dict, debt: dict) -> dict:
#     return {
#         "total_gain":       eq["total_gain"] + debt["total_gain"],
#         "stcg_gain":        eq["stcg_gain"] + debt["stcg_gain"],
#         "ltcg_gain":        eq["ltcg_gain"] + debt["ltcg_gain"],
#         "total_tax":        eq["total_tax"] + debt["total_tax"],
#         "stcg_tax":         eq["stcg_tax"] + debt["stcg_tax"],
#         "ltcg_tax":         eq["ltcg_tax"] + debt["ltcg_tax"],
#         "exemption_used":   eq["exemption_used"],          # only equity gets it
#         "ltcg_taxable":     eq["ltcg_taxable"] + debt["ltcg_taxable"],
#         "exemption_limit":  LTCG_EQUITY_EXEMPTION,
#         "equity":           eq,
#         "debt":             debt,
#     }
#
#
# # ══════════════════════════════════════════════════════════════
# # SCHEME METADATA (name / ISIN / AMFI category)
# # ══════════════════════════════════════════════════════════════
# def _get_scheme_meta(scheme_ids: list[int]) -> dict[int, dict]:
#     if not scheme_ids:
#         return {}
#     with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
#         cur.execute("""
#             SELECT DISTINCT ON (s.scheme_id)
#                    s.scheme_id,
#                    s.name AS scheme_name,
#                    s.isin,
#                    ns.category
#             FROM schemes s
#             LEFT JOIN nav_options no
#               ON no.isin_payout = s.isin OR no.isin_reinvest = s.isin
#             LEFT JOIN nav_schemes ns ON ns.scheme_code = no.scheme_code
#             WHERE s.scheme_id = ANY(%s)
#             ORDER BY s.scheme_id
#         """, (scheme_ids,))
#         rows = cur.fetchall()
#     return {
#         r["scheme_id"]: {
#             "scheme_name": r["scheme_name"] or "",
#             "isin": r["isin"] or "",
#             "category": r["category"] or "",
#         } for r in rows
#     }
#
#
# # ══════════════════════════════════════════════════════════════
# # PUBLIC API
# # ══════════════════════════════════════════════════════════════
# def get_client_capital_gains(client_id: int,
#                              fy_label: str = "All time",
#                              scheme_id: Optional[int] = None,
#                              as_of_date: Optional[date] = None) -> dict:
#     """
#     Realized capital gains for a client — FIFO per (folio, scheme).
#
#     fy_label     — "All time" or e.g. "2025-26". Filters matches by sell_date.
#     scheme_id    — optional scheme filter (still computes full FIFO history).
#     as_of_date   — cutoff; defaults to today.
#
#     Returns:
#       matches    — list[dict], one per matched buy/sell lot, filtered by FY
#       by_scheme  — list[dict], aggregated by scheme
#       summary    — totals + tax (equity exemption applied once across all equity)
#     """
#     start_date, end_date = _fy_range(fy_label)
#     if end_date is None:
#         end_date = as_of_date or date.today()
#
#     sql = """
#         SELECT vs.txn_id, vs.folio_id, vs.scheme_id,
#                vs.trade_date, vs.txn_type,
#                vs.signed_units, vs.txn_nav, vs.amount,
#                vs.rta, vs.folio_no, vs.product_code
#         FROM v_transactions_signed vs
#         WHERE vs.client_id = %s
#           AND vs.trade_date <= %s
#     """
#     params: list = [client_id, end_date]
#     if scheme_id is not None:
#         sql += " AND vs.scheme_id = %s"
#         params.append(scheme_id)
#     sql += " ORDER BY vs.trade_date, vs.txn_id"
#
#     with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
#         cur.execute(sql, params)
#         rows = cur.fetchall()
#
#     if not rows:
#         return {"matches": [], "by_scheme": [],
#                 "summary": _combine_summaries(
#                     _tax_for_matches_group([], "equity"),
#                     _tax_for_matches_group([], "debt"),
#                 )}
#
#     df = pd.DataFrame(rows)
#     scheme_ids = sorted({int(s) for s in df["scheme_id"].dropna().unique()})
#     meta_map = _get_scheme_meta(scheme_ids)
#
#     # Group per (folio_id, scheme_id) — FIFO is per folio+scheme in India
#     all_matches: list[Match] = []
#     for (folio_id, sid), grp in df.groupby(["folio_id", "scheme_id"], dropna=False):
#         if pd.isna(sid):
#             continue
#         sid_int = int(sid)
#         meta_info = meta_map.get(sid_int, {})
#         scheme_name = meta_info.get("scheme_name", "")
#         isin = meta_info.get("isin", "")
#         category = meta_info.get("category", "")
#         tax_cat = classify_tax_category(category, scheme_name)
#
#         rta = str(grp["rta"].iloc[0] or "")
#         folio_no = str(grp["folio_no"].iloc[0] or "")
#
#         meta = {
#             "folio_id": int(folio_id) if folio_id is not None and not pd.isna(folio_id) else None,
#             "scheme_id": sid_int,
#             "scheme_name": scheme_name,
#             "isin": isin,
#             "folio_no": folio_no,
#             "rta": rta,
#             "tax_category": tax_cat,
#         }
#         _, matches = _replay_group(grp, meta)
#
#         # Keep only matches whose sell_date falls inside the requested window
#         if start_date is not None:
#             matches = [m for m in matches if m.sell_date >= start_date]
#         matches = [m for m in matches if m.sell_date <= end_date]
#         all_matches.extend(matches)
#
#     # ── Convert to records ─────────────────────────────────
#     records = []
#     for m in all_matches:
#         records.append({
#             "Scheme":        m.scheme_name or f"Scheme {m.scheme_id}",
#             "ISIN":          m.isin,
#             "RTA":           m.rta,
#             "Folio":         m.folio_no,
#             "Buy Date":      m.buy_date,
#             "Buy Rate":      round(m.buy_rate, 4),
#             "Sell Date":     m.sell_date,
#             "Sell Rate":     round(m.sell_rate, 4),
#             "Units":         round(m.units, 4),
#             "Holding Days":  m.holding_days,
#             "Cost":          round(m.cost, 2),
#             "Proceeds":      round(m.proceeds, 2),
#             "Gain":          round(m.gain, 2),
#             "STCG/LTCG":     "LTCG" if m.is_ltcg else "STCG",
#             "Tax Category":  "Equity" if m.tax_category == "equity" else "Debt",
#             "Shortfall":     "⚠️" if m.shortfall else "",
#         })
#
#     # ── Summary by tax category ────────────────────────────
#     eq_matches  = [m for m in all_matches if m.tax_category == "equity"]
#     debt_matches = [m for m in all_matches if m.tax_category != "equity"]
#     eq_sum  = _tax_for_matches_group(eq_matches, "equity")
#     debt_sum = _tax_for_matches_group(debt_matches, "debt")
#     summary = _combine_summaries(eq_sum, debt_sum)
#     summary["shortfall_units"] = round(sum(m.units for m in all_matches if m.shortfall), 4)
#     summary["match_count"] = len(all_matches)
#
#     # ── By scheme aggregation ──────────────────────────────
#     by_scheme: dict[int, dict] = {}
#     for m in all_matches:
#         key = m.scheme_id
#         if key is None:
#             continue
#         bucket = by_scheme.setdefault(key, {
#             "Scheme": m.scheme_name,
#             "ISIN": m.isin,
#             "Tax Category": "Equity" if m.tax_category == "equity" else "Debt",
#             "STCG Gain": 0.0, "LTCG Gain": 0.0,
#             "Total Gain": 0.0, "Units": 0.0,
#         })
#         if m.is_ltcg:
#             bucket["LTCG Gain"] += m.gain
#         else:
#             bucket["STCG Gain"] += m.gain
#         bucket["Total Gain"] += m.gain
#         bucket["Units"] += m.units
#
#     by_scheme_rows = []
#     for b in by_scheme.values():
#         b["STCG Gain"] = round(b["STCG Gain"], 2)
#         b["LTCG Gain"] = round(b["LTCG Gain"], 2)
#         b["Total Gain"] = round(b["Total Gain"], 2)
#         b["Units"] = round(b["Units"], 4)
#         by_scheme_rows.append(b)
#     by_scheme_rows.sort(key=lambda x: x["Total Gain"], reverse=True)
#
#     return {"matches": records, "by_scheme": by_scheme_rows, "summary": summary}
#
#
# def available_financial_years(client_id: int) -> list[str]:
#     """FY labels with at least one transaction (sells) for the client — plus 'All time'."""
#     with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
#         cur.execute("""
#             SELECT min(trade_date) AS min_d, max(trade_date) AS max_d
#             FROM v_transactions_signed
#             WHERE client_id = %s
#         """, (client_id,))
#         row = cur.fetchone()
#
#     labels = ["All time"]
#     if not row or row["min_d"] is None:
#         return labels
#
#     min_d = row["min_d"]
#     max_d = row["max_d"] or date.today()
#     start_year = min_d.year if min_d.month >= 4 else min_d.year - 1
#     end_year = max_d.year if max_d.month >= 4 else max_d.year - 1
#
#     for y in range(end_year, start_year - 1, -1):
#         labels.append(f"{y}-{str(y + 1)[-2:]}")
#     return labels





"""
Capital Gains service: FIFO per (folio, scheme), date-aware tax rules.

Postgres-backed, pure Python. Uses v_transactions_signed (+ buy / - sell).
Estimate only. Excludes surcharge, 87A rebate, loss carry-forward between years,
and reversal pairing. Assumes resident individual, unlisted MF units (not ETFs).

Public API:
  get_client_capital_gains(client_id, fy_label="All time", scheme_id=None, as_of_date=None) -> dict
  available_financial_years(client_id) -> list[str]
  get_capital_gains_view(client_id, fy_label, scheme_id=None) -> dict  # for the UI
"""
from __future__ import annotations

import calendar
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

import pandas as pd
import psycopg
from psycopg.rows import dict_row

# ── rates (editable) ──────────────────────────────────────────
STCG_EQUITY_RATE = 0.20
LTCG_EQUITY_RATE = 0.125
LTCG_EQUITY_EXEMPTION = 125_000
OLD_STCG_EQUITY_RATE = 0.15
OLD_LTCG_EQUITY_RATE = 0.10
OLD_LTCG_EQUITY_EXEMPTION = 100_000        # up to FY 2023-24
LTCG_OTHER_RATE = 0.125                    # non-equity, sold on/after 23-Jul-2024
OLD_LTCG_OTHER_RATE = 0.20                 # with indexation
DEBT_SLAB_RATE = 0.30
CESS_RATE = 0.04

RATE_CHANGE = date(2024, 7, 23)
SPECIFIED_MF_FROM = date(2023, 4, 1)
NARROW_SPECIFIED_FROM = date(2025, 4, 1)   # gold/international/35-65% leave slab-only
EQUITY_LTCG_TAXED_FROM = date(2018, 4, 1)
GRANDFATHER_BUY_BEFORE = date(2018, 2, 1)
GRANDFATHER_NAV_DATE = date(2018, 1, 31)

# Cost Inflation Index, keyed by FY start year
CII = dict(zip(range(2001, 2025), [
    100, 105, 109, 113, 117, 122, 129, 137, 148, 167, 184, 200,
    220, 240, 254, 264, 272, 280, 289, 301, 317, 331, 348, 363]))

# force category for misclassified schemes: {"INF...": "equity" | "debt" | "other"}
CATEGORY_OVERRIDES: dict[str, str] = {}


def _conn():
    return psycopg.connect(os.environ["DATABASE_URL"])


# ── helpers ───────────────────────────────────────────────────
def _fy_start(d: date) -> int:
    return d.year if d.month >= 4 else d.year - 1


def _fy_label(y: int) -> str:
    return f"{y}-{str(y + 1)[-2:]}"


def _fy_range(label: str) -> tuple[Optional[date], Optional[date]]:
    m = re.match(r"^(\d{4})[-/](\d{2,4})$", (label or "").strip())
    if not m:
        return None, None
    y = int(m.group(1))
    return date(y, 4, 1), date(y + 1, 3, 31)


def _held_over(buy: date, sell: date, months: int) -> bool:
    y, m = divmod(buy.month - 1 + months, 12)
    y, m = buy.year + y, m + 1
    return sell > date(y, m, min(buy.day, calendar.monthrange(y, m)[1]))


def _parse_date(v) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except ValueError:
        ts = pd.to_datetime(s, dayfirst=True, errors="coerce")
        return ts.date() if pd.notna(ts) else None


def classify_tax_category(category: str = "", scheme_name: str = "") -> str:
    """'equity', 'debt' (specified MF) or 'other'. Name-based guesses: verify."""
    cat, name = (category or "").lower(), (scheme_name or "").lower()
    text = f"{cat} {name}"

    def has(pattern, s=text):
        return re.search(pattern, s) is not None

    if has(r"arbitrage|equity savings"):
        return "equity"
    if has(r"\bgold\b|\bsilver\b|overseas|international|global|nasdaq|s&p 500|\bus\b|china|japan"):
        return "other"
    if has(r"debt scheme|conservative hybrid", cat):
        return "debt"
    if has(r"fof|fund of fund"):
        return "other"
    if has(r"liquid|overnight|money market|gilt|g-?sec|\bsdl\b|bond|\bdebt\b|duration|"
           r"credit risk|floating rate|floater|banking (and|&) psu|corporate"):
        return "debt"
    if has(r"multi[- ]?asset|balanced hybrid"):
        return "other"
    if has(r"aggressive hybrid|balanced advantage|dynamic asset|equity|elss|tax saver|"
           r"large ?cap|mid ?cap|small ?cap|flexi ?cap|multi ?cap|large & mid|focused|"
           r"value fund|contra|dividend yield|sectoral|thematic|nifty|sensex|blue ?chip"):
        return "equity"
    return "other"


# ── data classes ──────────────────────────────────────────────
@dataclass
class Lot:
    buy_date: date
    rate: float
    remaining_units: float


@dataclass
class Match:
    buy_date: date
    buy_rate: float
    sell_date: date
    sell_rate: float
    units: float
    folio_id: Optional[int] = None
    scheme_id: Optional[int] = None
    scheme_name: str = ""
    isin: str = ""
    folio_no: str = ""
    rta: str = ""
    tax_category: str = "equity"
    shortfall: bool = False
    fmv_2018: Optional[float] = None

    @property
    def holding_days(self) -> int:
        return (self.sell_date - self.buy_date).days

    @property
    def cost(self) -> float:
        return self.units * self.buy_rate

    @property
    def proceeds(self) -> float:
        return self.units * self.sell_rate

    @property
    def gain(self) -> float:
        return 0.0 if self.shortfall else self.proceeds - self.cost

    @property
    def _slab_only(self) -> bool:
        if self.tax_category == "equity" or self.buy_date < SPECIFIED_MF_FROM:
            return False
        return self.tax_category == "debt" or self.sell_date < NARROW_SPECIFIED_FROM

    @property
    def is_ltcg(self) -> bool:
        if self.shortfall or self._slab_only:
            return False
        if self.tax_category == "equity":
            months = 12
        else:
            months = 24 if self.sell_date >= RATE_CHANGE else 36
        return _held_over(self.buy_date, self.sell_date, months)

    @property
    def rate(self) -> float:
        new = self.sell_date >= RATE_CHANGE
        if self.tax_category == "equity":
            if self.is_ltcg:
                if self.sell_date < EQUITY_LTCG_TAXED_FROM:
                    return 0.0
                return LTCG_EQUITY_RATE if new else OLD_LTCG_EQUITY_RATE
            return STCG_EQUITY_RATE if new else OLD_STCG_EQUITY_RATE
        if self.is_ltcg:
            return LTCG_OTHER_RATE if new else OLD_LTCG_OTHER_RATE
        return DEBT_SLAB_RATE

    @property
    def taxable_gain(self) -> float:
        if self.shortfall:
            return 0.0
        if not self.is_ltcg:
            return self.gain
        cost = self.cost
        if self.tax_category == "equity":
            if self.sell_date < EQUITY_LTCG_TAXED_FROM:
                return 0.0
            if self.buy_date < GRANDFATHER_BUY_BEFORE and self.fmv_2018:
                cost = max(cost, min(self.fmv_2018 * self.units, self.proceeds))
        elif self.sell_date < RATE_CHANGE:
            b, s = CII.get(_fy_start(self.buy_date)), CII.get(_fy_start(self.sell_date))
            if b and s:
                cost *= s / b
        return self.proceeds - cost


# ── FIFO ──────────────────────────────────────────────────────
def _consume_fifo(lots, sell_units, sell_date, sell_rate, meta=None) -> list[Match]:
    matches, remaining, meta = [], sell_units, meta or {}
    for lot in lots:
        if remaining <= 1e-9:
            break
        take = min(lot.remaining_units, remaining)
        if take <= 1e-9:
            continue
        matches.append(Match(lot.buy_date, lot.rate, sell_date, sell_rate, take, **meta))
        lot.remaining_units -= take
        remaining -= take
    if remaining > 1e-3:  # missing purchase history
        matches.append(Match(sell_date, 0.0, sell_date, sell_rate, remaining,
                             shortfall=True, **meta))
    return matches


def _replay_group(df: pd.DataFrame, meta: dict) -> tuple[list[Lot], list[Match]]:
    lots, matches = [], []
    # same day: purchases before redemptions
    df = df.sort_values(["trade_date", "signed_units", "txn_id"],
                        ascending=[True, False, True])
    for _, row in df.iterrows():
        d = _parse_date(row["trade_date"])
        su = row["signed_units"]
        if d is None or pd.isna(su) or abs(float(su)) < 1e-9:
            continue
        su = float(su)
        nav, amt = row.get("txn_nav"), row.get("amount")
        if pd.notna(nav) and float(nav) > 0:
            rate = float(nav)
        else:
            rate = abs(float(amt)) / abs(su) if pd.notna(amt) else 0.0
        if su > 0:
            lots.append(Lot(d, rate, su))
        else:
            matches.extend(_consume_fifo(lots, -su, d, rate, meta))
    return lots, matches


# ── tax: per FY, with set-off ─────────────────────────────────
def _tax_one_fy(fy: int, matches: list[Match]) -> dict:
    buckets: dict[tuple, float] = defaultdict(float)  # (is_lt, rate, category)
    for m in matches:
        if m.shortfall or (m.is_ltcg and m.rate == 0):
            continue
        buckets[(m.is_ltcg, m.rate, m.tax_category)] += m.taxable_gain

    gains = {k: v for k, v in buckets.items() if v > 0}
    stcl = -sum(v for k, v in buckets.items() if v < 0 and not k[0])
    ltcl = -sum(v for k, v in buckets.items() if v < 0 and k[0])

    def set_off(loss, keys):
        for k in sorted(keys, key=lambda k: -k[1]):
            used = min(loss, gains[k])
            gains[k] -= used
            loss -= used
        return loss

    ltcl = set_off(ltcl, [k for k in gains if k[0]])           # LTCL: LTCG only
    stcl = set_off(stcl, [k for k in gains if not k[0]])       # STCL: STCG first
    stcl = set_off(stcl, [k for k in gains if k[0]])           # then LTCG

    limit = LTCG_EQUITY_EXEMPTION if fy >= 2024 else OLD_LTCG_EQUITY_EXEMPTION
    eq_lt = [k for k in gains if k[0] and k[2] == "equity"]
    exemption_used = limit - set_off(limit, eq_lt)

    tax = defaultdict(float)
    for (is_lt, rate, cat), g in gains.items():
        tax[(cat, is_lt)] += g * rate
    return {"tax": tax, "exemption_used": exemption_used, "exemption_limit": limit,
            "ltcg_taxable": sum(g for k, g in gains.items() if k[0]),
            "unused_stcl": stcl, "unused_ltcl": ltcl}


def _summarise(matches: list[Match]) -> dict:
    by_fy = defaultdict(list)
    for m in matches:
        by_fy[_fy_start(m.sell_date)].append(m)
    years = {y: _tax_one_fy(y, ms) for y, ms in sorted(by_fy.items())}

    def part(cat):
        ms = [m for m in matches if m.tax_category == cat]
        st = sum(m.gain for m in ms if not m.is_ltcg)
        lt = sum(m.gain for m in ms if m.is_ltcg)
        st_tax = sum(r["tax"].get((cat, False), 0) for r in years.values())
        lt_tax = sum(r["tax"].get((cat, True), 0) for r in years.values())
        return {"stcg_gain": st, "ltcg_gain": lt, "total_gain": st + lt,
                "stcg_tax": st_tax, "ltcg_tax": lt_tax, "total_tax": st_tax + lt_tax,
                "tax_category": cat, "match_count": len(ms)}

    parts = {c: part(c) for c in ("equity", "debt", "other")}
    out = {k: sum(p[k] for p in parts.values())
           for k in ("stcg_gain", "ltcg_gain", "total_gain", "stcg_tax", "ltcg_tax")}
    base = out["stcg_tax"] + out["ltcg_tax"]
    out["cess"] = base * CESS_RATE
    out["total_tax"] = base + out["cess"]
    for k in ("exemption_used", "ltcg_taxable", "unused_stcl", "unused_ltcl"):
        out[k] = sum(r[k] for r in years.values())
    out["exemption_limit"] = (sum(r["exemption_limit"] for r in years.values())
                              or LTCG_EQUITY_EXEMPTION)
    short = [m for m in matches if m.shortfall]
    out["shortfall_units"] = round(sum(m.units for m in short), 4)
    out["shortfall_proceeds"] = round(sum(m.proceeds for m in short), 2)
    out["match_count"] = len(matches)
    out["by_fy"] = {
        _fy_label(y): {"tax_with_cess": sum(r["tax"].values()) * (1 + CESS_RATE),
                       **{k: v for k, v in r.items() if k != "tax"}}
        for y, r in years.items()}
    out.update(parts)
    return out


def _fmt_date(d) -> str:
    return d.strftime("%d-%m-%Y") if hasattr(d, "strftime") else "—"


def _fmt_inr(v) -> str:
    return f"₹ {float(v):,.2f}"


# ── DB ────────────────────────────────────────────────────────
def _get_scheme_meta(scheme_ids: list[int]) -> dict[int, dict]:
    if not scheme_ids:
        return {}
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT DISTINCT ON (s.scheme_id)
                   s.scheme_id, s.name AS scheme_name, s.isin, ns.category,
                   (SELECT n.nav FROM nav n
                     WHERE n.scheme_id = s.scheme_id
                       AND n.nav_date BETWEEN %s::date - 10 AND %s::date
                     ORDER BY n.nav_date DESC LIMIT 1) AS fmv_2018
            FROM schemes s
            LEFT JOIN nav_options no
              ON no.isin_payout = s.isin OR no.isin_reinvest = s.isin
            LEFT JOIN nav_schemes ns ON ns.scheme_code = no.scheme_code
            WHERE s.scheme_id = ANY(%s)
            ORDER BY s.scheme_id, ns.category NULLS LAST
        """, (GRANDFATHER_NAV_DATE, GRANDFATHER_NAV_DATE, scheme_ids))
        return {r["scheme_id"]: r for r in cur.fetchall()}


def get_client_capital_gains(client_id: int, fy_label: str = "All time",
                             scheme_id: Optional[int] = None,
                             as_of_date: Optional[date] = None) -> dict:
    """
    Realized gains. Full history is replayed; fy_label filters by sell date.
    scheme_id filters the rows shown; tax is always computed on all schemes.
    """
    start, end = _fy_range(fy_label)
    end = min(end or date.max, as_of_date or date.today())

    sql = """
        SELECT txn_id, folio_id, scheme_id, trade_date, signed_units,
               txn_nav, amount, rta, folio_no, product_code, txn_type
        FROM v_transactions_signed
        WHERE client_id = %s AND trade_date <= %s
    """
    params: list = [client_id, end]
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        df = pd.DataFrame(cur.fetchall())

    matches: list[Match] = []
    unlinked: list[dict] = []
    if not df.empty:
        unlinked = [
            {"Date": _fmt_date(r["trade_date"]), "RTA": r["rta"],
             "Folio": r["folio_no"], "Product Code": r["product_code"],
             "Type": r["txn_type"], "Units": float(r["signed_units"] or 0),
             "Amount": float(r["amount"]) if pd.notna(r["amount"]) else None}
            for _, r in df[df["scheme_id"].isna()].iterrows()]
        df = df.dropna(subset=["scheme_id"])
        meta_map = _get_scheme_meta(sorted({int(s) for s in df["scheme_id"]}))
        for (folio_id, sid), grp in df.groupby(["folio_id", "scheme_id"]):
            info = meta_map.get(int(sid), {})
            name, isin = info.get("scheme_name") or "", info.get("isin") or ""
            fmv = info.get("fmv_2018")
            meta = {
                "folio_id": int(folio_id), "scheme_id": int(sid),
                "scheme_name": name, "isin": isin,
                "folio_no": str(grp["folio_no"].iloc[0] or ""),
                "rta": str(grp["rta"].iloc[0] or ""),
                "tax_category": CATEGORY_OVERRIDES.get(isin)
                    or classify_tax_category(info.get("category"), name),
                "fmv_2018": float(fmv) if fmv is not None else None,
            }
            _, found = _replay_group(grp, meta)
            matches.extend(m for m in found if start is None or m.sell_date >= start)

    shown = [m for m in matches if scheme_id in (None, m.scheme_id)]

    records = [{
        "Scheme": m.scheme_name or f"Scheme {m.scheme_id}",
        "ISIN": m.isin, "RTA": m.rta, "Folio": m.folio_no,
        "Buy Date": None if m.shortfall else m.buy_date,
        "Buy Rate": round(m.buy_rate, 4),
        "Sell Date": m.sell_date, "Sell Rate": round(m.sell_rate, 4),
        "Units": round(m.units, 4),
        "Holding Days": None if m.shortfall else m.holding_days,
        "Cost": round(m.cost, 2), "Proceeds": round(m.proceeds, 2),
        "Gain": round(m.gain, 2), "Taxable Gain": round(m.taxable_gain, 2),
        "STCG/LTCG": "—" if m.shortfall else ("LTCG" if m.is_ltcg else "STCG"),
        "Tax Category": m.tax_category.title(),
        "Shortfall": "⚠️" if m.shortfall else "",
    } for m in sorted(shown, key=lambda m: (m.sell_date, m.scheme_name))]

    schemes: dict[int, dict] = {}
    for m in shown:
        b = schemes.setdefault(m.scheme_id, {
            "Scheme": m.scheme_name, "ISIN": m.isin,
            "Tax Category": m.tax_category.title(),
            "STCG Gain": 0.0, "LTCG Gain": 0.0, "Total Gain": 0.0, "Units": 0.0})
        b["LTCG Gain" if m.is_ltcg else "STCG Gain"] += m.gain
        b["Total Gain"] += m.gain
        b["Units"] += m.units
    by_scheme = sorted(
        ({k: round(v, 4 if k == "Units" else 2) if isinstance(v, float) else v
          for k, v in b.items()} for b in schemes.values()),
        key=lambda b: b["Total Gain"], reverse=True)

    summary = _summarise(matches)
    summary["unlinked_txns"] = len(unlinked)
    options = {m.scheme_id: m.scheme_name or f"Scheme {m.scheme_id}" for m in matches}
    return {"matches": records, "by_scheme": by_scheme, "summary": summary,
            "shown": _summarise(shown), "unlinked": unlinked, "schemes": options}


def available_financial_years(client_id: int) -> list[str]:
    """'All time' + FYs that have redemptions, newest first."""
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT DISTINCT EXTRACT(YEAR FROM trade_date - INTERVAL '3 months')::int AS fy
            FROM v_transactions_signed
            WHERE client_id = %s AND signed_units < 0
            ORDER BY fy DESC
        """, (client_id,))
        return ["All time"] + [_fy_label(r["fy"]) for r in cur.fetchall()]


# ── view model for app.py ─────────────────────────────────────
def get_capital_gains_view(client_id: int, fy_label: str = "All time",
                           scheme_id: Optional[int] = None) -> dict:
    """Everything the Capital Gains tab displays, already formatted."""
    data = get_client_capital_gains(client_id, fy_label, scheme_id)
    s, shown = data["summary"], data["shown"]

    schemes = {"All schemes": None}
    for sid, name in sorted(data["schemes"].items(), key=lambda x: x[1]):
        schemes[name if name not in schemes else f"{name} ({sid})"] = sid

    warnings = []
    if s["shortfall_units"] > 0.01:
        warnings.append(f"{s['shortfall_units']:.4f} unit(s) have no purchase "
                        "history. Excluded from gains and tax.")
    if data["unlinked"]:
        warnings.append(f"{len(data['unlinked'])} transaction(s) have no scheme "
                        "link. Excluded from gains and tax.")

    caption = (
        f"Equity LTCG exemption: {_fmt_inr(s['exemption_used'])} / "
        f"{_fmt_inr(s['exemption_limit'])} · Cess {_fmt_inr(s['cess'])} · "
        f"Current equity STCG {STCG_EQUITY_RATE * 100:g}%, "
        f"LTCG {LTCG_EQUITY_RATE * 100:g}% · "
        "Tax covers all schemes · Estimate only, excludes surcharge"
    )
    if s["unused_stcl"] or s["unused_ltcl"]:
        caption += (f" · Unused loss: short {_fmt_inr(s['unused_stcl'])}, "
                    f"long {_fmt_inr(s['unused_ltcl'])}")

    return {
        "schemes": schemes,
        "metrics": [
            ("Realized Gain", _fmt_inr(shown["total_gain"])),
            ("STCG Gain", _fmt_inr(shown["stcg_gain"])),
            ("LTCG Gain", _fmt_inr(shown["ltcg_gain"])),
            ("Est. Tax (all schemes)", _fmt_inr(s["total_tax"])),
        ],
        "caption": caption,
        "warnings": warnings,
        "by_scheme": data["by_scheme"],
        "lots": [{**m, "Buy Date": _fmt_date(m["Buy Date"]),
                  "Sell Date": _fmt_date(m["Sell Date"])} for m in data["matches"]],
        "unlinked": data["unlinked"],
    }