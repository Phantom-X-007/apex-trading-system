"""I/O for the two inefficiency studies (docs/pending/inefficiency_funding_mechanics.md, inefficiency_liquidation_cascades.md).

Everything here fetches, caches or reads. The study maths lives in funding_mechanics.py and cascade_study.py, which take frames.
Public data only, read-only on markets. Large files go under <root>/inefficiency/ (root defaults to the repo's gitignored data/).

Sources
  Binance USD-M archives (data.binance.vision): fundingRate monthly; premiumIndexKlines / markPriceKlines / indexPriceKlines / klines 1m
      monthly and daily; aggTrades daily (kept trade by trade, compact); metrics daily (5-minute OI).
  Hyperliquid info API (injectable `post`): fundingHistory (rate and premium), candleSnapshot.
  The PC's recorded HL tape (GROUND_TRUTH 3): trades, bbo, book, ctx hour files, split per coin and day.
Clock: exchange time in epoch ms everywhere. A kline is labelled by its open time. Archive timestamps in microseconds (some 2025+ files)
are divided by 1000.
"""
from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

import numpy as np
import pandas as pd

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

REPO = Path(__file__).resolve().parents[2]
BV = "https://data.binance.vision/data/futures/um"
HL_INFO = "https://api.hyperliquid.xyz/info"
UA = {"User-Agent": "apex-research/1.0"}

U20 = ("BTC", "ETH", "HYPE", "ZEC", "SOL", "VVV", "NEAR", "XRP", "XMR", "PUMP", "ENA", "AAVE", "kPEPE", "MON", "ADA", "ZRO", "BIGTIME",
       "BNB", "TRUMP", "LINK")
CASCADE10 = ("BTC", "ETH", "HYPE", "SOL", "ZEC", "XRP", "NEAR", "ENA", "DOGE", "SUI")
M1_LONG = ("BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AVAX", "LINK", "SUI", "BNB")
MONTHS = tuple(f"{p.year}-{p.month:02d}" for p in pd.period_range("2025-11", "2026-10", freq="M"))
KLINE_COLS = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume", "count", "taker_buy_volume",
              "taker_buy_quote_volume", "ignore"]


def binance_symbol(coin: str) -> str:
    return ("1000" + coin[1:] if coin.startswith("k") else coin) + "USDT"


def _http(url: str, data: Optional[bytes] = None, timeout: float = 60.0, tries: int = 4) -> Optional[bytes]:
    """GET (or POST) with a few retries on transient errors. A 404 returns None: the archive has no such file."""
    for k in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={**UA, **({"Content-Type": "application/json"} if data else {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if k == tries - 1 or not (e.code == 429 or e.code >= 500):
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            if k == tries - 1:
                raise
        time.sleep(3.0 * (k + 1))
    return None


def hl_post(body: dict) -> object:
    """Hyperliquid info through the shared apex.ratelimit budget (research priority)."""
    from apex.data.funding import _get
    return json.loads(_get(HL_INFO, json.dumps(body).encode(), timeout=30, priority="research"))


def _ms(x: pd.Series) -> np.ndarray:
    v = pd.to_numeric(x, errors="coerce").to_numpy(dtype="float64")
    v = np.where(v > 1e14, v / 1000.0, v)               # microsecond archives
    return v.astype("int64")


def _read_zip_csv(raw: bytes, names: Optional[List[str]] = None) -> pd.DataFrame:
    z = zipfile.ZipFile(io.BytesIO(raw))
    with z.open(z.namelist()[0]) as f:
        head = f.read(64)
    has_header = not head[:1].isdigit()
    with z.open(z.namelist()[0]) as f:
        if names is None:
            return pd.read_csv(f)
        return pd.read_csv(f, header=0 if has_header else None, names=names if not has_header else None)


# ------------------------------------------------------------------ Binance archives
def binance_funding(symbol: str, months: Sequence[str] = MONTHS, get=_http) -> pd.DataFrame:
    """Settlements: index calc_time (ms), columns rate, interval_h."""
    parts = []
    for m in months:
        raw = get(f"{BV}/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{m}.zip")
        if raw is None:
            continue
        d = _read_zip_csv(raw)
        tcol = "calc_time" if "calc_time" in d.columns else d.columns[0]
        parts.append(pd.DataFrame({"rate": d["last_funding_rate"].astype(float).to_numpy(),
                                   "interval_h": pd.to_numeric(d.get("funding_interval_hours"), errors="coerce").to_numpy()},
                                  index=_ms(d[tcol])))
    if not parts:
        return pd.DataFrame(columns=["rate", "interval_h"])
    out = pd.concat(parts).sort_index()
    return out[~out.index.duplicated()]


def binance_klines(kind: str, symbol: str, months: Sequence[str] = MONTHS, days: Sequence[str] = (), interval: str = "1m",
                   get=_http) -> pd.DataFrame:
    """kind in premiumIndexKlines, markPriceKlines, indexPriceKlines, klines. Index open_time ms; float columns o,h,l,c (+ qv, tbq for
    klines). Monthly files first, then daily files for days past the last month."""
    urls = [f"{BV}/monthly/{kind}/{symbol}/{interval}/{symbol}-{interval}-{m}.zip" for m in months]
    urls += [f"{BV}/daily/{kind}/{symbol}/{interval}/{symbol}-{interval}-{d}.zip" for d in days]
    parts = []
    for u in urls:
        raw = get(u)
        if raw is None:
            continue
        d = _read_zip_csv(raw, KLINE_COLS)
        f = pd.DataFrame({"o": d["open"].astype(float).to_numpy(), "h": d["high"].astype(float).to_numpy(),
                          "l": d["low"].astype(float).to_numpy(), "c": d["close"].astype(float).to_numpy()}, index=_ms(d["open_time"]))
        if kind == "klines":
            f["qv"] = d["quote_volume"].astype(float).to_numpy()
            f["tbq"] = d["taker_buy_quote_volume"].astype(float).to_numpy()
        parts.append(f)
    if not parts:
        return pd.DataFrame(columns=["o", "h", "l", "c"])
    out = pd.concat(parts).sort_index()
    return out[~out.index.duplicated()]


def binance_aggtrades_day(symbol: str, day: str, get=_http) -> Optional[pd.DataFrame]:
    """One day of aggTrades, trade by trade: time (ms), px, qty, buy (1 = taker bought, i.e. not is_buyer_maker)."""
    raw = get(f"{BV}/daily/aggTrades/{symbol}/{symbol}-aggTrades-{day}.zip", timeout=300)
    if raw is None:
        return None
    names = ["agg_trade_id", "price", "quantity", "first_trade_id", "last_trade_id", "transact_time", "is_buyer_maker"]
    d = _read_zip_csv(raw, names)
    ibm = d["is_buyer_maker"].astype(str).str.lower().isin(("true", "1"))
    return pd.DataFrame({"time": _ms(d["transact_time"]), "px": d["price"].astype(float).to_numpy(),
                         "qty": d["quantity"].astype("float32").to_numpy(), "buy": (~ibm).astype("int8").to_numpy()})


def binance_metrics_day(symbol: str, day: str, get=_http) -> Optional[pd.DataFrame]:
    raw = get(f"{BV}/daily/metrics/{symbol}/{symbol}-metrics-{day}.zip")
    if raw is None:
        return None
    d = _read_zip_csv(raw)
    t = pd.to_datetime(d["create_time"]).astype("int64") // 1_000_000
    return pd.DataFrame({"oi": d["sum_open_interest"].astype(float).to_numpy(),
                         "oi_usd": d["sum_open_interest_value"].astype(float).to_numpy()}, index=t.to_numpy())


def binance_spot_daily(symbol: str, months: Sequence[str], days: Sequence[str] = (), get=_http) -> pd.DataFrame:
    base = "https://data.binance.vision/data/spot"
    parts = []
    for u in [f"{base}/monthly/klines/{symbol}/1d/{symbol}-1d-{m}.zip" for m in months] + \
             [f"{base}/daily/klines/{symbol}/1d/{symbol}-1d-{d}.zip" for d in days]:
        raw = get(u)
        if raw is None:
            continue
        d = _read_zip_csv(raw, KLINE_COLS)
        parts.append(pd.DataFrame({"c": d["close"].astype(float).to_numpy()}, index=_ms(d["open_time"])))
    if not parts:
        return pd.DataFrame(columns=["c"])
    out = pd.concat(parts).sort_index()
    return out[~out.index.duplicated()]


# ------------------------------------------------------------------ Hyperliquid API
def hl_funding(coin: str, start_ms: int, end_ms: int, post: Callable[[dict], object] = hl_post) -> pd.DataFrame:
    """Hourly settlements: index time (ms, as published), columns rate, premium."""
    rows, t = [], int(start_ms)
    while t < end_ms:
        batch = post({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": int(end_ms)})
        if not batch:
            break
        rows += batch
        nt = int(batch[-1]["time"]) + 1
        if nt <= t or len(batch) < 2:
            break
        t = nt
    if not rows:
        return pd.DataFrame(columns=["rate", "premium"])
    out = pd.DataFrame({"rate": [float(r["fundingRate"]) for r in rows], "premium": [float(r.get("premium") or 0.0) for r in rows]},
                       index=np.array([int(r["time"]) for r in rows], dtype="int64"))
    return out[~out.index.duplicated()].sort_index()


def hl_candles(coin: str, interval: str, start_ms: int, end_ms: int, post: Callable[[dict], object] = hl_post) -> pd.DataFrame:
    rows = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": interval, "startTime": int(start_ms), "endTime": int(end_ms)}})
    if not rows:
        return pd.DataFrame(columns=["o", "h", "l", "c", "v"])
    d = pd.DataFrame(rows)
    out = pd.DataFrame({k: d[k].astype(float).to_numpy() for k in ("o", "h", "l", "c", "v")}, index=d["t"].astype("int64").to_numpy())
    return out[~out.index.duplicated()].sort_index()


# ------------------------------------------------------------------ HL recorded tape
TAPE_KINDS = {"trades": ["time", "coin", "side", "px", "sz"], "bbo": ["time", "coin", "bid", "bid_sz", "ask", "ask_sz"],
              "book": ["time", "coin", "side", "level", "px", "sz"], "ctx": ["time", "coin", "mark", "oracle", "mid", "funding", "premium", "oi"]}


def _read_hour(path: Path, cols: List[str]) -> Optional[pd.DataFrame]:
    pq = path.with_suffix("").with_suffix(".parquet")
    try:
        if path.exists():
            return pd.read_csv(path, usecols=cols)
        if pq.exists():
            return pd.read_parquet(pq, columns=cols)
    except (EOFError, OSError, ValueError, pd.errors.ParserError):
        return None                                     # torn tail of a file being written
    return None


def _extract_day(args) -> Dict[str, int]:
    tape, out, kind, day, coins = args
    cols = TAPE_KINDS[kind]
    parts = []
    for h in range(24):
        d = _read_hour(Path(tape) / kind / day / f"{h:02d}.csv.gz", cols)
        if d is not None and len(d):
            parts.append(d[d["coin"].isin(coins)])
    if not parts:
        return {}
    d = pd.concat(parts, ignore_index=True)
    if kind == "trades":
        d = d.drop_duplicates()                         # reconnect replays (GROUND_TRUTH 3: ~3.7 % of trades)
    res = {}
    for c, g in d.groupby("coin"):
        p = Path(out) / kind / c.replace(":", "_") / f"{day}.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        g.drop(columns=["coin"]).sort_values("time", kind="mergesort").reset_index(drop=True).to_parquet(p)
        res[c] = len(g)
    return res


def extract_tape(tape: Path, out: Path, kinds: Sequence[str], coins: Sequence[str], days: Optional[Sequence[str]] = None,
                 workers: int = 12) -> Dict[str, Dict[str, int]]:
    days = days or sorted(p.name for p in (Path(tape) / "trades").iterdir() if p.is_dir())
    jobs = [(str(tape), str(out), k, d, tuple(coins)) for k in kinds for d in days]
    with ProcessPoolExecutor(workers) as ex:
        res = list(ex.map(_extract_day, jobs))
    return {f"{j[2]}/{j[3]}": r for j, r in zip(jobs, res)}


def load_tape(root: Path, kind: str, coin: str, days: Optional[Sequence[str]] = None) -> pd.DataFrame:
    d = Path(root) / kind / coin.replace(":", "_")
    files = sorted(d.glob("*.parquet")) if days is None else [d / f"{x}.parquet" for x in days if (d / f"{x}.parquet").exists()]
    if not files:
        return pd.DataFrame(columns=[c for c in TAPE_KINDS[kind] if c != "coin"])
    return pd.concat([pd.read_parquet(f) for f in files], ignore_index=True).sort_values("time", kind="mergesort").reset_index(drop=True)


def tape_hours(tape: Path, kind: str = "trades") -> pd.DatetimeIndex:
    """Recorded hours (UTC hour starts) of one tape kind; a missing file is a gap."""
    hrs = []
    for d in sorted(p for p in (Path(tape) / kind).iterdir() if p.is_dir()):
        for f in d.iterdir():
            if f.name[:2].isdigit():
                hrs.append(pd.Timestamp(f"{d.name} {f.name[:2]}:00"))
    return pd.DatetimeIndex(sorted(set(hrs)))


def parallel_map(fn, items: Iterable, workers: int = 16) -> list:
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(fn, items))
