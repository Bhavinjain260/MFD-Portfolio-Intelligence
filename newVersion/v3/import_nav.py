"""
AMFI NAV importer.

    python import_nav.py            download today's NAVAll.txt and import
    python import_nav.py FILE       import a saved file

Needs DATABASE_URL. As before, only Regular Plan rows are kept when the file has a plan column.
"""
import os
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation

import psycopg
import requests

from import_cams import link_all

URL = "https://portal.amfiindia.com/spages/NAVAll.txt"


def parse(text):
    house = "Unknown"
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if ";" not in line:
            if line.lower().endswith("mutual fund"):
                house = line[:-len("mutual fund")].strip()
            continue
        p = [x.strip() for x in line.split(";")]
        if len(p) < 6 or not p[0].isdigit():
            continue
        plan, option = (p[4], p[5]) if len(p) >= 8 else ("Unknown", "Unknown")
        if len(p) >= 8 and plan.lower() != "regular plan":
            continue
        try:
            nav = Decimal(p[-2])
            date = datetime.strptime(p[-1], "%d-%b-%Y").date()
        except (InvalidOperation, ValueError):
            continue
        if not nav.is_finite() or nav <= 0:
            continue
        isins = [i.upper() if i not in ("", "-") else None for i in p[1:3]]
        yield int(p[0]), isins, p[3], house, plan, option, nav, date


def import_nav(path=None, url=None):
    if path:
        text = open(path, encoding="utf-8-sig").read()
    else:
        response = requests.get(URL, timeout=60)
        response.raise_for_status()
        text = response.text
    rows = list(parse(text))
    if not rows:
        raise SystemExit("No NAV rows found. Is this the AMFI NAV file?")
    # Short (6-column) rows carry scheme-level NAVs; when the same scheme+date
    # also appears as an 8-column plan-level row, the NAV would be stored twice
    # under two different nav_options rows. Drop the scheme-level copy.
    plan_dates = {(code, date) for code, _, _, _, plan, _, _, date in rows
                  if plan != "Unknown"}
    rows = [r for r in rows if r[4] != "Unknown" or (r[0], r[7]) not in plan_dates]
    with psycopg.connect(url or os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
        for code, isins, name, house, plan, option, nav, date in rows:
            cur.execute("""INSERT INTO nav_schemes (scheme_code, scheme_name, fund_house)
                VALUES (%s,%s,%s) ON CONFLICT (scheme_code)
                DO UPDATE SET scheme_name=EXCLUDED.scheme_name, fund_house=EXCLUDED.fund_house""",
                (code, name, house))
            cur.execute("""INSERT INTO nav_options (scheme_code, plan, option_name, isin_payout, isin_reinvest)
                VALUES (%s,%s,%s,%s,%s) ON CONFLICT (scheme_code, plan, option_name)
                DO UPDATE SET isin_payout=EXCLUDED.isin_payout, isin_reinvest=EXCLUDED.isin_reinvest
                RETURNING id""", (code, plan, option, *isins))
            option_id = cur.fetchone()[0]
            cur.execute("""INSERT INTO nav_history (nav_option_id, nav_value, nav_date) VALUES (%s,%s,%s)
                ON CONFLICT (nav_option_id, nav_date) DO UPDATE SET nav_value=EXCLUDED.nav_value""",
                (option_id, nav, date))
            for isin in filter(None, isins):
                cur.execute("""INSERT INTO schemes (isin, name) VALUES (%s,%s)
                    ON CONFLICT (isin) DO UPDATE SET isin=EXCLUDED.isin RETURNING scheme_id""", (isin, name))
                cur.execute("""INSERT INTO nav (scheme_id, nav_date, nav) VALUES (%s,%s,%s)
                    ON CONFLICT (scheme_id, nav_date) DO UPDATE SET nav=EXCLUDED.nav""",
                    (cur.fetchone()[0], date, nav))
        link_all(cur)
        cur.execute("INSERT INTO import_log (report, file_name, rows_in, rows_failed) VALUES ('nav',%s,%s,0)",
                    (os.path.basename(path) if path else URL, len(rows)))
    return len(rows)


if __name__ == "__main__":
    print(f"NAV rows imported: {import_nav(sys.argv[1] if len(sys.argv) > 1 else None)}")
