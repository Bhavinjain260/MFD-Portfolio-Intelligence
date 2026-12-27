"""
KFintech importer: folio master, transactions, SIP, brokerage and AUM.

    python import_kfin.py mfsd211 FILE      (Folio Master)
    python import_kfin.py mfsd201 FILE      (Transaction)
    python import_kfin.py mfsd243 FILE      (SIP)
    python import_kfin.py mfsd205 FILE      (brokerage)
    python import_kfin.py mfsd203 FILE      (AUM)

Import mfsd211 and mfsd201 first.

Needs DATABASE_URL. Uses import_cams.py from the same folder.
"""
import csv
import io
import re
import sys
from datetime import datetime

from import_cams import (clean, client_id, folio_id, norm_folio, norm_name, number,
                         pick_delimiter, run, save_transaction)


def read_rows(path):
    """KFinTech CSV/TSV reader.

    Differs from import_cams.read_rows in three ways:
      - knows about '~' (used by some legacy KFinTech mailback exports)
      - picks the separator by max occurrence with ',' first for tie-breaking
      - decodes UTF-16 LE/BE BOM and UTF-8 BOM
    """
    raw = open(path, "rb").read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")

    first = text.lstrip().split("\n", 1)[0]
    quote = "'" if first.startswith("'") else '"'
    sep = pick_delimiter(first, quote, ",;|~\t")

    rows = [
        r for r in csv.reader(io.StringIO(text.lstrip(), newline=""), delimiter=sep, quotechar=quote)
        if any(c.strip() for c in r)
    ]
    head = [re.sub(r"[^A-Z0-9]+", "_", h.strip().upper()).strip("_") for h in rows[0]]
    for r in rows[1:]:
        complete = len(r) >= len(head) and not any(c.strip() for c in r[len(head):])
        yield complete, dict(zip(head, (c.strip() for c in r)))


# Header names, as handled by the old data_manager.py
FOLIO_HEADERS = {
    'JOINT_NAME_1': 'JOINT_NAME1',
    'JOINT_NAME_2': 'JOINT_NAME2',
    'PHONE_RES_1': 'PHONE_RES1',
    'PHONE_RES_2': 'PHONE_RES2',
    'PHONE_OFF_1': 'PHONE_OFF1',
    'PHONE_OFF_2': 'PHONE_OFF2',
    'BANKACCNO': 'BANK_ACCNO',
    'HOLDER_1_AADHAAR_INFO': 'HOLDER1_AADHAAR',
    'HOLDER_2_AADHAAR_INFO': 'HOLDER2_AADHAAR',
    'HOLDER_3_AADHAAR_INFO': 'HOLDER3_AADHAAR',
    'GUARDIAN_AADHAAR_INFO': 'GUARDIAN_AADHAAR',
    # mfsd211 ships ADDRESS_1 / BANK_ADDRESS_1; DB columns have no underscore
    'ADDRESS_1': 'ADDRESS1',
    'ADDRESS_2': 'ADDRESS2',
    'ADDRESS_3': 'ADDRESS3',
    'BANK_ADDRESS_1': 'BANK_ADDRESS1',
    'BANK_ADDRESS_2': 'BANK_ADDRESS2',
    'BANK_ADDRESS_3': 'BANK_ADDRESS3',
}

MAILBACK_TO_TECHNICAL_ALT = {
    'PRODUCT': 'FMCODE',
    'CODE_FUND_FOLIO': 'TD_ACNO',
    'FOLIO_NUMBER': 'TD_ACNO',
    'NUMBER_SCHEME': 'SMCODE',
    'CODE_DIVIDEND': 'DIVOPT',
    'OPTION_FUND': 'FUNDDESC',
    'DESCRIPTION_TRANSACTION': 'TRDESC',
    'HEAD_TRANSACTION': 'TD_PURRED',
    'NUMBER_SWITCH_REF': 'TD_PURRED',
    'NO_INSTRUMENT': 'CHQNO',
    'NUMBER_INVESTOR': 'INVNAME',
    'NAME_TRANSACTION': 'TRNMODE',
    'MODE_TRANSACTION': 'TRNMODE',
    'STATUS_BRANCH': 'TRNSTAT',
    'NAME_BRANCH': 'TD_BRANCH',
    'NO_TRANSACTION': 'TD_TRNO',
    'NUMBER_TRANSACTION': 'TD_TRNO',
    'DATE_PROCESS': 'TD_PRDT',
    'DATE_TRANSACTION': 'TD_TRDT',
    'DATE_PRICE_LOAD': 'TD_POP',
    'PERCENTAGE_UNITS_AMOUNT_LOAD': 'LOADPER',
    'AMOUNT_AGENT': 'TD_AGENT',
    'AMOUNT_BROKER': 'TD_BROKER',
    'PERCENTAGE_BROKER': 'BROKPER',
    'AMOUNT_COMMISSION': 'BROKCOMM',
    'DATE_CREATED': 'CRDATE',
    'TIME_CREATED': 'CRTIME',
    'ID_APPLICATION': 'TD_APPNO',
    'ID_UNIQUE': 'UNQNO',
    'TYPE_TRANSACTION': 'TD_TRTYPE',
    'DATE_PURCHASE': 'PURDATE',
    'AMOUNT_PURCHASE': 'PURAMT',
    'UNITS_PURCHASE': 'PURUNITS',
    'FLAG_TRANSACTION': 'TRFLAG',
    'DATE_SWITCH_FUND': 'SFUNDDT',
    'DATE_CHEQUE': 'CHQDATE',
    'BANK_CHEQUE': 'CHQBANK',
    'NAV': 'TD_NAV',
    'NO_PREVIOUS_TRANSACTION': 'TD_PTRNO',
    'CHARGE_TRANSACTION': 'TRCHARGES',
    'DATE_SIP_REGISTRATION': 'SIPREGDT',
    'NUMBER_SIP_SERIAL': 'SIPREGSLNO',
    'PERCENTAGE_DIVIDEND': 'DIVPER',
    'COMMON_ACCOUNT_NUMBER': 'CAN',
    'NUMBER_INVESTOR_ID': 'INVID',
    'PAN': 'PAN1',
    'REMARKS': 'NCTREMARKS',
    'STATE_INVESTOR': 'INVSTATE',
    'FLAG_ELECTRONIC_TRANSACTION': 'ELECTRXNFLAG',
    'IHNO': 'IHNO',
    'BRANCHCODE': 'BRANCHCODE',
    'INWARDNO': 'INWARDNO',
    'STT': 'STT',
}

MAILBACK_TO_TECHNICAL = {
    'PRODUCT_CODE': 'FMCODE',
    'FUND': 'TD_FUND',
    'FOLIO_NUMBER': 'TD_ACNO',
    'SCHEME_CODE': 'SMCODE',
    'DIVIDEND_OPTION': 'DIVOPT',
    'FUND_DESCRIPTION': 'FUNDDESC',
    'TRANSACTION_HEAD': 'TD_PURRED',
    'TRANSACTION_NUMBER': 'TD_TRNO',
    'INVESTOR_NAME': 'INVNAME',
    'TRANSACTION_MODE': 'TRNMODE',
    'TRANSACTION_STATUS': 'TRNSTAT',
    'BRANCH_NAME': 'TD_BRANCH',
    'BRANCH_TRANSACTION_NO': 'ISCTRNO',
    'TRANSACTION_DATE': 'TD_TRDT',
    'PROCESS_DATE': 'TD_PRDT',
    'PRICE': 'TD_POP',
    'LOAD_PERCENTAGE': 'LOADPER',
    'UNITS': 'TD_UNITS',
    'AMOUNT': 'TD_AMT',
    'LOAD_AMOUNT': 'LOAD1',
    'AGENT_CODE': 'TD_AGENT',
    'SUB_BROKER_CODE': 'TD_BROKER',
    'BROKERAGE_PERCENTAGE': 'BROKPER',
    'COMMISSION': 'BROKCOMM',
    'INVESTOR_ID': 'INVID',
    'REPORT_DATE': 'CRDATE',
    'REPORT_TIME': 'CRTIME',
    'TRANSACTION_SUB': 'TRNSUB',
    'APPLICATION_NUMBER': 'TD_APPNO',
    'TRANSACTION_ID': 'UNQNO',
    'TRANSACTION_DESCRIPTION': 'TRDESC',
    'TRANSACTION_TYPE': 'TD_TRTYPE',
    'PURCHASE_DATE': 'PURDATE',
    'PURCHASE_AMOUNT': 'PURAMT',
    'PURCHASE_UNITS': 'PURUNITS',
    'TRANSACTION_FLAG': 'TRFLAG',
    'SWITCH_FUND_DATE': 'SFUNDDT',
    'INSTRUMENT_DATE': 'CHQDATE',
    'INSTRUMENT_BANK': 'CHQBANK',
    'NAV': 'TD_NAV',
    'PURCHASE_TRANSACTION_NO': 'TD_PTRNO',
    'STT': 'STT',
    'IHNO': 'IHNO',
    'BRANCH_CODE': 'BRANCHCODE',
    'INWARD_NUMBER': 'INWARDNO',
    'REMARKS': 'NCTREMARKS',
    'PAN1': 'PAN1',
    'TRCHARGES': 'TRCHARGES',
    'SIP_REGN_DATE': 'SIPREGDT',
    'DIVPER': 'DIVPER',
    'GUARDPANNO': 'GUARDPANNO',
    'INVESTORSTATE': 'INVSTATE',
    'COMMON_ACCOUNT_NUMBER': 'CAN',
    'EXCHANGE_ORGTRTYPE': 'EXCHORGTRTYPE',
    'ELECTRONIC_TRANSACTION_FLAG': 'ELECTRXNFLAG',
}


SIP_HEADERS = {
    "ECSBANKNAME": "ECS_BANK_NAME", "ECSACNO": "ECS_ACNO", "ECSHOLDERNAME": "ECS_HOLDER_NAME",
    "REGSLNO": "REG_SLNO", "INVDPID": "INV_DP_ID", "INVCLIENTID": "INV_CLIENT_ID",
    "DP_INVNAME": "DP_INV_NAME", "MODIFYFLAG": "MODIFY_FLAG",
    # mfsd243 ships concatenated headers; DB columns are underscored
    "REGISTRATIONDATE": "REGISTRATION_DATE",
    "AGENTCODE": "AGENT_CODE",
    "AGENTNAME": "AGENT_NAME",
    "SIPTYPE": "SIP_TYPE",
    "TERMINATEDATE": "TERMINATE_DATE",
    "TOPRODUCTCODE": "TO_PRODUCT_CODE",
    "TOSCHEMENAME": "TO_SCHEME_NAME",
}

# brokerage: our column -> other headers, in order of preference
BROKERAGE_HEADERS = {
    "PRODUCT_CODE": ("PRODUCT", "PRODCODE"), "FUND_DESCRIPTION": ("FUND_DESC", "SCHEME_NAME"),
    "FUND": ("FUND_CODE", "AMC_CODE"), "SCHEME": ("SCHEME_NAME",), "PLAN": ("PLAN_TYPE",),
    "OPTION": ("PLAN_OPTION",), "ACCOUNT_NUMBER": ("ACCT_NO", "FOLIO", "FOLIO_NO"),
    "APPLICATION_NUMBER": ("APP_NO", "TRXN_NO"), "INVESTOR_NAME": ("INV_NAME", "NAME"),
    "ADDRESS1": ("ADDR1", "ADDRESS_1"), "ADDRESS2": ("ADDR2", "ADDRESS_2"),
    "ADDRESS3": ("ADDR3", "ADDRESS_3"), "PINCODE": ("PIN",),
    "TRANSACTION_DESCRIPTION": ("TRXN_DESC", "DESCRIPTION"), "FROM_DATE": ("START_DATE",),
    "TO_DATE": ("END_DATE",), "AMOUNT": ("TRXN_AMT", "AMOUNT_IN_RS"),
    "TRANSACTION_DATE": ("TRXN_DATE", "TRADE_DATE"), "PROCESS_DATE": ("PROCESSED_DATE",),
    "PERCENTAGE": ("BROKERAGE_PCT",),
    "BROKERAGE": ("BROK_AMT", "BROKERAGE_AMT", "BROKERAGE_AMOUNT", "COMMISSION", "BROKERAGE_IN_RS"),
    "SUB_BROKER": ("SUB_BROKER_CODE",), "ACCOUNT_TYPE": ("ACCT_TYPE",),
    "BROKERAGE_HEAD": ("BROK_HEAD",), "BROKERAGE_TYPE": ("BROK_TYPE",),
    "TRANSACTION_NUMBER": ("TRXN_NO", "TRANSACTION_NO"), "BRANCH_CODE": ("BRANCH",),
    "CHEQUE_NUMBER": ("CHEQUE_NO",), "WARRANT_NUMBER": ("WARRANT_NO",),
    "AVERAGE_ASSETS": ("AVG_AUM",), "TRANSACTION_ID": ("TRXN_ID",),
    "TRANSACTION_HEAD": ("TRXN_HEAD",), "ADJUSTMENT_FLAG": ("ADJ_FLAG",),
    "GROSS_BROKERAGE": ("GROSS_BROK", "GROSS_COMMISSION", "GROSSBROKERAGE"),
    "STT_AMOUNT": ("STT", "STTAMOUNT"), "EDUCESS_AMOUNT": ("EDUCESS", "CESS", "EDUCESSAMOUNT"),
    "TRAN_TYPE_CODE": ("TRXN_TYPE", "TRANTYPECODE"),
}
BROKERAGE_NUMBERS = ("AMOUNT", "UNITS", "PERCENTAGE", "BROKERAGE", "GROSS_BROKERAGE", "STT_AMOUNT",
                     "EDUCESS_AMOUNT", "DAILY_PRODUCT", "CUMULATIVE_NAV", "AVERAGE_ASSETS")


def rename_brokerage(r):
    out, used = dict(r), set()
    for column, others in BROKERAGE_HEADERS.items():
        if column not in out:
            found = next((h for h in others if h in r), None)
            if found:
                out[column] = r[found]
                used.add(found)
    for h in used:
        out.pop(h, None)
    for column in BROKERAGE_NUMBERS:          # drop currency marks; "-" means empty
        if column in out:
            v = out[column]
            for mark in ("\u20b9", "Rs.", "Rs", "INR"):
                v = v.replace(mark, "")
            out[column] = "" if v.strip() == "-" else v.strip()
    # part of the unique key: an empty value would be inserted again on every import
    out["PERCENTAGE"] = out.get("PERCENTAGE") or "0"
    return out


MFSD203_HEADERS = {"ADDRESS_1": "ADDRESS1", "ADDRESS_2": "ADDRESS2", "ADDRESS_3": "ADDRESS3"}


def rename(report, r):
    if report == "mfsd203":
        return {MFSD203_HEADERS.get(k, k): v for k, v in r.items()}
    if report == "mfsd205":
        return rename_brokerage(r)
    if report == "mfsd243":
        return {SIP_HEADERS.get(k, k): v for k, v in r.items()}
    if report == "mfsd211":
        mapping = FOLIO_HEADERS
    elif "TD_TRNO" in r:
        return r
    elif "TRANSACTION_NUMBER" in r:
        mapping = MAILBACK_TO_TECHNICAL
    else:
        mapping = MAILBACK_TO_TECHNICAL_ALT
    return {mapping.get(k, k): v for k, v in r.items()}


def load_mfsd211(cur, r, seen):
    cid = client_id(cur, r.get("PAN_NUMBER"), "", norm_name(r.get("INVESTOR_NAME")))
    folio_id(cur, r.get("FUND"), r.get("FOLIO"), cid, rta="KFIN")


def load_mfsd201(cur, r, seen):
    fid = folio_id(cur, r.get("TD_FUND"), r.get("TD_ACNO"), rta="KFIN")
    trxn_no = r.get("TD_TRNO")
    if not trxn_no:
        raise ValueError("missing TD_TRNO")
    date = datetime.strptime(r.get("TD_TRDT", ""), "%d/%m/%Y").date()
    save_transaction(cur, seen, (
        fid, clean(r.get("FMCODE")), trxn_no, date, clean(r.get("TD_PURRED")),
        number(r.get("TD_UNITS")), number(r.get("TD_POP")), number(r.get("TD_AMT"))))
    # A guardian PAN means a minor's folio. The folio master does not carry it.
    name = norm_name(r.get("INVNAME"))
    if clean(r.get("GUARDPANNO")) and name:
        cur.execute("UPDATE folios SET client_id=%s WHERE folio_id=%s",
                    (client_id(cur, "", r.get("GUARDPANNO"), name), fid))
    return {"txn_date_iso": date.isoformat()}


def find_folio(cur, fund, folio):
    """Existing KFin folio only, so a different fund code cannot create a duplicate."""
    cur.execute("SELECT folio_id, amc_code, client_id FROM folios WHERE rta='KFIN' AND folio_no=%s",
                (norm_folio(folio),))
    found = cur.fetchall()
    exact = [f for f in found if f[1] == clean(fund)]
    pick = exact or found
    return (pick[0][0], pick[0][2]) if len(pick) == 1 else (None, None)


def load_mfsd203(cur, r, seen):
    return {"folio_id": find_folio(cur, r.get("FUND"), r.get("FOLIO_NUMBER"))[0]}


def load_mfsd205(cur, r, seen):
    return {"folio_id": find_folio(cur, r.get("FUND"), r.get("ACCOUNT_NUMBER"))[0]}


def load_mfsd243(cur, r, seen):
    regn = r.get("REG_SLNO")
    if not regn:
        raise ValueError("missing REG_SLNO")
    fid, cid = find_folio(cur, r.get("FUND_CODE"), r.get("FOLIO"))
    if cid is None:
        cid = client_id(cur, r.get("PAN"), "", norm_name(r.get("INVESTOR_NAME")))
    source = f"KFIN:{clean(r.get('FUND_CODE'))}"
    status = clean(r.get("STATUS")) or ("CEASED" if r.get("TERMINATE_DATE") else "REGISTERED")
    values = (cid, fid, number(r.get("AMOUNT")), status)
    if seen.setdefault(("sip", source, regn), values) != values:
        raise ValueError(f"two different SIPs share registration number {regn}")
    cur.execute("""INSERT INTO sips (source, regn_no, client_id, folio_id, amount, status)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (source, regn_no) DO UPDATE SET client_id=EXCLUDED.client_id,
          folio_id=EXCLUDED.folio_id, amount=EXCLUDED.amount, status=EXCLUDED.status""",
        (source, regn, *values))


REPORTS = {
    "mfsd211": (load_mfsd211, "FOLIO", "kfin_mfsd211_folio", ("folio", "fund", "product_code")),
    "mfsd201": (load_mfsd201, "TD_TRNO", "kfin_mfsd201_transaction", ("td_acno", "td_trno", "td_fund")),
    "mfsd243": (load_mfsd243, "FOLIO", "kfin_mfsd243_sip", ("reg_slno", "folio", "scheme")),
    "mfsd205": (load_mfsd205, "ACCOUNT_NUMBER", "kfin_mfsd205_brokerage",
                ("transaction_number", "account_number", "from_date", "percentage")),
    "mfsd203": (load_mfsd203, "FOLIO_NUMBER", "kfin_mfsd203_aum",
                ("folio_number", "product_code", "scheme_code", "report_date")),
}

if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in REPORTS:
        raise SystemExit(__doc__)
    total, errors, ignored = run(sys.argv[1], sys.argv[2], reports=REPORTS, rename=rename,
                                 reader=read_rows)
    print(f"rows: {total}  failed: {len(errors)}")
    if ignored:
        print("file columns with no table column:", ", ".join(ignored))
    for e in errors[:50]:
        print(e)