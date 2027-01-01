# """
# Pure-Python client query service.
#
# Functions:
#   list_clients(search=None)       → one row per unique client with source badges
#   get_client(client_id=None, ...) → resolve one client by any identifier
#   get_client_folios(client_id)    → all folios (CAMS + KFIN) for a client
#   get_client_summary()            → dashboard counts
#
# Dedup is already done at import time — clients.client_key is UNIQUE
# and keyed on PAN (adults) or guardian_pan+name (minors). Same person
# from BSE / CAMS / KFIN resolves to one client_id.
# """
# from __future__ import annotations
#
# import os
# from typing import Optional
#
# import psycopg
# from psycopg.rows import dict_row
#
#
# def _conn():
#     return psycopg.connect(os.environ["DATABASE_URL"])
#
#
# # ══════════════════════════════════════════════════════════════
# # LIST
# # ══════════════════════════════════════════════════════════════
# def list_clients(search: Optional[str] = None, limit: int = 500) -> list[dict]:
#     """
#     Return one row per unique client with source-coverage flags.
#
#     Source signals:
#       in_bse   — client has a row in client_uccs (from BSE client master)
#       in_cams  — client has folios with rta='CAMS'
#       in_kfin  — client has folios with rta='KFIN'
#
#     `search` matches (case-insensitive):
#       - name substring
#       - exact PAN
#       - exact guardian PAN
#       - exact UCC
#     """
#     sql = """
#         WITH stats AS (
#             SELECT
#                 c.client_id, c.name, c.pan, c.guardian_pan, c.client_key,
#                 (SELECT count(*) FROM client_uccs cu
#                  WHERE cu.client_id = c.client_id) AS bse_uccs,
#                 (SELECT count(*) FROM folios f
#                  WHERE f.client_id = c.client_id AND f.rta = 'CAMS') AS cams_folios,
#                 (SELECT count(*) FROM folios f
#                  WHERE f.client_id = c.client_id AND f.rta = 'KFIN') AS kfin_folios,
#                 (SELECT count(*) FROM folios f
#                  WHERE f.client_id = c.client_id) AS total_folios,
#                 (SELECT count(*) FROM transactions t
#                  JOIN folios f ON f.folio_id = t.folio_id
#                  WHERE f.client_id = c.client_id) AS total_txns
#             FROM clients c
#         )
#         SELECT
#             client_id, name, pan, guardian_pan, client_key,
#             bse_uccs, cams_folios, kfin_folios, total_folios, total_txns,
#             (bse_uccs > 0)     AS in_bse,
#             (cams_folios > 0)  AS in_cams,
#             (kfin_folios > 0)  AS in_kfin,
#             ((bse_uccs > 0)::int + (cams_folios > 0)::int
#               + (kfin_folios > 0)::int) AS source_count
#         FROM stats
#     """
#     params: list = []
#     if search and search.strip():
#         s = search.strip()
#         like = f"%{s}%"
#         sql += """
#             WHERE UPPER(name) LIKE UPPER(%s)
#                OR UPPER(COALESCE(pan, '')) = UPPER(%s)
#                OR UPPER(COALESCE(guardian_pan, '')) = UPPER(%s)
#                OR client_id IN (
#                    SELECT cu.client_id FROM client_uccs cu
#                    WHERE UPPER(cu.ucc) = UPPER(%s)
#                )
#         """
#         params = [like, s, s, s]
#     sql += " ORDER BY source_count DESC, total_folios DESC, name LIMIT %s"
#     params.append(limit)
#
#     with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
#         cur.execute(sql, params)
#         return cur.fetchall()
#
#
# # ══════════════════════════════════════════════════════════════
# # RESOLVE ONE CLIENT
# # ══════════════════════════════════════════════════════════════
# def get_client(client_id: Optional[int] = None,
#                pan: Optional[str] = None,
#                ucc: Optional[str] = None,
#                name: Optional[str] = None) -> Optional[dict]:
#     """
#     Resolve one client by any identifier.
#     Precedence: client_id > pan > ucc > name.
#     Returns dict {client_id, name, pan, guardian_pan, client_key} or None.
#     """
#     with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
#         if client_id is not None:
#             cur.execute("""
#                 SELECT client_id, name, pan, guardian_pan, client_key
#                 FROM clients WHERE client_id = %s
#             """, (client_id,))
#         elif pan and pan.strip():
#             cur.execute("""
#                 SELECT client_id, name, pan, guardian_pan, client_key
#                 FROM clients WHERE UPPER(COALESCE(pan, '')) = UPPER(%s)
#                 LIMIT 1
#             """, (pan.strip(),))
#         elif ucc and ucc.strip():
#             cur.execute("""
#                 SELECT c.client_id, c.name, c.pan, c.guardian_pan, c.client_key
#                 FROM client_uccs cu
#                 JOIN clients c ON c.client_id = cu.client_id
#                 WHERE UPPER(cu.ucc) = UPPER(%s)
#                 LIMIT 1
#             """, (ucc.strip(),))
#         elif name and name.strip():
#             cur.execute("""
#                 SELECT client_id, name, pan, guardian_pan, client_key
#                 FROM clients WHERE UPPER(name) LIKE UPPER(%s)
#                 ORDER BY client_id LIMIT 1
#             """, (f"%{name.strip()}%",))
#         else:
#             return None
#         return cur.fetchone()
#
#
# # ══════════════════════════════════════════════════════════════
# # FOLIOS FOR A CLIENT
# # ══════════════════════════════════════════════════════════════
# def get_client_folios(client_id: Optional[int] = None,
#                      pan: Optional[str] = None,
#                      ucc: Optional[str] = None,
#                      name: Optional[str] = None) -> list[dict]:
#     """
#     Return all folios (CAMS + KFIN) for a client.
#
#     Usually you'll pass `client_id` (from a list_clients row).
#     pan/ucc/name are convenience fallbacks that resolve via get_client().
#
#     Each row: {folio_id, rta, amc_code, folio_no, txn_count, scheme_count}.
#     """
#     if client_id is None:
#         c = get_client(pan=pan, ucc=ucc, name=name)
#         if not c:
#             return []
#         client_id = c["client_id"]
#
#     with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
#         cur.execute("""
#             SELECT
#                 f.folio_id, f.rta, f.amc_code, f.folio_no,
#                 (SELECT count(*) FROM transactions t
#                  WHERE t.folio_id = f.folio_id) AS txn_count,
#                 (SELECT count(DISTINCT t.scheme_id) FROM transactions t
#                  WHERE t.folio_id = f.folio_id AND t.scheme_id IS NOT NULL) AS scheme_count
#             FROM folios f
#             WHERE f.client_id = %s
#             ORDER BY f.rta, f.amc_code, f.folio_no
#         """, (client_id,))
#         return cur.fetchall()
#
#
# # ══════════════════════════════════════════════════════════════
# # SUMMARY — header of the client list page
# # ══════════════════════════════════════════════════════════════
# def get_client_summary() -> dict:
#     with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
#         cur.execute("""
#             SELECT
#                 (SELECT count(*) FROM clients) AS total_clients,
#                 (SELECT count(DISTINCT client_id) FROM client_uccs) AS clients_in_bse,
#                 (SELECT count(DISTINCT client_id) FROM folios
#                  WHERE rta = 'CAMS' AND client_id IS NOT NULL) AS clients_in_cams,
#                 (SELECT count(DISTINCT client_id) FROM folios
#                  WHERE rta = 'KFIN' AND client_id IS NOT NULL) AS clients_in_kfin,
#                 (SELECT count(*) FROM clients c
#                  WHERE NOT EXISTS (SELECT 1 FROM folios f
#                                    WHERE f.client_id = c.client_id)) AS clients_no_folios
#         """)
#         return cur.fetchone()



"""
Pure-Python client query service.

Depends on:
  • PostgreSQL via DATABASE_URL env var
  • common/xirr_service.py (for scheme/client XIRR)

Views created by ensure_holdings_views():
  v_transactions_signed     — signed units (+purchase / -redemption)
  v_holdings_by_folio_scheme — holdings per (folio, scheme) with latest NAV
  v_client_holdings          — holdings per (client, scheme) aggregated
"""
from __future__ import annotations

import os
from datetime import date
from typing import Optional

import psycopg
from psycopg.rows import dict_row


def _conn():
    return psycopg.connect(os.environ["DATABASE_URL"])


# ══════════════════════════════════════════════════════════════
# HOLDINGS VIEWS — SQL definitions + idempotent creation
# ══════════════════════════════════════════════════════════════
HOLDINGS_VIEWS_SQL = """
CREATE OR REPLACE VIEW v_transactions_signed AS
SELECT
    t.txn_id,
    t.folio_id,
    f.client_id,
    f.rta,
    f.amc_code,
    f.folio_no,
    t.scheme_id,
    t.product_code,
    t.trxn_no,
    t.trade_date,
    t.txn_type,
    t.units AS raw_units,
    CASE
        -- CAMS: source stores units positive; redemption type R1 / R% must negate
        WHEN f.rta = 'CAMS' THEN
            CASE
                WHEN t.units < 0 THEN t.units
                WHEN UPPER(TRIM(COALESCE(t.txn_type, ''))) LIKE 'R%'
                  OR UPPER(TRIM(COALESCE(t.txn_type, ''))) LIKE '%RED%'
                  OR UPPER(TRIM(COALESCE(t.txn_type, ''))) LIKE '%SWITCH_OUT%'
                  OR UPPER(TRIM(COALESCE(t.txn_type, ''))) LIKE '%SWITCH OUT%'
                  OR UPPER(TRIM(COALESCE(t.txn_type, ''))) IN ('SO', 'SWO', 'SWP')
                THEN -ABS(COALESCE(t.units, 0))
                ELSE ABS(COALESCE(t.units, 0))
            END
        -- KFIN: units already signed at source
        ELSE COALESCE(t.units, 0)
    END AS signed_units,
    t.nav AS txn_nav,
    t.amount
FROM transactions t
JOIN folios f ON f.folio_id = t.folio_id;

CREATE OR REPLACE VIEW v_holdings_by_folio_scheme AS
WITH txn_agg AS (
    SELECT
        folio_id,
        client_id,
        rta,
        amc_code,
        folio_no,
        scheme_id,
        CASE WHEN scheme_id IS NULL
             THEN UPPER(TRIM(COALESCE(product_code, '')))
             ELSE NULL END AS unlinked_pc,
        MAX(UPPER(TRIM(COALESCE(product_code, '')))) AS product_code,
        SUM(signed_units) AS units,
        SUM(CASE WHEN signed_units > 0 THEN signed_units ELSE 0 END) AS total_bought_units,
        SUM(CASE WHEN signed_units < 0 THEN ABS(signed_units) ELSE 0 END) AS total_sold_units,
        SUM(CASE WHEN signed_units > 0 THEN ABS(COALESCE(amount, 0))
                 WHEN signed_units < 0 THEN -ABS(COALESCE(amount, 0))
                 ELSE 0 END) AS net_cash_invested
    FROM v_transactions_signed
    GROUP BY folio_id, client_id, rta, amc_code, folio_no, scheme_id,
             CASE WHEN scheme_id IS NULL
                  THEN UPPER(TRIM(COALESCE(product_code, '')))
                  ELSE NULL END
)
SELECT
    ta.client_id,
    ta.folio_id,
    ta.rta,
    ta.amc_code,
    ta.folio_no,
    ta.scheme_id,
    s.isin,
    COALESCE(s.name, 'Unlinked: ' || ta.unlinked_pc) AS scheme_name,
    ta.product_code,
    ta.units,
    ta.total_bought_units,
    ta.total_sold_units,
    ta.net_cash_invested,
    n.nav AS latest_nav,
    n.nav_date AS latest_nav_date,
    CASE WHEN n.nav IS NOT NULL
         THEN ROUND(ta.units * n.nav, 2)
         ELSE NULL END AS current_value
FROM txn_agg ta
LEFT JOIN schemes s ON s.scheme_id = ta.scheme_id
LEFT JOIN LATERAL (
    SELECT nav, nav_date
    FROM nav
    WHERE nav.scheme_id = ta.scheme_id
    ORDER BY nav_date DESC
    LIMIT 1
) n ON true
WHERE ABS(ta.units) > 0.0001;

CREATE OR REPLACE VIEW v_client_holdings AS
SELECT
    h.client_id,
    h.scheme_id,
    h.isin,
    h.scheme_name,
    string_agg(DISTINCT h.product_code, ', ' ORDER BY h.product_code) AS product_codes,
    SUM(h.units) AS units,
    SUM(h.net_cash_invested) AS net_cash_invested,
    n.nav AS latest_nav,
    n.nav_date AS latest_nav_date,
    CASE WHEN n.nav IS NOT NULL
         THEN ROUND(SUM(h.units) * n.nav, 2)
         ELSE NULL END AS current_value,
    COUNT(DISTINCT h.folio_id) AS folio_count,
    string_agg(DISTINCT h.rta || ':' || h.folio_no, ', '
               ORDER BY h.rta || ':' || h.folio_no) AS folios
FROM v_holdings_by_folio_scheme h
LEFT JOIN LATERAL (
    SELECT nav, nav_date
    FROM nav
    WHERE nav.scheme_id = h.scheme_id
    ORDER BY nav_date DESC
    LIMIT 1
) n ON true
GROUP BY h.client_id, h.scheme_id, h.isin, h.scheme_name, n.nav, n.nav_date
HAVING ABS(SUM(h.units)) > 0.0001;
"""


def ensure_holdings_views() -> None:
    """Create or replace the holdings views. Idempotent."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(HOLDINGS_VIEWS_SQL)


# ══════════════════════════════════════════════════════════════
# LIST CLIENTS
# ══════════════════════════════════════════════════════════════
def list_clients(search: Optional[str] = None, limit: int = 500) -> list[dict]:
    sql = """
        WITH stats AS (
            SELECT
                c.client_id, c.name, c.pan, c.guardian_pan, c.client_key,
                (SELECT count(*) FROM client_uccs cu
                 WHERE cu.client_id = c.client_id) AS bse_uccs,
                (SELECT count(*) FROM folios f
                 WHERE f.client_id = c.client_id AND f.rta = 'CAMS') AS cams_folios,
                (SELECT count(*) FROM folios f
                 WHERE f.client_id = c.client_id AND f.rta = 'KFIN') AS kfin_folios,
                (SELECT count(*) FROM folios f
                 WHERE f.client_id = c.client_id) AS total_folios,
                (SELECT count(*) FROM transactions t
                 JOIN folios f ON f.folio_id = t.folio_id
                 WHERE f.client_id = c.client_id) AS total_txns
            FROM clients c
        )
        SELECT
            client_id, name, pan, guardian_pan, client_key,
            bse_uccs, cams_folios, kfin_folios, total_folios, total_txns,
            (bse_uccs > 0)     AS in_bse,
            (cams_folios > 0)  AS in_cams,
            (kfin_folios > 0)  AS in_kfin,
            ((bse_uccs > 0)::int + (cams_folios > 0)::int
              + (kfin_folios > 0)::int) AS source_count
        FROM stats
    """
    params: list = []
    if search and search.strip():
        s = search.strip()
        like = f"%{s}%"
        sql += """
            WHERE UPPER(name) LIKE UPPER(%s)
               OR UPPER(COALESCE(pan, '')) = UPPER(%s)
               OR UPPER(COALESCE(guardian_pan, '')) = UPPER(%s)
               OR client_id IN (
                   SELECT cu.client_id FROM client_uccs cu
                   WHERE UPPER(cu.ucc) = UPPER(%s)
               )
        """
        params = [like, s, s, s]
    sql += " ORDER BY source_count DESC, total_folios DESC, name LIMIT %s"
    params.append(limit)

    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


# ══════════════════════════════════════════════════════════════
# RESOLVE ONE CLIENT
# ══════════════════════════════════════════════════════════════
def get_client(client_id: Optional[int] = None,
               pan: Optional[str] = None,
               ucc: Optional[str] = None,
               name: Optional[str] = None) -> Optional[dict]:
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        if client_id is not None:
            cur.execute("""
                SELECT client_id, name, pan, guardian_pan, client_key
                FROM clients WHERE client_id = %s
            """, (client_id,))
        elif pan and pan.strip():
            cur.execute("""
                SELECT client_id, name, pan, guardian_pan, client_key
                FROM clients WHERE UPPER(COALESCE(pan, '')) = UPPER(%s)
                LIMIT 1
            """, (pan.strip(),))
        elif ucc and ucc.strip():
            cur.execute("""
                SELECT c.client_id, c.name, c.pan, c.guardian_pan, c.client_key
                FROM client_uccs cu
                JOIN clients c ON c.client_id = cu.client_id
                WHERE UPPER(cu.ucc) = UPPER(%s)
                LIMIT 1
            """, (ucc.strip(),))
        elif name and name.strip():
            cur.execute("""
                SELECT client_id, name, pan, guardian_pan, client_key
                FROM clients WHERE UPPER(name) LIKE UPPER(%s)
                ORDER BY client_id LIMIT 1
            """, (f"%{name.strip()}%",))
        else:
            return None
        return cur.fetchone()


# ══════════════════════════════════════════════════════════════
# FOLIOS FOR A CLIENT
# ══════════════════════════════════════════════════════════════
def get_client_folios(client_id: Optional[int] = None,
                      pan: Optional[str] = None,
                      ucc: Optional[str] = None,
                      name: Optional[str] = None) -> list[dict]:
    if client_id is None:
        c = get_client(pan=pan, ucc=ucc, name=name)
        if not c:
            return []
        client_id = c["client_id"]

    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT
                f.folio_id, f.rta, f.amc_code, f.folio_no,
                (SELECT count(*) FROM transactions t
                 WHERE t.folio_id = f.folio_id) AS txn_count,
                (SELECT count(DISTINCT t.scheme_id) FROM transactions t
                 WHERE t.folio_id = f.folio_id AND t.scheme_id IS NOT NULL) AS scheme_count
            FROM folios f
            WHERE f.client_id = %s
            ORDER BY f.rta, f.amc_code, f.folio_no
        """, (client_id,))
        return cur.fetchall()


# ══════════════════════════════════════════════════════════════
# SUMMARY
# ══════════════════════════════════════════════════════════════
def get_client_summary() -> dict:
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT
                (SELECT count(*) FROM clients) AS total_clients,
                (SELECT count(DISTINCT client_id) FROM client_uccs) AS clients_in_bse,
                (SELECT count(DISTINCT client_id) FROM folios
                 WHERE rta = 'CAMS' AND client_id IS NOT NULL) AS clients_in_cams,
                (SELECT count(DISTINCT client_id) FROM folios
                 WHERE rta = 'KFIN' AND client_id IS NOT NULL) AS clients_in_kfin,
                (SELECT count(*) FROM clients c
                 WHERE NOT EXISTS (SELECT 1 FROM folios f
                                   WHERE f.client_id = c.client_id)) AS clients_no_folios
        """)
        return cur.fetchone()


# ══════════════════════════════════════════════════════════════
# TRANSACTIONS & HOLDINGS
# ══════════════════════════════════════════════════════════════
def get_client_transactions(client_id: int,
                            folio_id: Optional[int] = None,
                            rta: Optional[str] = None,
                            scheme_id: Optional[int] = None) -> list[dict]:
    sql = """
        SELECT
            vs.txn_id, vs.folio_id, vs.client_id,
            vs.rta, vs.amc_code, vs.folio_no,
            vs.trade_date, vs.txn_type, vs.trxn_no, vs.product_code,
            vs.scheme_id, s.isin, s.name AS scheme_name,
            vs.raw_units, vs.signed_units,
            vs.txn_nav AS nav, vs.amount
        FROM v_transactions_signed vs
        LEFT JOIN schemes s ON s.scheme_id = vs.scheme_id
        WHERE vs.client_id = %s
    """
    params: list = [client_id]
    if folio_id is not None:
        sql += " AND vs.folio_id = %s"
        params.append(folio_id)
    if rta and rta.upper() != "ALL":
        sql += " AND vs.rta = %s"
        params.append(rta.upper())
    if scheme_id is not None:
        sql += " AND vs.scheme_id = %s"
        params.append(scheme_id)
    sql += " ORDER BY vs.trade_date DESC, vs.txn_id DESC"

    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def get_client_holdings(client_id: int) -> list[dict]:
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT
                client_id, scheme_id, isin, scheme_name, product_codes,
                units, net_cash_invested, latest_nav, latest_nav_date,
                current_value, folio_count, folios
            FROM v_client_holdings
            WHERE client_id = %s
            ORDER BY current_value DESC NULLS LAST, scheme_name
        """, (client_id,))
        return cur.fetchall()


def get_client_holdings_by_folio(client_id: int) -> list[dict]:
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT
                client_id, folio_id, rta, amc_code, folio_no,
                scheme_id, isin, scheme_name, product_code,
                units, total_bought_units, total_sold_units,
                net_cash_invested, latest_nav, latest_nav_date, current_value
            FROM v_holdings_by_folio_scheme
            WHERE client_id = %s
            ORDER BY rta, folio_no, scheme_name
        """, (client_id,))
        return cur.fetchall()


def get_client_holdings_summary(client_id: int) -> dict:
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT
                COUNT(DISTINCT COALESCE(h.scheme_id::text, 'U:' || h.scheme_name)) AS scheme_count,
                COUNT(DISTINCT CASE WHEN h.latest_nav IS NULL
                     THEN COALESCE(h.scheme_id::text, 'U:' || h.scheme_name)
                END) AS unpriced_scheme_count,
                COALESCE(SUM(h.current_value), 0) AS total_value,
                COALESCE(SUM(h.net_cash_invested), 0) AS total_net_cash_invested,
                COUNT(DISTINCT h.folio_id) AS folio_count
            FROM v_holdings_by_folio_scheme h
            WHERE h.client_id = %s
        """, (client_id,))
        return cur.fetchone()


# ══════════════════════════════════════════════════════════════
# PORTFOLIO — with XIRR + 1-day diff
# ══════════════════════════════════════════════════════════════
def get_client_portfolio(client_id: int,
                         as_of_date=None,
                         with_xirr: bool = True) -> list[dict]:
    from datetime import date
    as_of = as_of_date or date.today()

    sql = """
        WITH amc_lookup AS (
            SELECT DISTINCT ON (isin) isin, fund_house
            FROM (
                SELECT no.isin_payout AS isin, ns.fund_house
                FROM nav_options no
                JOIN nav_schemes ns ON ns.scheme_code = no.scheme_code
                WHERE no.isin_payout IS NOT NULL AND TRIM(no.isin_payout) <> ''
                UNION ALL
                SELECT no.isin_reinvest AS isin, ns.fund_house
                FROM nav_options no
                JOIN nav_schemes ns ON ns.scheme_code = no.scheme_code
                WHERE no.isin_reinvest IS NOT NULL AND TRIM(no.isin_reinvest) <> ''
            ) u
            ORDER BY isin, fund_house
        )
        SELECT
            h.client_id, h.scheme_id, h.isin, h.scheme_name,
            COALESCE(a.fund_house, '—') AS amc_name,
            h.product_codes, h.units, h.net_cash_invested,
            h.latest_nav, h.latest_nav_date, h.current_value,
            h.folio_count, h.folios,
            prev.nav      AS prev_nav,
            prev.nav_date AS prev_nav_date
        FROM v_client_holdings h
        LEFT JOIN amc_lookup a ON a.isin = h.isin
        LEFT JOIN LATERAL (
            SELECT nav, nav_date
            FROM nav
            WHERE nav.scheme_id = h.scheme_id
              AND h.latest_nav_date IS NOT NULL
              AND nav.nav_date < h.latest_nav_date
            ORDER BY nav.nav_date DESC
            LIMIT 1
        ) prev ON true
        WHERE h.client_id = %s
        ORDER BY h.current_value DESC NULLS LAST, h.scheme_name
    """

    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, (client_id,))
        rows = cur.fetchall()

    if not rows:
        return []

    total_value = sum(float(r["current_value"] or 0) for r in rows)

    result = []
    for r in rows:
        current_value = float(r["current_value"] or 0)
        invested = float(r["net_cash_invested"] or 0)
        gain_loss = current_value - invested
        gain_loss_pct = (gain_loss / invested * 100) if invested > 0 else None

        units = float(r["units"] or 0)
        cur_nav = float(r["latest_nav"]) if r["latest_nav"] is not None else None
        prev_nav = float(r["prev_nav"]) if r["prev_nav"] is not None else None
        one_day_diff = ((cur_nav - prev_nav) * units
                        if cur_nav is not None and prev_nav is not None else None)

        xirr_pct = None
        if with_xirr and r["scheme_id"] and current_value > 0:
            try:
                from xirr_service import compute_scheme_xirr
                xres = compute_scheme_xirr(client_id, r["scheme_id"], as_of)
                xirr_pct = xres.get("xirr_pct")
            except Exception:
                xirr_pct = None

        result.append({
            **r,
            "current_value": current_value,
            "invested": invested,
            "gain_loss": gain_loss,
            "gain_loss_pct": gain_loss_pct,
            "current_nav": cur_nav,
            "prev_nav": prev_nav,
            "one_day_diff": one_day_diff,
            "xirr_pct": xirr_pct,
            "portfolio_pct": (current_value / total_value * 100) if total_value > 0 else 0,
        })

    return result


def get_client_portfolio_summary(client_id: int,
                                 portfolio: Optional[list[dict]] = None) -> dict:
    if portfolio is None:
        portfolio = get_client_portfolio(client_id, with_xirr=False)

    total_value = sum(float(p["current_value"] or 0) for p in portfolio)
    total_invested = sum(float(p["invested"] or 0) for p in portfolio)
    total_gain = total_value - total_invested
    total_one_day = sum(float(p["one_day_diff"] or 0) for p in portfolio
                        if p.get("one_day_diff") is not None)

    try:
        from xirr_service import compute_client_xirr
        xirr_res = compute_client_xirr(client_id)
        xirr_pct = xirr_res.get("xirr_pct")
    except Exception:
        xirr_pct = None

    return {
        "scheme_count": len(portfolio),
        "total_value": total_value,
        "total_invested": total_invested,
        "total_gain": total_gain,
        "total_gain_pct": (total_gain / total_invested * 100) if total_invested > 0 else None,
        "total_one_day_diff": total_one_day,
        "portfolio_xirr_pct": xirr_pct,
        "unpriced_count": sum(
            1 for p in portfolio
            if p.get("current_value") is None or p.get("current_nav") is None
        ),
    }


# ══════════════════════════════════════════════════════════════
# PER-FOLIO BREAKDOWN
# ══════════════════════════════════════════════════════════════
def get_scheme_folio_breakdown(client_id: int, scheme_id: int) -> list[dict]:
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT folio_id, rta, amc_code, folio_no,
                   units, net_cash_invested, latest_nav, latest_nav_date,
                   current_value
            FROM v_holdings_by_folio_scheme
            WHERE client_id = %s AND scheme_id = %s
            ORDER BY rta, folio_no
        """, (client_id, scheme_id))
        return cur.fetchall()


# ══════════════════════════════════════════════════════════════
# SIPs — deduplicated
# ══════════════════════════════════════════════════════════════
def get_client_sips(client_id: int, include_ceased: bool = False) -> list[dict]:
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT
                s.sip_id, s.source, s.regn_no, s.amount, s.status, s.scheme_id,
                sc.name AS scheme_name,
                f.folio_no, f.rta AS folio_rta,
                bs.frequency_type AS bse_freq,
                bs.scheme_name    AS bse_scheme_name,
                cams.periodicity  AS cams_freq,
                cams.scheme       AS cams_scheme_name,
                kfin.frequency    AS kfin_freq,
                kfin.scheme_name  AS kfin_scheme_name
            FROM sips s
            LEFT JOIN schemes sc ON sc.scheme_id = s.scheme_id
            LEFT JOIN folios f ON f.folio_id = s.folio_id
            LEFT JOIN bse_sip bs
              ON s.source = 'BSE' AND bs.xsip_regn_no = s.regn_no
            LEFT JOIN cams_wbr49_sip cams
              ON starts_with(s.source, 'CAMS:') AND cams.auto_trno = s.regn_no
            LEFT JOIN kfin_mfsd243_sip kfin
              ON starts_with(s.source, 'KFIN:') AND kfin.reg_slno = s.regn_no
            WHERE s.client_id = %s
        """, (client_id,))
        all_rows = cur.fetchall()

    bse_regns = {r["regn_no"] for r in all_rows
                 if r["source"] == "BSE" and r["regn_no"]}

    active_statuses = ("ACTIVE", "LIVE SIP", "REGISTERED")

    result = []
    for r in all_rows:
        status_up = (r["status"] or "").strip().upper()
        is_active = status_up in active_statuses
        if not include_ceased and not is_active:
            continue

        if r["source"] == "BSE":
            r["display_source"] = "BSE"
            r["frequency_type"] = r["bse_freq"]
            if not r["scheme_name"]:
                r["scheme_name"] = r["bse_scheme_name"]
            result.append(r)
        elif r["regn_no"] in bse_regns:
            continue
        else:
            if r["source"].startswith("CAMS:"):
                r["display_source"] = "CAMS (Direct)"
                r["frequency_type"] = r["cams_freq"]
                if not r["scheme_name"]:
                    r["scheme_name"] = r["cams_scheme_name"]
            elif r["source"].startswith("KFIN:"):
                r["display_source"] = "KFin (Direct)"
                r["frequency_type"] = r["kfin_freq"]
                if not r["scheme_name"]:
                    r["scheme_name"] = r["kfin_scheme_name"]
            else:
                r["display_source"] = r["source"]
                r["frequency_type"] = None
            result.append(r)

    result.sort(key=lambda x: (x["display_source"] != "BSE",
                               x.get("scheme_name") or ""))
    return result


def get_client_pending_sips(client_id: int) -> list[dict]:
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT
                s.regn_no, s.amount, s.status, s.source,
                sc.name AS scheme_name,
                COALESCE(bs.frequency_type, cams.periodicity, kfin.frequency) AS frequency_type,
                COALESCE(bs.start_date, cams.from_date, kfin.start_date)     AS start_date
            FROM sips s
            LEFT JOIN schemes sc ON sc.scheme_id = s.scheme_id
            LEFT JOIN bse_sip bs
              ON s.source = 'BSE' AND bs.xsip_regn_no = s.regn_no
            LEFT JOIN cams_wbr49_sip cams
              ON starts_with(s.source, 'CAMS:') AND cams.auto_trno = s.regn_no
            LEFT JOIN kfin_mfsd243_sip kfin
              ON starts_with(s.source, 'KFIN:') AND kfin.reg_slno = s.regn_no
            WHERE s.client_id = %s
              AND s.folio_id IS NULL
              AND UPPER(COALESCE(s.status, '')) IN ('ACTIVE', 'LIVE SIP', 'REGISTERED')
            ORDER BY s.regn_no
        """, (client_id,))
        return cur.fetchall()