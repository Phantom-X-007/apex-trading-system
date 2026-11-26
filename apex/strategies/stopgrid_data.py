"""Data loaders for the stop-grid study (I/O only; the simulator in apex/strategies/stopgrid.py is pure).

Sources (public data only, read-only on markets):
* Hyperliquid recorded tape (repo recorder, GROUND_TRUTH 2): data/hl/tape/trades/<day>/<HH>.csv.gz
  (time = exchange event ms, trades never thinned) and data/hl/tape/bbo (<= 1 quote/s per coin).
  extract_hl_tape() copies the study coins into compact per-coin-per-day parquet under data/stopgrid/hl.
* Binance USD-M futures aggTrades day files (scripts/stopgrid_fetch_binance.py) under data/stopgrid/binance.
* Hyperliquid candleSnapshot 1m (REST, injectable post) and the repo's Binance 1m bars data/m1/<COIN>.parquet
  (bar label = open time) for the lower-fidelity bar fallback.
Clock: exchange event time only (never receipt or PC time).
"""
from __future__ import annotations

import json
import time
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

import numpy as np
import pandas as pd

from apex.strategies.stopgrid import Stream

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

REPO = Path(__file__).resolve().parents[2]
STUDY_COINS = ("BTC", "ETH", "HYPE", "SOL", "xyz:XYZ100", "xyz:SP500")
HL_INFO = "https://api.hyperliquid.xyz/info"


def safe_coin(coin: str) -> str:
    return coin.replace(":", "_")


# ------------------------------------------------------------------ HL tape extraction
def _extract_day(args) -> Dict:
    src_root, dst_root, day, coins = args
    from apex import tape_io  # local import: worker processes

    out: Dict[str, int] = {}
    trades: Dict[str, List[pd.DataFrame]] = {c: [] for c in coins}
    bbo: Dict[str, List[pd.DataFrame]] = {c: [] for c in coins}
    hours_t = tape_io.hour_paths(src_root, "trades", day)
    hours_b = tape_io.hour_paths(src_root, "bbo", day)
    for p in hours_t:
        try:
            df = tape_io.read_path(p, usecols=["time", "coin", "side", "px", "sz", "tid"])
        except Exception:
            continue
        df = df[df["coin"].isin(coins)]
        for c, g in df.groupby("coin"):
            trades[c].append(g)
    for p in hours_b:
        try:
            df = tape_io.read_path(p, usecols=["time", "coin", "bid", "ask"])
        except Exception:
            continue
        df = df[df["coin"].isin(coins)]
        for c, g in df.groupby("coin"):
            bbo[c].append(g)
    for c in coins:
        d = Path(dst_root) / safe_coin(c)
        d.mkdir(parents=True, exist_ok=True)
        if trades[c]:
            t = pd.concat(trades[c], ignore_index=True)
            t = t.drop_duplicates("tid").sort_values(["time", "tid"], kind="mergesort")
            t = pd.DataFrame({"ts_ms": t["time"].to_numpy(np.int64), "px": t["px"].to_numpy(np.float64),
                              "sz": t["sz"].to_numpy(np.float64), "side": t["side"].astype(str).to_numpy()})
            t.to_parquet(d / f"{day}_trades.parquet", index=False)
            out[f"{c}:trades"] = len(t)
        if bbo[c]:
            b = pd.concat(bbo[c], ignore_index=True).drop_duplicates(["time"]).sort_values("time", kind="mergesort")
            b = pd.DataFrame({"ts_ms": b["time"].to_numpy(np.int64), "bid": b["bid"].to_numpy(np.float64),
                              "ask": b["ask"].to_numpy(np.float64)})
            b.to_parquet(d / f"{day}_bbo.parquet", index=False)
            out[f"{c}:bbo"] = len(b)
    out["hours_trades"] = len(hours_t)
    out["hours_bbo"] = len(hours_b)
    return {"day": day, **out}


def extract_hl_tape(src_root: Path, dst_root: Path, days: Sequence[str], coins: Sequence[str] = STUDY_COINS,
                    workers: int = 8) -> pd.DataFrame:
    """Copy the study coins' trades and BBO out of the recorder tape (one parquet per coin-day)."""
    jobs = [(str(src_root), str(dst_root), d, tuple(coins)) for d in days]
    rows = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for r in ex.map(_extract_day, jobs):
            rows.append(r)
    return pd.DataFrame(rows).sort_values("day").reset_index(drop=True)


def hl_days(root: Path, coin: str) -> List[str]:
    d = Path(root) / safe_coin(coin)
    return sorted(p.name[:10] for p in d.glob("*_trades.parquet"))


def load_hl_trades(root: Path, coin: str, days: Sequence[str]) -> pd.DataFrame:
    parts = [pd.read_parquet(Path(root) / safe_coin(coin) / f"{d}_trades.parquet") for d in days
             if (Path(root) / safe_coin(coin) / f"{d}_trades.parquet").exists()]
    if not parts:
        return pd.DataFrame(columns=["ts_ms", "px", "sz", "side"])
    return pd.concat(parts, ignore_index=True).sort_values("ts_ms", kind="mergesort").reset_index(drop=True)


def load_hl_bbo(root: Path, coin: str, days: Sequence[str]) -> pd.DataFrame:
    parts = [pd.read_parquet(Path(root) / safe_coin(coin) / f"{d}_bbo.parquet") for d in days
             if (Path(root) / safe_coin(coin) / f"{d}_bbo.parquet").exists()]
    if not parts:
        return pd.DataFrame(columns=["ts_ms", "bid", "ask"])
    b = pd.concat(parts, ignore_index=True).sort_values("ts_ms", kind="mergesort").reset_index(drop=True)
    b = b[(b["bid"] > 0) & (b["ask"] >= b["bid"])]
    return b


def causal_half_spread(event_ts: np.ndarray, bbo: pd.DataFrame, default_hs: float, max_age_ms: int = 30_000) -> np.ndarray:
    """Half spread known at each event: the latest BBO at or before the event (no later quote), if it is
    at most max_age_ms old (GROUND_TRUTH 6.1 freshness), else default_hs."""
    if bbo is None or len(bbo) == 0:
        return np.full(len(event_ts), float(default_hs))
    bt = bbo["ts_ms"].to_numpy(np.int64)
    hs = ((bbo["ask"] - bbo["bid"]) / 2.0).to_numpy(np.float64)
    j = np.searchsorted(bt, event_ts, side="right") - 1
    out = np.full(len(event_ts), float(default_hs))
    ok = j >= 0
    jj = np.clip(j, 0, None)
    fresh = ok & ((event_ts - bt[jj]) <= max_age_ms)
    out[fresh] = hs[jj[fresh]]
    return out


def hl_trade_stream(root: Path, coin: str, days: Sequence[str], default_hs: float, max_gap_ms: int,
                    use_bbo_spread: bool = True) -> Stream:
    t = load_hl_trades(root, coin, days)
    ts = t["ts_ms"].to_numpy(np.int64)
    px = t["px"].to_numpy(np.float64)
    if use_bbo_spread:
        hs = causal_half_spread(ts, load_hl_bbo(root, coin, days), default_hs)
    else:
        hs = np.full(len(ts), default_hs)
    return Stream.make(f"HL:{coin}:trades", ts, px, hs, fidelity="tick", max_gap_ms=max_gap_ms,
                       meta={"coin": coin, "days": list(days), "source": "data/hl/tape/trades"})


def hl_trade_mid_stream(root: Path, coin: str, days: Sequence[str], default_hs: float, max_gap_ms: int) -> Stream:
    """Tick-resolution quote mid implied by each trade and its aggressor side (HL side B = buyer lifted the
    ask, A = seller hit the bid; checked against the BBO tape: 86-88 % of B prints at/above the ask):
    mid = px - hs for B, px + hs for A, hs = latest BBO half spread at or before the trade. Removes the
    bid-ask bounce of raw prints without the 1-second thinning of the BBO tape."""
    t = load_hl_trades(root, coin, days)
    ts = t["ts_ms"].to_numpy(np.int64)
    px = t["px"].to_numpy(np.float64)
    hs = causal_half_spread(ts, load_hl_bbo(root, coin, days), default_hs)
    side = t["side"].astype(str).to_numpy()
    mid = np.where(side == "B", px - hs, np.where(side == "A", px + hs, px))
    keep = np.r_[True, (np.diff(mid) != 0) | (np.diff(hs) != 0)]
    return Stream.make(f"HL:{coin}:trade_mid", ts[keep], mid[keep], hs[keep], fidelity="tick_mid",
                       max_gap_ms=max_gap_ms, meta={"coin": coin, "days": list(days),
                                                    "source": "data/hl/tape/trades side-adjusted by BBO half spread"})


def hl_quote_stream(root: Path, coin: str, days: Sequence[str], max_gap_ms: int) -> Stream:
    """Quote-mid stream from the <= 1/s BBO tape (lower fidelity than trades; used for the CFD model where
    stops trigger on the ask/bid and the TP on the opposite quote)."""
    b = load_hl_bbo(root, coin, days)
    ts = b["ts_ms"].to_numpy(np.int64)
    mid = ((b["bid"] + b["ask"]) / 2.0).to_numpy(np.float64)
    hs = ((b["ask"] - b["bid"]) / 2.0).to_numpy(np.float64)
    keep = np.r_[True, (np.diff(mid) != 0) | (np.diff(hs) != 0)]
    return Stream.make(f"HL:{coin}:bbo_mid", ts[keep], mid[keep], hs[keep], fidelity="quote_1s",
                       max_gap_ms=max_gap_ms, meta={"coin": coin, "days": list(days), "source": "data/hl/tape/bbo"})


# ------------------------------------------------------------------ Binance aggTrades
def binance_days(root: Path, symbol: str) -> List[str]:
    return sorted(p.stem for p in (Path(root) / symbol).glob("*.parquet"))


def load_binance(root: Path, symbol: str, days: Sequence[str]) -> pd.DataFrame:
    parts = [pd.read_parquet(Path(root) / symbol / f"{d}.parquet") for d in days
             if (Path(root) / symbol / f"{d}.parquet").exists()]
    if not parts:
        return pd.DataFrame(columns=["ts_ms", "px", "qty", "buyer_maker"])
    return pd.concat(parts, ignore_index=True).sort_values("ts_ms", kind="mergesort").reset_index(drop=True)


def binance_stream(root: Path, symbol: str, days: Sequence[str], hs: float, max_gap_ms: int = 300_000,
                   dedupe_same_px: bool = True) -> Stream:
    """Trade stream from aggTrades. Consecutive prints at the same price carry no new information for a
    stop grid (no level can be crossed between them), so they are collapsed when dedupe_same_px."""
    t = load_binance(root, symbol, days)
    ts = t["ts_ms"].to_numpy(np.int64)
    px = t["px"].to_numpy(np.float64)
    if dedupe_same_px and len(px) > 1:
        keep = np.r_[True, px[1:] != px[:-1]]
        ts, px = ts[keep], px[keep]
    return Stream.make(f"BIN:{symbol}:aggTrades", ts, px, hs, fidelity="tick", max_gap_ms=max_gap_ms,
                       meta={"symbol": symbol, "days": list(days), "source": "data.binance.vision aggTrades"})


# ------------------------------------------------------------------ bars (lower fidelity)
def _post_json(url: str, payload: Dict, timeout: float = 30.0) -> object:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json",
                                                                                 "User-Agent": "apex-research-stopgrid/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (fixed https host)
        return json.loads(r.read().decode())


def fetch_hl_candles(coin: str, interval: str, start_ms: int, end_ms: int,
                     post: Callable[[str, Dict], object] = _post_json, pause_s: float = 1.0) -> pd.DataFrame:
    """candleSnapshot pages (HL serves at most ~5000 recent candles per interval). Label = open time t (ms)."""
    rows: List[Dict] = []
    cur = int(start_ms)
    for _ in range(50):
        got = post(HL_INFO, {"type": "candleSnapshot", "req": {"coin": coin, "interval": interval,
                                                               "startTime": cur, "endTime": int(end_ms)}})
        if not isinstance(got, list) or not got:
            break
        rows.extend(got)
        last_t = int(got[-1]["t"])
        if last_t <= cur or len(got) < 2:
            break
        cur = last_t + 1
        if cur >= end_ms:
            break
        time.sleep(pause_s)
    if not rows:
        return pd.DataFrame(columns=["t", "o", "h", "l", "c", "v"])
    df = pd.DataFrame(rows)
    df = pd.DataFrame({"t": df["t"].astype(np.int64), "o": df["o"].astype(float), "h": df["h"].astype(float),
                       "l": df["l"].astype(float), "c": df["c"].astype(float), "v": df["v"].astype(float)})
    return df.drop_duplicates("t").sort_values("t").reset_index(drop=True)


def load_m1_bars(coin: str, start: str, end: str, root: Path) -> pd.DataFrame:
    """Repo Binance 1m bars (index = bar open, naive UTC). Returns t (ms), o, h, l, c for [start, end)."""
    df = pd.read_parquet(Path(root) / f"{coin}.parquet")
    df = df.loc[(df.index >= pd.Timestamp(start)) & (df.index < pd.Timestamp(end))]
    t = (df.index.astype("datetime64[ns]").asi8 // 1_000_000).astype(np.int64)
    return pd.DataFrame({"t": t, "o": df["open"].to_numpy(float), "h": df["high"].to_numpy(float),
                         "l": df["low"].to_numpy(float), "c": df["close"].to_numpy(float)})
