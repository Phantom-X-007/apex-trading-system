"""When each venue's market is open (APEX 2.0 phase 1, audit finding: no market-hours calendar).

Crypto perps (Hyperliquid, Binance, OKX, Bybit) trade 24/7. Hyperliquid's builder markets on stocks and ETFs (xyz:) also trade 24/7, but
their oracle follows the real US share price, which only moves in the NYSE core session: outside it the book drifts on its own and the
oracle is stale, so a strategy reading the "stock" outside those hours reads a price nobody is setting. IC Markets' FX and CFDs open
Sunday 17:00 New York and close Friday 17:00 New York (server time GMT+2, GMT+3 in US summer time).

US holidays and early closes: NYSE "Holidays & Trading Hours", https://www.nyse.com/trade/hours-calendars, read 2026-11-20.
Dates past 2027 are not here: us_equity_open() raises for them rather than guess.

Nothing here trades. It is a table of facts, read by the app and by research that needs to know whether a price was being set.
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Dict

import pandas as pd

NY = "America/New_York"
SOURCE = "https://www.nyse.com/trade/hours-calendars"
NYSE_HOLIDAYS = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19),
    date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18),
    date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25), date(2027, 12, 24),
}
NYSE_EARLY_CLOSE = {date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)}     # 13:00 New York
CORE_OPEN, CORE_CLOSE, EARLY_CLOSE = time(9, 30), time(16, 0), time(13, 0)
YEARS = (2026, 2027)

CRYPTO_VENUES = ("hyperliquid", "binance", "okx", "bybit", "deribit", "solana_dex")


def _ny(at: datetime) -> pd.Timestamp:
    t = pd.Timestamp(at)
    t = t.tz_localize("UTC") if t.tzinfo is None else t
    return t.tz_convert(NY)


def us_equity_open(at: datetime) -> bool:
    """The NYSE core session (09:30-16:00 New York, 13:00 on early-close days), weekdays, not on an NYSE holiday."""
    t = _ny(at)
    d = t.date()
    if d.year not in YEARS:
        raise ValueError(f"no NYSE calendar for {d.year} here; add it from {SOURCE}")
    if t.weekday() >= 5 or d in NYSE_HOLIDAYS:
        return False
    close = EARLY_CLOSE if d in NYSE_EARLY_CLOSE else CORE_CLOSE
    return CORE_OPEN <= t.time() < close


def fx_open(at: datetime) -> bool:
    """IC Markets FX and CFDs: from Sunday 17:00 to Friday 17:00 New York."""
    t = _ny(at)
    wd, hm = t.weekday(), t.time()
    if wd == 5:
        return False
    if wd == 6:
        return hm >= time(17, 0)
    if wd == 4:
        return hm < time(17, 0)
    return True


def status(venue: str, market: str = "", at: datetime = None) -> Dict[str, object]:
    """Is it open, and is the price being set. market: "xyz:NVDA"-style builder names, or "fx" / "cfd" at IC Markets."""
    at = at or datetime.now(timezone.utc)
    v = venue.lower()
    if v == "icmarkets":
        o = fx_open(at)
        return {"venue": v, "market": market, "open": o, "price_live": o, "why": "FX hours: Sunday 17:00 to Friday 17:00 New York"}
    if v in CRYPTO_VENUES:
        if v == "hyperliquid" and market.startswith("xyz:") and is_us_stock(market):
            live = us_equity_open(at)
            return {"venue": v, "market": market, "open": True, "price_live": live,
                    "why": "trades 24/7; its oracle follows the US share price, set only in the NYSE core session"}
        return {"venue": v, "market": market, "open": True, "price_live": True, "why": "24/7"}
    raise KeyError(f"no calendar for venue {venue!r}")


# Builder markets that are not US-listed shares: commodities, FX, non-US indices and shares, pre-IPO names. Their own hours are not modelled
# here (price_live True). UNVERIFIED reading of the names (2026-11-20): check a market against its deployer's page before relying on it.
NOT_US_STOCK = {"xyz:BRENTOIL", "xyz:CL", "xyz:NATGAS", "xyz:COPPER", "xyz:SILVER", "xyz:GOLD", "xyz:PLATINUM", "xyz:EUR", "xyz:JPY",
                "xyz:JP225", "xyz:SMSN", "xyz:SKHX", "xyz:SKHY", "xyz:SOFTBANK", "xyz:KIOXIA", "xyz:CXMT", "xyz:ZHIPU", "xyz:MINIMAX",
                "xyz:UNITREE", "xyz:ANT", "xyz:DRAM", "xyz:SPCX"}


def is_us_stock(market: str) -> bool:
    return market.startswith("xyz:") and market not in NOT_US_STOCK
