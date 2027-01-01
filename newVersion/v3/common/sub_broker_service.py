"""
Sub-broker service — pure Python, Postgres.

Tables:
  sub_brokers         — create / edit / delete
  sub_broker_clients  — client_id assignment
  sub_broker_payouts  — brokerage transfer records per period

Attribution: brokerage row → folio_id → folios.client_id →
             sub_broker_clients → sub_broker_id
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
# SCHEMA
# ══════════════════════════════════════════════════════════════
def ensure_sub_broker_tables() -> None:
    """Create sub_broker tables if missing. Idempotent."""
    with _conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sub_brokers (
                id          BIGSERIAL PRIMARY KEY,
                name        TEXT NOT NULL,
                email       TEXT,
                phone       TEXT,
                role        TEXT DEFAULT 'Sub-Broker',
                sharing_pct NUMERIC(5,2) NOT NULL DEFAULT 50,
                is_active   BOOLEAN DEFAULT TRUE,
                notes       TEXT,
                created_at  TIMESTAMPTZ DEFAULT now(),
                updated_at  TIMESTAMPTZ DEFAULT now()
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sub_broker_clients (
                sub_broker_id BIGINT NOT NULL REFERENCES sub_brokers(id) ON DELETE CASCADE,
                client_id     BIGINT NOT NULL REFERENCES clients(client_id) ON DELETE CASCADE,
                assigned_at   TIMESTAMPTZ DEFAULT now(),
                PRIMARY KEY (sub_broker_id, client_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sub_broker_payouts (
                id                  BIGSERIAL PRIMARY KEY,
                sub_broker_id       BIGINT NOT NULL REFERENCES sub_brokers(id) ON DELETE CASCADE,
                period_type         TEXT NOT NULL,
                period_key          TEXT NOT NULL,
                brokerage_generated NUMERIC(20,2) NOT NULL DEFAULT 0,
                share_amount        NUMERIC(20,2) NOT NULL DEFAULT 0,
                transferred_amount  NUMERIC(20,2) NOT NULL DEFAULT 0,
                transfer_date       DATE,
                transfer_reference  TEXT,
                transfer_notes      TEXT,
                status              TEXT DEFAULT 'pending',
                created_at          TIMESTAMPTZ DEFAULT now(),
                updated_at          TIMESTAMPTZ DEFAULT now(),
                UNIQUE (sub_broker_id, period_type, period_key)
            )
        """)


# ══════════════════════════════════════════════════════════════
# CRUD — sub_brokers
# ══════════════════════════════════════════════════════════════
def list_sub_brokers() -> list[dict]:
    ensure_sub_broker_tables()
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT sb.id, sb.name, sb.email, sb.phone, sb.role,
                   sb.sharing_pct, sb.is_active, sb.notes,
                   sb.created_at,
                   (SELECT COUNT(*) FROM sub_broker_clients sbc
                    WHERE sbc.sub_broker_id = sb.id) AS client_count
            FROM sub_brokers sb
            ORDER BY sb.is_active DESC, sb.name
        """)
        return cur.fetchall()


def create_sub_broker(name: str, email: str, phone: str,
                      sharing_pct: float, notes: str = "") -> int:
    ensure_sub_broker_tables()
    with _conn() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO sub_brokers (name, email, phone, role, sharing_pct, notes)
            VALUES (%s, %s, %s, 'Sub-Broker', %s, %s)
            RETURNING id
        """, (name.strip(), email.strip() or None, phone.strip() or None,
              float(sharing_pct), notes.strip() or None))
        return cur.fetchone()[0]


def update_sub_broker(sb_id: int, **kwargs) -> None:
    allowed = {"name", "email", "phone", "sharing_pct", "is_active", "notes"}
    fields = {k: v for k, v in kwargs.items() if k in allowed}
    if not fields:
        return
    set_clause = ", ".join(f'"{k}" = %s' for k in fields)
    with _conn() as conn:
        conn.execute(
            f"UPDATE sub_brokers SET {set_clause}, updated_at = now() "
            f"WHERE id = %s",
            list(fields.values()) + [sb_id],
        )


def delete_sub_broker(sb_id: int) -> None:
    ensure_sub_broker_tables()
    with _conn() as conn:
        conn.execute("DELETE FROM sub_brokers WHERE id = %s", (sb_id,))
        # CASCADE removes sub_broker_clients and sub_broker_payouts


# ══════════════════════════════════════════════════════════════
# CLIENT ASSIGNMENT
# ══════════════════════════════════════════════════════════════
def assign_clients(sb_id: int, client_ids: list[int]) -> None:
    """Assign these clients to the sub-broker. Removes them from any other."""
    ensure_sub_broker_tables()
    with _conn() as conn:
        for cid in client_ids:
            conn.execute(
                "DELETE FROM sub_broker_clients WHERE client_id = %s",
                (cid,),
            )
            conn.execute("""
                INSERT INTO sub_broker_clients (sub_broker_id, client_id)
                VALUES (%s, %s)
                ON CONFLICT DO NOTHING
            """, (sb_id, cid))


def unassign_client(sb_id: int, client_id: int) -> None:
    with _conn() as conn:
        conn.execute(
            "DELETE FROM sub_broker_clients "
            "WHERE sub_broker_id = %s AND client_id = %s",
            (sb_id, client_id),
        )


def get_clients_for_sub_broker(sb_id: int) -> list[dict]:
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT sbc.client_id, c.name, c.pan, c.guardian_pan,
                   sbc.assigned_at
            FROM sub_broker_clients sbc
            JOIN clients c ON c.client_id = sbc.client_id
            WHERE sbc.sub_broker_id = %s
            ORDER BY c.name
        """, (sb_id,))
        return cur.fetchall()


def get_client_to_sub_broker_map() -> dict[int, int]:
    """{client_id: sub_broker_id}."""
    ensure_sub_broker_tables()
    with _conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT client_id, sub_broker_id FROM sub_broker_clients")
        return {int(r[0]): int(r[1]) for r in cur.fetchall()}


# ══════════════════════════════════════════════════════════════
# SHARING COMPUTATION
# ══════════════════════════════════════════════════════════════
def _period_filter(rows: list[dict], period_type: str, period_key: str) -> list[dict]:
    if period_type == "year":
        return [r for r in rows
                if (r.get("month_key") or "").startswith(period_key + "-")]
    return [r for r in rows if r.get("month_key") == period_key]


def get_sharing_summary(period_type: str, period_key: str) -> list[dict]:
    """
    Per-sub-broker brokerage + share for a period.
    period_type: 'month' or 'year'; period_key: 'YYYY-MM' or 'YYYY'.
    """
    from brokerage_service import get_firm_brokerage

    all_rows = get_firm_brokerage()
    rows = _period_filter(all_rows, period_type, period_key)
    if not rows:
        return []

    client_sb_map = get_client_to_sub_broker_map()
    sbs = list_sub_brokers()
    sb_by_id = {sb["id"]: sb for sb in sbs}

    agg = defaultdict(lambda: {"brokerage": 0.0, "txn_count": 0, "clients": set()})
    for r in rows:
        cid = r.get("client_id")
        if cid is None:
            continue
        sb_id = client_sb_map.get(int(cid))
        if sb_id is None or sb_id not in sb_by_id:
            continue
        agg[sb_id]["brokerage"] += float(r.get("brokerage_amount") or 0)
        agg[sb_id]["txn_count"] += 1
        agg[sb_id]["clients"].add(int(cid))

    result = []
    for sb_id, data in agg.items():
        sb = sb_by_id[sb_id]
        pct = float(sb["sharing_pct"] or 0)
        brok = data["brokerage"]
        share = brok * pct / 100.0
        result.append({
            "sub_broker_id":    sb_id,
            "name":             sb["name"],
            "sharing_pct":      pct,
            "clients":          len(data["clients"]),
            "txn_count":        data["txn_count"],
            "total_brokerage":  round(brok, 2),
            "sub_broker_share": round(share, 2),
            "my_share":         round(brok - share, 2),
        })
    result.sort(key=lambda r: r["total_brokerage"], reverse=True)
    return result


def get_sharing_detail(sb_id: int, period_type: str, period_key: str) -> list[dict]:
    """Client-level breakdown for one sub-broker in a period."""
    from brokerage_service import get_firm_brokerage

    all_rows = get_firm_brokerage()
    rows = _period_filter(all_rows, period_type, period_key)

    client_sb_map = get_client_to_sub_broker_map()
    assigned_cids = {cid for cid, sid in client_sb_map.items() if sid == sb_id}
    if not assigned_cids:
        return []

    sbs = list_sub_brokers()
    sb = next((s for s in sbs if s["id"] == sb_id), None)
    if not sb:
        return []
    pct = float(sb["sharing_pct"] or 0)

    agg = defaultdict(lambda: {"brokerage": 0.0, "txn_count": 0})
    for r in rows:
        cid = r.get("client_id")
        if cid is None:
            continue
        cid = int(cid)
        if cid not in assigned_cids:
            continue
        agg[cid]["brokerage"] += float(r.get("brokerage_amount") or 0)
        agg[cid]["txn_count"] += 1

    if not agg:
        return []

    # Look up client names
    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT client_id, name, pan, guardian_pan
            FROM clients WHERE client_id = ANY(%s)
        """, (list(agg.keys()),))
        names = {int(r["client_id"]): r for r in cur.fetchall()}

    result = []
    for cid, data in agg.items():
        info = names.get(cid, {})
        brok = data["brokerage"]
        share = brok * pct / 100.0
        result.append({
            "client_id":        cid,
            "client_name":      info.get("name") or f"Client {cid}",
            "pan":              info.get("pan") or info.get("guardian_pan") or "—",
            "txn_count":        data["txn_count"],
            "brokerage":        round(brok, 2),
            "sub_broker_share": round(share, 2),
            "my_share":         round(brok - share, 2),
        })
    result.sort(key=lambda r: r["brokerage"], reverse=True)
    return result


def get_total_unassigned_brokerage(period_type: str, period_key: str) -> float:
    """Brokerage from clients not assigned to any sub-broker."""
    from brokerage_service import get_firm_brokerage

    all_rows = get_firm_brokerage()
    rows = _period_filter(all_rows, period_type, period_key)
    client_sb_map = get_client_to_sub_broker_map()
    total = 0.0
    for r in rows:
        cid = r.get("client_id")
        if cid is None or int(cid) not in client_sb_map:
            total += float(r.get("brokerage_amount") or 0)
    return round(total, 2)


# ══════════════════════════════════════════════════════════════
# PAYOUTS / TRANSFER RECORDS
# ══════════════════════════════════════════════════════════════
def record_payout(sb_id: int, period_type: str, period_key: str,
                  brokerage_generated: float, share_amount: float,
                  transferred_amount: float, transfer_date: Optional[str] = None,
                  transfer_reference: str = "", transfer_notes: str = "") -> None:
    if transferred_amount <= 0:
        status = "pending"
    elif transferred_amount + 0.01 >= share_amount:
        status = "transferred"
    else:
        status = "partial"

    with _conn() as conn:
        conn.execute("""
            INSERT INTO sub_broker_payouts
                (sub_broker_id, period_type, period_key,
                 brokerage_generated, share_amount,
                 transferred_amount, transfer_date, transfer_reference,
                 transfer_notes, status, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (sub_broker_id, period_type, period_key) DO UPDATE SET
                brokerage_generated = EXCLUDED.brokerage_generated,
                share_amount        = EXCLUDED.share_amount,
                transferred_amount  = EXCLUDED.transferred_amount,
                transfer_date       = EXCLUDED.transfer_date,
                transfer_reference  = EXCLUDED.transfer_reference,
                transfer_notes      = EXCLUDED.transfer_notes,
                status              = EXCLUDED.status,
                updated_at          = now()
        """, (sb_id, period_type, period_key,
              float(brokerage_generated), float(share_amount),
              float(transferred_amount), transfer_date or None,
              transfer_reference.strip() or None,
              transfer_notes.strip() or None, status))


def list_payouts(sb_id: Optional[int] = None,
                 period_type: Optional[str] = None,
                 period_key: Optional[str] = None) -> list[dict]:
    ensure_sub_broker_tables()
    sql = """
        SELECT p.id, p.sub_broker_id, sb.name AS sub_broker_name,
               p.period_type, p.period_key,
               p.brokerage_generated, p.share_amount,
               p.transferred_amount, p.transfer_date,
               p.transfer_reference, p.transfer_notes,
               p.status, p.created_at, p.updated_at
        FROM sub_broker_payouts p
        LEFT JOIN sub_brokers sb ON p.sub_broker_id = sb.id
        WHERE 1=1
    """
    params: list = []
    if sb_id is not None:
        sql += " AND p.sub_broker_id = %s"; params.append(sb_id)
    if period_type:
        sql += " AND p.period_type = %s"; params.append(period_type)
    if period_key:
        sql += " AND p.period_key = %s"; params.append(period_key)
    sql += " ORDER BY p.period_key DESC, sb.name"

    with _conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    for r in rows:
        if r.get("transfer_date") and hasattr(r["transfer_date"], "strftime"):
            r["transfer_date"] = r["transfer_date"].strftime("%Y-%m-%d")
    return rows


def delete_payout(payout_id: int) -> None:
    ensure_sub_broker_tables()
    with _conn() as conn:
        conn.execute("DELETE FROM sub_broker_payouts WHERE id = %s",
                     (payout_id,))


def get_payout(sb_id: int, period_type: str, period_key: str) -> Optional[dict]:
    rows = list_payouts(sb_id=sb_id, period_type=period_type, period_key=period_key)
    return rows[0] if rows else None