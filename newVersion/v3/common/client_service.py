"""
Pure-Python client query service.

Functions:
  list_clients(search=None)       → one row per unique client with source badges
  get_client(client_id=None, ...) → resolve one client by any identifier
  get_client_folios(client_id)    → all folios (CAMS + KFIN) for a client
  get_client_summary()            → dashboard counts

Dedup is already done at import time — clients.client_key is UNIQUE
and keyed on PAN (adults) or guardian_pan+name (minors). Same person
from BSE / CAMS / KFIN resolves to one client_id.
"""
from __future__ import annotations

import os
from typing import Optional

import psycopg
from psycopg.rows import dict_row


def _conn():
    return psycopg.connect(os.environ["DATABASE_URL"])


# ══════════════════════════════════════════════════════════════
# LIST
# ══════════════════════════════════════════════════════════════
def list_clients(search: Optional[str] = None, limit: int = 500) -> list[dict]:
    """
    Return one row per unique client with source-coverage flags.

    Source signals:
      in_bse   — client has a row in client_uccs (from BSE client master)
      in_cams  — client has folios with rta='CAMS'
      in_kfin  — client has folios with rta='KFIN'

    `search` matches (case-insensitive):
      - name substring
      - exact PAN
      - exact guardian PAN
      - exact UCC
    """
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
    """
    Resolve one client by any identifier.
    Precedence: client_id > pan > ucc > name.
    Returns dict {client_id, name, pan, guardian_pan, client_key} or None.
    """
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
    """
    Return all folios (CAMS + KFIN) for a client.

    Usually you'll pass `client_id` (from a list_clients row).
    pan/ucc/name are convenience fallbacks that resolve via get_client().

    Each row: {folio_id, rta, amc_code, folio_no, txn_count, scheme_count}.
    """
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
# SUMMARY — header of the client list page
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