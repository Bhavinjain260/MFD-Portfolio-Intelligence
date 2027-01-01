"""Standalone XIRR diagnostic — no Streamlit, no shell quoting."""
import os
import sys
import traceback
from pathlib import Path

# Bootstrap project paths — adjust if you run from elsewhere
PROJECT_ROOT = Path.cwd()
sys.path[:0] = [str(PROJECT_ROOT / "common"), str(PROJECT_ROOT)]

print("=" * 60)
print("STEP 1 — xirr_service import")
try:
    import xirr_service
    print(f"  OK: {xirr_service.__file__}")
except Exception:
    print("  FAILED:")
    traceback.print_exc()
    sys.exit(1)

print("=" * 60)
print("STEP 2 — scipy availability")
try:
    import scipy
    print(f"  OK: scipy {scipy.__version__}")
except Exception:
    print("  scipy MISSING — run: pip install scipy")
    sys.exit(1)

print("=" * 60)
print("STEP 3 — DB connection")
import psycopg
from psycopg.rows import dict_row

url = os.environ.get("DATABASE_URL")
if not url:
    print("  DATABASE_URL not set")
    sys.exit(1)

with psycopg.connect(url) as conn, conn.cursor(row_factory=dict_row) as cur:
    cid = cur.execute("SELECT client_id FROM clients LIMIT 1").fetchone()["client_id"]
    print(f"  client_id: {cid}")

    rows = cur.execute(
        """
        SELECT scheme_id, scheme_name, units, current_value, latest_nav
        FROM v_client_holdings
        WHERE client_id = %s
        LIMIT 3
        """,
        (cid,),
    ).fetchall()
    print(f"  holdings rows: {len(rows)}")
    for r in rows:
        print("-" * 60)
        print(f"  scheme_id={r['scheme_id']} name={r['scheme_name']}")
        print(f"  units={r['units']} current_value={r['current_value']} nav={r['latest_nav']}")

        if not r["scheme_id"]:
            print("  -> scheme_id NULL — XIRR skipped in get_client_portfolio")
            continue
        if not r["current_value"] or float(r["current_value"]) <= 0:
            print("  -> current_value 0/NULL — XIRR skipped (no NAV)")
            continue

        txns = cur.execute(
            """
            SELECT trade_date, signed_units, amount
            FROM v_transactions_signed
            WHERE client_id = %s AND scheme_id = %s
            ORDER BY trade_date
            """,
            (cid, r["scheme_id"]),
        ).fetchall()
        print(f"  txns: {len(txns)}")
        for t in txns[:5]:
            print(f"    {t['trade_date']}  units={t['signed_units']}  amount={t['amount']}")

        try:
            res = xirr_service.compute_scheme_xirr(cid, r["scheme_id"])
            print(f"  compute_scheme_xirr: xirr_pct={res.get('xirr_pct')} flows={len(res.get('cash_flows', []))}")
        except Exception:
            print("  compute_scheme_xirr RAISED:")
            traceback.print_exc()

print("=" * 60)
print("DONE")
