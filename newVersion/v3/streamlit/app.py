"""
app.py — MFD Portfolio Intelligence (fresh rebuild)

Two tabs:
  1. Clients  — search, browse, view all folios for a client (CAMS + KFIN)
  2. Upload   — file uploader that auto-detects the report type and
                dispatches to import_bse / import_cams / import_kfin / import_nav

Depends on:
  • client_service.py   (pure Python — no Streamlit)
  • import_service.py   (pure Python — no Streamlit)
  • DATABASE_URL env var

Run:
    export DATABASE_URL="postgresql://user@localhost/mfd"
    streamlit run app.py
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
from pathlib import Path

# Third-party imports FIRST — before adding v3/streamlit's parent to sys.path,
# so a folder named "streamlit/" under the project root cannot shadow the
# installed streamlit package.
import pandas as pd
import streamlit as st

# ══════════════════════════════════════════════════════════════
# PATH BOOTSTRAP — must run before local imports
# ══════════════════════════════════════════════════════════════
_PROJECT_ROOT = Path(__file__).resolve().parent.parent      # .../v3
_COMMON_DIR   = _PROJECT_ROOT / "common"

for _p in (str(_COMMON_DIR), str(_PROJECT_ROOT)):
    if _p not in sys.path:
        sys.path.append(_p)      # append, not insert(0) — safer on name collision

# Ensure import_nav writes/reads nav_data under v3/, regardless of CWD
os.environ.setdefault("NAV_TEXT_DIR", str(_PROJECT_ROOT / "nav_data"))

# Local service imports — now resolvable
from client_service import (
    list_clients,
    get_client,
    get_client_folios,
    get_client_summary,
)
from import_service import (
    upload_bytes,
    detect_report,
    list_supported_reports,
    relink_all,
)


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

# ── Startup guard — fail early if DATABASE_URL is missing ─────
if not os.environ.get("DATABASE_URL"):
    st.error(
        "**DATABASE_URL is not set.**  \n"
        "Set it before running the app:  \n"
        "`export DATABASE_URL=\"postgresql://user@localhost/mfd\"`"
    )
    st.stop()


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


# ══════════════════════════════════════════════════════════════
# TAB 1 — CLIENTS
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

    df = pd.DataFrame(rows)
    st.dataframe(
        df,
        use_container_width=True,
        hide_index=True,
        height=min(400, 40 + 35 * len(df)),
    )

    st.divider()

    # ── Client detail ────────────────────────────────────────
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

    # ── Identity card ────────────────────────────────────────
    id_cols = st.columns(4)
    id_cols[0].markdown(f"**Name**  \n{selected['name']}")
    id_cols[1].markdown(f"**PAN**  \n`{selected['pan'] or '—'}`")
    id_cols[2].markdown(f"**Guardian PAN**  \n`{selected['guardian_pan'] or '—'}`")
    id_cols[3].markdown(f"**client_id**  \n`{selected['client_id']}`")

    # ── Folios ───────────────────────────────────────────────
    folios = _cached_folios(selected["client_id"])

    if not folios:
        st.info("This client has no folios yet.")
        return

    cams_folios = [f for f in folios if f["rta"] == "CAMS"]
    kfin_folios = [f for f in folios if f["rta"] == "KFIN"]

    st.markdown("#### Folios")

    f1, f2, f3 = st.columns(3)
    f1.metric("CAMS folios", len(cams_folios))
    f2.metric("KFIN folios", len(kfin_folios))
    f3.metric("Total", len(folios))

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

    tab_cams, tab_kfin = st.tabs([
        f"CAMS ({len(cams_folios)})",
        f"KFIN ({len(kfin_folios)})",
    ])

    with tab_cams:
        if cams_folios:
            st.dataframe(
                _folio_table(cams_folios),
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("No CAMS folios.")

    with tab_kfin:
        if kfin_folios:
            st.dataframe(
                _folio_table(kfin_folios),
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("No KFIN folios.")


# ══════════════════════════════════════════════════════════════
# TAB 2 — UPLOAD
# ══════════════════════════════════════════════════════════════
def render_upload_page() -> None:
    st.header("Upload data file")

    st.caption(
        "Drop any supported file here. The importer is auto-detected from "
        "the file's header row. If detection is ambiguous, override it below."
    )

    # ── Report type override ─────────────────────────────────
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

    # ── File uploader ────────────────────────────────────────
    uploaded = st.file_uploader(
        "Choose a file",
        type=None,          # accept any — importer detects by content
        key="uploader",
    )

    if uploaded is None:
        return

    # ── Preview ──────────────────────────────────────────────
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

    # ── Detect report ────────────────────────────────────────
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

    # ── Import button ────────────────────────────────────────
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

            # Clear override + caches so the Clients page reflects new data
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