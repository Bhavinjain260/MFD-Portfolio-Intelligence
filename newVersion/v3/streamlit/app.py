"""
app.py — MFD Portfolio Intelligence (fresh rebuild)

Tabs:
  1. Clients  — search, client detail (Portfolio/AUM, SIPs, Transactions)
  2. Upload   — file uploader with auto-detect + override

Depends on:
  • common/client_service.py  (pure Python)
  • common/import_service.py  (pure Python)
  • common/xirr_service.py    (pure Python)
  • DATABASE_URL env var

Run:
    export DATABASE_URL="postgresql://user@localhost/mfd"
    streamlit run streamlit/app.py
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
from pathlib import Path

# Third-party imports FIRST (avoid local streamlit/ folder shadowing package)
import pandas as pd
import streamlit as st

# ══════════════════════════════════════════════════════════════
# PATH BOOTSTRAP
# ══════════════════════════════════════════════════════════════
_PROJECT_ROOT = Path(__file__).resolve().parent.parent      # .../v3
_COMMON_DIR   = _PROJECT_ROOT / "common"

for _p in (str(_COMMON_DIR), str(_PROJECT_ROOT)):
    if _p not in sys.path:
        sys.path.append(_p)

os.environ.setdefault("NAV_TEXT_DIR", str(_PROJECT_ROOT / "nav_data"))

# Local service imports (pure Python)
from client_service import (
    list_clients,
    get_client,
    get_client_folios,
    get_client_summary,
    ensure_holdings_views,
    get_client_transactions,
    get_client_portfolio,
    get_client_portfolio_summary,
    get_scheme_folio_breakdown,
    get_client_sips,
    get_client_pending_sips,
)
from import_service import (
    upload_bytes,
    detect_report,
    list_supported_reports,
    relink_all,
)

from capital_gain_service import (
    available_financial_years,
    get_capital_gains_view,
    compute_hypothetical_redemption,
    compute_hypothetical_no_redemption,
)
from brokerage_service import (
    get_client_brokerage,
    get_firm_brokerage,
    get_client_brokerage_summary,
    get_firm_brokerage_summary,
    get_available_brokerage_months,
    get_brokerage_by_month,
    get_brokerage_by_rta,
    get_brokerage_by_amc,
    get_brokerage_by_client,
    list_receipts,
    upsert_receipt,
    delete_receipt,
    get_receipts_reconciliation,
)

from sub_broker_service import (
    list_sub_brokers,
    create_sub_broker,
    update_sub_broker,
    delete_sub_broker,
    assign_clients,
    unassign_client,
    get_clients_for_sub_broker,
    get_sharing_summary,
    get_sharing_detail,
    get_total_unassigned_brokerage,
    record_payout,
    list_payouts,
    delete_payout,
    get_payout,
    ensure_sub_broker_tables,
)


# And these @st.cache_data wrappers (near _cached_no_redemption):
@st.cache_data(ttl=600, show_spinner=False)
def _cached_client_brokerage(client_id: int) -> list[dict]:
    return get_client_brokerage(client_id)

@st.cache_data(ttl=600, show_spinner=False)
def _cached_client_brokerage_summary(client_id: int) -> dict:
    return get_client_brokerage_summary(client_id)

@st.cache_data(ttl=600, show_spinner=False)
def _cached_brokerage_months(client_id) -> list[str]:
    return get_available_brokerage_months(client_id=client_id)

@st.cache_data(ttl=600, show_spinner=False)
def _cached_brokerage_by_month(client_id) -> list[dict]:
    return get_brokerage_by_month(client_id=client_id)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════
# PAGE CONFIG
# ══════════════════════════════════════════════════════════════
st.set_page_config(
    page_title="MFD Portfolio Intelligence",
    page_icon="💼",
    layout="wide",
    initial_sidebar_state="expanded",
)

if not os.environ.get("DATABASE_URL"):
    st.error(
        "**DATABASE_URL is not set.**  \n"
        "`export DATABASE_URL=\"postgresql://user@localhost/mfd\"`"
    )
    st.stop()

# Ensure SQL views exist once per session
if not st.session_state.get("holdings_views_ready"):
    try:
        ensure_holdings_views()
        st.session_state["holdings_views_ready"] = True
    except Exception as e:
        st.warning(f"Could not ensure holdings views: {e}")


# ══════════════════════════════════════════════════════════════
# CACHED WRAPPERS — cache lives here, services stay pure
# ══════════════════════════════════════════════════════════════
@st.cache_data(ttl=1800, show_spinner=False)
def _cached_summary() -> dict:
    return get_client_summary()


@st.cache_data(ttl=1800, show_spinner=False)
def _cached_list_clients(search: str) -> list[dict]:
    return list_clients(search=search or None)


@st.cache_data(ttl=1800, show_spinner=False)
def _cached_folios(client_id: int) -> list[dict]:
    return get_client_folios(client_id=client_id)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_portfolio(client_id: int) -> list[dict]:
    return get_client_portfolio(client_id, with_xirr=True)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_portfolio_summary(client_id: int, portfolio: list[dict]) -> dict:
    return get_client_portfolio_summary(client_id, portfolio=portfolio)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_scheme_folios(client_id: int, scheme_id: int) -> list[dict]:
    return get_scheme_folio_breakdown(client_id, scheme_id)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_sips(client_id: int, include_ceased: bool) -> list[dict]:
    return get_client_sips(client_id, include_ceased=include_ceased)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_transactions(client_id: int) -> list[dict]:
    return get_client_transactions(client_id)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_pending_sips(client_id: int) -> list[dict]:
    return get_client_pending_sips(client_id)

@st.cache_data(ttl=300, show_spinner=False)
def _cached_whatif(client_id: int, scheme_id: int, folio_id,
                   mode: str, units, amount) -> dict:
    return compute_hypothetical_redemption(
        client_id, scheme_id,
        folio_id=folio_id, mode=mode,
        units=units, amount=amount,
    )

@st.cache_data(ttl=300, show_spinner=False)
def _cached_no_redemption(client_id: int, fy_label: str, scheme_id) -> dict:
    return compute_hypothetical_no_redemption(
        client_id, fy_label, scheme_id=scheme_id,
    )

@st.cache_data(ttl=600, show_spinner=False)
def _cached_client_brokerage(client_id: int) -> list[dict]:
    return get_client_brokerage(client_id)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_client_brokerage_summary(client_id: int) -> dict:
    return get_client_brokerage_summary(client_id)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_firm_brokerage_summary() -> dict:
    return get_firm_brokerage_summary()


@st.cache_data(ttl=600, show_spinner=False)
def _cached_brokerage_months(client_id) -> list[str]:
    return get_available_brokerage_months(client_id=client_id)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_brokerage_by_month(client_id) -> list[dict]:
    return get_brokerage_by_month(client_id=client_id)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_brokerage_by_amc(client_id) -> list[dict]:
    return get_brokerage_by_amc(client_id=client_id)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_firm_brokerage(month) -> list[dict]:
    return get_firm_brokerage(month=month)

@st.cache_data(ttl=300, show_spinner=False)
def _cached_receipts(month) -> list[dict]:
    return list_receipts(month_key=month)


@st.cache_data(ttl=300, show_spinner=False)
def _cached_receipts_reconciliation(month) -> list[dict]:
    return get_receipts_reconciliation(month)

@st.cache_data(ttl=600, show_spinner=False)
def _cached_sub_brokers() -> list[dict]:
    return list_sub_brokers()


@st.cache_data(ttl=600, show_spinner=False)
def _cached_sharing_summary(period_type: str, period_key: str) -> list[dict]:
    return get_sharing_summary(period_type, period_key)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_sharing_detail(sb_id: int, period_type: str, period_key: str) -> list[dict]:
    return get_sharing_detail(sb_id, period_type, period_key)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_sub_broker_clients(sb_id: int) -> list[dict]:
    return get_clients_for_sub_broker(sb_id)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_payouts(sb_id=None, period_type=None, period_key=None) -> list[dict]:
    return list_payouts(sb_id=sb_id, period_type=period_type, period_key=period_key)

# ══════════════════════════════════════════════════════════════
# FORMATTERS
# ══════════════════════════════════════════════════════════════
def _fmt_inr(v) -> str:
    try:
        return f"₹ {float(v):,.2f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_pct(v, decimals: int = 2) -> str:
    if v is None:
        return "—"
    try:
        return f"{float(v):.{decimals}f}%"
    except (TypeError, ValueError):
        return "—"


def _fmt_date(d) -> str:
    if d is None:
        return "—"
    return d.strftime("%d-%m-%Y") if hasattr(d, "strftime") else str(d)


# ══════════════════════════════════════════════════════════════
# SIDEBAR
# ══════════════════════════════════════════════════════════════
with st.sidebar:
    st.title("💼 MFD Intelligence")
    st.caption("Fresh rebuild — Postgres-backed")

    page = st.radio(
        "Navigate",
        ["Clients", "Brokerage", "Upload"],
        label_visibility="collapsed",
        key="nav",
    )

    st.divider()

    if st.button("🔄 Refresh data", use_container_width=True):
        st.cache_data.clear()
        st.session_state.pop("holdings_views_ready", None)
        st.toast("Cache cleared — data reloaded.")
        st.rerun()

    st.caption(
        "Clears all cached queries and re-reads from the DB. "
        "Useful after a CLI import or a background worker run."
    )

    if st.button("🔄 Re-link all (no upload)", use_container_width=True):
        with st.spinner("Running link_all…"):
            result = relink_all()
        if result["ok"]:
            st.success(result["msg"])
            st.cache_data.clear()
        else:
            st.error(result["msg"])


def render_capital_gains(client_id: int) -> None:
    c1, c2 = st.columns([1, 2])
    fy = c1.selectbox("Financial Year", available_financial_years(client_id), key="cg_fy")
    key = f"cg_scheme_{client_id}_{fy}"
    choice = st.session_state.get(key, "All schemes")

    view = get_capital_gains_view(client_id, fy)
    scheme_id = view["schemes"].get(choice)
    c2.selectbox("Scheme", list(view["schemes"]), key=key)
    if scheme_id is not None:
        view = get_capital_gains_view(client_id, fy, scheme_id)

    for col, (label, value) in zip(st.columns(4), view["metrics"]):
        col.metric(label, value)
    st.caption(view["caption"])
    for w in view["warnings"]:
        st.warning(w)

    for title, rows in (("Scheme-wise gains", view["by_scheme"]),
                        ("Matched lots (FIFO)", view["lots"]),
                        ("Unlinked transactions", view["unlinked"])):
        if rows:
            st.markdown(f"#### {title}")
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
    if not view["lots"]:
        st.info("No redemptions for this period.")

    # ══════════════════════════════════════════════════════════
    # WHAT-IF: HYPOTHETICAL REDEMPTION
    # ══════════════════════════════════════════════════════════
    st.divider()
    st.subheader("🔮 What-if: Hypothetical Redemption")

    portfolio_w = _cached_portfolio(client_id)
    redeeming_schemes = [
        p for p in portfolio_w
        if p.get("scheme_id")
        and p.get("units") is not None
        and float(p["units"]) > 0.0001
    ]

    if not redeeming_schemes:
        st.info("No schemes with units available to redeem.")
        return

    scheme_map = {
        f"{p['scheme_name'] or p['product_codes'] or '—'}  ·  "
        f"{float(p['units']):.4f} units": p["scheme_id"]
        for p in redeeming_schemes
    }
    scheme_label = st.selectbox(
        "Scheme to redeem",
        list(scheme_map.keys()),
        key="whatif_scheme",
    )
    scheme_id_w = scheme_map[scheme_label]

    fb_w = _cached_scheme_folios(client_id, scheme_id_w)
    if len(fb_w) <= 1:
        folio_id_w = fb_w[0]["folio_id"] if fb_w else None
        if fb_w:
            st.caption(
                f"Folio: {fb_w[0]['rta']} · {fb_w[0]['folio_no']}  ·  "
                f"{float(fb_w[0]['units'] or 0):.4f} units"
            )
    else:
        folio_opts = {"All folios (FIFO across folios)": None}
        for f in fb_w:
            folio_opts[
                f"{f['rta']} · {f['folio_no']}  ·  "
                f"{float(f['units'] or 0):.4f} units"
            ] = f["folio_id"]
        folio_label = st.selectbox(
            "Folio", list(folio_opts.keys()), key="whatif_folio",
        )
        folio_id_w = folio_opts[folio_label]

    mode_label = st.radio(
        "Redemption type",
        ["Full (all units)", "Partial — by units", "Partial — by amount (₹)"],
        horizontal=True,
        key="whatif_mode",
    )
    mode_map = {
        "Full (all units)": "full",
        "Partial — by units": "units",
        "Partial — by amount (₹)": "amount",
    }
    mode_w = mode_map[mode_label]

    units_w = None
    amount_w = None
    if mode_w == "units":
        units_w = st.number_input(
            "Units to redeem",
            min_value=0.0, value=0.0, step=1.0,
            format="%.4f",
            key="whatif_units",
        )
    elif mode_w == "amount":
        amount_w = st.number_input(
            "Amount to redeem (₹)",
            min_value=0.0, value=0.0, step=1000.0,
            format="%.2f",
            key="whatif_amount",
        )

    ready = (
        mode_w == "full"
        or (mode_w == "units" and units_w and units_w > 0)
        or (mode_w == "amount" and amount_w and amount_w > 0)
    )

    if not ready:
        st.info("Enter a positive value to calculate.")
        return

    result = _cached_whatif(
        client_id, scheme_id_w, folio_id_w,
        mode_w, units_w, amount_w,
    )

    if not result.get("ok"):
        st.error(result.get("error", "Calculation failed"))
        return

    nav_used = result["current_nav"]
    nav_date_str = _fmt_date(result["nav_date"])

    st.success(
        f"Current NAV: **₹{nav_used:.4f}**  ·  as of **{nav_date_str}**  ·  "
        f"redeeming **{result['units_to_redeem']:.4f}** of "
        f"**{result['total_units_available']:.4f}** units held"
    )

    sw = result["summary"]

    wc1, wc2, wc3, wc4 = st.columns(4)
    wc1.metric("Units Redeemed", f"{result['units_to_redeem']:.4f}")
    wc2.metric("Est. Proceeds", _fmt_inr(sw.get("total_proceeds", 0)))
    wc3.metric("Total Gain", _fmt_inr(sw["total_gain"]))
    wc4.metric("Marginal Tax", _fmt_inr(sw["marginal_tax"]))

    st.caption(
        f"**Marginal tax** = current FY tax with this redemption − "
        f"current FY tax without it. Accounts for per-FY set-off and "
        f"equity LTCG exemption ({sw['current_fy']}). "
        f"Exemption change: {_fmt_inr(sw['exemption_change'])}. "
        f"Estimate only — excludes surcharge and rebate."
    )

    bc1, bc2, bc3, bc4 = st.columns(4)
    bc1.metric("STCG Gain", _fmt_inr(sw["stcg_gain"]))
    bc2.metric("LTCG Gain", _fmt_inr(sw["ltcg_gain"]))
    bc3.metric("Tax Base", _fmt_inr(sw["marginal_tax_base"]))
    bc4.metric("Cess (4%)", _fmt_inr(sw["marginal_cess"]))

    if len(result["by_folio"]) > 1:
        st.markdown("**Per-folio breakdown**")
        st.dataframe(
            pd.DataFrame(result["by_folio"])
            .drop(columns=["folio_id"], errors="ignore"),
            use_container_width=True,
            hide_index=True,
            column_config={
                "Units":     st.column_config.NumberColumn(format="%.4f"),
                "Cost":      st.column_config.NumberColumn(format="₹ %.2f"),
                "Proceeds":  st.column_config.NumberColumn(format="₹ %.2f"),
                "Gain":      st.column_config.NumberColumn(format="₹ %.2f"),
                "STCG Gain": st.column_config.NumberColumn(format="₹ %.2f"),
                "LTCG Gain": st.column_config.NumberColumn(format="₹ %.2f"),
            },
        )

    st.markdown("**FIFO-matched lots**")
    whatif_rows = [{
        "Folio":       m["Folio"],
        "RTA":         m["RTA"],
        "Buy Date":    _fmt_date(m["Buy Date"]),
        "Buy Rate":    m["Buy Rate"],
        "Sell Date":   _fmt_date(m["Sell Date"]),
        "Sell Rate":   m["Sell Rate"],
        "Units":       m["Units"],
        "Days":        m["Holding Days"],
        "Cost":        m["Cost"],
        "Proceeds":    m["Proceeds"],
        "Gain":        m["Gain"],
        "Taxable":     m["Taxable Gain"],
        "Type":        m["STCG/LTCG"],
        "Rate %":      m["Rate %"],
    } for m in result["matches"]]

    st.dataframe(
        pd.DataFrame(whatif_rows),
        use_container_width=True,
        hide_index=True,
        height=min(400, 40 + 35 * len(whatif_rows)),
        column_config={
            "Buy Rate":  st.column_config.NumberColumn(format="₹ %.4f"),
            "Sell Rate": st.column_config.NumberColumn(format="₹ %.4f"),
            "Units":     st.column_config.NumberColumn(format="%.4f"),
            "Cost":      st.column_config.NumberColumn(format="₹ %.2f"),
            "Proceeds":  st.column_config.NumberColumn(format="₹ %.2f"),
            "Gain":      st.column_config.NumberColumn(format="₹ %.2f"),
            "Taxable":   st.column_config.NumberColumn(format="₹ %.2f"),
            "Rate %":    st.column_config.NumberColumn(format="%.2f%%"),
        },
    )

    # ══════════════════════════════════════════════════════════
    # WHAT-IF: "IF YOU HADN'T REDEEMED"
    # ══════════════════════════════════════════════════════════
    st.divider()
    st.subheader("🧮 What-if: If you hadn't redeemed")

    with st.spinner("Computing counterfactual…"):
        cw = _cached_no_redemption(client_id, fy, scheme_id)

    if not cw["matches"]:
        st.info("No realized redemptions in this period to evaluate.")
    else:
        s = cw["summary"]

        # ── Primary metrics ──
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Units Redeemed", f"{s['total_units_redeemed']:.4f}")
        k2.metric("Proceeds Received", _fmt_inr(s["total_proceeds"]))
        k3.metric("Held Value Today", _fmt_inr(s["total_held_value_today"]))
        opp_color = "normal" if s["total_opportunity"] >= 0 else "inverse"
        opp_pct = (
            f"{s['total_opportunity_pct']:+.2f}%"
            if s["total_opportunity_pct"] is not None else None
        )
        k4.metric(
            "Opportunity",
            _fmt_inr(s["total_opportunity"]),
            delta=opp_pct,
            delta_color=opp_color,
            help="Positive = holding would have been worth more today. "
                 "Negative = sale was at a higher NAV than today.",
        )

        # ── Portfolio-level counterfactual ──
        p1, p2, p3 = st.columns(3)
        p1.metric("Actual Portfolio Value", _fmt_inr(s["actual_portfolio_value"]))
        p2.metric(
            "If You Had Held",
            _fmt_inr(s["counterfactual_portfolio_value"]),
            help="Actual portfolio + value today of units you redeemed",
        )
        p3.metric(
            "Net Difference",
            _fmt_inr(s["delta_portfolio"]),
            delta_color="normal" if s["delta_portfolio"] >= 0 else "inverse",
            help="Counterfactual portfolio − (actual portfolio + proceeds received)",
        )

        st.caption(
            "**Held Value Today** = units redeemed × current NAV. "
            "**Opportunity** = held value today − proceeds you received. "
            "Positive → better to have held; Negative → good timing to sell. "
            "Assumes redemption proceeds are not re-invested. "
            "Current NAV is the latest available ≤ today."
        )

        if s["unpriced_units"] > 0.01:
            st.warning(
                f"⚠️ {s['unpriced_units']:.4f} units "
                f"(proceeds {_fmt_inr(s['unpriced_proceeds'])}) — no current "
                f"NAV available for some schemes (delisted?). Excluded from "
                f"held value and opportunity."
            )

        # ── Per-scheme summary ──
        with st.expander("📊 By-scheme opportunity", expanded=False):
            st.dataframe(
                pd.DataFrame(cw["by_scheme"]),
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Units Redeemed":    st.column_config.NumberColumn(format="%.4f"),
                    "Proceeds":          st.column_config.NumberColumn(format="₹ %.2f"),
                    "Held Value Today":  st.column_config.NumberColumn(format="₹ %.2f"),
                    "Opportunity":       st.column_config.NumberColumn(format="₹ %.2f"),
                    "Current NAV":       st.column_config.NumberColumn(format="₹ %.4f"),
                },
            )

        # ── Per-lot detail ──
        st.markdown("#### Per-redemption detail")
        lot_rows = [{
            "Scheme":         m["Scheme"],
            "Folio":          m["Folio"],
            "RTA":            m["RTA"],
            "Buy Date":       _fmt_date(m["Buy Date"]),
            "Buy Rate":       m["Buy Rate"],
            "Sell Date":      _fmt_date(m["Sell Date"]),
            "Sell Rate":      m["Sell Rate"],
            "Units":          m["Units"],
            "Proceeds":       m["Proceeds"],
            "Current NAV":    m["Current NAV"],
            "Held Value Today": m["Held Value Today"],
            "Opportunity":    m["Opportunity"],
            "Opportunity %":  m["Opportunity %"],
            "STCG/LTCG":      m["STCG/LTCG"],
        } for m in cw["matches"]]

        st.dataframe(
            pd.DataFrame(lot_rows),
            use_container_width=True,
            hide_index=True,
            height=min(450, 40 + 35 * len(lot_rows)),
            column_config={
                "Buy Rate":        st.column_config.NumberColumn(format="₹ %.4f"),
                "Sell Rate":       st.column_config.NumberColumn(format="₹ %.4f"),
                "Units":           st.column_config.NumberColumn(format="%.4f"),
                "Proceeds":        st.column_config.NumberColumn(format="₹ %.2f"),
                "Current NAV":     st.column_config.NumberColumn(format="₹ %.4f"),
                "Held Value Today": st.column_config.NumberColumn(format="₹ %.2f"),
                "Opportunity":     st.column_config.NumberColumn(format="₹ %.2f"),
                "Opportunity %":   st.column_config.NumberColumn(format="%.2f%%"),
            },
        )

def render_client_brokerage(client_id: int) -> None:
    """Client-level brokerage view."""
    rows = _cached_client_brokerage(client_id)
    if not rows:
        st.info("No brokerage records for this client. "
                "Upload CAMS WBR77 and KFin MFSD205 files first.")
        return

    summary = _cached_client_brokerage_summary(client_id)

    # ── Metrics ──
    mc1, mc2, mc3, mc4 = st.columns(4)
    mc1.metric("Total Brokerage", _fmt_inr(summary["total_brokerage"]))
    mc2.metric("Transactions", summary["txn_count"])
    mc3.metric("CAMS", _fmt_inr(summary["cams_brokerage"]),
               delta=f"{summary['cams_count']} txns")
    mc4.metric("KFIN", _fmt_inr(summary["kfin_brokerage"]),
               delta=f"{summary['kfin_count']} txns")

    if summary["latest_month"]:
        st.caption(f"Latest month: **{summary['latest_month']}** · "
                   f"{summary['month_count']} month(s) of data")

    # ── Monthly trend ──
    monthly = _cached_brokerage_by_month(client_id)
    if monthly:
        st.markdown("#### 📈 Monthly Trend")
        df_monthly = pd.DataFrame(monthly).sort_values("month")
        st.bar_chart(df_monthly.set_index("month")["brokerage_amount"])

    # ── Scheme-wise breakdown ──
    st.markdown("#### 📊 Scheme-wise Brokerage")
    by_scheme: dict[tuple, dict] = {}
    for r in rows:
        key = (r["scheme_code"], r["scheme_name"], r["rta"])
        b = by_scheme.setdefault(key, {
            "Scheme Code": r["scheme_code"],
            "Scheme": r["scheme_name"],
            "RTA": r["rta"],
            "Transactions": 0,
            "Brokerage": 0.0,
        })
        b["Transactions"] += 1
        b["Brokerage"] += float(r.get("brokerage_amount") or 0)
    scheme_df = pd.DataFrame(list(by_scheme.values()))
    scheme_df = scheme_df.sort_values("Brokerage", ascending=False)
    st.dataframe(
        scheme_df,
        use_container_width=True,
        hide_index=True,
        column_config={
            "Brokerage": st.column_config.NumberColumn(format="₹ %.2f"),
        },
    )

    # ── Transaction detail ──
    st.markdown("#### 📜 Transaction Detail")

    fc1, fc2 = st.columns(2)
    with fc1:
        month_opts = ["All"] + _cached_brokerage_months(client_id)
        month_pick = st.selectbox("Month", month_opts, key="brk_client_month")
    with fc2:
        rta_opts = ["All"] + sorted({r["rta"] for r in rows})
        rta_pick = st.selectbox("RTA", rta_opts, key="brk_client_rta")

    filtered = rows
    if month_pick != "All":
        filtered = [r for r in filtered if r["month_key"] == month_pick]
    if rta_pick != "All":
        filtered = [r for r in filtered if r["rta"] == rta_pick]

    st.caption(f"{len(filtered)} transaction(s)")

    if filtered:
        detail_rows = [{
            "Date": _fmt_date(r.get("proc_date")),
            "RTA": r["rta"],
            "Folio": r["folio_no"],
            "Scheme": r["scheme_name"] or r["scheme_code"],
            "Txn No": r.get("txn_no") or "—",
            "Txn Amount": round(float(r.get("txn_amount") or 0), 2),
            "Brokerage %": round(float(r.get("brokerage_pct") or 0), 4),
            "Brokerage": round(float(r.get("brokerage_amount") or 0), 2),
            "Type": r.get("brokerage_type") or "—",
        } for r in filtered]

        st.dataframe(
            pd.DataFrame(detail_rows),
            use_container_width=True,
            hide_index=True,
            height=min(500, 40 + 35 * len(detail_rows)),
            column_config={
                "Txn Amount":  st.column_config.NumberColumn(format="₹ %.2f"),
                "Brokerage %": st.column_config.NumberColumn(format="%.4f"),
                "Brokerage":   st.column_config.NumberColumn(format="₹ %.2f"),
            },
        )

        csv = pd.DataFrame(detail_rows).to_csv(index=False).encode("utf-8")
        st.download_button(
            "⬇️ Download Brokerage (CSV)",
            csv,
            f"brokerage_client_{client_id}.csv",
            "text/csv",
            key=f"brk_client_dl_{client_id}",
        )

# ══════════════════════════════════════════════════════════════
# PAGE 1 — CLIENTS
# ══════════════════════════════════════════════════════════════
def render_clients_page() -> None:
    st.header("Clients")

    # ── KPI strip ────────────────────────────────────────────
    summary = _cached_summary()
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total clients", summary["total_clients"])
    c2.metric("In BSE", summary["clients_in_bse"])
    c3.metric("In CAMS", summary["clients_in_cams"])
    c4.metric("In KFIN", summary["clients_in_kfin"])
    c5.metric("No folios", summary["clients_no_folios"])

    st.divider()

    # ── Search ───────────────────────────────────────────────
    search = st.text_input(
        "Search",
        placeholder="Name · PAN · Guardian PAN · UCC",
        key="client_search",
    )

    clients = _cached_list_clients(search)
    if not clients:
        st.info("No clients match your search.")
        return
    st.caption(f"{len(clients)} client(s)")

    # ── Client list table ────────────────────────────────────
    rows = []
    for c in clients:
        badges = "".join([
            "🅑 " if c["in_bse"] else "",
            "🅒 " if c["in_cams"] else "",
            "🅚 " if c["in_kfin"] else "",
        ]).strip() or "—"

        kind = "Minor" if (not c["pan"] and c["guardian_pan"]) else "Adult"

        rows.append({
            "Name": c["name"],
            "PAN": c["pan"] or "—",
            "Guardian PAN": c["guardian_pan"] or "—",
            "Type": kind,
            "Sources": badges,
            "Src": c["source_count"],
            "Folios": c["total_folios"],
            "Txns": c["total_txns"],
        })

    st.dataframe(
        pd.DataFrame(rows),
        use_container_width=True,
        hide_index=True,
        height=min(400, 40 + 35 * len(rows)),
    )

    st.divider()

    # ── Client selector ──────────────────────────────────────
    st.subheader("Client detail")
    options = {
        f"{c['name']}  ({c['pan'] or c['guardian_pan'] or 'no PAN'})  ·  "
        f"id={c['client_id']}": c
        for c in clients
    }
    choice_label = st.selectbox(
        "Select a client",
        list(options.keys()),
        key="client_select",
    )
    selected = options[choice_label]
    client_id = selected["client_id"]

    # ── Identity card ────────────────────────────────────────
    id_cols = st.columns(4)
    id_cols[0].markdown(f"**Name**  \n{selected['name']}")
    id_cols[1].markdown(f"**PAN**  \n`{selected['pan'] or '—'}`")
    id_cols[2].markdown(f"**Guardian PAN**  \n`{selected['guardian_pan'] or '—'}`")
    id_cols[3].markdown(f"**client_id**  \n`{client_id}`")

    # ── Folios or pending SIPs ───────────────────────────────
    folios = _cached_folios(client_id)
    if not folios:
        pending = _cached_pending_sips(client_id)
        if pending:
            st.warning("⏳ SIP registered — first installment pending")
            st.dataframe(
                pd.DataFrame([{
                    "Scheme": p.get("scheme_name") or "—",
                    "Amount": _fmt_inr(p.get("amount")),
                    "Frequency": p.get("frequency_type") or "—",
                    "Status": p.get("status") or "—",
                    "Start Date": p.get("start_date") or "—",
                } for p in pending]),
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("This client has no folios yet.")
        return

    cams_folios = [f for f in folios if f["rta"] == "CAMS"]
    kfin_folios = [f for f in folios if f["rta"] == "KFIN"]

    f1, f2, f3 = st.columns(3)
    f1.metric("CAMS folios", len(cams_folios))
    f2.metric("KFIN folios", len(kfin_folios))
    f3.metric("Total folios", len(folios))

    # ── Tabs ─────────────────────────────────────────────────
    tab_portfolio, tab_cg, tab_brokerage, tab_sips, tab_transactions = st.tabs(
        ["📈 Portfolio & AUM", "💰 Capital Gains", "💼 Brokerage",
         "🔄 Active SIPs", "📜 Transactions"]
    )
    with tab_cg:
        render_capital_gains(client_id)
    with tab_brokerage:
        render_client_brokerage(client_id)

    # ══════════════════════════════════════════════════════════
    # TAB 1 — PORTFOLIO
    # ══════════════════════════════════════════════════════════
    with tab_portfolio:
        with st.spinner("Computing holdings & XIRR…"):
            portfolio = _cached_portfolio(client_id)
            p_summary = _cached_portfolio_summary(client_id, portfolio)

        if not portfolio:
            st.info("No holdings (all positions have zero units).")
        else:
            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("Total Value", _fmt_inr(p_summary["total_value"]))
            m2.metric("Total Invested", _fmt_inr(p_summary["total_invested"]))
            m3.metric(
                "Gain / Loss",
                _fmt_inr(p_summary["total_gain"]),
                delta=_fmt_pct(p_summary["total_gain_pct"]),
            )
            m4.metric(
                "Portfolio XIRR",
                _fmt_pct(p_summary["portfolio_xirr_pct"]),
                help="Aggregated XIRR across all positions",
            )
            m5.metric("1-Day Diff", _fmt_inr(p_summary["total_one_day_diff"]))

            if p_summary["unpriced_count"] > 0:
                st.warning(
                    f"⚠️ {p_summary['unpriced_count']} scheme(s) have no NAV — "
                    "total value may be understated."
                )

            table_rows = []
            for p in portfolio:
                table_rows.append({
                    "AMC": p.get("amc_name") or "—",
                    "Scheme": p["scheme_name"] or "—",
                    "ISIN": p["isin"] or "—",
                    "Folios": p["folio_count"],
                    "Units": round(p["units"], 4) if p["units"] is not None else None,
                    "Invested": round(p["invested"], 2),
                    "Current Value": (
                        round(p["current_value"], 2)
                        if p["current_value"] is not None else None
                    ),
                    "Gain / Loss": round(p["gain_loss"], 2),
                    "Gain %": (
                        round(p["gain_loss_pct"], 2)
                        if p["gain_loss_pct"] is not None else None
                    ),
                    "XIRR %": (
                        round(p["xirr_pct"], 2)
                        if p["xirr_pct"] is not None else None
                    ),
                    "1D Diff": (
                        round(p["one_day_diff"], 2)
                        if p["one_day_diff"] is not None else None
                    ),
                    "Current NAV": (
                        round(p["current_nav"], 4)
                        if p["current_nav"] is not None else None
                    ),
                    "NAV Date": _fmt_date(p.get("latest_nav_date")),
                    "% Portfolio": round(p["portfolio_pct"], 2),
                })

            st.dataframe(
                pd.DataFrame(table_rows),
                use_container_width=True,
                hide_index=True,
                height=min(500, 40 + 35 * len(table_rows)),
                column_config={
                    "Invested":      st.column_config.NumberColumn(format="₹ %.2f"),
                    "Current Value": st.column_config.NumberColumn(format="₹ %.2f"),
                    "Gain / Loss":   st.column_config.NumberColumn(format="₹ %.2f"),
                    "Gain %":        st.column_config.NumberColumn(format="%.2f%%"),
                    "XIRR %":        st.column_config.NumberColumn(format="%.2f%%"),
                    "1D Diff":       st.column_config.NumberColumn(format="₹ %.2f"),
                    "Current NAV":   st.column_config.NumberColumn(format="%.4f"),
                    "% Portfolio":   st.column_config.NumberColumn(format="%.2f%%"),
                    "Units":         st.column_config.NumberColumn(format="%.4f"),
                },
            )

            # ── Scheme drill-down ──
            st.divider()
            scheme_opts = {
                f"{p['scheme_name'] or p['product_codes'] or '—'}  ·  "
                f"{_fmt_inr(p['current_value'])}": p
                for p in portfolio
            }
            selected_scheme_label = st.selectbox(
                "Drill into scheme",
                ["—"] + list(scheme_opts.keys()),
                key="scheme_drill_select",
            )

            if selected_scheme_label != "—":
                p = scheme_opts[selected_scheme_label]
                scheme_id = p["scheme_id"]

                fb = _cached_scheme_folios(client_id, scheme_id)
                if fb:
                    st.markdown(f"**Per-folio breakdown — {p['scheme_name']}**")
                    fb_rows = [{
                        "RTA": f["rta"],
                        "Folio": f["folio_no"],
                        "AMC": f["amc_code"],
                        "Units": round(float(f["units"] or 0), 4),
                        "Invested": round(float(f["net_cash_invested"] or 0), 2),
                        "Current Value": (
                            round(float(f["current_value"] or 0), 2)
                            if f["current_value"] is not None else None
                        ),
                        "Current NAV": (
                            round(float(f["latest_nav"] or 0), 4)
                            if f["latest_nav"] is not None else None
                        ),
                        "NAV Date": _fmt_date(f.get("latest_nav_date")),
                    } for f in fb]
                    st.dataframe(
                        pd.DataFrame(fb_rows),
                        use_container_width=True,
                        hide_index=True,
                        column_config={
                            "Invested":      st.column_config.NumberColumn(format="₹ %.2f"),
                            "Current Value": st.column_config.NumberColumn(format="₹ %.2f"),
                            "Current NAV":   st.column_config.NumberColumn(format="%.4f"),
                            "Units":         st.column_config.NumberColumn(format="%.4f"),
                        },
                    )

                scheme_txns = get_client_transactions(client_id, scheme_id=scheme_id)
                st.markdown(f"**Transactions — {p['scheme_name']}**")
                if scheme_txns:
                    txn_rows = [{
                        "Date": _fmt_date(t.get("trade_date")),
                        "RTA": t["rta"],
                        "Folio": t["folio_no"],
                        "Type": t["txn_type"] or "—",
                        "Trxn No": t["trxn_no"] or "—",
                        "Units": (
                            round(float(t["signed_units"]), 4)
                            if t["signed_units"] is not None else None
                        ),
                        "NAV": (
                            round(float(t["nav"]), 4)
                            if t["nav"] is not None else None
                        ),
                        "Amount": (
                            round(float(t["amount"]), 2)
                            if t["amount"] is not None else None
                        ),
                    } for t in scheme_txns]
                    st.dataframe(
                        pd.DataFrame(txn_rows),
                        use_container_width=True,
                        hide_index=True,
                        column_config={
                            "Units":  st.column_config.NumberColumn(format="%.4f"),
                            "NAV":    st.column_config.NumberColumn(format="%.4f"),
                            "Amount": st.column_config.NumberColumn(format="₹ %.2f"),
                        },
                    )
                else:
                    st.info("No transactions for this scheme.")

            # ── Folios (CAMS / KFIN) ──
            with st.expander("📁 All folios", expanded=False):
                def _folio_table(rows: list[dict]) -> pd.DataFrame:
                    if not rows:
                        return pd.DataFrame(
                            columns=["Folio no", "AMC code", "Schemes", "Transactions"]
                        )
                    return pd.DataFrame([{
                        "Folio no": f["folio_no"],
                        "AMC code": f["amc_code"],
                        "Schemes": f["scheme_count"],
                        "Transactions": f["txn_count"],
                    } for f in rows])

                t_cams, t_kfin = st.tabs([
                    f"CAMS ({len(cams_folios)})",
                    f"KFIN ({len(kfin_folios)})",
                ])
                with t_cams:
                    if cams_folios:
                        st.dataframe(
                            _folio_table(cams_folios),
                            use_container_width=True,
                            hide_index=True,
                        )
                    else:
                        st.info("No CAMS folios.")
                with t_kfin:
                    if kfin_folios:
                        st.dataframe(
                            _folio_table(kfin_folios),
                            use_container_width=True,
                            hide_index=True,
                        )
                    else:
                        st.info("No KFIN folios.")

    # ══════════════════════════════════════════════════════════
    # TAB 2 — SIPs
    # ══════════════════════════════════════════════════════════
    with tab_sips:
        include_ceased = st.toggle(
            "Show ceased / closed SIPs",
            value=False,
            key="sips_include_ceased",
        )
        sips = _cached_sips(client_id, include_ceased)

        if not sips:
            st.info("No SIPs registered for this client.")
        else:
            active_statuses = ("ACTIVE", "LIVE SIP", "REGISTERED")
            active_count = sum(
                1 for s in sips
                if (s.get("status") or "").strip().upper() in active_statuses
            )
            total_monthly = sum(
                float(s.get("amount") or 0) for s in sips
                if (s.get("status") or "").strip().upper() in active_statuses
            )

            s1, s2, s3 = st.columns(3)
            s1.metric("Total SIPs", len(sips))
            s2.metric("Active SIPs", active_count)
            s3.metric("Monthly Commitment", _fmt_inr(total_monthly))

            sources = sorted({s["display_source"] for s in sips})
            st.caption(
                "Sources: " + " | ".join(
                    f"{src}: {sum(1 for s in sips if s['display_source'] == src)}"
                    for src in sources
                )
            )

            sip_rows = [{
                "Source": s["display_source"],
                "Scheme": s.get("scheme_name") or "—",
                "Folio": s.get("folio_no") or "—",
                "Amount": round(float(s.get("amount") or 0), 2),
                "Frequency": s.get("frequency_type") or "—",
                "Status": s.get("status") or "—",
                "Regn No": s.get("regn_no") or "—",
            } for s in sips]

            st.dataframe(
                pd.DataFrame(sip_rows),
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Amount": st.column_config.NumberColumn(format="₹ %.2f"),
                },
            )

    # ══════════════════════════════════════════════════════════
    # TAB 3 — TRANSACTIONS
    # ══════════════════════════════════════════════════════════
    with tab_transactions:
        txns = _cached_transactions(client_id)
        if not txns:
            st.info("No transactions found for this client.")
        else:
            fc1, fc2, fc3 = st.columns(3)
            with fc1:
                rta_opts = ["All"] + sorted({t["rta"] for t in txns if t["rta"]})
                rta_filter = st.selectbox("RTA", rta_opts, key="txn_rta_filter")
            with fc2:
                folio_opts = ["All"] + sorted({
                    f"{t['rta']} · {t['folio_no']}" for t in txns
                })
                folio_filter = st.selectbox("Folio", folio_opts, key="txn_folio_filter")
            with fc3:
                scheme_opts = sorted({
                    (t["scheme_name"] or t["product_code"] or "—")
                    for t in txns
                })
                scheme_opts = ["All"] + scheme_opts
                scheme_filter = st.selectbox("Scheme", scheme_opts, key="txn_scheme_filter")

            filtered = txns
            if rta_filter != "All":
                filtered = [t for t in filtered if t["rta"] == rta_filter]
            if folio_filter != "All":
                rta_part, folio_part = folio_filter.split(" · ", 1)
                filtered = [
                    t for t in filtered
                    if t["rta"] == rta_part and t["folio_no"] == folio_part
                ]
            if scheme_filter != "All":
                filtered = [
                    t for t in filtered
                    if (t["scheme_name"] or t["product_code"] or "—") == scheme_filter
                ]

            st.caption(f"{len(filtered)} transaction(s)")

            if filtered:
                txn_rows = [{
                    "Date": _fmt_date(t.get("trade_date")),
                    "RTA": t["rta"],
                    "Folio": t["folio_no"],
                    "Scheme": t["scheme_name"] or t["product_code"] or "—",
                    "ISIN": t["isin"] or "—",
                    "Type": t["txn_type"] or "—",
                    "Trxn No": t["trxn_no"] or "—",
                    "Units": (
                        round(float(t["signed_units"]), 4)
                        if t["signed_units"] is not None else None
                    ),
                    "NAV": (
                        round(float(t["nav"]), 4)
                        if t["nav"] is not None else None
                    ),
                    "Amount": (
                        round(float(t["amount"]), 2)
                        if t["amount"] is not None else None
                    ),
                } for t in filtered]

                st.dataframe(
                    pd.DataFrame(txn_rows),
                    use_container_width=True,
                    hide_index=True,
                    height=min(600, 40 + 35 * len(txn_rows)),
                    column_config={
                        "Units":  st.column_config.NumberColumn(format="%.4f"),
                        "NAV":    st.column_config.NumberColumn(format="%.4f"),
                        "Amount": st.column_config.NumberColumn(format="₹ %.2f"),
                    },
                )


# ══════════════════════════════════════════════════════════════
# PAGE 2 — UPLOAD
# ══════════════════════════════════════════════════════════════
def render_upload_page() -> None:
    st.header("Upload data file")

    st.caption(
        "Drop any supported file here. The importer is auto-detected from "
        "the file's header row. If detection is ambiguous, override it below."
    )

    reports = list_supported_reports()
    grouped: dict[str, list[dict]] = {}
    for r in reports:
        grouped.setdefault(r["group"], []).append(r)

    with st.expander("⚙️ Override detection (optional)", expanded=False):
        cols = st.columns(len(grouped))
        for col, (grp, items) in zip(cols, grouped.items()):
            with col:
                st.markdown(f"**{grp}**")
                for it in items:
                    if st.button(
                        it["label"],
                        key=f"hint_{it['key']}",
                        use_container_width=True,
                    ):
                        st.session_state["report_hint"] = it["key"]
                        st.toast(f"Override set: {it['label']}")

        hint = st.session_state.get("report_hint")
        if hint:
            st.success(f"Override active: `{hint}`")
            if st.button("Clear override", key="clear_hint"):
                st.session_state.pop("report_hint", None)
                st.rerun()
        else:
            st.info("No override — detection will run on the file headers.")

    st.divider()

    uploaded = st.file_uploader(
        "Choose a file",
        type=None,
        key="uploader",
    )

    if uploaded is None:
        return

    try:
        head = uploaded.getvalue()[:2000]
        try:
            head_text = head.decode("utf-8", errors="replace")
        except UnicodeDecodeError:
            head_text = head.decode("latin-1", errors="replace")
        first_lines = "\n".join(
            l for l in head_text.splitlines() if l.strip()
        )[:500]
    except Exception:
        first_lines = "(preview unavailable)"

    st.caption(f"File: `{uploaded.name}` · {uploaded.size:,} bytes")
    with st.expander("Preview (first few lines)", expanded=False):
        st.code(first_lines or "(empty)", language="text")

    hint = st.session_state.get("report_hint")

    if hint:
        detected_label = f"override: `{hint}`"
        can_import = True
    else:
        with tempfile.NamedTemporaryFile(
            delete=False, suffix=Path(uploaded.name).suffix or ".txt"
        ) as tmp:
            tmp.write(uploaded.getvalue())
            tmp_path = tmp.name
        try:
            det = detect_report(tmp_path)
        finally:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass

        if det:
            mod, rep = det
            detected_label = f"`{mod}` · `{rep}`"
            can_import = True
        else:
            detected_label = "❌ not detected — pick an override"
            can_import = False

    st.info(f"**Will import as:** {detected_label}")

    if st.button(
        "⬆️ Import",
        type="primary",
        disabled=not can_import,
        use_container_width=True,
    ):
        with st.spinner(f"Importing {uploaded.name}…"):
            result = upload_bytes(
                uploaded.getvalue(),
                uploaded.name,
                report_hint=hint,
            )

        if result["ok"]:
            st.success(
                f"✓ {result['module']} · {result['report']} — "
                f"**{result['rows']}** rows imported"
            )

            if result.get("errors"):
                st.warning(
                    f"{len(result['errors'])} row(s) failed — "
                    f"first 20 shown below"
                )
                for line in result["errors"][:20]:
                    st.code(line, language="text")

            if result.get("ignored"):
                st.info(
                    "Columns with no table column (ignored): "
                    + ", ".join(result["ignored"])
                )

            st.session_state.pop("report_hint", None)
            st.cache_data.clear()
            st.toast("Import complete — caches cleared. Go to Clients to see changes.")

        else:
            st.error(f"Import failed: {result.get('error_msg', 'unknown')}")


# ══════════════════════════════════════════════════════════════
# PAGE — BROKERAGE (firm-wide)
# ══════════════════════════════════════════════════════════════
def render_brokerage_page() -> None:
    st.header("💼 Brokerage")

    firm = _cached_firm_brokerage_summary()
    if firm["txn_count"] == 0:
        st.info("No brokerage data yet. Upload CAMS WBR77 and KFin MFSD205 files.")
        return

    # ── Firm-wide KPIs ──
    f1, f2, f3, f4 = st.columns(4)
    f1.metric("Total Brokerage", _fmt_inr(firm["total_brokerage"]))
    f2.metric("Transactions", firm["txn_count"])
    f3.metric("Unique Folios", firm["unique_folios"])
    f4.metric("Latest Month", firm["latest_month"] or "—")

    f5, f6, f7 = st.columns(3)
    f5.metric("CAMS Brokerage", _fmt_inr(firm["cams_brokerage"]),
              delta=f"{firm['cams_count']} txns")
    f6.metric("KFIN Brokerage", _fmt_inr(firm["kfin_brokerage"]),
              delta=f"{firm['kfin_count']} txns")
    f7.metric("Months of Data", firm["month_count"])

    st.divider()

    # ── Month filter (applies to detail + top clients) ──
    months = _cached_brokerage_months(None)
    mf1, mf2, mf3 = st.columns([2, 1, 3])
    with mf1:
        month_pick = st.selectbox("Filter by Month", ["All"] + months,
                                  key="brk_page_month")
    month_filter = None if month_pick == "All" else month_pick
    if month_filter:
        with mf2:
            st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
            st.caption(f"Filtered to **{month_filter}**")

    # ── Monthly trend chart ──
    st.markdown("### 📈 Monthly Trend")
    monthly_all = _cached_brokerage_by_month(None)
    if monthly_all:
        df_monthly = pd.DataFrame(monthly_all).sort_values("month")
        st.bar_chart(df_monthly.set_index("month")["brokerage_amount"])

    st.divider()

    # ── Two-column split: RTA + AMC ──
    col1, col2 = st.columns(2)

    with col1:
        st.markdown("### 🏢 RTA Split")
        rta_rows = get_brokerage_by_rta(client_id=None)
        if rta_rows:
            rta_df = pd.DataFrame(rta_rows).sort_values(
                "brokerage_amount", ascending=False)
            rta_df["share_pct"] = (
                rta_df["brokerage_amount"] / rta_df["brokerage_amount"].sum() * 100
            ).round(2)
            st.dataframe(
                rta_df.rename(columns={
                    "rta": "RTA",
                    "brokerage_amount": "Brokerage",
                    "txn_count": "Txns",
                    "share_pct": "Share %",
                }),
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Brokerage": st.column_config.NumberColumn(format="₹ %.2f"),
                    "Share %":   st.column_config.NumberColumn(format="%.2f%%"),
                },
            )

    with col2:
        st.markdown("### 🏦 Top AMCs")
        amc_rows = get_brokerage_by_amc(client_id=None, top=15)
        if amc_rows:
            amc_df = pd.DataFrame(amc_rows).rename(columns={
                "rta": "RTA",
                "amc_code": "AMC Code",
                "brokerage_amount": "Brokerage",
                "txn_count": "Txns",
            })
            st.dataframe(
                amc_df,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Brokerage": st.column_config.NumberColumn(format="₹ %.2f"),
                },
            )

    # ══════════════════════════════════════════════════════════
    # MANUAL BROKERAGE RECEIPTS — reconciliation ledger
    # ══════════════════════════════════════════════════════════
    st.divider()
    st.markdown("### 📝 Manual Brokerage Receipts")
    st.caption(
        "Record brokerage you've received from AMCs. Compare against "
        "calculated brokerage (WBR77 / MFSD205) to reconcile."
    )

    # ── Form to add/update a receipt ──
    with st.expander("➕ Record a Receipt", expanded=False):
        with st.form("brokerage_receipt_form", clear_on_submit=True):
            rc1, rc2, rc3 = st.columns(3)
            with rc1:
                r_month = st.selectbox(
                    "Month", months,
                    key="brk_receipt_month",
                )
                r_rta = st.selectbox(
                    "RTA", ["CAMS", "KFIN"],
                    key="brk_receipt_rta",
                )
            with rc2:
                r_amc = st.text_input(
                    "AMC Code", placeholder="e.g. G, H, 105",
                    key="brk_receipt_amc",
                )
                r_amount = st.number_input(
                    "Amount Received (₹)",
                    min_value=0.0, step=100.0,
                    format="%.2f",
                    key="brk_receipt_amount",
                )
            with rc3:
                r_date = st.date_input(
                    "Received Date",
                    key="brk_receipt_date",
                )
                r_ref = st.text_input(
                    "Reference (UTR / Cheque / Statement ID)",
                    key="brk_receipt_ref",
                )
            r_notes = st.text_input("Notes (optional)", key="brk_receipt_notes")

            if st.form_submit_button("💾 Save Receipt", type="primary"):
                if not r_amc.strip():
                    st.error("AMC Code is required.")
                elif r_amount <= 0:
                    st.error("Amount must be positive.")
                else:
                    upsert_receipt(
                        rta=r_rta,
                        amc_code=r_amc.strip(),
                        month_key=r_month,
                        amount=r_amount,
                        received_date=r_date.strftime("%Y-%m-%d") if r_date else None,
                        reference=r_ref,
                        notes=r_notes,
                    )
                    st.success(f"Recorded ₹{r_amount:,.2f} for {r_rta} / {r_amc} / {r_month}")
                    st.cache_data.clear()
                    st.rerun()

    # ── All receipts table ──
    all_receipts = _cached_receipts(None)
    if not all_receipts:
        st.info("No receipts recorded yet. Use the form above to add one.")
    else:
        with st.expander(f"📋 All Receipts ({len(all_receipts)})", expanded=False):
            rec_df = pd.DataFrame([{
                "Month":         r["month_key"],
                "RTA":           r["rta"],
                "AMC Code":      r["amc_code"],
                "Amount":        round(float(r["amount"]), 2),
                "Received Date": r.get("received_date") or "—",
                "Reference":     r.get("reference") or "—",
                "Notes":         r.get("notes") or "—",
            } for r in all_receipts])

            st.dataframe(
                rec_df,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Amount": st.column_config.NumberColumn(format="₹ %.2f"),
                },
            )

            # Delete option
            del_opts = {f"#{r['id']} — {r['month_key']} {r['rta']} {r['amc_code']} "
                        f"(₹{float(r['amount']):,.2f})": r["id"]
                        for r in all_receipts}
            del_sel = st.selectbox(
                "Delete a receipt",
                ["—"] + list(del_opts.keys()),
                key="brk_receipt_del_sel",
            )
            if del_sel != "—" and st.button("🗑️ Delete", key="brk_receipt_del_btn"):
                delete_receipt(del_opts[del_sel])
                st.success("Deleted.")
                st.cache_data.clear()
                st.rerun()

    # ── Reconciliation for a month ──
    st.markdown("#### 🔍 Reconciliation by Month")
    recon_month = st.selectbox(
        "Select Month to reconcile",
        months,
        key="brk_recon_month",
    )

    recon_rows = _cached_receipts_reconciliation(recon_month)

    if not recon_rows:
        st.info(f"No calculated or received brokerage for {recon_month}.")
    else:
        total_calc = sum(r["Calculated"] or 0 for r in recon_rows)
        total_recv = sum(r["Received"] or 0 for r in recon_rows
                         if r["Received"] is not None)
        total_diff = total_recv - total_calc

        matched = sum(1 for r in recon_rows if r["Status"] == "matched")
        pending = sum(1 for r in recon_rows if r["Status"] == "pending")
        mismatched = sum(1 for r in recon_rows
                        if r["Status"] in ("under", "over"))

        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Calculated", _fmt_inr(total_calc))
        k2.metric("Received", _fmt_inr(total_recv))
        k3.metric("Difference", _fmt_inr(total_diff),
                  delta_color="normal" if total_diff >= 0 else "inverse")
        k4.metric("Status",
                  f"{matched} ✓ · {mismatched} ⚠ · {pending} ⏳")

        st.dataframe(
            pd.DataFrame(recon_rows),
            use_container_width=True,
            hide_index=True,
            column_config={
                "Calculated": st.column_config.NumberColumn(format="₹ %.2f"),
                "Received":   st.column_config.NumberColumn(format="₹ %.2f"),
                "Diff":       st.column_config.NumberColumn(format="₹ %.2f"),
            },
        )

        # Colour-coded hint
        if mismatched:
            st.warning(
                f"⚠️ {mismatched} AMC(s) have a mismatch between calculated "
                f"and received. Review 'under'/'over' status rows above."
            )
        if pending:
            st.info(
                f"⏳ {pending} AMC(s) haven't had a receipt recorded yet for "
                f"{recon_month}."
            )
    client_rows = get_brokerage_by_client(top=20, month=month_filter)
    if client_rows:
        client_df = pd.DataFrame(client_rows).rename(columns={
            "investor_name": "Investor",
            "folio_no": "Folio",
            "brokerage_amount": "Brokerage",
            "txn_count": "Txns",
        })
        st.dataframe(
            client_df,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Brokerage": st.column_config.NumberColumn(format="₹ %.2f"),
            },
        )

    st.divider()

    # ── Transaction detail ──
    st.markdown("### 📜 All Transactions")

    detail = _cached_firm_brokerage(month_filter)
    if not detail:
        st.info(f"No brokerage transactions for {month_filter or 'any month'}.")
        return

    fc1, fc2, fc3 = st.columns(3)
    with fc1:
        rta_opts = ["All"] + sorted({r["rta"] for r in detail})
        rta_pick = st.selectbox("RTA", rta_opts, key="brk_page_rta")
    with fc2:
        investor_opts = sorted({r.get("investor_name") or "Unknown"
                                for r in detail})
        inv_pick = st.selectbox("Investor",
                                ["All"] + investor_opts,
                                key="brk_page_inv")
    with fc3:
        amc_opts = ["All"] + sorted({r.get("amc_code") or "Unknown"
                                     for r in detail})
        amc_pick = st.selectbox("AMC Code", amc_opts, key="brk_page_amc")

    filtered = detail
    if rta_pick != "All":
        filtered = [r for r in filtered if r["rta"] == rta_pick]
    if inv_pick != "All":
        filtered = [r for r in filtered
                    if (r.get("investor_name") or "Unknown") == inv_pick]
    if amc_pick != "All":
        filtered = [r for r in filtered
                    if (r.get("amc_code") or "Unknown") == amc_pick]

    st.caption(f"{len(filtered)} transaction(s)")

    if filtered:
        detail_rows = [{
            "Date": _fmt_date(r.get("proc_date")),
            "RTA": r["rta"],
            "Folio": r["folio_no"],
            "Investor": r.get("investor_name") or "—",
            "AMC": r.get("amc_code") or "—",
            "Scheme": r["scheme_name"] or r["scheme_code"],
            "Txn No": r.get("txn_no") or "—",
            "Txn Amount": round(float(r.get("txn_amount") or 0), 2),
            "Brokerage %": round(float(r.get("brokerage_pct") or 0), 4),
            "Brokerage": round(float(r.get("brokerage_amount") or 0), 2),
            "Type": r.get("brokerage_type") or "—",
            "Sub-Broker": r.get("sub_broker") or "—",
        } for r in filtered]

        st.dataframe(
            pd.DataFrame(detail_rows),
            use_container_width=True,
            hide_index=True,
            height=min(600, 40 + 35 * len(detail_rows)),
            column_config={
                "Txn Amount":  st.column_config.NumberColumn(format="₹ %.2f"),
                "Brokerage %": st.column_config.NumberColumn(format="%.4f"),
                "Brokerage":   st.column_config.NumberColumn(format="₹ %.2f"),
            },
        )

        csv = pd.DataFrame(detail_rows).to_csv(index=False).encode("utf-8")
        st.download_button(
            "⬇️ Download Brokerage (CSV)",
            csv,
            f"brokerage_{month_filter or 'all'}.csv",
            "text/csv",
            key=f"brk_page_dl_{month_filter or 'all'}",
        )

    # ══════════════════════════════════════════════════════════
    # SUB-BROKERS — management + sharing report
    # ══════════════════════════════════════════════════════════
    ensure_sub_broker_tables()

    st.divider()
    st.markdown("### 🏷️ Sub-Brokers")
    st.caption(
        "Create sub-brokers, set their sharing %, assign clients, and view "
        "the brokerage share owed each month/year."
    )

    # ── Create ──
    with st.expander("➕ Create Sub-Broker", expanded=False):
        with st.form("create_sb_form", clear_on_submit=True):
            c1, c2 = st.columns(2)
            with c1:
                sb_name = st.text_input("Name *", key="sb_new_name")
                sb_email = st.text_input("Email", key="sb_new_email")
                sb_phone = st.text_input("Phone", key="sb_new_phone")
            with c2:
                sb_pct = st.number_input(
                    "Sharing % *", 0.0, 100.0, 50.0, 1.0,
                    key="sb_new_pct",
                    help="Percent of brokerage on this sub-broker's clients "
                         "that goes to them",
                )
                sb_notes = st.text_input("Notes", key="sb_new_notes")

            if st.form_submit_button("Create Sub-Broker", type="primary"):
                if not sb_name.strip():
                    st.error("Name is required.")
                else:
                    create_sub_broker(sb_name, sb_email, sb_phone, sb_pct, sb_notes)
                    st.success(f"Created: {sb_name}")
                    st.cache_data.clear()
                    st.rerun()

    sbs = _cached_sub_brokers()
    if not sbs:
        st.info("No sub-brokers yet. Create one above.")
    else:
        # ── List ──
        st.dataframe(
            pd.DataFrame([{
                "ID":             s["id"],
                "Name":           s["name"],
                "Email":          s["email"] or "—",
                "Phone":          s["phone"] or "—",
                "Sharing %":      float(s["sharing_pct"]),
                "Clients":        s["client_count"],
                "Active":         "✅" if s["is_active"] else "❌",
                "Notes":          s["notes"] or "—",
            } for s in sbs]),
            use_container_width=True,
            hide_index=True,
            column_config={
                "Sharing %": st.column_config.NumberColumn(format="%.2f%%"),
            },
        )

        # ── Client assignment ──
        st.markdown("#### 🎯 Client Assignment")
        sb_opts = {f"{s['name']} ({float(s['sharing_pct']):.0f}% · {s['client_count']} clients)": s["id"]
                   for s in sbs}
        sel_label = st.selectbox("Select Sub-Broker", list(sb_opts.keys()),
                                 key="sb_assign_sel")
        sel_sb_id = sb_opts[sel_label]

        assigned = _cached_sub_broker_clients(sel_sb_id)

        ac1, ac2 = st.columns([3, 2])
        with ac1:
            st.markdown(f"**Assigned clients ({len(assigned)})**")
            if assigned:
                st.dataframe(
                    pd.DataFrame([{
                        "client_id": c["client_id"],
                        "Name":      c["name"],
                        "PAN":       c["pan"] or c["guardian_pan"] or "—",
                    } for c in assigned]),
                    use_container_width=True, hide_index=True,
                )
            else:
                st.caption("No clients assigned yet.")

        with ac2:
            st.markdown("**Add clients**")
            all_clients = _cached_list_clients("")  # search=""
            assigned_ids = {c["client_id"] for c in assigned}
            addable = [c for c in all_clients if c["client_id"] not in assigned_ids]
            add_opts = {
                f"{c['name']}  ({c['pan'] or c['guardian_pan'] or 'no PAN'})  ·  id={c['client_id']}": c["client_id"]
                for c in addable
            }
            picked = st.multiselect(
                "Select clients",
                list(add_opts.keys()),
                key=f"sb_add_ms_{sel_sb_id}",
            )
            if st.button("➕ Assign", key=f"sb_assign_btn_{sel_sb_id}",
                         type="primary"):
                cids = [add_opts[p] for p in picked]
                if cids:
                    assign_clients(sel_sb_id, cids)
                    st.success(f"Assigned {len(cids)} client(s).")
                    st.cache_data.clear()
                    st.rerun()
                else:
                    st.warning("Select at least one client.")

        # ── Edit / delete ──
        st.markdown("#### ⚙️ Edit or Delete")
        edit_label = st.selectbox("Select Sub-Broker to edit",
                                  list(sb_opts.keys()), key="sb_edit_sel")
        edit_sb_id = sb_opts[edit_label]
        edit_row = next(s for s in sbs if s["id"] == edit_sb_id)

        with st.form(f"edit_sb_{edit_sb_id}"):
            ec1, ec2 = st.columns(2)
            with ec1:
                new_name  = st.text_input("Name", value=edit_row["name"])
                new_email = st.text_input("Email", value=edit_row["email"] or "")
                new_phone = st.text_input("Phone", value=edit_row["phone"] or "")
            with ec2:
                new_pct = st.number_input(
                    "Sharing %", 0.0, 100.0,
                    float(edit_row["sharing_pct"]), 1.0,
                )
                new_active = st.checkbox("Active", value=bool(edit_row["is_active"]))
                new_notes  = st.text_input("Notes", value=edit_row["notes"] or "")
            if st.form_submit_button("💾 Save Changes", type="primary"):
                update_sub_broker(
                    edit_sb_id,
                    name=new_name, email=new_email, phone=new_phone,
                    sharing_pct=new_pct,
                    is_active=1 if new_active else 0,
                    notes=new_notes,
                )
                st.success("Updated.")
                st.cache_data.clear()
                st.rerun()

        if st.button("🗑️ Delete Sub-Broker", key=f"del_sb_{edit_sb_id}"):
            delete_sub_broker(edit_sb_id)
            st.success("Deleted.")
            st.cache_data.clear()
            st.rerun()

        # ── Remove a client from current selection ──
        if assigned:
            st.markdown("**Remove a client assignment**")
            rem_opts = {
                f"{c['name']}  (id={c['client_id']})": c["client_id"]
                for c in assigned
            }
            rem_pick = st.selectbox(
                "Client to unassign",
                list(rem_opts.keys()),
                key=f"sb_unassign_sel_{sel_sb_id}",
            )
            if st.button("Remove", key=f"sb_unassign_btn_{sel_sb_id}"):
                unassign_client(sel_sb_id, rem_opts[rem_pick])
                st.success("Removed.")
                st.cache_data.clear()
                st.rerun()

    # ══════════════════════════════════════════════════════════
    # SUB-BROKER SHARING REPORT
    # ══════════════════════════════════════════════════════════
    st.divider()
    st.markdown("### 💹 Sub-Broker Sharing Report")
    st.caption(
        "Brokerage generated on assigned clients, split by each sub-broker's "
        "sharing %. Record transfers here."
    )

    sbs = _cached_sub_brokers()
    if not sbs:
        st.info("Create sub-brokers and assign clients first.")
    else:
        # Period picker
        months = _cached_brokerage_months(None)
        if not months:
            st.info("No brokerage data yet.")
        else:
            pc1, pc2 = st.columns([1, 2])
            with pc1:
                period_type = st.radio(
                    "Period",
                    ["Monthly", "Yearly"],
                    horizontal=True,
                    key="sb_period_type",
                )
            period_type_key = "month" if period_type == "Monthly" else "year"

            years = sorted({m[:4] for m in months if m}, reverse=True)
            with pc2:
                if period_type_key == "month":
                    period_key = st.selectbox("Month", months, key="sb_month_pick")
                else:
                    period_key = st.selectbox("Year", years, key="sb_year_pick")

            period_label = (
                period_key if period_type_key == "month"
                else f"Year {period_key}"
            )

            # Compute summary
            summary_rows = _cached_sharing_summary(period_type_key, period_key)

            if not summary_rows:
                st.info(f"No assigned-client brokerage for {period_label}.")
            else:
                total_sb_share = sum(r["sub_broker_share"] for r in summary_rows)
                total_my_share = sum(r["my_share"] for r in summary_rows)
                total_brok     = sum(r["total_brokerage"] for r in summary_rows)
                unassigned     = get_total_unassigned_brokerage(
                    period_type_key, period_key
                )

                kc1, kc2, kc3, kc4 = st.columns(4)
                kc1.metric("Total Brokerage (assigned)",
                           _fmt_inr(total_brok))
                kc2.metric("Sub-Brokers' Share", _fmt_inr(total_sb_share))
                kc3.metric("Your Share", _fmt_inr(total_my_share))
                kc4.metric("Unassigned", _fmt_inr(unassigned),
                           help="Brokerage from clients not assigned to any sub-broker")

                # Load payouts for this period to show transfer status
                payouts_period = _cached_payouts(
                    sb_id=None,
                    period_type=period_type_key,
                    period_key=period_key,
                )
                payout_map = {p["sub_broker_id"]: p for p in payouts_period}

                # Summary table
                display_rows = []
                for r in summary_rows:
                    pay = payout_map.get(r["sub_broker_id"], {})
                    transferred = float(pay.get("transferred_amount") or 0)
                    display_rows.append({
                        "Sub-Broker":       r["name"],
                        "Sharing %":        r["sharing_pct"],
                        "Clients":          r["clients"],
                        "Transactions":     r["txn_count"],
                        "Total Brokerage":  r["total_brokerage"],
                        "Sub-Broker Share": r["sub_broker_share"],
                        "My Share":         r["my_share"],
                        "Transferred":      transferred,
                        "Status":           (pay.get("status") or "pending").upper(),
                        "Transfer Date":    pay.get("transfer_date") or "—",
                    })

                st.dataframe(
                    pd.DataFrame(display_rows),
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Sharing %":        st.column_config.NumberColumn(format="%.2f%%"),
                        "Total Brokerage":  st.column_config.NumberColumn(format="₹ %.2f"),
                        "Sub-Broker Share": st.column_config.NumberColumn(format="₹ %.2f"),
                        "My Share":         st.column_config.NumberColumn(format="₹ %.2f"),
                        "Transferred":      st.column_config.NumberColumn(format="₹ %.2f"),
                    },
                )

                # ── Record transfer ──
                st.markdown("#### 💸 Record / Update Transfer")

                sb_pick_opts = {
                    f"{r['name']}  (share: ₹{r['sub_broker_share']:,.2f})": r["sub_broker_id"]
                    for r in summary_rows
                }
                pick_label = st.selectbox("Sub-Broker to record transfer for",
                                          list(sb_pick_opts.keys()),
                                          key="sb_transfer_pick")
                pick_sb_id = sb_pick_opts[pick_label]
                pick_row = next(r for r in summary_rows
                                if r["sub_broker_id"] == pick_sb_id)
                current_pay = payout_map.get(pick_sb_id, {})

                with st.form(f"transfer_form_{pick_sb_id}_{period_key}"):
                    tf1, tf2 = st.columns(2)
                    with tf1:
                        t_amt = st.number_input(
                            "Amount Transferred (₹)",
                            min_value=0.0,
                            value=float(current_pay.get("transferred_amount") or 0),
                            step=100.0,
                        )
                        t_date = st.date_input(
                            "Transfer Date",
                            value=(
                                __import__("datetime").datetime.strptime(
                                    current_pay["transfer_date"], "%Y-%m-%d"
                                ).date()
                                if current_pay.get("transfer_date")
                                else __import__("datetime").date.today()
                            ),
                        )
                    with tf2:
                        t_ref = st.text_input(
                            "Reference (UTR / Cheque / Note)",
                            value=current_pay.get("transfer_reference") or "",
                        )
                        t_notes = st.text_input(
                            "Notes",
                            value=current_pay.get("transfer_notes") or "",
                        )
                    if st.form_submit_button("💾 Save Transfer",
                                             type="primary"):
                        record_payout(
                            sb_id=pick_sb_id,
                            period_type=period_type_key,
                            period_key=period_key,
                            brokerage_generated=float(pick_row["total_brokerage"]),
                            share_amount=float(pick_row["sub_broker_share"]),
                            transferred_amount=t_amt,
                            transfer_date=t_date.strftime("%Y-%m-%d"),
                            transfer_reference=t_ref,
                            transfer_notes=t_notes,
                        )
                        st.success("Transfer recorded.")
                        st.cache_data.clear()
                        st.rerun()

                # ── Client-level detail ──
                st.markdown("#### 🔍 Client-level Detail")
                detail_sb_opts = {
                    r["name"]: r["sub_broker_id"] for r in summary_rows
                }
                det_sb_name = st.selectbox("Sub-Broker",
                                            list(detail_sb_opts.keys()),
                                            key="sb_detail_pick")
                det_sb_id = detail_sb_opts[det_sb_name]

                detail = _cached_sharing_detail(det_sb_id, period_type_key,
                                                 period_key)
                if detail:
                    st.dataframe(
                        pd.DataFrame([{
                            "Client Code":  r["client_id"],
                            "Client Name":  r["client_name"],
                            "PAN":          r["pan"],
                            "Txns":         r["txn_count"],
                            "Brokerage":    r["brokerage"],
                            "Sub-Broker Share": r["sub_broker_share"],
                            "My Share":     r["my_share"],
                        } for r in detail]),
                        use_container_width=True,
                        hide_index=True,
                        column_config={
                            "Brokerage":        st.column_config.NumberColumn(format="₹ %.2f"),
                            "Sub-Broker Share": st.column_config.NumberColumn(format="₹ %.2f"),
                            "My Share":         st.column_config.NumberColumn(format="₹ %.2f"),
                        },
                    )
                else:
                    st.info(f"No client brokerage for {det_sb_name} in {period_label}.")

                # ── Transfer history ──
                st.markdown("#### 📜 Transfer History")
                all_payouts = _cached_payouts()
                if not all_payouts:
                    st.info("No transfers recorded yet.")
                else:
                    st.dataframe(
                        pd.DataFrame([{
                            "Sub-Broker":   p["sub_broker_name"],
                            "Period Type":  p["period_type"],
                            "Period":       p["period_key"],
                            "Brokerage":    float(p["brokerage_generated"]),
                            "Share":        float(p["share_amount"]),
                            "Transferred":  float(p["transferred_amount"]),
                            "Status":       (p["status"] or "pending").upper(),
                            "Date":         p["transfer_date"] or "—",
                            "Reference":    p["transfer_reference"] or "—",
                            "Notes":        p["transfer_notes"] or "—",
                        } for p in all_payouts]),
                        use_container_width=True,
                        hide_index=True,
                        column_config={
                            "Brokerage":   st.column_config.NumberColumn(format="₹ %.2f"),
                            "Share":       st.column_config.NumberColumn(format="₹ %.2f"),
                            "Transferred": st.column_config.NumberColumn(format="₹ %.2f"),
                        },
                    )

                    del_opts = {
                        f"#{p['id']} — {p['sub_broker_name']} {p['period_key']} "
                        f"(₹{float(p['share_amount']):,.2f})": p["id"]
                        for p in all_payouts
                    }
                    del_pick = st.selectbox("Delete a transfer record",
                                            ["—"] + list(del_opts.keys()),
                                            key="sb_del_payout_sel")
                    if del_pick != "—" and st.button("🗑️ Delete",
                                                     key="sb_del_payout_btn"):
                        delete_payout(del_opts[del_pick])
                        st.success("Deleted.")
                        st.cache_data.clear()
                        st.rerun()

# ══════════════════════════════════════════════════════════════
# ROUTING
# ══════════════════════════════════════════════════════════════
if page == "Clients":
    render_clients_page()
elif page == "Brokerage":
    render_brokerage_page()
else:
    render_upload_page()