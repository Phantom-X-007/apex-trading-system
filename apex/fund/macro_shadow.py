"""The macro pod in shadow. No capital. It failed cluster 33, so it earns its place forward or not at all.

Each run re-simulates from scratch: ETF closes pick the positions, and P&L comes from the real perps with their real funding and this
venue's costs. No stored state can drift, and a missed day is filled in later. ETF closes (about 20:00 UTC) decide; the perp's next
UTC day earns, so a position cannot see its own return.

Pre-registered before the first forward day:
  start        2026-11-05
  CANDIDATE    52+ weeks, t >= 2 on weekly returns, mean above zero
  FAILED       52+ weeks, mean at or below zero
A Sharpe of 0.62 reaches t = 2 only after about 10 years, so this is a high bar on purpose. CANDIDATE changes nothing by itself:
the book must also pass the gates, then the owner decides.
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Callable, Dict, Optional

import numpy as np
import pandas as pd

from ..perp_book import INVERTED, PROXY, holdings, market_snapshot, venue_from, _post, _side_bp

START = pd.Timestamp("2026-11-05")
MIN_WEEKS = 52
STATE = Path("state/fund/macro_shadow")
LIVE_ETF = Path("data/etf_live")
RUN_EVERY_H = 20


def refresh_etfs(out: Path = LIVE_ETF, base: Path = Path("data/etf"), etfs=None, download: Optional[Callable] = None) -> pd.Timestamp:
    """A separate copy with recent closes appended. The research data in data/etf stays fixed."""
    import yfinance as yf
    dl = download or (lambda t: yf.download(t, period="60d", interval="1d", auto_adjust=True, progress=False))
    out.mkdir(parents=True, exist_ok=True)
    last = None
    for t in etfs or [e for e in PROXY if not e.endswith("USDT")]:
        old = pd.read_csv(base / f"{t}_D1.csv", index_col=0, parse_dates=True)
        d = dl(t)
        d.columns = [c[0].lower() if isinstance(c, tuple) else c.lower() for c in d.columns]
        d = d[["open", "high", "low", "close", "volume"]].dropna()
        d.index = pd.to_datetime(d.index).tz_localize(None)
        d.index.name = "time"
        # yfinance adjusts history when a dividend lands, so splice on the first shared close instead of mixing levels
        shared = old.index.intersection(d.index)
        if len(shared):
            k = float(old.loc[shared[-1], "close"]) / float(d.loc[shared[-1], "close"])
            new = d[d.index > old.index[-1]].copy()
            new[["open", "high", "low", "close"]] *= k
            merged = pd.concat([old, new])
        else:
            merged = old
        merged.to_csv(out / f"{t}_D1.csv")
        last = merged.index[-1] if last is None else min(last, merged.index[-1])
    return last


def refresh_crypto(out: Path = LIVE_ETF, base: Path = Path("data"), now_ms: Optional[int] = None, post: Callable = _post) -> None:
    """BTC and ETH: the research files stop where they stop, so recent hours come from Hyperliquid's candles, spliced on price level."""
    now_ms = now_ms or int(time.time() * 1000)
    out.mkdir(parents=True, exist_ok=True)
    for sym, coin in (("BTCUSDT", "BTC"), ("ETHUSDT", "ETH")):
        old = pd.read_csv(base / f"{sym}_H1.csv", index_col=0, parse_dates=True)
        start = int(old.index[-1].timestamp() * 1000) + 1
        rows = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": start, "endTime": now_ms}})
        bar_ms = 3_600_000
        rows = [r for r in rows if r["t"] + bar_ms <= now_ms]             # closed bars only
        new = pd.DataFrame({"open": [float(r["o"]) for r in rows], "high": [float(r["h"]) for r in rows], "low": [float(r["l"]) for r in rows],
                            "close": [float(r["c"]) for r in rows], "volume": [float(r["v"]) for r in rows]}, index=pd.to_datetime([r["t"] for r in rows], unit="ms"))
        new.index.name = old.index.name
        pd.concat([old, new[old.columns.intersection(new.columns)]]).to_csv(out / f"{sym}_H1.csv")


def load_live_panel(etf_dir: Path = LIVE_ETF):
    from ..factors import load_panel
    P, cls = load_panel(etf_dir=str(etf_dir), crypto_dir=str(etf_dir))
    keep = [c for c in PROXY if c in P.columns]
    return P[keep], cls[keep]


def perp_days(coin: str, now_ms: int, post: Callable = _post, pause: float = 0.2):
    """Closed UTC days of the perp, and the funding summed per day."""
    start = int(START.timestamp() * 1000) - 5 * 86_400_000
    d = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d", "startTime": start, "endTime": now_ms}})
    time.sleep(pause)
    idx = pd.to_datetime([r["t"] for r in d], unit="ms")
    px = pd.Series([float(r["c"]) for r in d], index=idx, name=coin)
    today = pd.Timestamp(now_ms, unit="ms").floor("D")
    px = px[px.index < today]
    rows, t = [], start
    while t < now_ms:
        b = post({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": now_ms})
        time.sleep(pause)
        if not b:
            break
        rows += b
        if len(b) < 500:
            break
        t = b[-1]["time"] + 1
    f = pd.Series([float(r["fundingRate"]) for r in rows], index=pd.to_datetime([r["time"] for r in rows], unit="ms"), dtype=float)
    return px, (f.groupby(f.index.floor("D")).sum() if len(f) else f)


def score(H: pd.DataFrame, px: Dict[str, pd.Series], fund: Dict[str, pd.Series], side_bp: Dict[str, float], start: pd.Timestamp = START) -> pd.DataFrame:
    """Daily P&L per calendar day from `start`. H is in ETF terms (a long FXY is a short USD/JPY perp), so inverted markets flip here.
    A day with no fresh holding keeps the last one: weights do not change at weekends, but the perps still move and pay funding.
    These are the real contracts, so nothing is added for dividends: the price and funding already show what a holder gets."""
    days = pd.date_range(start, max([p.index.max() for p in px.values() if len(p)], default=start), freq="D")
    rows = {}
    H = H.reindex(H.index.union(days)).ffill().reindex(days).fillna(0.0)
    for etf in H.columns:
        p = px.get(etf)
        if p is None or not len(p):
            rows[etf] = pd.DataFrame({"gross": 0.0, "fund": 0.0, "cost": 0.0}, index=days)
            continue
        sign = -1.0 if etf in INVERTED else 1.0
        h = H[etf]                                               # held through each day, signed in ETF terms
        r = p.pct_change(fill_method=None).reindex(days).fillna(0.0)
        f = fund.get(etf, pd.Series(dtype=float)).reindex(days).fillna(0.0)
        rows[etf] = pd.DataFrame({"gross": h * sign * r, "fund": h * sign * f, "cost": h.diff().abs().fillna(h.abs()) * side_bp[etf] * 1e-4}, index=days)
    tot = sum(rows.values())
    tot["net"] = tot["gross"] - tot["fund"] - tot["cost"]
    tot["gross_exposure"] = H.abs().sum(axis=1)
    return tot


def verdict(daily: pd.Series) -> dict:
    wk = (1 + daily).resample("W-FRI").prod() - 1
    n = len(wk)
    t = float(wk.mean() / wk.std(ddof=1) * math.sqrt(n)) if n > 1 and wk.std(ddof=1) > 0 else 0.0
    v = "COLLECTING"
    if n >= MIN_WEEKS:
        v = "CANDIDATE" if t >= 2 and wk.mean() > 0 else ("FAILED" if wk.mean() <= 0 else "COLLECTING")
    return {"weeks": n, "t": round(t, 2), "total_return": round(float((1 + daily).prod() - 1), 5) if len(daily) else 0.0, "verdict": v}


def due(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    p = state / "summary.json"
    if not p.exists():
        return True
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    return (now - pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["ran"])) >= pd.Timedelta(hours=RUN_EVERY_H)


def run(state: Path = STATE, now: Optional[pd.Timestamp] = None, post: Callable = _post, refresh: bool = True) -> dict:
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    if refresh:
        refresh_etfs()
        refresh_crypto(now_ms=int(now.timestamp() * 1000), post=post)
    P, cls = load_live_panel()
    snap = market_snapshot()
    v = venue_from(snap)
    H = holdings(P, cls, v, etf_dir=str(LIVE_ETF), crypto_dir=str(LIVE_ETF))
    now_ms = int(now.timestamp() * 1000)
    px, fund = {}, {}
    for etf, coin in PROXY.items():
        px[etf], fund[etf] = perp_days(coin, now_ms, post)
    side = {e: _side_bp(e, snap["markets"][e], False) for e in PROXY}
    state.mkdir(parents=True, exist_ok=True)
    latest = H.iloc[-1]
    out = {"ran": now.isoformat(timespec="seconds"), "start": str(START.date()), "last_signal_day": str(H.index[-1].date()),
           "targets": {k: round(float(x), 4) for k, x in latest.items() if abs(x) > 1e-4}, "gross": round(float(latest.abs().sum()), 3)}
    if now >= START + pd.Timedelta(days=1):
        d = score(H, px, fund, side)
        d.to_parquet(state / "daily.parquet")
        out.update(verdict(d["net"]), fees_and_funding=round(float((d["fund"] + d["cost"]).sum()), 5))
    else:
        out.update(weeks=0, t=0.0, total_return=0.0, verdict="COLLECTING", note=f"forward scoring starts {START.date()}")
    tmp = state / "summary.tmp"
    tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    tmp.replace(state / "summary.json")
    return out


if __name__ == "__main__":
    print(json.dumps(run(), indent=1))
