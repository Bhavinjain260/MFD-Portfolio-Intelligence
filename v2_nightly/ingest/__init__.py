"""
ingest package — all upload/parse logic (BSE, CAMS, KFinTech, AMFI NAV,
mailback sync) plus the shared helpers and the data-version counter.

Typical usage:
    from ingest import parse_cams_wbr9_folio, parse_bse_scheme_master
    from ingest.common import bump, current, raw_val
"""
from .common import (
    bump, current,
    raw_val, raw_num,
    format_aum, format_currency, format_brokerage,
    get_credential, set_credential,
    _clean_cols, _read_csv_auto, _batch_id,
    _cams_date_to_iso, _kfin_date_to_iso,
)
from .cams import (
    parse_cams_wbr4_aum,
    parse_cams_wbr9_folio,
    parse_cams_wbr2_transaction,
    parse_cams_wbr49_sip,
    parse_cams_wbr77_brokerage,
)
from .kfin import (
    parse_kfin_mfsd203_aum,
    parse_kfin_mfsd211_folio,
    parse_kfin_mfsd201_transaction,
    parse_kfin_mfsd243_sip,
    parse_kfin_mfsd205_brokerage,
)
from .bse import (
    parse_bse_client_master,
    parse_bse_sip,
    parse_bse_scheme_master,
)
from .amfi_nav import (
    parse_nav_file,
    parse_nav_filepath,
    ingest_nav_file_to_db,
)

__all__ = [
    "bump", "current",
    "raw_val", "raw_num",
    "format_aum", "format_currency", "format_brokerage",
    "get_credential", "set_credential",
    "parse_cams_wbr4_aum", "parse_cams_wbr9_folio", "parse_cams_wbr2_transaction",
    "parse_cams_wbr49_sip", "parse_cams_wbr77_brokerage",
    "parse_kfin_mfsd203_aum", "parse_kfin_mfsd211_folio", "parse_kfin_mfsd201_transaction",
    "parse_kfin_mfsd243_sip", "parse_kfin_mfsd205_brokerage",
    "parse_bse_client_master", "parse_bse_sip", "parse_bse_scheme_master",
    "parse_nav_file", "parse_nav_filepath", "ingest_nav_file_to_db",
]