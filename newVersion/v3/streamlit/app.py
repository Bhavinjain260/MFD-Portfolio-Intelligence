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

from capital_gain_service import available_financial_years, get_capital_gains_view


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
        ["Clients", "Upload"],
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
    tab_portfolio, tab_cg, tab_sips, tab_transactions = st.tabs(
        ["📈 Portfolio & AUM", "💰 Capital Gains", "🔄 Active SIPs", "📜 Transactions"]
    )
    with tab_cg:
        render_capital_gains(client_id)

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
# ROUTING
# ══════════════════════════════════════════════════════════════
if page == "Clients":
    render_clients_page()
else:
    render_upload_page()