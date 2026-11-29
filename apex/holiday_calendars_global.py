"""Track F — Frozen Global Exchange Holiday Closure Calendar Table (2020–2028) & Projection-to-15 Engine.

Fulfills the frozen-table and projection prerequisites of `docs/pending/holiday_fade_global_calendars.md`
(sister registration of `apex/holiday_fade.py`, HL_EDGE #131).

Covers 7 global regions / 9 major cash equity exchanges for 2020–2028 inclusive:
  - HK:          `HKEX`        (Hong Kong Exchanges and Clearing / SEHK; Mon–Fri)
  - KOREA:       `KRX`         (Korea Exchange; Mon–Fri)
  - INDIA:       `NSE`         (National Stock Exchange of India / BSE; Mon–Fri)
  - MIDDLE_EAST: `TADAWUL`     (Saudi Exchange; Sun–Thu trading week, Fri–Sat weekend)
                 `UAE_ADX_DFM` (Abu Dhabi Securities Exchange & Dubai Financial Market;
                               Sun–Thu in 2020–2021, Mon–Fri from 2022-01-03)
  - US:          `NYSE`        (New York Stock Exchange; Mon–Fri)
  - JAPAN:       `TSE`         (Tokyo Stock Exchange / JPX; Mon–Fri)
  - EUROPE:      `EURONEXT`    (Euronext Amsterdam/Paris/Brussels/Lisbon; Mon–Fri)
                 `XETRA`       (Deutsche Börse Xetra Frankfurt; Mon–Fri)

Published source & provenance notes (read 2026-11-29):
  - `HKEX`, `KRX`, `TSE` (2026-11..2028-01): bit-for-bit aligned with `apex/holiday_fade.py`
    (SEHK circular CT 077, KRX 2027 calendar guidelines, JPX Market Holidays 2026/2027 + standing Jan 1–3).
    2020–2026 historical dates from published exchange circulars; 2028 statutory & Lunar New Year / Chuseok /
    Golden Week dates from published 2028 calendar schedules.
  - `NYSE` (2020–2028): aligned bit-for-bit with `apex/venue_calendar.py` (2026–2027) and NYSE official
    published holiday calendar (https://www.nyse.com/trade/hours-calendars; Juneteenth added 2022;
    Jan 1 2028 Saturday not weekday-observed). Unscheduled closures (e.g. mourning days) excluded per
    `docs/pending/holiday_fade_global_calendars.md` ("table must be known in advance").
  - `NSE` (2020–2028): NSE Equity/F&O circulars for 2020–2026; 2027–2028 scheduled gazetted/festive weekday
    closures (Diwali Muhurat special-evening days are regular-session closed).
  - `TADAWUL` & `UAE_ADX_DFM` (2020–2028): Saudi Exchange / SAMA / UAE SCA circulars for 2020–2026;
    2027–2028 Eid al-Fitr / Eid al-Adha dates explicitly tagged in `PROVISIONAL_ISLAMIC_LUNAR_DATES`
    because Islamic-lunar closures shift ~11 days/yr and require official moon-sighting confirmation before
    counting as live events (`docs/pending/holiday_fade_global_calendars.md`).
  - `EURONEXT` & `XETRA` (2020–2028): Euronext & Deutsche Börse TARGET2 trading calendars
    (Xetra closed Dec 24 & Dec 31 when weekdays; Euronext half-day on Dec 24 & Dec 31, full closed Dec 25/26,
    Jan 1, Good Friday, Easter Monday, May 1).
  - `XYZ_MARKETS_BY_EXCHANGE`: verified against local `data/hl/xyz/universe.json` on 2026-11-29.
    India (`NSE`) has 3 live `xyz:` markets (`xyz:RELIANCE`, `xyz:JIO`, `xyz:NIFTY`); Middle East
    (`TADAWUL`, `UAE_ADX_DFM`) currently has 0 live `xyz:` markets (honestly empty, never padded).

Hard invariants:
  - `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`.
  - Pure stdlib + exact `decimal.Decimal`; zero `apex.live`, zero network calls, zero subprocesses.
  - Same-reopen-day closures across exchanges merge into ONE deduplicated observation event so multi-exchange
    holidays (Lunar New Year, Golden Week, Easter, Eid) never inflate event counts.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

# --------------------------------------------------------------------------- safety & schema markers
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.holiday_calendars_global.v1"

YEAR_MIN: int = 2020
YEAR_MAX: int = 2028
DEFAULT_REGISTERED_DATE: str = "2026-11-29"
DEFAULT_PROJECTION_END: str = "2028-12-31"
DEFAULT_DEADLINE_DATE: str = "2027-12-31"
DEFAULT_MIN_EVENTS: int = 15

_CALC_CTX = Context(prec=50)
_Q2 = Decimal("0.01")
_DAYS_PER_MONTH = Decimal("30.4375")  # 365.25 / 12

# --------------------------------------------------------------------------- exchanges, regions & aliases
EXCHANGES: Tuple[str, ...] = (
    "HKEX",
    "KRX",
    "NSE",
    "TADAWUL",
    "UAE_ADX_DFM",
    "NYSE",
    "TSE",
    "EURONEXT",
    "XETRA",
)

EXCHANGE_REGIONS: Dict[str, str] = {
    "HKEX": "HK",
    "KRX": "KOREA",
    "NSE": "INDIA",
    "TADAWUL": "MIDDLE_EAST",
    "UAE_ADX_DFM": "MIDDLE_EAST",
    "NYSE": "US",
    "TSE": "JAPAN",
    "EURONEXT": "EUROPE",
    "XETRA": "EUROPE",
}

REGION_EXCHANGES: Dict[str, Tuple[str, ...]] = {
    "HK": ("HKEX",),
    "KOREA": ("KRX",),
    "INDIA": ("NSE",),
    "MIDDLE_EAST": ("TADAWUL", "UAE_ADX_DFM"),
    "US": ("NYSE",),
    "JAPAN": ("TSE",),
    "EUROPE": ("EURONEXT", "XETRA"),
}

EXCHANGE_ALIASES: Dict[str, str] = {
    "HK": "HKEX",
    "SEHK": "HKEX",
    "KOREA": "KRX",
    "KR": "KRX",
    "INDIA": "NSE",
    "NSE_BSE": "NSE",
    "BSE": "NSE",
    "SAUDI": "TADAWUL",
    "SA": "TADAWUL",
    "UAE": "UAE_ADX_DFM",
    "ADX": "UAE_ADX_DFM",
    "DFM": "UAE_ADX_DFM",
    "AE": "UAE_ADX_DFM",
    "US": "NYSE",
    "NASDAQ": "NYSE",
    "JPX": "TSE",
    "JAPAN": "TSE",
    "JP": "TSE",
    "EU": "EURONEXT",
    "DE": "XETRA",
    "FRANKFURT": "XETRA",
}

# Verified against `data/hl/xyz/universe.json` on 2026-11-29 (zero padding for exchanges without xyz listings)
XYZ_MARKETS_BY_EXCHANGE: Dict[str, Tuple[str, ...]] = {
    "HKEX": ("xyz:MINIMAX", "xyz:ZHIPU", "xyz:SHEIN"),
    "KRX": ("xyz:SKHX", "xyz:SMSN", "xyz:HYUNDAI", "xyz:KR200"),
    "NSE": ("xyz:RELIANCE", "xyz:JIO", "xyz:NIFTY"),
    "TADAWUL": (),
    "UAE_ADX_DFM": (),
    "NYSE": (
        "xyz:AAPL", "xyz:NVDA", "xyz:TSLA", "xyz:MSFT", "xyz:AMZN",
        "xyz:GOOGL", "xyz:META", "xyz:SP500", "xyz:XYZ100",
    ),
    "TSE": ("xyz:KIOXIA", "xyz:SOFTBANK", "xyz:JP225"),
    "EURONEXT": ("xyz:ASML",),
    "XETRA": (),
}

EXCHANGE_METADATA: Dict[str, Dict[str, Any]] = {
    "HKEX": {
        "region": "HK",
        "name": "Hong Kong Exchanges and Clearing (SEHK)",
        "trading_week": "MON_FRI",
        "timezone": "Asia/Hong_Kong",
        "source": "HKEX/SEHK published circulars (2020-2027 incl. CT 077) + 2028 statutory/lunar schedule",
    },
    "KRX": {
        "region": "KOREA",
        "name": "Korea Exchange",
        "trading_week": "MON_FRI",
        "timezone": "Asia/Seoul",
        "source": "KRX published calendars (2020-2027) + 2028 statutory/lunar schedule",
    },
    "NSE": {
        "region": "INDIA",
        "name": "National Stock Exchange of India",
        "trading_week": "MON_FRI",
        "timezone": "Asia/Kolkata",
        "source": "NSE Equity/F&O circulars (2020-2026) + 2027-2028 scheduled gazetted/festive calendar",
    },
    "TADAWUL": {
        "region": "MIDDLE_EAST",
        "name": "Saudi Exchange (Tadawul)",
        "trading_week": "SUN_THU",
        "timezone": "Asia/Riyadh",
        "source": "Saudi Exchange / SAMA circulars (2020-2026) + provisional 2027-2028 Eid projections",
    },
    "UAE_ADX_DFM": {
        "region": "MIDDLE_EAST",
        "name": "Abu Dhabi Securities Exchange & Dubai Financial Market",
        "trading_week": "SUN_THU_UNTIL_2021_THEN_MON_FRI",
        "mon_fri_effective_date": "2022-01-03",
        "timezone": "Asia/Dubai",
        "source": "UAE SCA / ADX / DFM circulars (2020-2026) + provisional 2027-2028 Eid projections",
    },
    "NYSE": {
        "region": "US",
        "name": "New York Stock Exchange",
        "trading_week": "MON_FRI",
        "timezone": "America/New_York",
        "source": "NYSE official Holidays & Trading Hours 2020-2028 (scheduled closures only)",
    },
    "TSE": {
        "region": "JAPAN",
        "name": "Tokyo Stock Exchange (JPX)",
        "trading_week": "MON_FRI",
        "timezone": "Asia/Tokyo",
        "source": "JPX Market Holidays (2020-2027) + 2028 statutory & standing Jan 1-3 / Dec 31 schedule",
    },
    "EURONEXT": {
        "region": "EUROPE",
        "name": "Euronext (Amsterdam/Paris/Brussels/Lisbon)",
        "trading_week": "MON_FRI",
        "timezone": "Europe/Paris",
        "source": "Euronext Cash/Derivatives TARGET2 full-day closure schedule 2020-2028",
    },
    "XETRA": {
        "region": "EUROPE",
        "name": "Deutsche Boerse Xetra (Frankfurt)",
        "trading_week": "MON_FRI",
        "timezone": "Europe/Berlin",
        "source": "Deutsche Boerse Xetra TARGET2 + Dec 24/31 trading calendar 2020-2028",
    },
}

# --------------------------------------------------------------------------- frozen 2020-2028 holiday tables
# Every date below is strictly a scheduled trading weekday for its exchange (verified by unit tests).
GLOBAL_HOLIDAY_CALENDARS: Dict[str, Tuple[str, ...]] = {
    # HKEX (Hong Kong, Mon-Fri). 2026-12-25..2027-12-27 matches apex/holiday_fade.py exactly.
    "HKEX": (
        # 2020
        "2020-01-01", "2020-01-27", "2020-01-28", "2020-04-10", "2020-04-13", "2020-04-30",
        "2020-05-01", "2020-06-25", "2020-07-01", "2020-10-01", "2020-10-02", "2020-10-26",
        "2020-12-25",
        # 2021
        "2021-01-01", "2021-02-12", "2021-02-15", "2021-04-02", "2021-04-05", "2021-04-06",
        "2021-05-19", "2021-06-14", "2021-07-01", "2021-09-22", "2021-10-01", "2021-10-14",
        "2021-12-27",
        # 2022
        "2022-02-01", "2022-02-02", "2022-02-03", "2022-04-05", "2022-04-15", "2022-04-18",
        "2022-05-02", "2022-05-09", "2022-06-03", "2022-07-01", "2022-09-12", "2022-10-04",
        "2022-12-26", "2022-12-27",
        # 2023
        "2023-01-02", "2023-01-23", "2023-01-24", "2023-01-25", "2023-04-05", "2023-04-07",
        "2023-04-10", "2023-05-01", "2023-05-26", "2023-06-22", "2023-10-02", "2023-10-23",
        "2023-12-25", "2023-12-26",
        # 2024
        "2024-01-01", "2024-02-12", "2024-02-13", "2024-03-29", "2024-04-01", "2024-04-04",
        "2024-05-01", "2024-05-15", "2024-06-10", "2024-07-01", "2024-09-18", "2024-10-01",
        "2024-10-11", "2024-12-25", "2024-12-26",
        # 2025
        "2025-01-01", "2025-01-29", "2025-01-30", "2025-01-31", "2025-04-04", "2025-04-18",
        "2025-04-21", "2025-05-01", "2025-05-05", "2025-07-01", "2025-10-01", "2025-10-07",
        "2025-10-29", "2025-12-25", "2025-12-26",
        # 2026 (matches holiday_fade.py on 2026-12-25)
        "2026-01-01", "2026-02-17", "2026-02-18", "2026-02-19", "2026-04-03", "2026-04-06",
        "2026-04-07", "2026-05-01", "2026-05-25", "2026-06-19", "2026-07-01", "2026-10-01",
        "2026-10-19", "2026-12-25",
        # 2027 (exact match with apex/holiday_fade.py HOLIDAYS["HKEX"])
        "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-26", "2027-03-29", "2027-04-05",
        "2027-05-13", "2027-06-09", "2027-07-01", "2027-09-16", "2027-10-01", "2027-10-08",
        "2027-12-27",
        # 2028
        "2028-01-26", "2028-01-27", "2028-01-28", "2028-04-04", "2028-04-14", "2028-04-17",
        "2028-05-01", "2028-05-02", "2028-05-29", "2028-10-02", "2028-10-04", "2028-10-26",
        "2028-12-25", "2028-12-26",
    ),
    # KRX (South Korea, Mon-Fri). 2026-12-25..2027-12-31 matches apex/holiday_fade.py exactly.
    "KRX": (
        # 2020
        "2020-01-01", "2020-01-24", "2020-01-27", "2020-04-15", "2020-04-30", "2020-05-01",
        "2020-05-05", "2020-08-17", "2020-09-30", "2020-10-01", "2020-10-02", "2020-10-09",
        "2020-12-25", "2020-12-31",
        # 2021
        "2021-01-01", "2021-02-11", "2021-02-12", "2021-03-01", "2021-05-05", "2021-05-19",
        "2021-08-16", "2021-09-20", "2021-09-21", "2021-09-22", "2021-10-04", "2021-10-11",
        "2021-12-31",
        # 2022
        "2022-01-31", "2022-02-01", "2022-02-02", "2022-03-01", "2022-03-09", "2022-05-05",
        "2022-06-01", "2022-06-06", "2022-08-15", "2022-09-09", "2022-09-12", "2022-10-03",
        "2022-10-10", "2022-12-30",
        # 2023
        "2023-01-23", "2023-01-24", "2023-03-01", "2023-05-01", "2023-05-05", "2023-05-29",
        "2023-06-06", "2023-08-15", "2023-09-28", "2023-09-29", "2023-10-03", "2023-10-09",
        "2023-12-25", "2023-12-29",
        # 2024
        "2024-01-01", "2024-02-09", "2024-02-12", "2024-03-01", "2024-04-10", "2024-05-01",
        "2024-05-06", "2024-05-15", "2024-06-06", "2024-08-15", "2024-09-16", "2024-09-17",
        "2024-09-18", "2024-10-03", "2024-10-09", "2024-12-25", "2024-12-31",
        # 2025
        "2025-01-01", "2025-01-28", "2025-01-29", "2025-01-30", "2025-03-03", "2025-05-01",
        "2025-05-05", "2025-05-06", "2025-06-06", "2025-08-15", "2025-10-03", "2025-10-06",
        "2025-10-07", "2025-10-08", "2025-10-09", "2025-12-25", "2025-12-31",
        # 2026 (matches holiday_fade.py on 2026-12-25, 2026-12-31)
        "2026-01-01", "2026-02-16", "2026-02-17", "2026-02-18", "2026-03-02", "2026-05-01",
        "2026-05-05", "2026-05-25", "2026-08-17", "2026-09-24", "2026-09-25", "2026-10-05",
        "2026-10-09", "2026-12-25", "2026-12-31",
        # 2027 (exact match with apex/holiday_fade.py HOLIDAYS["KRX"])
        "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-01", "2027-05-03", "2027-05-05",
        "2027-05-13", "2027-07-19", "2027-08-16", "2027-09-14", "2027-09-15", "2027-09-16",
        "2027-10-04", "2027-10-11", "2027-12-27", "2027-12-31",
        # 2028
        "2028-01-26", "2028-01-27", "2028-01-28", "2028-03-01", "2028-05-01", "2028-05-02",
        "2028-05-05", "2028-06-06", "2028-08-15", "2028-10-02", "2028-10-03", "2028-10-04",
        "2028-10-05", "2028-10-09", "2028-12-25", "2028-12-29",
    ),
    # NSE (India, Mon-Fri)
    "NSE": (
        # 2020
        "2020-02-21", "2020-03-10", "2020-04-02", "2020-04-06", "2020-04-10", "2020-04-14",
        "2020-05-01", "2020-05-25", "2020-10-02", "2020-11-16", "2020-11-30", "2020-12-25",
        # 2021
        "2021-01-26", "2021-03-11", "2021-03-29", "2021-04-02", "2021-04-14", "2021-04-21",
        "2021-05-13", "2021-07-21", "2021-08-19", "2021-09-10", "2021-10-15", "2021-11-04",
        "2021-11-05", "2021-11-19",
        # 2022
        "2022-01-26", "2022-03-01", "2022-03-18", "2022-04-14", "2022-04-15", "2022-05-03",
        "2022-08-09", "2022-08-15", "2022-08-31", "2022-10-05", "2022-10-24", "2022-10-26",
        "2022-11-08",
        # 2023
        "2023-01-26", "2023-03-07", "2023-03-30", "2023-04-04", "2023-04-07", "2023-04-14",
        "2023-05-01", "2023-06-29", "2023-08-15", "2023-09-19", "2023-10-02", "2023-10-24",
        "2023-11-14", "2023-11-27", "2023-12-25",
        # 2024
        "2024-01-26", "2024-03-08", "2024-03-25", "2024-03-29", "2024-04-11", "2024-04-17",
        "2024-05-01", "2024-06-17", "2024-07-17", "2024-08-15", "2024-10-02", "2024-11-01",
        "2024-11-15", "2024-12-25",
        # 2025 (verified NSE circular)
        "2025-02-26", "2025-03-14", "2025-03-31", "2025-04-10", "2025-04-14", "2025-04-18",
        "2025-05-01", "2025-08-15", "2025-08-27", "2025-10-02", "2025-10-21", "2025-10-22",
        "2025-11-05", "2025-12-25",
        # 2026 (verified NSE circular)
        "2026-01-26", "2026-03-03", "2026-03-26", "2026-03-31", "2026-04-03", "2026-04-14",
        "2026-05-01", "2026-05-28", "2026-06-26", "2026-09-14", "2026-10-02", "2026-10-20",
        "2026-11-10", "2026-11-24", "2026-12-25",
        # 2027 (verified scheduled weekday closures + consecutive Ambedkar/Ram Navami Apr 14-15)
        "2027-01-26", "2027-03-22", "2027-03-26", "2027-04-14", "2027-04-15", "2027-04-19",
        "2027-05-17", "2027-06-15", "2027-10-29",
        # 2028 (scheduled gazetted & festive weekday closures)
        "2028-01-26", "2028-02-23", "2028-02-28", "2028-03-10", "2028-04-03", "2028-04-14",
        "2028-05-01", "2028-05-05", "2028-08-15", "2028-08-24", "2028-09-28", "2028-10-02",
        "2028-10-17", "2028-10-18", "2028-11-02", "2028-12-25",
    ),
    # TADAWUL (Saudi Exchange, Sun-Thu trading week! Fri=4, Sat=5 are weekends!)
    "TADAWUL": (
        # 2020 (Eid al-Fitr Sun May 24 - Thu May 28; Eid al-Adha Thu Jul 30 - Mon Aug 3; National Day Wed Sep 23)
        "2020-05-24", "2020-05-25", "2020-05-26", "2020-05-27", "2020-05-28",
        "2020-07-30", "2020-08-02", "2020-08-03", "2020-09-23",
        # 2021 (Eid al-Fitr Wed May 12 - Sun May 16; Eid al-Adha Mon Jul 19 - Thu Jul 22; National Day Thu Sep 23)
        "2021-05-12", "2021-05-13", "2021-05-16",
        "2021-07-19", "2021-07-20", "2021-07-21", "2021-07-22", "2021-09-23",
        # 2022 (Founding Day Tue Feb 22; Eid al-Fitr Sun May 1 - Thu May 5; Eid al-Adha Sun Jul 10 - Tue Jul 12; National Day Thu Sep 22)
        "2022-02-22",
        "2022-05-01", "2022-05-02", "2022-05-03", "2022-05-04", "2022-05-05",
        "2022-07-10", "2022-07-11", "2022-07-12", "2022-09-22",
        # 2023 (Founding Day Wed Feb 22; Eid al-Fitr Wed Apr 19 - Mon Apr 24; Eid al-Adha Tue Jun 27 - Sun Jul 2; National Day Sun Sep 24)
        "2023-02-22",
        "2023-04-19", "2023-04-20", "2023-04-23", "2023-04-24",
        "2023-06-27", "2023-06-28", "2023-06-29", "2023-07-02", "2023-09-24",
        # 2024 (Founding Day Thu Feb 22; Eid al-Fitr Mon Apr 8 - Thu Apr 11; Eid al-Adha Sun Jun 16 - Wed Jun 19; National Day Mon Sep 23)
        "2024-02-22",
        "2024-04-08", "2024-04-09", "2024-04-10", "2024-04-11",
        "2024-06-16", "2024-06-17", "2024-06-18", "2024-06-19", "2024-09-23",
        # 2025 (verified: Founding Day Sun Feb 23; Eid al-Fitr Mon Mar 31 - Thu Apr 3; Eid al-Adha Sun Jun 1 - Wed Jun 4; National Day Tue Sep 23)
        "2025-02-23",
        "2025-03-31", "2025-04-01", "2025-04-02", "2025-04-03",
        "2025-06-01", "2025-06-02", "2025-06-03", "2025-06-04", "2025-09-23",
        # 2026 (verified: Founding Day Sun Feb 22; Eid al-Fitr Tue Mar 17 - Mon Mar 23; Eid al-Adha Sun May 24 - Thu May 28; National Day Wed Sep 23)
        "2026-02-22",
        "2026-03-17", "2026-03-18", "2026-03-19", "2026-03-22", "2026-03-23",
        "2026-05-24", "2026-05-25", "2026-05-26", "2026-05-27", "2026-05-28",
        "2026-09-23",
        # 2027 (Founding Day Mon Feb 22; Provisional Eid al-Fitr Sun Mar 7 - Thu Mar 11; Provisional Eid al-Adha Sun May 16 - Thu May 20; National Day Thu Sep 23)
        "2027-02-22",
        "2027-03-07", "2027-03-08", "2027-03-09", "2027-03-10", "2027-03-11",
        "2027-05-16", "2027-05-17", "2027-05-18", "2027-05-19", "2027-05-20",
        "2027-09-23",
        # 2028 (Founding Day Tue Feb 22; Provisional Eid al-Fitr Sun Feb 27 - Wed Mar 1; Provisional Eid al-Adha Thu May 4 - Tue May 9; National Day Sun Sep 24)
        "2028-02-22",
        "2028-02-27", "2028-02-28", "2028-02-29", "2028-03-01",
        "2028-05-04", "2028-05-07", "2028-05-08", "2028-05-09",
        "2028-09-24",
    ),
    # UAE_ADX_DFM (Sun-Thu in 2020-2021; Mon-Fri effective 2022-01-03!)
    "UAE_ADX_DFM": (
        # 2020 (Sun-Thu)
        "2020-01-01", "2020-05-24", "2020-05-25", "2020-05-26",
        "2020-07-30", "2020-08-02", "2020-08-23", "2020-10-29", "2020-12-01", "2020-12-02", "2020-12-03",
        # 2021 (Sun-Thu)
        "2021-05-11", "2021-05-12", "2021-05-13",
        "2021-07-19", "2021-07-20", "2021-07-21", "2021-07-22", "2021-08-12", "2021-10-21",
        "2021-12-01", "2021-12-02",
        # 2022 (Mon-Fri from 2022-01-03)
        "2022-05-02", "2022-05-03", "2022-05-04", "2022-07-08", "2022-07-11",
        "2022-12-01", "2022-12-02",
        # 2023 (Mon-Fri)
        "2023-01-02", "2023-04-20", "2023-04-21", "2023-06-27", "2023-06-28", "2023-06-29", "2023-06-30",
        "2023-07-21", "2023-09-29", "2023-12-04",
        # 2024 (Mon-Fri)
        "2024-01-01", "2024-04-08", "2024-04-09", "2024-04-10", "2024-04-11", "2024-04-12",
        "2024-06-17", "2024-06-18", "2024-12-02", "2024-12-03",
        # 2025 (Mon-Fri)
        "2025-01-01", "2025-03-31", "2025-04-01", "2025-04-02",
        "2025-06-05", "2025-06-06", "2025-06-27", "2025-09-05", "2025-12-02", "2025-12-03",
        # 2026 (Mon-Fri; verified Eid al-Adha Tue May 26 - Fri May 29; UAE National Day Wed Dec 2 - Thu Dec 3)
        "2026-01-01", "2026-03-20",
        "2026-05-26", "2026-05-27", "2026-05-28", "2026-05-29",
        "2026-06-16", "2026-08-25", "2026-12-02", "2026-12-03",
        # 2027 (Mon-Fri; Provisional Eid al-Fitr Mon Mar 8 - Thu Mar 11; Provisional Eid al-Adha Mon May 17 - Tue May 18; National Day Thu Dec 2 - Fri Dec 3)
        "2027-01-01",
        "2027-03-08", "2027-03-09", "2027-03-10", "2027-03-11",
        "2027-05-17", "2027-05-18", "2027-06-07", "2027-08-16", "2027-12-02", "2027-12-03",
        # 2028 (Mon-Fri; Provisional Eid al-Fitr Mon Feb 28 - Wed Mar 1; Provisional Eid al-Adha Thu May 4 - Mon May 8; National Day Mon Dec 4)
        "2028-02-28", "2028-02-29", "2028-03-01",
        "2028-05-04", "2028-05-05", "2028-05-08", "2028-05-25", "2028-08-03", "2028-12-04",
    ),
    # NYSE (United States, Mon-Fri; 2026-2027 exact match with apex/venue_calendar.py)
    "NYSE": (
        # 2020
        "2020-01-01", "2020-01-20", "2020-02-17", "2020-04-10", "2020-05-25", "2020-07-03",
        "2020-09-07", "2020-11-26", "2020-12-25",
        # 2021
        "2021-01-01", "2021-01-18", "2021-02-15", "2021-04-02", "2021-05-31", "2021-07-05",
        "2021-09-06", "2021-11-25", "2021-12-24",
        # 2022 (Juneteenth added)
        "2022-01-17", "2022-02-21", "2022-04-15", "2022-05-30", "2022-06-20", "2022-07-04",
        "2022-09-05", "2022-11-24", "2022-12-26",
        # 2023
        "2023-01-02", "2023-01-16", "2023-02-20", "2023-04-07", "2023-05-29", "2023-06-19",
        "2023-07-04", "2023-09-04", "2023-11-23", "2023-12-25",
        # 2024
        "2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27", "2024-06-19",
        "2024-07-04", "2024-09-02", "2024-11-28", "2024-12-25",
        # 2025 (scheduled holidays only; unscheduled mourning day 2025-01-09 excluded)
        "2025-01-01", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26", "2025-06-19",
        "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25",
        # 2026 (exact match with apex/venue_calendar.py)
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19",
        "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
        # 2027 (exact match with apex/venue_calendar.py)
        "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
        "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
        # 2028 (exact match with NYSE official 2028 schedule; Jan 1 Saturday unobserved)
        "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19", "2028-07-04",
        "2028-09-04", "2028-11-23", "2028-12-25",
    ),
    # TSE (Tokyo Stock Exchange / JPX, Mon-Fri; 2026-11-23..2028-01-03 exact match with apex/holiday_fade.py HOLIDAYS["JPX"])
    "TSE": (
        # 2020
        "2020-01-01", "2020-01-02", "2020-01-03", "2020-01-13", "2020-02-11", "2020-02-24",
        "2020-03-20", "2020-04-29", "2020-05-04", "2020-05-05", "2020-05-06", "2020-07-23",
        "2020-07-24", "2020-08-10", "2020-09-21", "2020-09-22", "2020-11-03", "2020-11-23",
        "2020-12-31",
        # 2021
        "2021-01-01", "2021-01-11", "2021-02-11", "2021-02-23", "2021-04-29", "2021-05-03",
        "2021-05-04", "2021-05-05", "2021-07-22", "2021-07-23", "2021-08-09", "2021-09-20",
        "2021-09-23", "2021-11-03", "2021-11-23", "2021-12-31",
        # 2022
        "2022-01-03", "2022-01-10", "2022-02-11", "2022-02-23", "2022-03-21", "2022-04-29",
        "2022-05-03", "2022-05-04", "2022-05-05", "2022-07-18", "2022-08-11", "2022-09-19",
        "2022-09-23", "2022-10-10", "2022-11-03", "2022-11-23",
        # 2023
        "2023-01-02", "2023-01-03", "2023-01-09", "2023-02-23", "2023-03-21", "2023-05-03",
        "2023-05-04", "2023-05-05", "2023-07-17", "2023-08-11", "2023-09-18", "2023-10-09",
        "2023-11-03", "2023-11-23",
        # 2024
        "2024-01-01", "2024-01-02", "2024-01-03", "2024-01-08", "2024-02-12", "2024-02-23",
        "2024-03-20", "2024-04-29", "2024-05-03", "2024-05-06", "2024-07-15", "2024-08-12",
        "2024-09-16", "2024-09-23", "2024-10-14", "2024-11-04", "2024-12-31",
        # 2025
        "2025-01-01", "2025-01-02", "2025-01-03", "2025-01-13", "2025-02-11", "2025-02-24",
        "2025-03-20", "2025-04-29", "2025-05-05", "2025-05-06", "2025-07-21", "2025-08-11",
        "2025-09-15", "2025-09-23", "2025-10-13", "2025-11-03", "2025-11-24", "2025-12-31",
        # 2026 (matches holiday_fade.py on 2026-11-23, 2026-12-31)
        "2026-01-01", "2026-01-02", "2026-01-12", "2026-02-11", "2026-02-23", "2026-03-20",
        "2026-04-29", "2026-05-04", "2026-05-05", "2026-05-06", "2026-07-20", "2026-08-11",
        "2026-09-21", "2026-09-22", "2026-09-23", "2026-10-12", "2026-11-03", "2026-11-23",
        "2026-12-31",
        # 2027 (exact match with apex/holiday_fade.py HOLIDAYS["JPX"])
        "2027-01-01", "2027-01-11", "2027-02-11", "2027-02-23", "2027-03-22", "2027-04-29",
        "2027-05-03", "2027-05-04", "2027-05-05", "2027-07-19", "2027-08-11", "2027-09-20",
        "2027-09-23", "2027-10-11", "2027-11-03", "2027-11-23", "2027-12-31",
        # 2028 (starts with 2028-01-03 matching holiday_fade.py)
        "2028-01-03", "2028-01-10", "2028-02-11", "2028-02-23", "2028-03-20", "2028-05-03",
        "2028-05-04", "2028-05-05", "2028-07-17", "2028-08-11", "2028-09-18", "2028-09-22",
        "2028-10-09", "2028-11-03", "2028-11-23",
    ),
    # EURONEXT (Europe, Mon-Fri; TARGET2 full-day closures: Jan 1, Good Friday, Easter Monday, May 1, Dec 25, Dec 26)
    "EURONEXT": (
        # 2020
        "2020-01-01", "2020-04-10", "2020-04-13", "2020-05-01", "2020-12-25",
        # 2021
        "2021-01-01", "2021-04-02", "2021-04-05",
        # 2022
        "2022-04-15", "2022-04-18", "2022-12-26",
        # 2023
        "2023-04-07", "2023-04-10", "2023-05-01", "2023-12-25", "2023-12-26",
        # 2024
        "2024-01-01", "2024-03-29", "2024-04-01", "2024-05-01", "2024-12-25", "2024-12-26",
        # 2025
        "2025-01-01", "2025-04-18", "2025-04-21", "2025-05-01", "2025-12-25", "2025-12-26",
        # 2026
        "2026-01-01", "2026-04-03", "2026-04-06", "2026-05-01", "2026-12-25",
        # 2027
        "2027-01-01", "2027-03-26", "2027-03-29",
        # 2028
        "2028-04-14", "2028-04-17", "2028-05-01", "2028-12-25", "2028-12-26",
    ),
    # XETRA (Deutsche Boerse Frankfurt, Mon-Fri; TARGET2 + Dec 24 & Dec 31 full non-trading days when weekdays)
    "XETRA": (
        # 2020
        "2020-01-01", "2020-04-10", "2020-04-13", "2020-05-01", "2020-06-01", "2020-12-24",
        "2020-12-25", "2020-12-31",
        # 2021
        "2021-01-01", "2021-04-02", "2021-04-05", "2021-05-24", "2021-12-24", "2021-12-31",
        # 2022
        "2022-04-15", "2022-04-18", "2022-12-26",
        # 2023
        "2023-04-07", "2023-04-10", "2023-05-01", "2023-12-25", "2023-12-26",
        # 2024
        "2024-01-01", "2024-03-29", "2024-04-01", "2024-05-01", "2024-12-24", "2024-12-25",
        "2024-12-26", "2024-12-31",
        # 2025
        "2025-01-01", "2025-04-18", "2025-04-21", "2025-05-01", "2025-12-24", "2025-12-25",
        "2025-12-26", "2025-12-31",
        # 2026
        "2026-01-01", "2026-04-03", "2026-04-06", "2026-05-01", "2026-12-24", "2026-12-25",
        "2026-12-31",
        # 2027
        "2027-01-01", "2027-03-26", "2027-03-29", "2027-12-24", "2027-12-31",
        # 2028
        "2028-04-14", "2028-04-17", "2028-05-01", "2028-12-25", "2028-12-26",
    ),
}

# Future Islamic-lunar dates pending official moon-sighting circulars (flagged transparently per registration)
PROVISIONAL_ISLAMIC_LUNAR_DATES: Dict[str, frozenset[str]] = {
    "TADAWUL": frozenset({
        "2027-03-07", "2027-03-08", "2027-03-09", "2027-03-10", "2027-03-11",
        "2027-05-16", "2027-05-17", "2027-05-18", "2027-05-19", "2027-05-20",
        "2028-02-27", "2028-02-28", "2028-02-29", "2028-03-01",
        "2028-05-04", "2028-05-07", "2028-05-08", "2028-05-09",
    }),
    "UAE_ADX_DFM": frozenset({
        "2027-03-08", "2027-03-09", "2027-03-10", "2027-03-11",
        "2027-05-17", "2027-05-18", "2027-06-07", "2027-08-16",
        "2028-02-28", "2028-02-29", "2028-03-01",
        "2028-05-04", "2028-05-05", "2028-05-08", "2028-05-25", "2028-08-03",
    }),
    "NSE": frozenset({
        "2027-05-17", "2027-06-15", "2028-02-28", "2028-05-05",
    }),
}


# --------------------------------------------------------------------------- validation & helpers
class HolidayCalendarError(ValueError):
    """Fail-closed validation error for unknown exchanges or malformed calendar inputs."""


def normalize_exchange(name: str) -> str:
    """Resolve canonical exchange code (accepts region/exchange aliases)."""
    key = name.strip().upper()
    if key in GLOBAL_HOLIDAY_CALENDARS:
        return key
    if key in EXCHANGE_ALIASES:
        return EXCHANGE_ALIASES[key]
    raise HolidayCalendarError(f"Unknown exchange or alias: {name!r}")


def resolve_exchanges(exchanges: Optional[Sequence[str]] = None) -> Tuple[str, ...]:
    """Expand exchange names or region names into a deterministic sorted tuple of canonical exchanges."""
    if exchanges is None:
        return EXCHANGES
    out: List[str] = []
    seen: Set[str] = set()
    for raw in exchanges:
        key = raw.strip().upper()
        if key in REGION_EXCHANGES:
            for ex in REGION_EXCHANGES[key]:
                if ex not in seen:
                    seen.add(ex)
                    out.append(ex)
        else:
            ex = normalize_exchange(key)
            if ex not in seen:
                seen.add(ex)
                out.append(ex)
    if not out:
        raise HolidayCalendarError("No exchanges selected.")
    return tuple(out)


def is_trading_weekday(exchange: str, d: dt.date) -> bool:
    """Return True if `d` is a regular scheduled trading weekday (ignoring holidays) for `exchange`.

    - `TADAWUL`: Sunday (6) through Thursday (3) — Fri (4) and Sat (5) are weekend.
    - `UAE_ADX_DFM`: Sunday–Thursday through 2021-12-31; Monday–Friday from 2022-01-03 onward.
    - All other exchanges (`HKEX`, `KRX`, `NSE`, `NYSE`, `TSE`, `EURONEXT`, `XETRA`): Mon (0) – Fri (4).
    """
    ex = normalize_exchange(exchange)
    wd = d.weekday()  # Mon=0 .. Sun=6
    if ex == "TADAWUL":
        return wd not in (4, 5)
    if ex == "UAE_ADX_DFM":
        if d < dt.date(2022, 1, 3):
            return wd not in (4, 5)
        return wd < 5
    return wd < 5


def first_trading_weekday_of_week(exchange: str, d: dt.date) -> int:
    """Return Python weekday int of the exchange's post-weekend reopen day (0=Mon, 6=Sun)."""
    ex = normalize_exchange(exchange)
    if ex == "TADAWUL":
        return 6  # Sunday
    if ex == "UAE_ADX_DFM" and d < dt.date(2022, 1, 3):
        return 6
    return 0  # Monday


def calendar_table_sha256(exchanges: Optional[Sequence[str]] = None) -> str:
    """Compute canonical SHA-256 hex digest of the frozen 2020–2028 global holiday table."""
    selected = sorted(resolve_exchanges(exchanges))
    payload = {
        "schema": SCHEMA,
        "year_min": YEAR_MIN,
        "year_max": YEAR_MAX,
        "calendars": {ex: list(GLOBAL_HOLIDAY_CALENDARS[ex]) for ex in selected},
        "regions": {ex: EXCHANGE_REGIONS[ex] for ex in selected},
        "xyz_markets": {ex: list(XYZ_MARKETS_BY_EXCHANGE[ex]) for ex in selected},
        "provisional_islamic_lunar": {
            ex: sorted(PROVISIONAL_ISLAMIC_LUNAR_DATES.get(ex, frozenset()))
            for ex in selected
            if ex in PROVISIONAL_ISLAMIC_LUNAR_DATES
        },
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# Frozen canonical SHA-256 digest of the complete 9-exchange 2020–2028 table (verified on load & by tests)
FROZEN_CALENDAR_TABLE_SHA256: str = "4b907229d5a44f33ca97f59dbfd6cf39c6d69cfeff62b3f57112ae001c83893a"
TABLE_VERSIONS: Dict[str, str] = {
    "4b907229d5a4": "frozen 2026-11-29 (2020-2028 9-exchange global table)",
}


def verify_frozen_table_integrity() -> Dict[str, Any]:
    """Audit every calendar entry for date bounds, sorting, uniqueness, trading-weekday validity, and SHA-256 lock."""
    violations: List[str] = []
    counts_by_exchange: Dict[str, int] = {}
    for ex in EXCHANGES:
        dates = GLOBAL_HOLIDAY_CALENDARS[ex]
        counts_by_exchange[ex] = len(dates)
        if list(dates) != sorted(set(dates)):
            violations.append(f"{ex}: dates are not strictly sorted and unique")
        for ds in dates:
            try:
                d = dt.date.fromisoformat(ds)
            except ValueError:
                violations.append(f"{ex}: invalid ISO date {ds!r}")
                continue
            if not (YEAR_MIN <= d.year <= YEAR_MAX):
                violations.append(f"{ex}: {ds} outside [{YEAR_MIN}, {YEAR_MAX}]")
            if not is_trading_weekday(ex, d):
                violations.append(f"{ex}: {ds} ({d.strftime('%a')}) is not a scheduled trading weekday")

    computed = calendar_table_sha256()
    hash_matches = (computed == FROZEN_CALENDAR_TABLE_SHA256) and (computed[:12] in TABLE_VERSIONS)
    if not hash_matches:
        violations.append(f"SHA-256 mismatch: computed={computed} vs frozen={FROZEN_CALENDAR_TABLE_SHA256}")

    return {
        "ok": len(violations) == 0,
        "computed_sha256": computed,
        "frozen_sha256": FROZEN_CALENDAR_TABLE_SHA256,
        "hash_registered": computed[:12] in TABLE_VERSIONS,
        "counts_by_exchange": counts_by_exchange,
        "total_holiday_days": sum(counts_by_exchange.values()),
        "violations": violations,
    }


# --------------------------------------------------------------------------- closure runs & multi-region events
def exchange_closure_runs(
    exchange: str,
    *,
    start_date: str = DEFAULT_REGISTERED_DATE,
    end_date: str = DEFAULT_PROJECTION_END,
    min_sessions: int = 2,
    exclude_monday_reopen: bool = True,
    include_provisional_lunar: bool = True,
) -> List[Dict[str, Any]]:
    """Compute contiguous shut trading-session runs (bridging weekends) for one exchange.

    Mirrors `apex/holiday_fade.py:closures()`:
      - A closure counts only if its `last_session` is strictly after `start_date` and its `reopen_date <= end_date`.
      - When `exclude_monday_reopen=True`, omits closures that reopen on the exchange's post-weekend day
        (Monday for Mon–Fri exchanges; Sunday for Saudi Tadawul) to prevent double-counting `weekend_fade`.
      - Classifies Stratum A (`sessions >= 2` and non-week-start reopen) vs Stratum B (`sessions == 1`).
    """
    ex = normalize_exchange(exchange)
    if isinstance(min_sessions, bool) or not isinstance(min_sessions, int) or min_sessions < 1:
        raise HolidayCalendarError(f"min_sessions must be int >= 1, got {min_sessions!r}")
    start_d = dt.date.fromisoformat(start_date)
    end_d = dt.date.fromisoformat(end_date)
    if end_d < start_d:
        raise HolidayCalendarError(f"end_date={end_date!r} < start_date={start_date!r}")

    prov = PROVISIONAL_ISLAMIC_LUNAR_DATES.get(ex, frozenset())
    shut_dates: Set[dt.date] = set()
    for ds in GLOBAL_HOLIDAY_CALENDARS[ex]:
        if (not include_provisional_lunar) and (ds in prov):
            continue
        shut_dates.add(dt.date.fromisoformat(ds))
    if not shut_dates:
        return []

    scan_lo = min(shut_dates) - dt.timedelta(days=14)
    scan_hi = max(shut_dates) + dt.timedelta(days=14)
    trading_days: List[dt.date] = []
    cur = scan_lo
    while cur <= scan_hi:
        if is_trading_weekday(ex, cur):
            trading_days.append(cur)
        cur += dt.timedelta(days=1)

    runs: List[Dict[str, Any]] = []
    run: List[dt.date] = []
    for idx, day in enumerate(trading_days):
        if day in shut_dates:
            run.append(day)
            continue
        if run:
            first_idx = idx - len(run)
            if first_idx > 0:
                last_session = trading_days[first_idx - 1]
                reopen_day = day
                is_week_start = reopen_day.weekday() == first_trading_weekday_of_week(ex, reopen_day)
                if (
                    len(run) >= min_sessions
                    and (not exclude_monday_reopen or not is_week_start)
                    and last_session > start_d
                    and reopen_day <= end_d
                ):
                    run_iso = [r.isoformat() for r in run]
                    has_prov = any(ds in prov for ds in run_iso)
                    runs.append(
                        {
                            "exchange": ex,
                            "region": EXCHANGE_REGIONS[ex],
                            "last_session": last_session.isoformat(),
                            "reopen_date": reopen_day.isoformat(),
                            "sessions": len(run),
                            "calendar_days_closed": (reopen_day - last_session).days,
                            "closed_dates": run_iso,
                            "stratum": "A" if len(run) >= 2 else "B",
                            "provisional_islamic_lunar": has_prov,
                            "xyz_markets": list(XYZ_MARKETS_BY_EXCHANGE[ex]),
                        }
                    )
            run = []
    return sorted(runs, key=lambda r: (r["reopen_date"], r["exchange"]))


def multi_region_closure_events(
    *,
    start_date: str = DEFAULT_REGISTERED_DATE,
    end_date: str = DEFAULT_PROJECTION_END,
    exchanges: Optional[Sequence[str]] = None,
    min_sessions: int = 2,
    exclude_monday_reopen: bool = True,
    include_stratum_b: bool = False,
    require_xyz_market: bool = False,
    include_provisional_lunar: bool = True,
) -> List[Dict[str, Any]]:
    """Return deduplicated closure observations grouped by `reopen_date` across selected exchanges.

    Per `docs/pending/holiday_fade_global_calendars.md`, closures sharing a reopen date
    (e.g. Lunar New Year in HKEX and KRX, or Eid in TADAWUL and UAE) count as ONE observation
    so statistical significance and projection counts can never be inflated by overlapping calendars.
    """
    selected = resolve_exchanges(exchanges)
    eff_min = 1 if include_stratum_b else min_sessions
    all_runs: List[Dict[str, Any]] = []
    for ex in selected:
        if require_xyz_market and not XYZ_MARKETS_BY_EXCHANGE[ex]:
            continue
        for r in exchange_closure_runs(
            ex,
            start_date=start_date,
            end_date=end_date,
            min_sessions=eff_min,
            exclude_monday_reopen=exclude_monday_reopen,
            include_provisional_lunar=include_provisional_lunar,
        ):
            if (not include_stratum_b) and r["stratum"] != "A":
                continue
            all_runs.append(r)

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in all_runs:
        grouped.setdefault(r["reopen_date"], []).append(r)

    events: List[Dict[str, Any]] = []
    for reopen_date in sorted(grouped.keys()):
        bucket = sorted(grouped[reopen_date], key=lambda x: x["exchange"])
        exs = [x["exchange"] for x in bucket]
        regs = sorted({x["region"] for x in bucket})
        xyz_mkts = sorted({m for x in bucket for m in x["xyz_markets"]})
        max_sess = max(x["sessions"] for x in bucket)
        min_sess = min(x["sessions"] for x in bucket)
        events.append(
            {
                "reopen_date": reopen_date,
                "exchanges": exs,
                "regions": regs,
                "exchange_count": len(exs),
                "region_count": len(regs),
                "is_multi_region": len(regs) > 1,
                "is_multi_exchange": len(exs) > 1,
                "max_sessions": max_sess,
                "min_sessions": min_sess,
                "stratum": "A" if max_sess >= 2 else "B",
                "contains_provisional_lunar": any(x["provisional_islamic_lunar"] for x in bucket),
                "xyz_markets": xyz_mkts,
                "runs": bucket,
            }
        )
    return events


def project_events_to_target(
    min_events: int = DEFAULT_MIN_EVENTS,
    *,
    start_date: str = DEFAULT_REGISTERED_DATE,
    end_date: str = DEFAULT_PROJECTION_END,
    exchanges: Optional[Sequence[str]] = None,
    min_sessions: int = 2,
    exclude_monday_reopen: bool = True,
    include_stratum_b: bool = False,
    require_xyz_market: bool = False,
    include_provisional_lunar: bool = True,
    deadline_date: str = DEFAULT_DEADLINE_DATE,
    max_months_from_first: int = 18,
) -> Dict[str, Any]:
    """Project forward deduplicated closure observations to reach `min_events` (default 15).

    Implements the projection rule of `docs/pending/holiday_fade_global_calendars.md`:
      - Reports exact cumulative timeline of deduplicated reopen-day observations (not raw rows).
      - Reports exact date when cumulative observations reach `min_events`, days & months elapsed
        from `start_date` and from the first counted closure, whether it beats `deadline_date`
        (`2027-12-31`), and whether it satisfies the 18-month horizon rule.
      - Reports Stratum B (single-session weekday closures) separately, never pooled into Stratum A.
    """
    if isinstance(min_events, bool) or not isinstance(min_events, int) or min_events < 1:
        raise HolidayCalendarError(f"min_events must be positive int, got {min_events!r}")

    selected = resolve_exchanges(exchanges)
    events = multi_region_closure_events(
        start_date=start_date,
        end_date=end_date,
        exchanges=selected,
        min_sessions=min_sessions,
        exclude_monday_reopen=exclude_monday_reopen,
        include_stratum_b=include_stratum_b,
        require_xyz_market=require_xyz_market,
        include_provisional_lunar=include_provisional_lunar,
    )

    # Compute Stratum B separately (strictly single-session non-Monday reopen) for dose-response visibility
    stratum_b_all = multi_region_closure_events(
        start_date=start_date,
        end_date=end_date,
        exchanges=selected,
        min_sessions=1,
        exclude_monday_reopen=exclude_monday_reopen,
        include_stratum_b=True,
        require_xyz_market=require_xyz_market,
        include_provisional_lunar=include_provisional_lunar,
    )
    stratum_b_only = [e for e in stratum_b_all if e["max_sessions"] == 1]

    start_d = dt.date.fromisoformat(start_date)
    target_reached = len(events) >= min_events
    target_date: Optional[str] = events[min_events - 1]["reopen_date"] if target_reached else None
    first_date: Optional[str] = events[0]["reopen_date"] if events else None

    days_from_start: Optional[int] = None
    months_from_start: Optional[str] = None
    months_from_first: Optional[str] = None
    meets_deadline = False
    meets_18m = False

    with localcontext(_CALC_CTX):
        if target_date is not None:
            td = dt.date.fromisoformat(target_date)
            days_from_start = (td - start_d).days
            months_from_start = str((Decimal(days_from_start) / _DAYS_PER_MONTH).quantize(_Q2, rounding=ROUND_HALF_EVEN))
            meets_deadline = target_date <= deadline_date
            if first_date is not None:
                fd = dt.date.fromisoformat(first_date)
                m_first = Decimal((td - fd).days) / _DAYS_PER_MONTH
                months_from_first = str(m_first.quantize(_Q2, rounding=ROUND_HALF_EVEN))
                meets_18m = m_first <= Decimal(max_months_from_first)

    by_exchange: Dict[str, int] = {ex: 0 for ex in selected}
    by_region: Dict[str, int] = {}
    total_raw_runs = 0
    timeline: List[Dict[str, Any]] = []
    for idx, ev in enumerate(events, start=1):
        total_raw_runs += len(ev["runs"])
        for ex in ev["exchanges"]:
            by_exchange[ex] = by_exchange.get(ex, 0) + 1
        for reg in ev["regions"]:
            by_region[reg] = by_region.get(reg, 0) + 1
        timeline.append(
            {
                "n": idx,
                "reopen_date": ev["reopen_date"],
                "exchanges": ev["exchanges"],
                "regions": ev["regions"],
                "max_sessions": ev["max_sessions"],
                "provisional_lunar": ev["contains_provisional_lunar"],
            }
        )

    rep: Dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "calendar_table_sha256": calendar_table_sha256(),
        "selected_exchanges": list(selected),
        "start_date": start_date,
        "end_date": end_date,
        "min_events": min_events,
        "min_sessions": min_sessions,
        "exclude_monday_reopen": exclude_monday_reopen,
        "require_xyz_market": require_xyz_market,
        "include_provisional_lunar": include_provisional_lunar,
        "total_observations": len(events),
        "total_exchange_closures": total_raw_runs,
        "multi_region_observations": sum(1 for e in events if e["is_multi_region"]),
        "stratum_b_separate_observations": len(stratum_b_only),
        "first_event_date": first_date,
        "target_reached": target_reached,
        "target_reached_date": target_date,
        "days_to_target": days_from_start,
        "months_to_target": months_from_start,
        "months_from_first_to_target": months_from_first,
        "deadline_date": deadline_date,
        "meets_2027_deadline": meets_deadline,
        "meets_18_month_rule": meets_18m,
        "by_exchange": by_exchange,
        "by_region": dict(sorted(by_region.items())),
        "cumulative_timeline": timeline,
    }
    blob = json.dumps(rep, sort_keys=True, separators=(",", ":")).encode("utf-8")
    rep["snapshot_sha256"] = hashlib.sha256(blob).hexdigest()
    return rep


# --------------------------------------------------------------------------- CLI
def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Global 2020-2028 Holiday Closure Calendar & Projection-to-15")
    ap.add_argument("--start-date", default=DEFAULT_REGISTERED_DATE)
    ap.add_argument("--end-date", default=DEFAULT_PROJECTION_END)
    ap.add_argument("--min-events", type=int, default=DEFAULT_MIN_EVENTS)
    ap.add_argument("--require-xyz", action="store_true", help="Restrict to exchanges with live xyz: markets")
    ap.add_argument("--exchanges", nargs="*", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    integrity = verify_frozen_table_integrity()
    proj = project_events_to_target(
        min_events=args.min_events,
        start_date=args.start_date,
        end_date=args.end_date,
        exchanges=args.exchanges,
        require_xyz_market=bool(args.require_xyz),
    )
    out = {"integrity": integrity, "projection": proj}
    if args.json:
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        print(f"Calendar Table SHA-256: {integrity['computed_sha256']} (integrity_ok={integrity['ok']})")
        print(
            f"Projection ({args.start_date}..{args.end_date}, require_xyz={args.require_xyz}): "
            f"{proj['total_observations']} dedup observations ({proj['total_exchange_closures']} raw closures) | "
            f"target {args.min_events} reached={proj['target_reached']} on {proj['target_reached_date']} "
            f"({proj['months_to_target']} mo from start; meets_2027={proj['meets_2027_deadline']}, "
            f"meets_18m={proj['meets_18_month_rule']})"
        )
    return 0 if integrity["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
