"""Application-wide constants. Pure values — no logic, no DB, no network.

Every module that needs a constant imports from here. If a value feels like
a constant but is computed, it goes in cache.py or domain/. This file is
imported at app startup and must stay side-effect free.
"""
from __future__ import annotations

from zoneinfo import ZoneInfo

# ── Time ────────────────────────────────────────────────────────────────────
TZ = ZoneInfo("Asia/Kolkata")

# ── Domain constants ────────────────────────────────────────────────────────
LTCG_EXEMPTION = 125_000           # Rs, FY 2024-25 onwards
LTCG_THRESHOLD_DAYS = 365          # holding period cutoff for LTCG
STCG_RATE = 0.20
LTCG_RATE = 0.125
GRANDFATHER_CUTOFF = "2018-01-31"  # FMV cutoff for LTCG grandfathering

# ── UI ──────────────────────────────────────────────────────────────────────
PAGE_SIZE = 20

# ── NAV fetching ────────────────────────────────────────────────────────────
AMFI_TEXT_URL = "https://www.amfiindia.com/spages/NAVAll.txt"
NAV_HISTORY_URL = "https://portal.amfiindia.com/DownloadNAVHistoryReport_Po.aspx"
LOOKBACK_DELAY_SECONDS = 1.5       # delay between successive AMFI requests

# ── Cache ───────────────────────────────────────────────────────────────────
# TTLs are safety nets, not the primary invalidation mechanism. The primary
# mechanism is cache_epoch() — see cache.py. TTL exists only to bound memory
# growth in a long-lived session.
CACHE_TTL_SECONDS = 86_400