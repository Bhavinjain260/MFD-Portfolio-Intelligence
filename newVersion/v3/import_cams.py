"""
CAMS importer: folio master, transactions, SIP, brokerage and AUM.

    python import_cams.py wbr9 FILE      (Folio Master)
    python import_cams.py wbr2 FILE      (Transaction)
    python import_cams.py wbr49 FILE      (SIP)
    python import_cams.py wbr77 FILE      (brokerage)
    python import_cams.py wbr4 FILE       (AUM)

Import wbr9 and wbr2 first.

Needs DATABASE_URL, e.g. postgresql://user:password@localhost/mfd
"""
import csv
import io
import os
import re
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation

import psycopg
from psycopg.types.json import Jsonb


def clean(v) -> str:
    return " ".join(str(v or "").upper().split())


def norm_folio(v) -> str:
    return clean(v).split("/")[0].strip()


def norm_name(v) -> str:
    s = clean(re.sub(r"[^A-Za-z0-9 ]", " ", str(v or "")))
    # KFin and some BSE files append "REP BY <guardian>" to a minor's name.
    # Drop it so the same minor gets one client_key regardless of convention.
    s = re.sub(r"\bREP\s+BY\b.*$", "", s).strip()
    return s


def pick_delimiter(line, quote, order="\t,;|"):
    """Pick the delimiter by count outside quoted fields.
    Ties are broken in the original preference order (tab > , > ; > |)."""
    counts = {}
    for cand in order:
        n, in_q = 0, False
        for ch in line:
            if ch == quote:
                in_q = not in_q
            elif ch == cand and not in_q:
                n += 1
        counts[cand] = n
    return max(order, key=lambda c: counts[c])


def read_rows(path):
    raw = open(path, "rb").read()
    encoding = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    first = text.lstrip().split("\n", 1)[0]
    quote = "'" if first.startswith("'") else '"'
    sep = pick_delimiter(first, quote)
    rows = [r for r in csv.reader(io.StringIO(text.lstrip(), newline=""), delimiter=sep, quotechar=quote)
            if any(c.strip() for c in r)]
    head = [re.sub(r"[^A-Z0-9]+", "_", h.strip().upper()).strip("_") for h in rows[0]]
    for r in rows[1:]:
        # extra empty cells at the end of a line are harmless
        yield len(r) >= len(head) and not any(c.strip() for c in r[len(head):]), dict(zip(head, (c.strip() for c in r)))


def number(v):
    s = str(v or "").replace(",", "").strip()
    if not s:
        return None
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def cams_date(v):
    s = (v or "").strip()
    if not s:
        raise ValueError("missing date")
    return datetime.strptime(s.split()[0], "%m/%d/%Y").date()


def client_id(cur, pan, guard_pan, name):
    pan, guard_pan = clean(pan), clean(guard_pan)
    if guard_pan:
        key = f"M:{guard_pan}:{name}" if name else None
    else:
        key = f"P:{pan}" if pan else None
    if not key:
        return None
    cur.execute("""INSERT INTO clients (client_key, name, pan, guardian_pan) VALUES (%s,%s,%s,%s)
        ON CONFLICT (client_key) DO UPDATE SET client_key = EXCLUDED.client_key
        RETURNING client_id""", (key, name, pan, guard_pan))
    return cur.fetchone()[0]


def folio_id(cur, amc, folio, client=None, rta="CAMS"):
    amc, folio = clean(amc), norm_folio(folio)
    if not amc or not folio:
        raise ValueError("missing AMC code or folio")
    cur.execute("""INSERT INTO folios (rta, amc_code, folio_no, client_id) VALUES (%s,%s,%s,%s)
        ON CONFLICT (rta, amc_code, folio_no)
        DO UPDATE SET client_id = COALESCE(folios.client_id, EXCLUDED.client_id)
        RETURNING folio_id""", (rta, amc, folio, client))
    return cur.fetchone()[0]


# name in our table -> other header seen in files
ALIASES = {
    "product": "PRODCODE",
    "sch_name": "SCHEME",
    "broker_code": "BROKCODE",
    "brokerage_accrual_month": "BROKERAGE_ACRUAL_MONTH",
}


def table_columns(cur, table):
    cur.execute("""SELECT column_name, data_type FROM information_schema.columns
        WHERE table_name = %s AND table_schema = current_schema() AND column_name NOT IN ('id', 'imported_at')
        ORDER BY ordinal_position""", (table,))
    return cur.fetchall()


def save_source(cur, table, key, columns, r, extra, seen):
    """Upsert one file row, all fields, into its cams_* table."""
    kinds = dict(columns)
    values = {}
    for name, kind in columns:
        if name in extra:
            values[name] = extra[name]
            continue
        text = r.get(name.upper(), r.get(ALIASES.get(name, ""), ""))
        if kind in ("numeric", "integer"):
            values[name] = number(text)
        else:
            values[name] = text
    # Postgres treats NULL as distinct in unique constraints, so a NULL in any
    # key column bypasses ON CONFLICT and inserts a duplicate on re-import.
    for k in key:
        if k in values and values[k] is None:
            values[k] = 0 if kinds.get(k) in ("numeric", "integer") else ""
    # CAMS writes "0" as a sentinel for "not a SIP-linked transaction"
    # in wbr2.siptrxnno. Convert to NULL so the FK to cams_wbr49_sip holds.
    if table == "cams_wbr2_transaction":
        v = values.get("siptrxnno")
        if v is not None and str(v).strip().upper() in ("", "0", "NA", "N/A", "-"):
            values["siptrxnno"] = None
    # Same key twice in one file with different data: report it, do not overwrite.
    row_key = (table, tuple(values[k] for k in key))
    data = {n: v for n, v in values.items() if n not in ("upload_batch", "folio_id")}
    if seen.setdefault(row_key, data) != data:
        raise ValueError(f"two different rows share the key {', '.join(key)}")
    names = ", ".join(f'"{n}"' for n in values)
    marks = ", ".join(["%s"] * len(values))
    updates = ", ".join(f'"{n}"=EXCLUDED."{n}"' for n in values if n not in key)
    cur.execute(f"""INSERT INTO {table} ({names}) VALUES ({marks})
        ON CONFLICT ({", ".join(key)}) DO UPDATE SET {updates}""", list(values.values()))


def load_wbr9(cur, r, seen):
    cid = client_id(cur, r.get("PAN_NO"), r.get("GUARD_PAN"), norm_name(r.get("INV_NAME")))
    folio_id(cur, r.get("AMC_CODE"), r.get("FOLIOCHK"), cid)


def load_wbr2(cur, r, seen):
    fid = folio_id(cur, r.get("AMC_CODE"), r.get("FOLIO_NO"))
    trxn_no = r.get("TRXNNO")
    if not trxn_no:
        raise ValueError("missing TRXNNO")
    values = (fid, clean(r.get("PRODCODE")), trxn_no, cams_date(r.get("TRADDATE", "")),
              clean(r.get("TRXNTYPE")), number(r.get("UNITS")), number(r.get("PURPRICE")),
              number(r.get("AMOUNT")))
    # Same number twice in one file with different data: report it, do not overwrite.
    save_transaction(cur, seen, values)
    return {"txn_date_iso": values[3].isoformat()}


def save_transaction(cur, seen, values):
    """values: folio_id, product_code, trxn_no, date, type, units, nav, amount"""
    fid, trxn_no = values[0], values[2]
    if seen.setdefault((fid, trxn_no), values) != values:
        raise ValueError(f"duplicate transaction number {trxn_no} with different data")
    cur.execute("""INSERT INTO transactions
        (folio_id, product_code, trxn_no, trade_date, txn_type, units, nav, amount)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (folio_id, trxn_no) DO UPDATE SET
          product_code=EXCLUDED.product_code, trade_date=EXCLUDED.trade_date,
          txn_type=EXCLUDED.txn_type, units=EXCLUDED.units, nav=EXCLUDED.nav,
          amount=EXCLUDED.amount""", values)


def load_wbr4(cur, r, seen):
    cid = client_id(cur, r.get("PAN_NO"), r.get("GUARD_PAN"), norm_name(r.get("INV_NAME")))
    return {"folio_id": folio_id(cur, r.get("AMC_CODE"), r.get("FOLIOCHK"), cid)}


def load_wbr77(cur, r, seen):
    return {"folio_id": folio_id(cur, r.get("AMC_CODE"), r.get("FOLIO_NO"))}


def load_wbr49(cur, r, seen):
    amc, regn = clean(r.get("AMC_CODE")), r.get("AUTO_TRNO")
    if not amc or not regn:
        raise ValueError("missing AMC code or AUTO_TRNO")
    fid = cid = None
    if norm_folio(r.get("FOLIO_NO")):          # a new SIP may have no folio yet
        fid = folio_id(cur, amc, r.get("FOLIO_NO"))
        cur.execute("SELECT client_id FROM folios WHERE folio_id=%s", (fid,))
        cid = cur.fetchone()[0]
    cur.execute("""INSERT INTO sips (source, regn_no, client_id, folio_id, amount, status)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (source, regn_no) DO UPDATE SET client_id=EXCLUDED.client_id,
          folio_id=EXCLUDED.folio_id, amount=EXCLUDED.amount, status=EXCLUDED.status""",
        (f"CAMS:{amc}", regn, cid, fid, number(r.get("AUTO_AMOUNT")),
         "CEASED" if r.get("CEASE_DATE") else "REGISTERED"))


# report: (loader, required column, source table, unique key)
REPORTS = {
    "wbr9": (load_wbr9, "FOLIOCHK", "cams_wbr9_folio", ("foliochk", "product", "amc_code")),
    "wbr2": (load_wbr2, "TRXNNO", "cams_wbr2_transaction", ("amc_code", "folio_no", "trxnno")),
    "wbr49": (load_wbr49, "AUTO_TRNO", "cams_wbr49_sip", ("auto_trno", "folio_no")),
    "wbr77": (load_wbr77, "TRXN_NO", "cams_wbr77_brokerage",
              ("trxn_no", "folio_no", "brokerage_accrual_month",
               "brkage_type", "defer_no_of_installment",
               "pay_installment_no", "brkage_from", "brkage_to")),
    "wbr4": (load_wbr4, "FOLIOCHK", "cams_wbr4_aum", ("foliochk", "product", "rep_date", "amc_code")),
}


def link_all(cur):
    """Fill links that depend on another file, so import order does not matter."""
    cur.execute("""UPDATE transactions t SET scheme_id = c.scheme_id
        FROM folios f, scheme_codes c
        WHERE t.scheme_id IS NULL AND f.folio_id = t.folio_id
          AND c.rta = f.rta AND c.code = t.product_code""")
    cur.execute("""UPDATE sips s SET client_id = u.client_id
        FROM bse_sip b, client_uccs u
        WHERE s.source = 'BSE' AND s.regn_no = b.xsip_regn_no
          AND u.ucc = b.client_code AND s.client_id IS NULL""")
    # same folio number and same client; left empty if two AMCs match
    cur.execute("""UPDATE sips s SET folio_id = m.folio_id
        FROM (SELECT b.xsip_regn_no, MAX(f.folio_id) AS folio_id
              FROM bse_sip b
              JOIN client_uccs u ON u.ucc = b.client_code
              JOIN folios f ON f.client_id = u.client_id
               AND f.folio_no = TRIM(SPLIT_PART(UPPER(b.folio_no), '/', 1))
              GROUP BY b.xsip_regn_no HAVING COUNT(*) = 1) m
        WHERE s.source = 'BSE' AND s.regn_no = m.xsip_regn_no AND s.folio_id IS NULL""")
    # rta_scheme_code is per-AMC (three AMCs all use '02'), so join on
    # (rta_scheme_code, scheme_name) instead. The -I / -L / -L1 variants
    # share ISIN with the base, so they collapse to one scheme_id per name.
    # rta_scheme_code alone is not unique (three AMCs use '02', four use
    # 'MSGP'), and scheme_name can differ between the SIP file and the
    # master only by spacing/punctuation (FLEXICAP vs FLEXI CAP). Strip
    # everything except alphanumerics so both sides compare on the same
    # token set; the HAVING guard still rejects ambiguous groups.
    cur.execute("""UPDATE sips s SET scheme_id = k.scheme_id
        FROM bse_sip b
        JOIN (SELECT m.rta_scheme_code,
                     UPPER(REGEXP_REPLACE(m.scheme_name, '[^A-Za-z0-9]+', '', 'g')) AS norm_name,
                     MIN(x.scheme_id) AS scheme_id
              FROM bse_scheme_master m JOIN schemes x ON x.isin = UPPER(TRIM(m.isin))
              GROUP BY m.rta_scheme_code,
                       UPPER(REGEXP_REPLACE(m.scheme_name, '[^A-Za-z0-9]+', '', 'g'))
              HAVING COUNT(DISTINCT x.scheme_id) = 1) k
          ON k.rta_scheme_code = b.rta_scheme_code
         AND k.norm_name = UPPER(REGEXP_REPLACE(b.scheme_name, '[^A-Za-z0-9]+', '', 'g'))
        WHERE s.source = 'BSE' AND s.regn_no = b.xsip_regn_no AND s.scheme_id IS NULL""")

    # A BSE-registered SIP carries the same XSIP Regn No on the AMC side:
    # cams_wbr49_sip.request_ref_no and kfin_mfsd243_sip.reg_slno.
    # Propagate links across all three sips rows so whichever side resolved
    # client_id / folio_id / scheme_id first fills the others. Each query is
    # guarded with HAVING COUNT(*) = 1 so an ambiguous reference (same value
    # on multiple rows on the opposite side) is skipped, not mis-joined.

    # CAMS sips <- BSE sips
    cur.execute("""UPDATE sips s SET
          client_id = COALESCE(s.client_id, m.client_id),
          folio_id  = COALESCE(s.folio_id,  m.folio_id),
          scheme_id = COALESCE(s.scheme_id, m.scheme_id)
        FROM (SELECT cs.source AS src, c.auto_trno,
                     MAX(bs.client_id) AS client_id,
                     MAX(bs.folio_id)  AS folio_id,
                     MAX(bs.scheme_id) AS scheme_id
              FROM cams_wbr49_sip c
              JOIN sips cs ON cs.source = 'CAMS:' || UPPER(TRIM(c.amc_code))
                          AND cs.regn_no = c.auto_trno
              JOIN bse_sip b ON b.xsip_regn_no = c.request_ref_no
              JOIN sips bs ON bs.source = 'BSE' AND bs.regn_no = b.xsip_regn_no
              WHERE COALESCE(c.request_ref_no, '') <> ''
                AND COALESCE(b.xsip_regn_no, '') <> ''
              GROUP BY cs.source, c.auto_trno
              HAVING COUNT(*) = 1) m
        WHERE s.source = m.src AND s.regn_no = m.auto_trno
          AND (s.client_id IS NULL OR s.folio_id IS NULL OR s.scheme_id IS NULL)""")

    # BSE sips <- CAMS sips
    cur.execute("""UPDATE sips s SET
          client_id = COALESCE(s.client_id, m.client_id),
          folio_id  = COALESCE(s.folio_id,  m.folio_id),
          scheme_id = COALESCE(s.scheme_id, m.scheme_id)
        FROM (SELECT bs.source AS src, bs.regn_no,
                     MAX(cs.client_id) AS client_id,
                     MAX(cs.folio_id)  AS folio_id,
                     MAX(cs.scheme_id) AS scheme_id
              FROM bse_sip b
              JOIN sips bs ON bs.source = 'BSE' AND bs.regn_no = b.xsip_regn_no
              JOIN cams_wbr49_sip c ON c.request_ref_no = b.xsip_regn_no
              JOIN sips cs ON cs.source = 'CAMS:' || UPPER(TRIM(c.amc_code))
                          AND cs.regn_no = c.auto_trno
              WHERE COALESCE(c.request_ref_no, '') <> ''
                AND COALESCE(b.xsip_regn_no, '') <> ''
              GROUP BY bs.source, bs.regn_no
              HAVING COUNT(*) = 1) m
        WHERE s.source = m.src AND s.regn_no = m.regn_no
          AND (s.client_id IS NULL OR s.folio_id IS NULL OR s.scheme_id IS NULL)""")

    # ── KFin source-table folio_id backfill ──────────────────────────
    # KFin's mfsd243/205/203 importers use find_folio() (returns None
    # when the folio doesn't exist yet) instead of folio_id() (creates
    # placeholder). If those files arrive before mfsd211 (folio master),
    # their folio_id stays NULL. These passes fill it once the master
    # lands — matched on (rta, amc_code, folio_no), unique in folios
    # so at most one match per row. Idempotent — only fills NULLs.

    # KFin SIPs -> unified `sips` table backfill (kfin_mfsd243_sip has no
    # folio_id column; its raw folio is text, so link via the folios table
    # and fill the sips row that load_mfsd243 created).
    cur.execute("""UPDATE sips s
        SET folio_id  = COALESCE(s.folio_id,  f.folio_id),
            client_id = COALESCE(s.client_id, f.client_id)
        FROM kfin_mfsd243_sip k
        JOIN folios f
          ON f.rta = 'KFIN'
         AND f.amc_code = UPPER(TRIM(k.fund_code))
         AND f.folio_no = TRIM(SPLIT_PART(UPPER(k.folio), '/', 1))
        WHERE s.source = 'KFIN:' || UPPER(TRIM(k.fund_code))
          AND s.regn_no = k.reg_slno
          AND (s.folio_id IS NULL OR s.client_id IS NULL)
          AND COALESCE(k.folio, '') <> ''
          AND COALESCE(k.fund_code, '') <> ''""")

    # KFin brokerage (mfsd205)
    cur.execute("""UPDATE kfin_mfsd205_brokerage b SET folio_id = f.folio_id
        FROM folios f
        WHERE b.folio_id IS NULL
          AND f.rta = 'KFIN'
          AND f.amc_code = UPPER(TRIM(b.fund))
          AND f.folio_no = TRIM(SPLIT_PART(UPPER(b.account_number), '/', 1))
          AND COALESCE(b.account_number, '') <> ''
          AND COALESCE(b.fund, '') <> ''""")

    # KFin AUM (mfsd203)
    cur.execute("""UPDATE kfin_mfsd203_aum a SET folio_id = f.folio_id
        FROM folios f
        WHERE a.folio_id IS NULL
          AND f.rta = 'KFIN'
          AND f.amc_code = UPPER(TRIM(a.fund))
          AND f.folio_no = TRIM(SPLIT_PART(UPPER(a.folio_number), '/', 1))
          AND COALESCE(a.folio_number, '') <> ''
          AND COALESCE(a.fund, '') <> ''""")

    # KFin sips <- BSE sips
    cur.execute("""UPDATE sips s SET
          client_id = COALESCE(s.client_id, m.client_id),
          folio_id  = COALESCE(s.folio_id,  m.folio_id),
          scheme_id = COALESCE(s.scheme_id, m.scheme_id)
        FROM (SELECT ks.source AS src, k.reg_slno,
                     MAX(bs.client_id) AS client_id,
                     MAX(bs.folio_id)  AS folio_id,
                     MAX(bs.scheme_id) AS scheme_id
              FROM kfin_mfsd243_sip k
              JOIN sips ks ON ks.source = 'KFIN:' || UPPER(TRIM(k.fund_code))
                          AND ks.regn_no = k.reg_slno
              JOIN bse_sip b ON b.xsip_regn_no = k.reg_slno
              JOIN sips bs ON bs.source = 'BSE' AND bs.regn_no = b.xsip_regn_no
              WHERE COALESCE(k.reg_slno, '') <> ''
                AND COALESCE(b.xsip_regn_no, '') <> ''
              GROUP BY ks.source, k.reg_slno
              HAVING COUNT(*) = 1) m
        WHERE s.source = m.src AND s.regn_no = m.reg_slno
          AND (s.client_id IS NULL OR s.folio_id IS NULL OR s.scheme_id IS NULL)""")

    # BSE sips <- KFin sips
    cur.execute("""UPDATE sips s SET
          client_id = COALESCE(s.client_id, m.client_id),
          folio_id  = COALESCE(s.folio_id,  m.folio_id),
          scheme_id = COALESCE(s.scheme_id, m.scheme_id)
        FROM (SELECT bs.source AS src, bs.regn_no,
                     MAX(ks.client_id) AS client_id,
                     MAX(ks.folio_id)  AS folio_id,
                     MAX(ks.scheme_id) AS scheme_id
              FROM bse_sip b
              JOIN sips bs ON bs.source = 'BSE' AND bs.regn_no = b.xsip_regn_no
              JOIN kfin_mfsd243_sip k ON k.reg_slno = b.xsip_regn_no
              JOIN sips ks ON ks.source = 'KFIN:' || UPPER(TRIM(k.fund_code))
                          AND ks.regn_no = k.reg_slno
              WHERE COALESCE(k.reg_slno, '') <> ''
                AND COALESCE(b.xsip_regn_no, '') <> ''
              GROUP BY bs.source, bs.regn_no
              HAVING COUNT(*) = 1) m
        WHERE s.source = m.src AND s.regn_no = m.regn_no
          AND (s.client_id IS NULL OR s.folio_id IS NULL OR s.scheme_id IS NULL)""")


def run(report, path, url=None, reports=REPORTS, rename=None, reader=read_rows):
    load, required, table, key = reports[report]
    rows = list(reader(path))
    if rename:
        rows = [(ok, rename(report, r)) for ok, r in rows]
    if not rows or required not in rows[0][1]:
        raise SystemExit(f"Not a {report.upper()} file: column {required} not found")
    errors, seen = [], {}
    with psycopg.connect(url or os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO import_log (report, file_name, rows_in) VALUES (%s,%s,%s) RETURNING id",
                    (report, os.path.basename(path), len(rows)))
        import_id = cur.fetchone()[0]
        columns = table_columns(cur, table)
        known = {n.upper() for n, _ in columns} | {ALIASES[n] for n, _ in columns if n in ALIASES}
        ignored = [h for h in rows[0][1] if h not in known]
        for line, (complete, r) in enumerate(rows, 2):
            try:
                if not complete:
                    raise ValueError("wrong number of columns")
                with conn.transaction():          # a bad row rolls back alone
                    extra = load(cur, r, seen) or {}
                    extra["upload_batch"] = str(import_id)
                    save_source(cur, table, key, columns, r, extra, seen)
            except (ValueError, IndexError, InvalidOperation,
                    psycopg.DataError, psycopg.IntegrityError) as e:
                errors.append(f"row {line}: {e}")
                cur.execute("""INSERT INTO import_errors (import_id, line_no, error, data)
                    VALUES (%s,%s,%s,%s)""", (import_id, line, str(e), Jsonb(r)))
        link_all(cur)
        cur.execute("UPDATE import_log SET rows_failed=%s WHERE id=%s", (len(errors), import_id))
    return len(rows), errors, ignored


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in REPORTS:
        raise SystemExit(__doc__)
    total, errors, ignored = run(sys.argv[1], sys.argv[2])
    print(f"rows: {total}  failed: {len(errors)}")
    if ignored:
        print("file columns with no table column:", ", ".join(ignored))
    for e in errors[:50]:
        print(e)
