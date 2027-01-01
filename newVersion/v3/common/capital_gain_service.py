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
    """
    Replay FIFO over one (folio, scheme) transaction group.
    Returns (remaining_lots, realized_matches).
    Remaining lots are the source for the what-if redemption calculator.
    """
    lots: list[Lot] = []
    matches: list[Match] = []

    df = df.sort_values(["trade_date", "txn_id"])
    for _, row in df.iterrows():
        d = _parse_date(row["trade_date"])
        if d is None:
            continue
        su = float(row["signed_units"] or 0)
        if abs(su) < 1e-9:
            continue

        rate = None
        nav = row.get("nav")
        if nav is not None and pd.notna(nav):
            try:
                r = float(nav)
                if r > 0 and pd.notna(r):
                    rate = r
            except (TypeError, ValueError):
                pass
        if rate is None:
            amt = abs(float(row.get("amount") or 0))
            rate = amt / abs(su) if su else 0.0

        if su > 0:
            lots.append(Lot(buy_date=d, rate=rate, remaining_units=su))
        else:
            matches.extend(_consume_fifo(lots, abs(su), d, rate, meta))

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


# ══════════════════════════════════════════════════════════════
# INTERNAL — fetch all matches for a client (for marginal tax)
# ══════════════════════════════════════════════════════════════
def _fetch_client_matches(client_id: int, as_of: date) -> list[Match]:
    """Replay FIFO for every (folio, scheme) of the client up to `as_of`."""
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT txn_id, folio_id, scheme_id, trade_date, signed_units,
                   txn_nav, amount, rta, folio_no, product_code, txn_type
            FROM v_transactions_signed
            WHERE client_id = %s AND trade_date <= %s
        """, (client_id, as_of))
        rows = cur.fetchall()

    if not rows:
        return []

    df = pd.DataFrame(rows)
    df = df.dropna(subset=["scheme_id"])
    if df.empty:
        return []

    meta_map = _get_scheme_meta(sorted({int(s) for s in df["scheme_id"]}))
    matches: list[Match] = []

    for (folio_id, sid), grp in df.groupby(["folio_id", "scheme_id"]):
        info = meta_map.get(int(sid), {})
        name = info.get("scheme_name") or ""
        isin = info.get("isin") or ""
        fmv = info.get("fmv_2018")
        meta = {
            "folio_id": int(folio_id) if folio_id is not None and not pd.isna(folio_id) else 0,
            "scheme_id": int(sid),
            "scheme_name": name,
            "isin": isin,
            "folio_no": str(grp["folio_no"].iloc[0] or ""),
            "rta": str(grp["rta"].iloc[0] or ""),
            "tax_category": CATEGORY_OVERRIDES.get(isin)
                            or classify_tax_category(info.get("category"), name),
            "fmv_2018": float(fmv) if fmv is not None else None,
        }
        _, found = _replay_group(grp, meta)
        matches.extend(found)

    return matches


# ══════════════════════════════════════════════════════════════
# WHAT-IF — HYPOTHETICAL REDEMPTION
# ══════════════════════════════════════════════════════════════
def compute_hypothetical_redemption(
    client_id: int,
    scheme_id: int,
    folio_id: Optional[int] = None,
    mode: str = "full",
    units: Optional[float] = None,
    amount: Optional[float] = None,
    as_of_date: Optional[date] = None,
) -> dict:
    """
    What-if: what capital gain / tax would result if the client redeemed
    some units of `scheme_id` today?

    Parameters
    ----------
    client_id    : client whose holdings to evaluate
    scheme_id    : scheme to redeem from
    folio_id     : specific folio, or None for "all folios"
                   (global FIFO across the scheme's lots sorted by buy_date)
    mode         : "full" | "units" | "amount"
    units        : required when mode="units"
    amount       : required when mode="amount"
    as_of_date   : valuation date; default today

    Tax summary
    -----------
    `marginal_tax` = (current FY tax WITH this redemption) −
                     (current FY tax WITHOUT this redemption),
    including per-FY set-off and equity LTCG exemption.
    So if the client has ₹50k STCL unused and the what-if produces
    ₹30k STCG, marginal_tax = 0 (loss absorbs the gain). If exemption
    already used up in the FY, marginal_tax reflects the true extra.
    """
    as_of = as_of_date or date.today()
    current_fy = _fy_start(as_of)

    # ── 1. Current NAV ─────────────────────────────────────
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT nav, nav_date
            FROM nav
            WHERE scheme_id = %s AND nav_date <= %s
            ORDER BY nav_date DESC LIMIT 1
        """, (scheme_id, as_of))
        nav_row = cur.fetchone()

    if not nav_row or nav_row["nav"] is None:
        return {"ok": False, "error": f"No NAV available for scheme {scheme_id}"}

    current_nav = float(nav_row["nav"])
    nav_date = nav_row["nav_date"]

    # ── 2. Transaction history for this (client, scheme) ──
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT txn_id, folio_id, scheme_id, trade_date, signed_units,
                   txn_nav, amount, rta, folio_no, product_code, txn_type
            FROM v_transactions_signed
            WHERE client_id = %s AND scheme_id = %s AND trade_date <= %s
            ORDER BY trade_date, txn_id
        """, (client_id, scheme_id, as_of))
        rows = cur.fetchall()

    if not rows:
        return {"ok": False, "error": "No transactions found for this scheme"}

    df = pd.DataFrame(rows)
    meta_map = _get_scheme_meta([scheme_id])
    info = meta_map.get(scheme_id, {})
    scheme_name = info.get("scheme_name") or f"Scheme {scheme_id}"
    isin = info.get("isin") or ""
    fmv = info.get("fmv_2018")
    tax_cat = CATEGORY_OVERRIDES.get(isin) or classify_tax_category(
        info.get("category"), scheme_name
    )

    # ── 3. Replay FIFO per folio → remaining lots ──────────
    lots_by_folio: dict[int, list[Lot]] = {}
    folio_meta: dict[int, dict] = {}

    for folio_key, grp in df.groupby("folio_id"):
        fid = int(folio_key) if folio_key is not None and not pd.isna(folio_key) else 0
        meta = {
            "folio_id": fid,
            "scheme_id": scheme_id,
            "scheme_name": scheme_name,
            "isin": isin,
            "folio_no": str(grp["folio_no"].iloc[0] or ""),
            "rta": str(grp["rta"].iloc[0] or ""),
            "tax_category": tax_cat,
            "fmv_2018": float(fmv) if fmv is not None else None,
        }
        lots, _ = _replay_group(grp, meta)
        if lots and any(l.remaining_units > 1e-9 for l in lots):
            lots_by_folio[fid] = lots
            folio_meta[fid] = meta

    if not lots_by_folio:
        return {"ok": False, "error": "No remaining units in this scheme"}

    # ── 4. Scope: specific folio or all folios ─────────────
    if folio_id is not None:
        if folio_id not in lots_by_folio:
            return {"ok": False, "error": f"Folio {folio_id} has no units of this scheme"}
        scope_lots = {folio_id: lots_by_folio[folio_id]}
    else:
        scope_lots = lots_by_folio

    total_available = sum(
        lot.remaining_units for lots in scope_lots.values() for lot in lots
    )
    if total_available <= 1e-9:
        return {"ok": False, "error": "No units available to redeem"}

    # ── 5. Units to redeem ─────────────────────────────────
    if mode == "full":
        units_to_redeem = total_available
    elif mode == "units":
        if units is None or units <= 0:
            return {"ok": False, "error": "Enter positive units"}
        units_to_redeem = min(float(units), total_available)
    elif mode == "amount":
        if amount is None or amount <= 0:
            return {"ok": False, "error": "Enter positive amount"}
        units_to_redeem = min(round(float(amount) / current_nav, 4), total_available)
    else:
        return {"ok": False, "error": f"Unknown mode: {mode}"}

    if units_to_redeem <= 1e-9:
        return {"ok": False, "error": "Nothing to redeem"}

    # ── 6. Consume lots FIFO (oldest buy_date first) ───────
    flat_lots: list[tuple[int, Lot]] = [
        (fid, lot) for fid, lots in scope_lots.items() for lot in lots
    ]
    flat_lots.sort(key=lambda x: x[1].buy_date)

    matches: list[Match] = []
    remaining = units_to_redeem
    for fid, lot in flat_lots:
        if remaining <= 1e-9:
            break
        if lot.remaining_units <= 1e-9:
            continue
        take = min(lot.remaining_units, remaining)
        meta = folio_meta[fid]
        m = Match(
            buy_date=lot.buy_date,
            buy_rate=lot.rate,
            sell_date=as_of,
            sell_rate=current_nav,
            units=take,
            folio_id=meta["folio_id"],
            scheme_id=meta["scheme_id"],
            scheme_name=meta["scheme_name"],
            isin=meta["isin"],
            folio_no=meta["folio_no"],
            rta=meta["rta"],
            tax_category=meta["tax_category"],
            fmv_2018=meta["fmv_2018"],
        )
        matches.append(m)
        remaining -= take

    # ── 7. Gains in isolation ──────────────────────────────
    proceeds = sum(m.proceeds for m in matches)
    cost = sum(m.cost for m in matches)
    gain_iso = sum(m.gain for m in matches)
    stcg_iso = sum(m.gain for m in matches if not m.is_ltcg)
    ltcg_iso = sum(m.gain for m in matches if m.is_ltcg)

    # ── 8. Marginal tax — current FY with vs without this redemption ──
    realized = _fetch_client_matches(client_id, as_of)
    fy_realized = [m for m in realized if _fy_start(m.sell_date) == current_fy]

    r_without = _tax_one_fy(current_fy, fy_realized)
    r_with = _tax_one_fy(current_fy, fy_realized + matches)

    base_without = sum(r_without["tax"].values())
    base_with = sum(r_with["tax"].values())
    marginal_base = base_with - base_without
    marginal_tax = marginal_base * (1 + CESS_RATE)
    marginal_cess = marginal_base * CESS_RATE
    exemption_change = r_with["exemption_used"] - r_without["exemption_used"]

    summary = {
        "total_proceeds":   round(proceeds, 2),
        "total_cost":       round(cost, 2),
        "total_gain":       round(gain_iso, 2),
        "stcg_gain":        round(stcg_iso, 2),
        "ltcg_gain":        round(ltcg_iso, 2),
        "marginal_tax":     round(marginal_tax, 2),
        "marginal_tax_base": round(marginal_base, 2),
        "marginal_cess":    round(marginal_cess, 2),
        "exemption_change": round(exemption_change, 2),
        "current_fy":       _fy_label(current_fy),
    }

    # ── 9. Per-folio breakdown ─────────────────────────────
    by_folio: dict[int, dict] = {}
    for m in matches:
        fid = m.folio_id or 0
        bucket = by_folio.setdefault(fid, {
            "Folio": m.folio_no, "RTA": m.rta,
            "Units": 0.0, "Cost": 0.0, "Proceeds": 0.0, "Gain": 0.0,
            "STCG Gain": 0.0, "LTCG Gain": 0.0,
        })
        bucket["Units"] += m.units
        bucket["Cost"] += m.cost
        bucket["Proceeds"] += m.proceeds
        bucket["Gain"] += m.gain
        bucket["STCG Gain" if not m.is_ltcg else "LTCG Gain"] += m.gain

    by_folio_rows = []
    for fid, b in by_folio.items():
        b["Units"] = round(b["Units"], 4)
        b["Cost"] = round(b["Cost"], 2)
        b["Proceeds"] = round(b["Proceeds"], 2)
        b["Gain"] = round(b["Gain"], 2)
        b["STCG Gain"] = round(b["STCG Gain"], 2)
        b["LTCG Gain"] = round(b["LTCG Gain"], 2)
        by_folio_rows.append({"folio_id": fid, **b})
    by_folio_rows.sort(key=lambda x: x["Gain"], reverse=True)

    # ── 10. Match records ──────────────────────────────────
    match_records = [{
        "Scheme":       m.scheme_name,
        "Folio":        m.folio_no,
        "RTA":          m.rta,
        "Buy Date":     m.buy_date,
        "Buy Rate":     round(m.buy_rate, 4),
        "Sell Date":    m.sell_date,
        "Sell Rate":    round(m.sell_rate, 4),
        "Units":        round(m.units, 4),
        "Holding Days": m.holding_days,
        "Cost":         round(m.cost, 2),
        "Proceeds":     round(m.proceeds, 2),
        "Gain":         round(m.gain, 2),
        "Taxable Gain": round(m.taxable_gain, 2),
        "STCG/LTCG":    "LTCG" if m.is_ltcg else "STCG",
        "Tax Category": m.tax_category.title(),
        "Rate %":       round(m.rate * 100, 2),
    } for m in matches]

    return {
        "ok": True,
        "error": None,
        "current_nav": current_nav,
        "nav_date": nav_date,
        "total_units_available": round(total_available, 4),
        "units_to_redeem": round(units_to_redeem, 4),
        "matches": match_records,
        "by_folio": by_folio_rows,
        "summary": summary,
        "scheme_name": scheme_name,
    }

# ══════════════════════════════════════════════════════════════
# WHAT-IF — "IF YOU HADN'T REDEEMED"
# ══════════════════════════════════════════════════════════════
def compute_hypothetical_no_redemption(
    client_id: int,
    fy_label: str = "All time",
    scheme_id: Optional[int] = None,
    as_of_date: Optional[date] = None,
) -> dict:
    """
    What-if: what if you hadn't redeemed — what would those units be worth today?

    For every realized redemption in the FY window (and scheme filter), look
    up the scheme's current NAV. If those units were still held:
      - held_value_today = units × current_nav
      - proceeds         = units × sell_rate (what you actually got)
      - opportunity      = held_value_today − proceeds
                           (+ = better to have held; − = you sold at a good price)

    Portfolio-level:
      - actual_portfolio_value        = current value of remaining holdings
      - counterfactual_portfolio_value = actual + sum(held_value_today)
      - delta_portfolio                = counterfactual − actual − total_proceeds

    The FY filter applies to `sell_date` of each redemption.
    """
    as_of = as_of_date or date.today()
    start, end = _fy_range(fy_label)
    end = min(end or date.max, as_of)

    # ── 1. Realized matches for the client, up to `end` ────
    all_matches = _fetch_client_matches(client_id, as_of)

    matches: list[Match] = []
    for m in all_matches:
        if m.shortfall:
            continue
        if start is not None and m.sell_date < start:
            continue
        if m.sell_date > end:
            continue
        if scheme_id is not None and m.scheme_id != scheme_id:
            continue
        matches.append(m)

    if not matches:
        return {
            "ok": True,
            "matches": [],
            "by_scheme": [],
            "summary": {
                "total_units_redeemed": 0.0,
                "total_proceeds": 0.0,
                "total_cost": 0.0,
                "total_realized_gain": 0.0,
                "total_held_value_today": 0.0,
                "total_opportunity": 0.0,
                "total_opportunity_pct": None,
                "actual_portfolio_value": 0.0,
                "counterfactual_portfolio_value": 0.0,
                "delta_portfolio": 0.0,
                "unpriced_units": 0.0,
                "unpriced_proceeds": 0.0,
            },
        }

    # ── 2. Current NAV per scheme involved ─────────────────
    scheme_ids = sorted({m.scheme_id for m in matches if m.scheme_id})
    nav_map: dict[int, tuple[float, date]] = {}
    if scheme_ids:
        with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("""
                SELECT DISTINCT ON (scheme_id) scheme_id, nav, nav_date
                FROM nav
                WHERE scheme_id = ANY(%s) AND nav_date <= %s
                ORDER BY scheme_id, nav_date DESC
            """, (scheme_ids, as_of))
            for r in cur.fetchall():
                nav_map[int(r["scheme_id"])] = (float(r["nav"]), r["nav_date"])

    # ── 3. Per-match enrichment ────────────────────────────
    enriched = []
    for m in matches:
        nav_info = nav_map.get(m.scheme_id) if m.scheme_id else None
        if nav_info is None:
            cur_nav = cur_nav_date = None
            held_value = opportunity = opportunity_pct = None
        else:
            cur_nav, cur_nav_date = nav_info
            held_value = m.units * cur_nav
            opportunity = held_value - m.proceeds
            opportunity_pct = (
                (opportunity / m.proceeds * 100) if m.proceeds > 0 else None
            )

        enriched.append({
            "Scheme":            m.scheme_name,
            "Folio":             m.folio_no,
            "RTA":               m.rta,
            "Buy Date":          m.buy_date,
            "Buy Rate":          round(m.buy_rate, 4),
            "Sell Date":         m.sell_date,
            "Sell Rate":         round(m.sell_rate, 4),
            "Units":             round(m.units, 4),
            "Cost":              round(m.cost, 2),
            "Proceeds":          round(m.proceeds, 2),
            "Realized Gain":     round(m.gain, 2),
            "Current NAV":       round(cur_nav, 4) if cur_nav is not None else None,
            "Current NAV Date":  cur_nav_date,
            "Held Value Today":  round(held_value, 2) if held_value is not None else None,
            "Opportunity":       round(opportunity, 2) if opportunity is not None else None,
            "Opportunity %":     round(opportunity_pct, 2) if opportunity_pct is not None else None,
            "STCG/LTCG":         "LTCG" if m.is_ltcg else "STCG",
        })

    # ── 4. Totals ──────────────────────────────────────────
    total_units       = sum(m.units for m in matches)
    total_proceeds    = sum(m.proceeds for m in matches)
    total_cost        = sum(m.cost for m in matches)
    total_realized_g  = sum(m.gain for m in matches)

    priced   = [m for m in matches if m.scheme_id in nav_map]
    unpriced = [m for m in matches if m.scheme_id not in nav_map]

    total_held_today   = sum(m.units * nav_map[m.scheme_id][0] for m in priced)
    total_opportunity  = total_held_today - sum(m.proceeds for m in priced)
    total_opportunity_pct = (
        (total_opportunity / total_proceeds * 100) if total_proceeds > 0 else None
    )

    # ── 5. Actual portfolio value from v_client_holdings ───
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT COALESCE(SUM(current_value), 0) AS total
            FROM v_client_holdings WHERE client_id = %s
        """, (client_id,))
        row = cur.fetchone()
        actual_portfolio_value = float(row["total"]) if row else 0.0

    counterfactual_portfolio_value = actual_portfolio_value + total_held_today
    delta_portfolio = (
        counterfactual_portfolio_value
        - actual_portfolio_value
        - total_proceeds
    )

    summary = {
        "total_units_redeemed":          round(total_units, 4),
        "total_proceeds":                round(total_proceeds, 2),
        "total_cost":                    round(total_cost, 2),
        "total_realized_gain":           round(total_realized_g, 2),
        "total_held_value_today":        round(total_held_today, 2),
        "total_opportunity":             round(total_opportunity, 2),
        "total_opportunity_pct":         round(total_opportunity_pct, 2) if total_opportunity_pct is not None else None,
        "actual_portfolio_value":        round(actual_portfolio_value, 2),
        "counterfactual_portfolio_value": round(counterfactual_portfolio_value, 2),
        "delta_portfolio":               round(delta_portfolio, 2),
        "unpriced_units":                round(sum(m.units for m in unpriced), 4),
        "unpriced_proceeds":             round(sum(m.proceeds for m in unpriced), 2),
    }

    # ── 6. By-scheme aggregation ───────────────────────────
    by_scheme: dict[int, dict] = {}
    for m in priced:
        nav_info = nav_map[m.scheme_id]
        cur_nav = nav_info[0]
        held_val = m.units * cur_nav
        opp = held_val - m.proceeds

        key = m.scheme_id
        b = by_scheme.setdefault(key, {
            "Scheme":            m.scheme_name,
            "ISIN":              m.isin,
            "Tax Category":      m.tax_category.title(),
            "Units Redeemed":    0.0,
            "Proceeds":          0.0,
            "Held Value Today":  0.0,
            "Opportunity":       0.0,
            "Current NAV":       round(cur_nav, 4),
        })
        b["Units Redeemed"] += m.units
        b["Proceeds"] += m.proceeds
        b["Held Value Today"] += held_val
        b["Opportunity"] += opp

    by_scheme_list = []
    for b in by_scheme.values():
        b["Units Redeemed"] = round(b["Units Redeemed"], 4)
        b["Proceeds"] = round(b["Proceeds"], 2)
        b["Held Value Today"] = round(b["Held Value Today"], 2)
        b["Opportunity"] = round(b["Opportunity"], 2)
        by_scheme_list.append(b)
    by_scheme_list.sort(key=lambda x: abs(x["Opportunity"]), reverse=True)

    return {
        "ok": True,
        "matches": enriched,
        "by_scheme": by_scheme_list,
        "summary": summary,
    }
