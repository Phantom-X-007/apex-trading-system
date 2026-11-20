"""OHLCV loading with integrity checks. All frames come out UTC-naive (GMT) indexed by bar OPEN time
with columns open/high/low/close/volume and optional spread_px (price units)."""
from __future__ import annotations

import time
from typing import Optional

import numpy as np
import pandas as pd

from ..core.types import SymbolSpec


def load_csv(path: str, tz_offset_hours: float = 0.0) -> pd.DataFrame:
    """CSV with a time/timestamp/date column. tz_offset_hours converts broker server time to GMT
    (IC Markets MT5 server time is GMT+2, GMT+3 in summer: pass 2 or 3, or use mt5 loader)."""
    df = pd.read_csv(path)
    tcol = next(c for c in df.columns if c.lower() in ("time", "timestamp", "date", "datetime"))
    df.index = pd.to_datetime(df[tcol]) - pd.Timedelta(hours=tz_offset_hours)
    df.index.name = "time"
    df.columns = [c.lower() for c in df.columns]
    keep = [c for c in ("open", "high", "low", "close", "volume", "spread_px") if c in df.columns]
    return clean(df[keep])


def clean(df: pd.DataFrame) -> pd.DataFrame:
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df.dropna(subset=["open", "high", "low", "close"])
    bad = (df["high"] < df[["open", "close"]].max(axis=1)) | (df["low"] > df[["open", "close"]].min(axis=1))
    if bad.any():
        df.loc[bad, "high"] = df.loc[bad, ["open", "high", "close"]].max(axis=1)
        df.loc[bad, "low"] = df.loc[bad, ["open", "low", "close"]].min(axis=1)
    if "volume" not in df:
        df["volume"] = 0.0
    return df


INTERVAL = {"M1": "1min", "M5": "5min", "M15": "15min", "M30": "30min", "H1": "1h", "H4": "4h", "D1": "1D"}


def drop_open_bar(df: pd.DataFrame, interval: str, now: Optional[pd.Timestamp] = None) -> pd.DataFrame:
    """Bars are labelled by OPEN time, so a bar whose open plus its length is after `now` is still forming and its close is only the last trade
    (data-layer review, 2026-11-20: load_binance_spot, load_ccxt and load_mt5 all returned it as the newest row). `now` is UTC, naive."""
    if not len(df):
        return df
    now = pd.Timestamp.now(tz="UTC").tz_localize(None) if now is None else pd.Timestamp(now)
    step = pd.Timedelta(INTERVAL.get(interval, interval))
    return df[df.index + step <= now]


def integrity_report(df: pd.DataFrame) -> dict:
    step = df.index.to_series().diff().mode().iloc[0]
    gaps = df.index.to_series().diff()
    big = gaps[gaps > step * 3]
    return {"bars": len(df), "start": str(df.index[0]), "end": str(df.index[-1]), "bar": str(step),
            "gaps_over_3_bars": int(len(big)), "largest_gap": str(big.max()) if len(big) else "0",
            "zero_range_bars": int((df["high"] == df["low"]).sum())}


def load_mt5(symbol: str, timeframe: str = "M5", bars: int = 200_000, server_gmt_offset: Optional[float] = None) -> pd.DataFrame:
    """Pull history from a running MetaTrader 5 terminal. Spread (points) is converted to price units.
    The server offset is inferred from the last tick time vs UTC now unless given."""
    import MetaTrader5 as mt5

    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()} (is the terminal running and logged in?)")
    try:
        mt5.symbol_select(symbol, True)
        tf = getattr(mt5, f"TIMEFRAME_{timeframe}")
        r = mt5.copy_rates_from_pos(symbol, tf, 0, bars)
        if r is None or len(r) == 0:
            raise RuntimeError(f"no rates for {symbol}: {mt5.last_error()}")
        info = mt5.symbol_info(symbol)
        if server_gmt_offset is None:
            tick = mt5.symbol_info_tick(symbol)
            server_gmt_offset = round((tick.time - time.time()) / 3600) if tick else 0
        df = pd.DataFrame(r)
        df.index = pd.to_datetime(df["time"], unit="s") - pd.Timedelta(hours=server_gmt_offset)
        df.index.name = "time"
        df = df.rename(columns={"tick_volume": "volume"})
        df["spread_px"] = df["spread"] * info.point
        return drop_open_bar(clean(df[["open", "high", "low", "close", "volume", "spread_px"]]), timeframe)
    finally:
        mt5.shutdown()


def mt5_symbol_spec(symbol: str, commission_per_lot: float = 0.0) -> SymbolSpec:
    import MetaTrader5 as mt5

    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
    try:
        i = mt5.symbol_info(symbol)
        return SymbolSpec(symbol, i.trade_contract_size, i.volume_min, i.volume_step, i.volume_max, i.trade_tick_size,
                          spread=i.spread * i.point, commission_per_lot=commission_per_lot,
                          swap_long=i.swap_long, swap_short=i.swap_short)
    finally:
        mt5.shutdown()


def load_ccxt(exchange: str, symbol: str, timeframe: str = "5m", since: str = "2024-01-01T00:00:00Z") -> pd.DataFrame:
    import ccxt

    ex = getattr(ccxt, exchange)({"enableRateLimit": True})
    ms = ex.parse8601(since)
    rows = []
    while True:
        b = ex.fetch_ohlcv(symbol, timeframe, since=ms, limit=1000)
        if not b:
            break
        rows += b
        ms = b[-1][0] + 1
        if len(b) < 1000:
            break
    df = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"])
    df.index = pd.to_datetime(df.pop("time"), unit="ms")
    df.index.name = "time"
    return drop_open_bar(clean(df), timeframe)


def load_binance_spot(symbol: str, interval: str = "5m", since: str = "2024-06-01", until: Optional[str] = None,
                      host: str = "https://data-api.binance.vision", now: Optional[pd.Timestamp] = None) -> pd.DataFrame:
    """Public Binance spot klines over plain HTTPS (no ccxt market loading, which also hits futures hosts)."""
    import json
    import urllib.request

    ms = int(pd.Timestamp(since, tz="UTC").timestamp() * 1000)
    end = int(pd.Timestamp(until, tz="UTC").timestamp() * 1000) if until else None
    rows = []
    while True:
        url = f"{host}/api/v3/klines?symbol={symbol}&interval={interval}&startTime={ms}&limit=1000"
        for attempt in range(5):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "apex/1.0"}), timeout=20) as r:
                    b = json.loads(r.read())
                break
            except Exception:
                time.sleep(2 * (attempt + 1))
        else:
            raise RuntimeError(f"binance klines failed at {ms}")
        if not b:
            break
        rows += b
        ms = b[-1][0] + 1
        if len(b) < 1000 or (end and ms >= end):
            break
    df = pd.DataFrame([r[:6] for r in rows], columns=["time", "open", "high", "low", "close", "volume"]).astype(float)
    df.index = pd.to_datetime(df.pop("time").astype("int64"), unit="ms")
    df.index.name = "time"
    return drop_open_bar(clean(df), interval, now)


def resample(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    if "spread_px" in df:
        agg["spread_px"] = "mean"
    return df.resample(rule, label="left", closed="left").agg(agg).dropna(subset=["open"])


def load_binance_archive(symbol: str, interval: str, months: list, cache_dir: str = "data/archive",
                         host: str = "https://data.binance.vision", market: str = "spot") -> pd.DataFrame:
    """Binance bulk monthly kline archives (one zip per month): orders of magnitude faster than paging the
    REST API for 1m history. `months` like ["2025-01", "2025-02"]. Files are cached locally.
    `market` is "spot" or "futures/um" (USD-M perps); months before a listing are skipped."""
    import urllib.error
    import io
    import urllib.request
    import zipfile
    from pathlib import Path

    d = Path(cache_dir) / ("" if market == "spot" else market.replace("/", "_")) / symbol / interval
    d.mkdir(parents=True, exist_ok=True)
    parts = []
    for m in months:
        f = d / f"{symbol}-{interval}-{m}.zip"
        if not f.exists():
            url = f"{host}/data/{market}/monthly/klines/{symbol}/{interval}/{symbol}-{interval}-{m}.zip"
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "apex/1.0"}), timeout=60) as r:
                    tmp = f.with_name(f.name + ".part")                # whole or absent: a half zip cached under its final name failed every later read
                    tmp.write_bytes(r.read())
                    tmp.replace(f)
            except urllib.error.HTTPError as e:
                if e.code == 404 and market != "spot":
                    continue                       # not listed that month
                raise
        with zipfile.ZipFile(f) as z:
            raw = pd.read_csv(io.BytesIO(z.read(z.namelist()[0])), header=None, usecols=range(6))
        raw.columns = ["time", "open", "high", "low", "close", "volume"]
        raw = raw[pd.to_numeric(raw["time"], errors="coerce").notna()].astype(float)
        # Binance switched spot archives to microsecond timestamps in 2025
        unit = "us" if raw["time"].iloc[0] > 1e14 else "ms"
        raw.index = pd.to_datetime(raw.pop("time").astype("int64"), unit=unit)
        parts.append(raw)
    if not parts:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    df = pd.concat(parts).sort_index()
    df.index.name = "time"
    return clean(df[~df.index.duplicated()])
