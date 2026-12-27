"""
BSE StAR MF importer: client master, SIP (XSIP) and scheme master.

    python3 import_bse.py client FILE
    python3 import_bse.py sip FILE
    python3 import_bse.py scheme FILE

Needs DATABASE_URL. Excel or delimited text. Uses import_cams.py from the same folder.
"""
import re
import sys

import pandas as pd

from import_cams import (clean, client_id, norm_name, number, read_rows, run, table_columns)

# Header choices, as used by the old data_manager.py
CLIENT_ALIASES = [
    ('client_code', 'ucc'),
    ('member_code', 'member_id'),
    ('primary_holder_first_name', 'first_name'),
    ('primary_holder_middle_name', 'middle_name'),
    ('primary_holder_last_name', 'last_name'),
    ('primary_holder_dob_incorporation', 'primary_holder_dob_incorp', 'dob', 'date_of_birth'),
    ('occupation_code', 'occupation'),
    ('holding_nature', 'mode_of_holding'),
    ('primary_holder_pan', 'pan'),
    ('primary_holder_kyc_type', 'kyc_type'),
    ('primary_holder_ckyc_no', 'primary_holder_ckyc_number', 'ckyc_number'),
    ('second_holder_ckyc_no', 'second_holder_ckyc_number'),
    ('third_holder_ckyc_no', 'third_holder_ckyc_number'),
    ('guardian_ckyc_no', 'guardian_ckyc_number'),
    ('primary_holder_kra_exempt', 'primary_holder_kra_exempt_ref'),
    ('second_holder_kra_exempt', 'second_holder_kra_exempt_ref'),
    ('third_holder_kra_exempt', 'third_holder_kra_exempt_ref'),
    ('guardian_kra_exempt', 'guardian_exempt_ref_no'),
    ('aadhaar_updated', 'aadhaar_flag'),
    ('email_declaration_flag', 'email_decl_flag'),
    ('mobile_declaration_flag', 'mobile_decl_flag'),
    ('email', 'primary_holder_email'),
    ('indian_mobile_no', 'mobile', 'mobile_no', 'mobile_number', 'phone', 'contact_no', 'primary_holder_mobile'),
    ('communication_mode', 'comm_mode'),
    ('address1', 'address_1', 'address_line_1'),
    ('address2', 'address_2'),
    ('address3', 'address_3'),
    ('pincode', 'pin_code'),
    ('created_at', 'creation_date'),
    ('last_modified_at', 'last_modified_date'),
    ('second_holder_email_declaration', 'second_holder_email_decl'),
    ('second_holder_mobile_declaration', 'second_holder_mobile_decl'),
    ('third_holder_email_declaration', 'third_holder_email_decl'),
    ('third_holder_mobile_declaration', 'third_holder_mobile_decl'),
    # BSE file headers that don't match DB columns verbatim
    ('cdsl_cltid', 'cdslcltid'),
    ('nsdl_dpid', 'nsdldpid'),
    ('nsdl_cltid', 'nsdlcltid'),
    ('foreign_address1', 'foreign_address_1'),
    ('foreign_address2', 'foreign_address_2'),
    ('foreign_address3', 'foreign_address_3'),
    ('foreign_city', 'foreign_address_city'),
    ('foreign_pincode', 'foreign_address_pincode'),
    ('foreign_state', 'foreign_address_state'),
    ('foreign_country', 'foreign_address_country'),
    ('foreign_resi_phone', 'foreign_address_resi_phone'),
    ('foreign_resi_fax', 'foreign_address_fax'),
    ('foreign_off_phone', 'foreign_address_off_phone'),
    ('foreign_off_fax', 'foreign_address_off_fax'),
    ('primary_holder_kra_exempt', 'primary_holder_kra_exempt_ref_no'),
    ('second_holder_kra_exempt', 'second_holder_kra_exempt_ref_no'),
    ('third_holder_kra_exempt', 'third_holder_kra_exempt_ref_no'),
    ('nomination_auth_mode', 'nomination_authentication_mode'),
    ('nomination_auth_date', 'nomination_authentication_date'),
]

SIP_ALIASES = [
    ('xsip_regn_no', 'registration_no', 'regn_no'),
    ('client_code', 'ucc'),
    ('client_name', 'investor_name', 'name'),
    ('status', 'sip_status'),
    ('amc_name', 'amc'),
    ('rta_scheme_code', 'scheme_code'),
    ('frequency_type', 'frequency'),
    ('installments_amt', 'sip_amount', 'amount'),
    ('no_of_installments', 'installments'),
    ('folio_no', 'folio'),
    ('sub_broker_arncode', 'sub_broker_arn_code', 'sub_broker'),
    ('regn_date', 'registration_date'),
    ('pg_bank_reference_no', 'pg_bank_ref_no', 'pg_ref_no'),
    ('primary_holder_email', 'primary_email', 'email'),
    ('primary_holder_mobile', 'primary_mobile', 'mobile'),
    ('health_declaration_flag', 'health_decl_flag'),
]

SCHEME_ALIASES = {
    'unique_no': ['unique no', 'uniqueno', 'unique_no'],
    'scheme_code': ['scheme code', 'scheme_code'],
    'rta_scheme_code': ['rta scheme code', 'rta_scheme_code'],
    'amc_scheme_code': ['amc scheme code', 'amc_scheme_code'],
    'isin': ['isin'],
    'amc_code': ['amc code', 'amc_code'],
    'scheme_type': ['scheme type', 'scheme_type'],
    'scheme_plan': ['scheme plan', 'scheme_plan'],
    'scheme_name': ['scheme name', 'scheme_name'],
    'purchase_allowed': ['purchase allowed', 'purchase_allowed'],
    'purchase_transaction_mode': ['purchase transaction mode', 'purchase_transaction_mode'],
    'min_purchase_amount': ['minimum purchase amount', 'min_purchase_amount'],
    'additional_purchase_amount': ['additional purchase amount', 'additional_purchase_amount'],
    'max_purchase_amount': ['maximum purchase amount', 'max_purchase_amount'],
    'purchase_amount_multiplier': ['purchase amount multiplier', 'purchase_amount_multiplier'],
    'purchase_cutoff_time': ['purchase cutoff time', 'purchase_cutoff_time'],
    'redemption_allowed': ['redemption allowed', 'redemption_allowed'],
    'redemption_transaction_mode': ['redemption transaction mode', 'redemption_transaction_mode'],
    'min_redemption_qty': ['minimum redemption qty', 'min_redemption_qty'],
    'redemption_qty_multiplier': ['redemption qty multiplier', 'redemption_qty_multiplier'],
    'max_redemption_qty': ['maximum redemption qty', 'max_redemption_qty'],
    'redemption_amount_min': ['redemption amount - minimum', 'redemption amount minimum', 'redemption_amount_minimum', 'redemption_amount_min'],
    'redemption_amount_max': ['redemption amount maximum', 'redemption amount - maximum', 'redemption_amount – maximum', 'redemption_amount_maximum', 'redemption_amount_max'],
    'redemption_amount_multiple': ['redemption amount multiple', 'redemption_amount_multiple'],
    'redemption_cutoff_time': ['redemption cut off time', 'redemption cutoff time', 'redemption_cutoff_time'],
    'rta_agent_code': ['rta agent code', 'rta_agent_code'],
    'amc_active_flag': ['amc active flag', 'amc_active_flag'],
    'dividend_reinvestment_flag': ['dividend reinvestment flag', 'dividend_reinvestment_flag'],
    'sip_flag': ['sip flag', 'sip_flag'],
    'stp_flag': ['stp flag', 'stp_flag'],
    'swp_flag': ['swp flag', 'swp_flag'],
    'switch_flag': ['switch flag', 'switch_flag'],
    'settlement_type': ['settlement type', 'settlement_type'],
    'amc_ind': ['amc_ind', 'amc ind'],
    'face_value': ['face value', 'face_value'],
    'start_date': ['start date', 'start_date'],
    'end_date': ['end date', 'end_date'],
    'exit_load_flag': ['exit load flag', 'exit_load_flag'],
    'exit_load': ['exit load', 'exit_load'],
    'lock_in_period_flag': ['lock-in period flag', 'lock in period flag', 'lock_in_period_flag'],
    'lock_in_period': ['lock-in period', 'lock in period', 'lock_in_period'],
    'channel_partner_code': ['channel partner code', 'channel_partner_code'],
    'reopening_date': ['reopening date', 'reopening_date'],
}


def norm_header(h) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", str(h).upper()).strip("_")


def _excel_cell(v):
    """Excel numeric cells come back as floats ("12345.0"); recover the integer form."""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, int):
        return str(v)
    return str(v).strip()


def read_bse(path):
    if not path.lower().endswith((".xlsx", ".xls")):
        yield from read_rows(path)
        return
    df = pd.read_excel(path, dtype=object).fillna("")
    head = [norm_header(h) for h in df.columns]
    for values in df.itertuples(index=False, name=None):
        yield True, dict(zip(head, (_excel_cell(v) for v in values)))


_DIRECT_RE = re.compile(r"\bDIRECT\b")


def scheme_reader(path):
    """Yield only regular-plan scheme rows — skip every Direct Plan row.

    Exclusion (not inclusion): schemes like 'FIXED TERM PLAN ...' are regular
    plans whose SCHEME_NAME doesn't say 'REGULAR'. Only rows explicitly
    marked direct (in SCHEME_PLAN or SCHEME_NAME) are dropped.
    The -I / -L / -L1 / -L1-I variants are REGULAR plans and are kept.
    """
    skipped = 0
    for ok, r in read_bse(path):
        plan = (r.get("SCHEME_PLAN") or "").strip().upper()
        name = (r.get("SCHEME_NAME") or "").strip().upper()
        if _DIRECT_RE.search(plan) or _DIRECT_RE.search(name):
            skipped += 1
            continue
        yield ok, r
    if skipped:
        print(f"scheme_reader: skipped {skipped} Direct Plan rows")


def take(r, target, choices):
    """Copy the first header found in choices to the target column name."""
    if target not in r:
        for c in choices:
            if c in r:
                r[target] = r.pop(c)
                return


def bank_and_nominee_choices(column):
    """Other spellings for numbered bank and nominee columns."""
    m = re.match(r"^(ACCOUNT_TYPE|ACCOUNT_NO|MICR_NO|IFSC_CODE|BANK_NAME|BANK_BRANCH|DEFAULT_BANK_FLAG)_(\d)$", column)
    if m:
        name, n = m.groups()
        extra = {"ACCOUNT_NO": ["AC_NO"], "MICR_NO": ["MICR"], "IFSC_CODE": ["IFSC"],
                 "BANK_BRANCH": ["BRANCH"]}.get(name, [])
        return [f"{p}_{n}" for p in extra] + [f"BANK{n}_{x}" for x in [name, *extra]] + [f"BANK_{name}_{n}"]
    m = re.match(r"^(BANK)(\d)_(.+)$", column)
    if m:
        return [f"BANK_{m[2]}_{m[3]}", f"{m[3]}_{m[2]}"]
    m = re.match(r"^(?:NOMINEE|NOM)(\d)_(.+)$", column)
    if m:
        n, rest = m.groups()
        other = {"NAME": [], "APPLICABLE_PCT": ["PERCENTAGE", "APPLICABLE"], "MINOR_FLAG": ["IS_MINOR"],
                 "GUARDIAN": ["GUARDIAN_NAME"], "MOB": ["MOBILE"], "ADD1": ["ADDRESS1"],
                 "ADD2": ["ADDRESS2"], "ADD3": ["ADDRESS3"], "PIN": ["PINCODE"]}.get(rest, [])
        out = []
        for x in [rest, *other]:
            out += [f"NOMINEE{n}_{x}", f"NOMINEE_{n}_{x}", f"NOM{n}_{x}", f"NOM_{n}_{x}"]
        return out
    return []


def renamer(columns):
    def rename(report, row):
        r = {k: ("" if v.upper() in ("-", "NA", "N.A.", "NAN") and k not in ("CLIENT_CODE",) else v)
             for k, v in row.items()}
        if report == "scheme":
            for target, choices in SCHEME_ALIASES.items():
                take(r, norm_header(target), [norm_header(c) for c in choices])
        else:
            for choices in (CLIENT_ALIASES if report == "client" else SIP_ALIASES):
                names = [c.upper() for c in choices]
                target = next((c for c in names if c.lower() in columns), None)
                if target:
                    take(r, target, names)
            for column in columns:
                take(r, column.upper(), bank_and_nominee_choices(column.upper()))
        return r
    return rename


def load_client(cur, r, seen):
    ucc = r.get("CLIENT_CODE")
    if not ucc:
        raise ValueError("missing client code")
    name = norm_name(" ".join(r.get(f"PRIMARY_HOLDER_{p}_NAME", "") for p in ("FIRST", "MIDDLE", "LAST")))
    cid = client_id(cur, r.get("PRIMARY_HOLDER_PAN"), r.get("GUARDIAN_PAN"), name)
    if cid:                                    # without a PAN the row is stored but not linked
        cur.execute("""INSERT INTO client_uccs (ucc, client_id) VALUES (%s,%s)
            ON CONFLICT (ucc) DO UPDATE SET client_id=EXCLUDED.client_id""", (ucc, cid))


def load_sip(cur, r, seen):
    regn = r.get("XSIP_REGN_NO")
    if not regn or not r.get("CLIENT_CODE"):
        raise ValueError("missing registration number or client code")
    cur.execute("""INSERT INTO sips (source, regn_no, amount, status) VALUES ('BSE',%s,%s,%s)
        ON CONFLICT (source, regn_no) DO UPDATE SET amount=EXCLUDED.amount, status=EXCLUDED.status""",
        (regn, number(r.get("INSTALLMENTS_AMT")), clean(r.get("STATUS"))))


def load_scheme(cur, r, seen):
    if not r.get("SCHEME_CODE") and not r.get("RTA_SCHEME_CODE"):
        raise ValueError("missing scheme code")
    isin, code = clean(r.get("ISIN")), clean(r.get("CHANNEL_PARTNER_CODE"))
    if not isin:
        raise ValueError("missing ISIN")
    cur.execute("""INSERT INTO schemes (isin, name) VALUES (%s,%s)
        ON CONFLICT (isin) DO UPDATE SET name=EXCLUDED.name RETURNING scheme_id""",
        (isin, r.get("SCHEME_NAME")))
    sid = cur.fetchone()[0]
    if code:
        agent = clean(r.get("RTA_AGENT_CODE"))
        rtas = ["CAMS"] if "CAMS" in agent else ["KFIN"] if ("KARVY" in agent or "KFIN" in agent) else ["CAMS", "KFIN"]
        for rta in rtas:
            cur.execute("""INSERT INTO scheme_codes (rta, code, scheme_id) VALUES (%s,%s,%s)
                ON CONFLICT (rta, code) DO NOTHING""", (rta, code, sid))


REPORTS = {
    "client": (load_client, "CLIENT_CODE", "bse_client_master", ("client_code",)),
    "sip": (load_sip, "XSIP_REGN_NO", "bse_sip", ("xsip_regn_no",)),
    "scheme": (load_scheme, "RTA_SCHEME_CODE", "bse_scheme_master", ("scheme_code", "rta_scheme_code")),
}


def import_bse(report, path, url=None):
    import os
    import psycopg
    with psycopg.connect(url or os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
        columns = {name for name, _ in table_columns(cur, REPORTS[report][2])}
    reader = scheme_reader if report == "scheme" else read_bse
    return run(report, path, url, reports=REPORTS, rename=renamer(columns), reader=reader)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in REPORTS:
        raise SystemExit(__doc__)
    total, errors, ignored = import_bse(sys.argv[1], sys.argv[2])
    print(f"rows: {total}  failed: {len(errors)}")
    if ignored:
        print("file columns with no table column:", ", ".join(ignored))
    for e in errors[:50]:
        print(e)
