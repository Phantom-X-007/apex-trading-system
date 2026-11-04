"""Two Hyperliquid books scored forward, with no capital. Rules are in docs/HL_EDGE.md, section 5.

floor_carry    long spot, short perp on the five coins of cluster 44
binance_carry  rank by Binance funding, trade here. The live feed for Binance funding is unreachable from this connection, so the
               signal is rebuilt from Binance's published premium files, which appear a day later. Its entry is therefore one day late.

Each run re-simulates from the cached prices, so nothing stored can drift and a missed day is filled in later. Paper only: this module
places no orders of any kind.
"""
from __future__ import annotations

import io
import json
import math
import time
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd
import requests

from ..hl_data import CARRY, post
from ..hl_edge import PERP_TAKER_BP, RISK_UNIT, SLIP_LARGE_BP, SLIP_SMALL_BP, balanced, carry_book, universe

START = pd.Timestamp("2026-11-05")
STATE = Path("state/fund/hl_shadow")
LIVE = Path("data/hl/live")
VISION = "https://data.binance.vision/data/futures/um"
RUN_EVERY_H = 20
TOP = 50
WARMUP_DAYS = 45
INTEREST_8H = 1e-4
CLAMP_8H = 5e-4


def rebuild_funding(premium: pd.Series) -> pd.Series:
    """Binance's published formula on hourly premium closes, as a rate per day. Uses the 8-hour form for every coin, since a coin's interval
    can change. Tracks real 7-day funding at 0.90 to 0.99 on 8-hour coins and 0.72 to 0.85 on 4-hour coins (checked on 2026-10)."""
    avg = premium.rolling(8, min_periods=4).mean()
    rate = avg + (INTEREST_8H - avg).clip(-CLAMP_8H, CLAMP_8H)
    return rate.groupby(rate.index.floor("D")).mean() * 3


def binance_symbol(coin: str) -> str:
    return f"1000{coin[1:]}USDT" if coin.startswith("k") else f"{coin}USDT"


def premium_day(symbol: str, day: pd.Timestamp, get: Callable = requests.get) -> Optional[pd.Series]:
    d = str(day.date())
    r = get(f"{VISION}/daily/premiumIndexKlines/{symbol}/1h/{symbol}-1h-{d}.zip", timeout=30)
    if r.status_code != 200:
        return None
    z = zipfile.ZipFile(io.BytesIO(r.content))
    t = pd.read_csv(z.open(z.namelist()[0]))
    t.columns = [c.lower() for c in t.columns]
    return pd.Series(t["close"].astype(float).values, index=pd.to_datetime(t["open_time"], unit="ms"))


def _merge(path: Path, new: pd.DataFrame) -> pd.DataFrame:
    if path.exists():
        new = pd.concat([pd.read_parquet(path), new])
    new = new[~new.index.duplicated(keep="last")].sort_index()
    path.parent.mkdir(parents=True, exist_ok=True)
    new.to_parquet(path)
    return new


def _candles(coin: str, start_ms: int, now_ms: int, fetch: Callable) -> pd.DataFrame:
    rows = fetch({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d", "startTime": start_ms, "endTime": now_ms}})
    if not rows:
        return pd.DataFrame(columns=["c", "v"], dtype=float)
    d = pd.DataFrame({"c": [float(r["c"]) for r in rows], "v": [float(r["v"]) for r in rows]}, index=pd.to_datetime([r["t"] for r in rows], unit="ms"))
    return d[d.index < pd.Timestamp(now_ms, unit="ms").floor("D")]            # closed days only


def _funding(coin: str, start_ms: int, now_ms: int, fetch: Callable) -> pd.DataFrame:
    rows, t = [], start_ms
    while t < now_ms:
        b = fetch({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": now_ms})
        if not b:
            break
        rows += b
        if len(b) < 500:
            break
        t = b[-1]["time"] + 1
    if not rows:
        return pd.DataFrame(columns=["rate"], dtype=float)
    return pd.DataFrame({"rate": [float(r["fundingRate"]) for r in rows]}, index=pd.to_datetime([r["time"] for r in rows], unit="ms"))


# ------------------------------------------------------------------------------------------------ floor carry
def floor_score(data: Dict[str, pd.DataFrame], start: pd.Timestamp = START) -> pd.Series:
    r, _, _ = carry_book(data)
    return r[r.index >= start]


def refresh_floor(now_ms: int, fetch: Callable, root: Path = LIVE / "carry") -> Dict[str, pd.DataFrame]:
    """Each coin starts at its first day with $100k of spot volume, as cluster 44 does, from the research files, and is extended here."""
    from ..hl_edge import load_carry
    pairs = json.load(open("data/hl/carry/pairs.json", encoding="utf-8"))
    base = load_carry(100_000.0)
    out = {}
    start = int((pd.Timestamp(now_ms, unit="ms") - pd.Timedelta(days=30)).timestamp() * 1000)
    for perp, tok in CARRY.items():
        spot = _merge(root / f"{tok}_spot.parquet", _candles(pairs[tok], start, now_ms, fetch))["c"]
        px = _merge(root / f"{perp}_perp.parquet", _candles(perp, start, now_ms, fetch))["c"]
        fu = _merge(root / f"{perp}_funding.parquet", _funding(perp, start, now_ms, fetch))["rate"]
        old = base[perp]
        d = pd.concat([old, pd.DataFrame({"spot": spot, "perp": px}).dropna()])
        d = d[~d.index.duplicated(keep="last")].sort_index()
        f = pd.concat([old.attrs["funding"], fu])
        d.attrs["funding"] = f[~f.index.duplicated(keep="last")].sort_index()
        out[perp] = d
    return out


# ------------------------------------------------------------------------------------------------ binance carry
def carry_weights(signal: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame) -> pd.DataFrame:
    """Mondays, top and bottom third of the 50 largest, volatility-normalised. `signal` is already what was known at each close."""
    elig, _ = universe(V, TOP, 5e5)
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (balanced(signal.where(elig)) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT
    w = w.where(pd.Series(w.index.dayofweek == 0, index=w.index), np.nan).ffill().fillna(0.0)
    still_trades = P.shift(-1).notna()                 # a coin with no next price has been delisted: flat at its last close
    still_trades.iloc[-1] = P.iloc[-1].notna()         # the newest day has no next price for anyone yet, so use its own
    return w.where(still_trades, 0.0)


def carry_score(w: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, start: pd.Timestamp = START) -> pd.DataFrame:
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    _, large = universe(V, TOP, 5e5)
    bp = pd.DataFrame(np.where(large.reindex_like(w).fillna(False), SLIP_LARGE_BP, SLIP_SMALL_BP), index=w.index, columns=w.columns) + PERP_TAKER_BP
    out = pd.DataFrame({"gross": (held * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1), "fund": (held * F.reindex_like(held).fillna(0.0)).sum(axis=1),
                        "cost": (change * bp * 1e-4).sum(axis=1), "gross_exposure": held.abs().sum(axis=1)})
    out["net"] = out["gross"] - out["fund"] - out["cost"]
    return out[out.index >= start]


def refresh_carry(now: pd.Timestamp, fetch: Callable, get: Callable = requests.get, root: Path = LIVE) -> Dict[str, pd.DataFrame]:
    now_ms = int(now.timestamp() * 1000)
    meta = fetch({"type": "meta"})
    coins = [u["name"] for u in meta["universe"] if not u.get("isDelisted")]
    start = int((now - pd.Timedelta(days=WARMUP_DAYS + 30)).timestamp() * 1000)
    close, vol = {}, {}
    for c in coins:
        d = _merge(root / "d1" / f"{c}.parquet", _candles(c, start, now_ms, fetch))
        if len(d):
            close[c], vol[c] = d["c"], d["c"] * d["v"]
    P, V = pd.concat(close, axis=1).sort_index(), pd.concat(vol, axis=1).sort_index()
    adv = V.fillna(0.0).rolling(30, min_periods=10).mean().iloc[-1]
    wanted = list(adv.sort_values(ascending=False).index[:TOP + 15])
    today = now.floor("D")
    sig = {}
    for c in wanted:
        path = root / "premium" / f"{c}.parquet"
        have = pd.read_parquet(path) if path.exists() else pd.DataFrame(columns=["p"], dtype=float)
        got = []
        for k in range(1, 11):                                    # the file for a day appears about a day later
            day = today - pd.Timedelta(days=k)
            if len(have) and (have.index.floor("D") == day).sum() >= 24:
                continue
            s = premium_day(binance_symbol(c), day, get)
            if s is not None:
                got.append(s)
        if got:
            have = _merge(path, pd.concat(got).to_frame("p"))
        if len(have):
            sig[c] = rebuild_funding(have["p"])
    B = pd.concat(sig, axis=1).reindex(P.index) if sig else pd.DataFrame(index=P.index)
    known = B.rolling(7, min_periods=5).sum().shift(1)            # at a day's close, that day's premium file has not been published yet
    F = {}
    for c in wanted:
        f = _merge(root / "funding" / f"{c}.parquet", _funding(c, int((now - pd.Timedelta(days=12)).timestamp() * 1000), now_ms, fetch))["rate"]
        F[c] = f.groupby(f.index.floor("D")).sum()
    F = pd.concat(F, axis=1).reindex(P.index).reindex(columns=P.columns).fillna(0.0)
    return {"P": P, "V": V * 1.0, "signal": (-known).reindex(columns=P.columns), "F": F}


# ------------------------------------------------------------------------------------------------ verdicts
def verdict_floor(daily: pd.Series) -> dict:
    """12 weeks, positive net return, and no book day worse than -1 %: the point is to see whether the yield and the hedge hold."""
    n = int(len(daily) // 7)
    total = float((1 + daily).prod() - 1) if len(daily) else 0.0
    worst = float(daily.min()) if len(daily) else 0.0
    v = "COLLECTING"
    if len(daily) and worst < -0.01:
        v = "FAILED"
    elif n >= 12:
        v = "CANDIDATE" if total > 0 else "FAILED"
    return {"weeks": n, "total_return": round(total, 5), "ann_return": round((1 + total) ** (365 / max(len(daily), 1)) - 1, 4) if len(daily) else 0.0, "worst_day": round(worst, 5), "verdict": v}


def verdict_carry(daily: pd.Series) -> dict:
    """The macro shadow's bar: 52+ weeks, t >= 2 on weekly returns, mean above zero."""
    if not len(daily):
        return {"weeks": 0, "t": 0.0, "total_return": 0.0, "verdict": "COLLECTING"}
    wk = (1 + daily).resample("W-FRI").prod() - 1
    n, sd = len(wk), wk.std(ddof=1)
    t = float(wk.mean() / sd * math.sqrt(n)) if n > 1 and sd > 0 else 0.0
    v = "COLLECTING"
    if n >= 52:
        v = "CANDIDATE" if t >= 2 and wk.mean() > 0 else ("FAILED" if wk.mean() <= 0 else "COLLECTING")
    return {"weeks": n, "t": round(t, 2), "total_return": round(float((1 + daily).prod() - 1), 5), "verdict": v}


def due(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    p = state / "summary.json"
    if not p.exists():
        return True
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    return (now - pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["ran"])) >= pd.Timedelta(hours=RUN_EVERY_H)


def run(state: Path = STATE, now: Optional[pd.Timestamp] = None, fetch: Optional[Callable] = None, get: Callable = requests.get) -> dict:
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    fetch = fetch or (lambda body: post(body, pause=1.5))
    state.mkdir(parents=True, exist_ok=True)
    out: dict = {"ran": now.isoformat(timespec="seconds"), "start": str(START.date()), "capital": 0}
    data = refresh_floor(int(now.timestamp() * 1000), fetch)
    fl = floor_score(data)
    fl.to_frame("net").to_parquet(state / "floor_daily.parquet")
    out["floor_carry"] = verdict_floor(fl)
    d = refresh_carry(now, fetch, get)
    w = carry_weights(d["signal"], d["P"], d["V"])
    sc = carry_score(w, d["P"], d["V"], d["F"])
    sc.to_parquet(state / "carry_daily.parquet")
    latest = w.iloc[-1]
    out["binance_carry"] = {**verdict_carry(sc["net"]), "as_of": str(w.index[-1].date()), "longs": int((latest > 0).sum()), "shorts": int((latest < 0).sum()),
                            "signal_coins": int(d["signal"].iloc[-1].notna().sum())}
    tmp = state / "summary.tmp"
    tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    tmp.replace(state / "summary.json")
    return out


if __name__ == "__main__":
    print(json.dumps(run(), indent=1))
