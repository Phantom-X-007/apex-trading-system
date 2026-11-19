"""Daily bars and funding from other venues, in data/universe's shape, for the cross-venue study (docs/HL_EDGE.md section 100).

python -m apex.venues bybit     every Bybit USDT linear perp listed now: daily bars and funding        -> data/venues/bybit/{COIN}.parquet
python -m apex.venues okx       every OKX USDT swap listed now: daily bars; funding (the venue serves about three months of it)
python -m apex.venues mt5       the MetaTrader 5 terminal on this PC (read only): daily bars of its forex, metals, index and energy
                                symbols and each symbol's costs (spread, commission is not served, swap long and short)  -> data/venues/mt5/

Columns: open, high, low close, qvol (quote volume in USD, where the venue gives it), funding (sum per UTC day, a long pays when positive).
Coins are named as data/universe names them (BTCUSDT), so panels line up across venues. Only symbols listed today are served by these
venues' APIs, so these universes have survivorship that Binance's archive (data/universe) does not; the study compares venues on the coins
they share. Reads only; nothing here signs or sends an order. The MetaTrader 5 part reads history and symbol settings; it never trades.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

ROOT = Path("data/venues")
START_MS = int(pd.Timestamp("2022-01-01", tz="UTC").value // 1_000_000)
BYBIT = "https://api.bybit.com"
OKX = "https://www.okx.com"
MT5_GROUPS = ("forex", "metal", "index", "indices", "energ", "oil", "commod", "cfd")


def _get_json(url: str, getter: Optional[Callable[[str], bytes]] = None) -> dict:
    if getter is None:
        from .data.funding import _get
        getter = _get
    return json.loads(getter(url))


def _frame(rows: Dict[int, dict]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "qvol", "funding"])
    d = pd.DataFrame.from_dict(rows, orient="index").sort_index()
    d.index = pd.to_datetime(d.index, unit="ms").normalize()
    return d[~d.index.duplicated(keep="last")]


# ------------------------------------------------------------------------------------------------ Bybit
def bybit_symbols(getter=None) -> List[str]:
    out, cursor = [], ""
    while True:
        j = _get_json(f"{BYBIT}/v5/market/instruments-info?category=linear&limit=1000" + (f"&cursor={cursor}" if cursor else ""), getter)
        res = j.get("result") or {}
        out += [x["symbol"] for x in res.get("list") or [] if x.get("contractType") == "LinearPerpetual" and x.get("quoteCoin") == "USDT"]
        cursor = res.get("nextPageCursor") or ""
        if not cursor:
            return sorted(set(out))


def bybit_daily(sym: str, getter=None) -> pd.DataFrame:
    rows: Dict[int, dict] = {}
    end = int(time.time() * 1000)
    while end > START_MS:
        j = _get_json(f"{BYBIT}/v5/market/kline?category=linear&symbol={sym}&interval=D&start={START_MS}&end={end}&limit=1000", getter)
        lst = (j.get("result") or {}).get("list") or []
        if not lst:
            break
        for t, o, h, l, c, v, turnover in (x[:7] for x in lst):
            rows[int(t)] = {"open": float(o), "high": float(h), "low": float(l), "close": float(c), "qvol": float(turnover)}
        oldest = min(int(x[0]) for x in lst)
        if oldest >= end or len(lst) < 1000:
            break
        end = oldest - 1
    d = _frame(rows)
    fund: Dict[int, float] = {}
    end = int(time.time() * 1000)
    while end > START_MS:
        j = _get_json(f"{BYBIT}/v5/market/funding/history?category=linear&symbol={sym}&startTime={START_MS}&endTime={end}&limit=200", getter)
        lst = (j.get("result") or {}).get("list") or []
        if not lst:
            break
        for x in lst:
            fund[int(x["fundingRateTimestamp"])] = float(x["fundingRate"])
        oldest = min(int(x["fundingRateTimestamp"]) for x in lst)
        if oldest >= end or len(lst) < 200:
            break
        end = oldest - 1
    if fund and len(d):
        f = pd.Series(fund)
        f.index = pd.to_datetime(f.index, unit="ms")
        d["funding"] = f.groupby(f.index.floor("D")).sum().reindex(d.index)
    else:
        d["funding"] = np.nan
    return d


# ------------------------------------------------------------------------------------------------ OKX
def okx_symbols(getter=None) -> List[str]:
    j = _get_json(f"{OKX}/api/v5/public/instruments?instType=SWAP", getter)
    return sorted(x["instId"] for x in j.get("data") or [] if x.get("settleCcy") == "USDT" and x.get("instId", "").endswith("-USDT-SWAP"))


def okx_daily(inst: str, getter=None) -> pd.DataFrame:
    rows: Dict[int, dict] = {}
    after = ""
    for _ in range(40):                                    # 100 days a page: back to 2022 in about 18
        j = _get_json(f"{OKX}/api/v5/market/history-candles?instId={inst}&bar=1Dutc&limit=100" + (f"&after={after}" if after else ""), getter)
        lst = j.get("data") or []
        if not lst:
            break
        for x in lst:
            t = int(x[0])
            rows[t] = {"open": float(x[1]), "high": float(x[2]), "low": float(x[3]), "close": float(x[4]),
                       "qvol": float(x[7]) if len(x) > 7 and x[7] not in ("", None) else np.nan}
        oldest = min(int(x[0]) for x in lst)
        if oldest <= START_MS:
            break
        after = str(oldest)
    d = _frame(rows)
    fund: Dict[int, float] = {}
    after = ""
    for _ in range(10):
        j = _get_json(f"{OKX}/api/v5/public/funding-rate-history?instId={inst}&limit=100" + (f"&after={after}" if after else ""), getter)
        lst = j.get("data") or []
        if not lst:
            break
        for x in lst:
            fund[int(x["fundingTime"])] = float(x.get("realizedRate") or x["fundingRate"])
        after = str(min(int(x["fundingTime"]) for x in lst))
    if fund and len(d):
        f = pd.Series(fund)
        f.index = pd.to_datetime(f.index, unit="ms")
        d["funding"] = f.groupby(f.index.floor("D")).sum().reindex(d.index)
    else:
        d["funding"] = np.nan
    return d


def okx_name(inst: str) -> str:
    return inst.replace("-USDT-SWAP", "USDT").replace("-", "")


# ------------------------------------------------------------------------------------------------ MetaTrader 5 (read only)
def mt5_fetch(root: Path = ROOT / "mt5", start: str = "2015-01-01") -> int:
    """Daily bars of the terminal's forex, metal, index and energy symbols, and each symbol's cost settings, into data/venues/mt5. Reads
    history and symbol settings only: no order function of the MetaTrader5 package is called anywhere in APEX's research code."""
    import MetaTrader5 as mt5                                  # Windows only; present when the terminal is installed
    if not mt5.initialize():
        raise RuntimeError(f"MetaTrader 5 did not start: {mt5.last_error()} (is the terminal open and logged in?)")
    root.mkdir(parents=True, exist_ok=True)
    n, specs = 0, {}
    try:
        acc = mt5.account_info()
        server = getattr(acc, "server", None) if acc else None
        for s in mt5.symbols_get() or []:
            path = str(getattr(s, "path", "")).lower()
            if not any(g in path for g in MT5_GROUPS):
                continue
            mt5.symbol_select(s.name, True)
            r = mt5.copy_rates_range(s.name, mt5.TIMEFRAME_D1, pd.Timestamp(start).to_pydatetime(), pd.Timestamp.now().to_pydatetime())
            if r is None or len(r) < 200:
                continue
            d = pd.DataFrame(r)
            d.index = pd.to_datetime(d["time"], unit="s").dt.normalize()
            d = d.rename(columns={"tick_volume": "ticks"})[["open", "high", "low", "close", "ticks", "spread"]]
            d.to_parquet(root / f"{s.name}.parquet")
            specs[s.name] = {"path": s.path, "digits": s.digits, "point": s.point, "contract_size": s.trade_contract_size,
                             "spread_points_now": s.spread, "swap_long": s.swap_long, "swap_short": s.swap_short, "swap_mode": s.swap_mode,
                             "currency_profit": s.currency_profit, "description": s.description}
            n += 1
        (root / "_specs.json").write_text(json.dumps({"server": server, "read": pd.Timestamp.now(tz="UTC").isoformat(), "symbols": specs},
                                                     indent=1, default=str), encoding="utf-8")
    finally:
        mt5.shutdown()
    return n


# ------------------------------------------------------------------------------------------------ the runs
def fetch(venue: str, root: Path = ROOT, getter=None, limit: Optional[int] = None) -> int:
    if venue == "mt5":
        return mt5_fetch(root / "mt5")
    out = Path(root) / venue
    out.mkdir(parents=True, exist_ok=True)
    syms = bybit_symbols(getter) if venue == "bybit" else okx_symbols(getter)
    n = 0
    for s in syms[:limit] if limit else syms:
        name = s if venue == "bybit" else okx_name(s)
        p = out / f"{name}.parquet"
        if p.exists() and (time.time() - p.stat().st_mtime) < 86400:
            n += 1
            continue
        try:
            d = bybit_daily(s, getter) if venue == "bybit" else okx_daily(s, getter)
        except Exception as e:                                  # one symbol's fault is reported, the rest go on
            print(f"{venue} {s}: {type(e).__name__}", flush=True)
            continue
        if len(d) >= 30:
            d.to_parquet(p)
            n += 1
    print(f"{venue}: {n} of {len(syms)} symbols with daily bars in {out}", flush=True)
    return n


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("bybit", "okx", "mt5"):
        raise SystemExit("usage: python -m apex.venues bybit|okx|mt5")
    fetch(sys.argv[1])
