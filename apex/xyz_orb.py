"""Opening-range breakout at the US cash open, on Hyperliquid's xyz equity and index perps, scored forward only.

python -m apex.xyz_orb forward [--day YYYY-MM-DD]   score finished sessions from DEFINED_FROM not yet in the journal (or one day)
python -m apex.xyz_orb status                         one line
python -m apex.xyz_orb backfill                       store the 5-minute session bars the venue still serves (pool for the timemachine)
python -m apex.xyz_orb replay                         REALITY CHECK on those bars: never evidence, never used to set a parameter
python -m apex.xyz_orb timemachine COIN DAY           DIAGNOSTIC: the pack's 10,000-path resampling for one coin-day

PRESERVED DESIGN (dated 2026-11-12 by the interrupted implementation; docs/XYZ_ORB.md records its provenance limits)

Source. The day-trader-skill pack (github.com/Jakeschincariol/day-trader-skill: trader-scanner `orb`, trader-entry, trader-exit,
trader-timemachine), read as text only. Every number below is the pack's default or the owner's brief, none was chosen here.
  Session      NYSE regular session, 09:30 to 16:00 America/New_York (14:30 UTC in winter, 13:30 UTC in summer, through zoneinfo).
               NYSE holidays are skipped; on the 13:00 early closes the pack's own cutoffs apply (entries to 12:30, flat by 12:55).
  Range        the high and low of the 09:30, 09:35 and 09:40 five-minute bars (all three must exist).
  Trigger      the first completed 5-minute bar after the range whose CLOSE is strictly above the range high (long) or strictly below
               the range low (short, the mirror; the pack plans longs only, so the short side is its own cell). A wick is not a trigger.
               One trigger per side per coin per day: the first. Entry at that bar's close, at its close time. Entries from the 09:45
               bar (closes 09:50) to a bar closing at 15:30 at the latest. Every bar from 09:30 to the trigger bar must exist (the pack's
               "usable chart"); a coin-day with a gap before its trigger is not traded.
  Stop         the range midpoint. Risk R = |entry - stop|. Refused, as the pack does, when R is under 0.05 % of the entry.
               The pack's rounding to the cent is not applied (perp ticks are not cents); it moves no stop by more than a cent.
  Target       1R (the brief's default and the pack's worked example; trader-exit's own default is 2R, recorded, not used).
  Exit         bars after the entry bar, in order. A bar that touches the stop and the target both counts as the stop (the pack's
               rule and the conservative one). A bar that opens through the stop fills at its open, a target fills at the target.
               Flat at 15:55 (the close of the 15:50 bar), win or lose; 12:55 on an early close.
Universe. US-listed common stocks and ADRs (the pack's scanner universe, ETFs out) and the two US indices, as xyz lists them: US_UNIVERSE
below, fixed from names only. Each day a coin is eligible when (a) it is listed and not delisted, (b) its trailing 30-day median daily
notional, known at the day's 00:00 UTC, is at least $1M (hl_xyz.MIN_USD), (c) the three range bars traded at least $20,000 between them
(the tape lab's MIN_NTL floor, known at 09:45), and (d) the recorded tape shows a two-sided quote in the range window whose median
half-spread is no wider than the slippage the cost model assumes for it. Without the tape for that window the day is not scored.
Cost, per side, as apex/hl_xyz.py models xyz: taker fee 0.9 bp in growth mode, 9 bp otherwise (today's growthMode, as hl_xyz applies it),
plus slippage of 1, 3 or 8 bp by the market's rank in trailing 30-day median volume (top ten, to thirtieth, the rest). Round trip twice
that. Hourly funding is charged on every settlement held, from data/hl/xyz/funding or the venue's fundingHistory.
Per coin per day: gross and net in R and in bp. Per side per day: the mean net bp of that side's trades, 0 on a day with none.
Reading. Two cells, `long` (the pack) and `short` (its mirror). Days are scored US sessions from DEFINED_FROM. Looks at 28, 56, 112 and 182
sessions (2026-12-23, 2027-02-04, 2027-04-27, 2027-08-06 if none is missed): CANDIDATE when the daily net bp series of the first n sessions
has t >= 3.9 and a positive mean in both halves; FLAT at 182 otherwise. 2 cells x 4 looks = 8 reads, 1,256 to 1,264. A CANDIDATE earns one
registered cluster and a paper book, nothing more. Running figures decide nothing and the status line shows counts, not returns.
DEFINED_FROM 2026-11-13, the first full session after registration. Nothing before it is scored, and the replay below is not evidence.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import secrets
import time
import zlib
import tempfile
from functools import wraps
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from apex.tape_io import hour_path, read_path

from . import hl_xyz as x
from .fsutil import replace_retry

NY = ZoneInfo("America/New_York")
STATE = Path("state/xyz_orb")
TAPE = Path("data/hl/tape")
DEFINED_FROM = pd.Timestamp("2026-11-13")
CHECKPOINTS = (28, 56, 112, 182)
T_BAR = 3.9
CELLS = ("long", "short")
BAR = pd.Timedelta(minutes=5)
OR_BARS = 3                       # 09:30, 09:35, 09:40
MIN_RISK_FRAC = 0.0005            # trader-exit refuses a risk under 0.05 % of the price
TARGET_R = 1.0
MIN_OR_NTL = 20_000.0             # tape_lab.MIN_NTL
SETTLE = pd.Timedelta(minutes=10) # a session is scored this long after its close, once the last bar is final
CANDLE_REACH = pd.Timedelta(days=16)   # the venue serves about 5,000 five-minute bars (17 days); older days need the tape
TAPE_WAIT = pd.Timedelta(hours=24)     # live tape cannot be backfilled; settle unrecorded sessions as unscored_no_tape after 24 h past close
MIN_TAPE_SPAN_MS = 5 * 60_000          # at least one full 5-min OR bar of valid two-sided quotes in [open, or_end)
TM_REPLAYS, TM_SEED, TM_WINDOW, TM_POOL, TM_MIN = 10_000, 19, 2, 59, 20      # trader-timemachine defaults

# NYSE, 2026 and 2027 (holidays and 13:00 early closes). Extend each year.
HOLIDAYS = frozenset(date.fromisoformat(d) for d in (
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24"))
EARLY_CLOSE = frozenset(date.fromisoformat(d) for d in ("2026-11-27", "2026-12-24", "2027-11-26"))
CALENDAR_YEARS = (2026, 2027)

INDICES = ("xyz:SP500", "xyz:XYZ100")
STOCKS = ("AAOI", "AAPL", "AMAT", "AMD", "AMZN", "ARM", "ASML", "AVGO", "BABA", "BB", "BE", "BIRD", "BMNR", "BX", "COIN", "COST", "CRCL", "CRWD",
          "CRWV", "CVX", "DELL", "DKNG", "EBAY", "GEV", "GLW", "GME", "GOOGL", "HIMS", "HOOD", "IBM", "ICE", "INTC", "IREN", "LITE", "LLY", "LRCX",
          "META", "MRNA", "MRVL", "MSFT", "MSTR", "MU", "NBIS", "NET", "NFLX", "NOK", "NOW", "NVDA", "ORCL", "PLTR", "QCOM", "RDDT", "RIVN",
          "RKLB", "SKHY", "SNDK", "TSLA", "TSM", "TTWO", "TWST", "UMC", "USAR", "WDC", "ZM")
US_UNIVERSE = INDICES + tuple(f"xyz:{s}" for s in STOCKS)
# Left out by class, from names only: ETFs and leveraged ETFs (EWJ EWT EWY EWZ KORU MAGS SMH SNXX SOXL TLT URNM XBI XLE), a preferred (STRC),
# local Asian listings and indices (SKHX SMSN HYUNDAI KIOXIA SOFTBANK MINIMAX ZHIPU GIGADEV CXMT UNITREE SHEIN CAMBRICON RELIANCE JIO KR200
# JP225 NIFTY), commodities and FX, pre-IPO or unconfirmed names (ANT SPCX OURA CBRS QNT BOT SHAZ KSTR LYTE NCLD PURRDAT DRAM MUU).


# ------------------------------------------------------------------------------------------------ calendar
def _d(day) -> date:
    return pd.Timestamp(day).date()


def is_session(day) -> bool:
    d = _d(day)
    if d.year not in CALENDAR_YEARS:
        raise ValueError(f"no NYSE calendar for {d.year}: extend HOLIDAYS and EARLY_CLOSE")
    return d.weekday() < 5 and d not in HOLIDAYS


def _utc(d: date, hh: int, mm: int) -> pd.Timestamp:
    return pd.Timestamp(datetime(d.year, d.month, d.day, hh, mm, tzinfo=NY).astimezone(timezone.utc).replace(tzinfo=None))


def session_times(day) -> Dict[str, pd.Timestamp]:
    """Naive UTC times. last_entry is the latest trigger-bar close; flat_by is when the trade is out."""
    d = _d(day)
    if not is_session(d):
        raise ValueError(f"{d} is not an NYSE session")
    early = d in EARLY_CLOSE
    return {"open": _utc(d, 9, 30), "or_end": _utc(d, 9, 45), "last_entry": _utc(d, 12, 30) if early else _utc(d, 15, 30),
            "flat_by": _utc(d, 12, 55) if early else _utc(d, 15, 55), "close": _utc(d, 13, 0) if early else _utc(d, 16, 0), "early": early}


def sessions(a, b) -> List[pd.Timestamp]:
    """Sessions from a to b inclusive, as midnight timestamps."""
    return [t for t in pd.date_range(pd.Timestamp(a).normalize(), pd.Timestamp(b).normalize(), freq="D") if is_session(t)]


def look_dates(start: pd.Timestamp = DEFINED_FROM) -> Dict[int, str]:
    s = sessions(start, pd.Timestamp(f"{CALENDAR_YEARS[-1]}-12-31"))
    return {n: str(s[n - 1].date()) for n in CHECKPOINTS if n <= len(s)}


# ------------------------------------------------------------------------------------------------ the rule
def opening_range(bars: pd.DataFrame, day) -> Optional[dict]:
    """bars: one coin, indexed by bar start (naive UTC), columns o h l c v."""
    st = session_times(day)
    want = [st["open"] + i * BAR for i in range(OR_BARS)]
    if not all(t in bars.index for t in want):
        return None
    r = bars.loc[want]
    hi, lo = float(r["h"].max()), float(r["l"].min())
    return {"high": hi, "low": lo, "mid": (hi + lo) / 2, "ntl": float((r["v"] * r["c"]).sum())}


def trade(bars: pd.DataFrame, day, side: int) -> dict:
    """One side's trade for one coin-day under the registered rule, in gross terms. side +1 long, -1 short."""
    if side not in (-1, 1):
        raise ValueError("side must be +1 or -1")
    st = session_times(day)
    rng = opening_range(bars, day)
    if rng is None:
        return {"status": "no_range"}
    out = {"or_high": rng["high"], "or_low": rng["low"], "or_ntl": rng["ntl"]}
    if rng["high"] <= rng["low"]:
        return {**out, "status": "flat_range"}
    b = bars[(bars.index >= st["open"]) & (bars.index < st["flat_by"])].sort_index()
    t = st["or_end"]
    entry_t = None
    while t + BAR <= st["last_entry"]:
        if t not in b.index:                                   # the pack's usable chart: no gap before the trigger
            return {**out, "status": "gap"}
        c = float(b.at[t, "c"])
        if (side > 0 and c > rng["high"]) or (side < 0 and c < rng["low"]):
            entry_t = t
            break
        t += BAR
    if entry_t is None:
        return {**out, "status": "no_trigger"}
    entry = float(b.at[entry_t, "c"])
    stop = rng["mid"]
    risk = abs(entry - stop)
    if risk < MIN_RISK_FRAC * entry:
        return {**out, "status": "risk_too_tight", "entry_time": entry_t + BAR, "entry": entry}
    target = entry + side * TARGET_R * risk
    exit_px, exit_t, reason = None, None, "flat"
    after = b[b.index > entry_t]
    for bt in pd.date_range(entry_t + BAR, st["flat_by"] - BAR, freq=BAR):
        if bt not in after.index:
            return {**out, "status": "incomplete_exit", "entry_time": entry_t + BAR, "missing_bar": bt}
        row = after.loc[bt]
        o, h, l = float(row["o"]), float(row["h"]), float(row["l"])
        hit_stop = l <= stop if side > 0 else h >= stop
        hit_target = h >= target if side > 0 else l <= target
        if hit_stop:                                           # stop first when one bar touches both
            gap = (o < stop) if side > 0 else (o > stop)
            exit_px, exit_t, reason = (o if gap else stop), bt + BAR, "stop"
            break
        if hit_target:
            exit_px, exit_t, reason = target, bt + BAR, "target"
            break
    if exit_px is None:
        last = after.iloc[-1] if len(after) else b.loc[[entry_t]].iloc[-1]
        exit_px, exit_t = float(last["c"]), (after.index[-1] if len(after) else entry_t) + BAR
    gross_bp = side * (exit_px / entry - 1) * 1e4
    return {**out, "status": "traded", "side": side, "entry_time": entry_t + BAR, "entry": entry, "stop": stop, "target": target,
            "risk_bp": risk / entry * 1e4, "exit_time": exit_t, "exit": exit_px, "reason": reason, "gross_bp": gross_bp,
            "gross_R": side * (exit_px - entry) / risk}


# ------------------------------------------------------------------------------------------------ cost, funding, eligibility
def cost_table(day, root: Path = x.ROOT, d: Optional[dict] = None) -> pd.DataFrame:
    """Per side, per coin: fee and slippage as hl_xyz models them, from what was known at the day's 00:00 UTC."""
    day0 = pd.Timestamp(day).normalize()
    d = d if d is not None else x.load(now=day0, root=root)
    med = x.median_usd(d["Q"])
    med = med[med.index < day0]
    if not len(med):
        return pd.DataFrame(columns=["med_usd", "fee_bp", "slip_bp"])
    slip = x.slip_bp(med).iloc[-1]
    fee = x.fee_bp(d["growth"], med.columns)
    return pd.DataFrame({"med_usd": med.iloc[-1], "fee_bp": fee, "slip_bp": slip})


def funding_bp(rates: Optional[pd.Series], side: int, entry_t: pd.Timestamp, exit_t: pd.Timestamp) -> tuple:
    """(bp paid or earned, settlements missing). Settlements at each hour h with entry_t < h <= exit_t; a long pays a positive rate."""
    hours = pd.date_range(entry_t.ceil("h"), exit_t.floor("h"), freq="h")
    hours = hours[(hours > entry_t) & (hours <= exit_t)]
    if not len(hours):
        return 0.0, 0
    if rates is None or not len(rates):
        return 0.0, len(hours)
    r = rates.reindex(hours).replace([np.inf, -np.inf], np.nan)
    return float(-side * r.fillna(0.0).sum() * 1e4), int(r.isna().sum())


def _rates_file(coin: str, root: Path = x.ROOT) -> Optional[pd.Series]:
    p = x._file(coin, "funding", root)
    if not p.exists():
        return None
    f = pd.read_parquet(p)["rate"]
    f.index = f.index.floor("h")
    return f[~f.index.duplicated(keep="last")]


def _book_spread(tape: Path, st: Dict[str, pd.Timestamp], coin_list: List[str]) -> Optional[pd.Series]:
    """Causal fallback: top-of-book (level 0) two-sided bid/ask from l2Book tape in the exact [open, or_end) window."""
    p = hour_path(tape, "book", f"{st['open']:%Y-%m-%d}", f"{st['open']:%H}")
    if not p.exists():
        return None
    try:
        k = read_path(p, low_memory=False)
    except (OSError, EOFError, ValueError, zlib.error):
        return None
    if not {"time", "coin", "side", "level", "px"} <= set(k.columns):
        return None
    a, b = int(st["open"].timestamp() * 1000), int(st["or_end"].timestamp() * 1000)
    k = k[(k["time"] >= a) & (k["time"] < b) & (k["level"] == 0) & k["coin"].isin(coin_list)]
    if not len(k):
        return None
    bids = k[k["side"] == "B"][["time", "coin", "px"]].rename(columns={"px": "bid"})
    asks = k[k["side"] == "A"][["time", "coin", "px"]].rename(columns={"px": "ask"})
    q = bids.merge(asks, on=["time", "coin"], how="inner").dropna(subset=["bid", "ask"])
    q = q[(q["bid"] > 0) & (q["ask"] >= q["bid"])]
    if not len(q) or (q["time"].max() - q["time"].min()) < MIN_TAPE_SPAN_MS:
        return None
    half = (q["ask"] - q["bid"]) / ((q["ask"] + q["bid"]) / 2) * 1e4 / 2
    return half.groupby(q["coin"]).median()


def quote_spread(tape: Path, day, coins: Iterable[str]) -> Optional[pd.Series]:
    """Median half-spread in bp over the range window, per coin with a two-sided quote. None when the tape does not cover the window."""
    st = session_times(day)
    coin_list = list(coins)
    p = hour_path(tape, "bbo", f"{st['open']:%Y-%m-%d}", f"{st['open']:%H}")
    if p.exists():
        try:
            q = read_path(p, low_memory=False)
        except (OSError, EOFError, ValueError, zlib.error):
            q = None
        if q is not None and {"time", "coin", "bid", "ask"} <= set(q.columns):
            a, b = int(st["open"].timestamp() * 1000), int(st["or_end"].timestamp() * 1000)
            q = q[(q["time"] >= a) & (q["time"] < b) & q["coin"].isin(coin_list)].dropna(subset=["bid", "ask"])
            q = q[(q["bid"] > 0) & (q["ask"] >= q["bid"])]
            if len(q) and (q["time"].max() - q["time"].min()) >= MIN_TAPE_SPAN_MS:
                half = (q["ask"] - q["bid"]) / ((q["ask"] + q["bid"]) / 2) * 1e4 / 2
                return half.groupby(q["coin"]).median()
    return _book_spread(tape, st, coin_list)


# ------------------------------------------------------------------------------------------------ bars
def fetch_candles(coin: str, a: pd.Timestamp, b: pd.Timestamp, pause: float = 2.0) -> pd.DataFrame:
    """5-minute candles with start in [a, b), closed bars only. Read-only public info API."""
    rows = x.post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "5m", "startTime": int(a.timestamp() * 1000), "endTime": int(b.timestamp() * 1000)}}, pause=pause)
    return _frame(rows, a, b)


def _frame(rows, a: pd.Timestamp, b: pd.Timestamp) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=list("ohlcv"))
    d = pd.DataFrame(rows)
    d.index = pd.to_datetime(d["t"], unit="ms")
    d = d[list("ohlcv")].astype(float)
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    d = d[(d.index >= a) & (d.index < b) & (d.index + BAR <= now)]
    return d[~d.index.duplicated(keep="last")].sort_index()


def bars_from_tape(tape: Path, day, coins: Iterable[str]) -> Dict[str, pd.DataFrame]:
    """5-minute OHLCV from the recorded trades, deduplicated by trade id, for when the venue no longer serves the candles."""
    st = session_times(day)
    hours = pd.date_range(st["open"].floor("h"), (st["flat_by"] - pd.Timedelta(seconds=1)).floor("h"), freq="h")
    parts = []
    for h in hours:
        p = hour_path(tape, "trades", f"{h:%Y-%m-%d}", f"{h:%H}")
        try:
            t = read_path(p, low_memory=False, usecols=["time", "coin", "px", "sz", "tid"])
        except (OSError, EOFError, ValueError, zlib.error):
            return {}                                          # a missing or cut hour: no tape bars for this day
        parts.append(t[t["coin"].isin(list(coins))])
    t = pd.concat(parts).drop_duplicates(subset=["coin", "tid"]).sort_values("time")
    t["bar"] = pd.to_datetime(t["time"], unit="ms").dt.floor("5min")
    out = {}
    for c, g in t.groupby("coin"):
        k = g.groupby("bar")
        out[c] = pd.DataFrame({"o": k["px"].first(), "h": k["px"].max(), "l": k["px"].min(), "c": k["px"].last(), "v": k["sz"].sum()}).astype(float)
    return out


def _bars_path(state: Path, day) -> Path:
    return Path(state) / "bars" / f"{pd.Timestamp(day):%Y-%m-%d}.parquet"


def _write_whole(df: pd.DataFrame, p: Path) -> None:
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        df.to_parquet(tmp)
        with open(tmp, "r+b") as f:                               # Windows refuses fsync on a read-only handle
            os.fsync(f.fileno())
        replace_retry(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def save_bars(state: Path, day, bars: Dict[str, pd.DataFrame], source: str) -> None:
    rows = [b.assign(coin=c, t=b.index) for c, b in bars.items() if len(b)]
    if rows:
        _write_whole(pd.concat(rows, ignore_index=True).assign(source=source), _bars_path(state, day))


def load_bars(state: Path, day) -> Dict[str, pd.DataFrame]:
    p = _bars_path(state, day)
    if not p.exists():
        return {}
    d = pd.read_parquet(p)
    return {c: g.set_index("t")[list("ohlcv")].sort_index() for c, g in d.groupby("coin")}


def session_bars(day, coins: Iterable[str], state: Path = STATE, tape: Path = TAPE, fetch: Callable = fetch_candles,
                 now: Optional[pd.Timestamp] = None) -> tuple:
    """(bars per coin, source): stored first, then the venue's candles while it still serves them, then the recorded trades."""
    coins = list(coins)
    got = load_bars(state, day)
    st = session_times(day)
    grid = pd.date_range(st["open"], st["flat_by"] - BAR, freq=BAR)
    if got and all(c in got and grid.isin(got[c].index).all() for c in coins):
        return got, "stored"
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    if now - st["open"] <= CANDLE_REACH:
        got = {}
        for c in coins:
            try:
                got[c] = fetch(c, st["open"], st["close"])
            except (KeyError, ValueError, RuntimeError):
                return {}, "incomplete_candles"          # do not freeze a partially fetched universe
        if any(len(b) for b in got.values()):
            save_bars(state, day, got, "candles")
            return got, "candles"
    got = bars_from_tape(tape, day, coins)
    if got:
        save_bars(state, day, got, "tape")
    return got, "tape" if got else "none"


# ------------------------------------------------------------------------------------------------ one day
def score_day(day, bars: Dict[str, pd.DataFrame], costs: pd.DataFrame, listed: Iterable[str], spread: Optional[pd.Series],
              rates: Callable[[str], Optional[pd.Series]] = lambda c: None, need_spread: bool = True) -> pd.DataFrame:
    """Every universe coin's row for one session: eligibility and, per side, the outcome in R and bp net of cost and funding."""
    listed = set(listed)
    rows = []
    for coin in US_UNIVERSE:
        base = {"day": str(pd.Timestamp(day).date()), "coin": coin}
        if coin not in listed:
            rows.append({**base, "eligible": False, "why": "not_listed"})
            continue
        if coin not in costs.index or not np.isfinite(costs.at[coin, "med_usd"]) or costs.at[coin, "med_usd"] < x.MIN_USD:
            rows.append({**base, "eligible": False, "why": "volume"})
            continue
        b = bars.get(coin)
        rng = opening_range(b, day) if b is not None and len(b) else None
        if rng is None:
            rows.append({**base, "eligible": False, "why": "no_range"})
            continue
        if rng["ntl"] < MIN_OR_NTL:
            rows.append({**base, "eligible": False, "why": "range_notional"})
            continue
        fee, slip = float(costs.at[coin, "fee_bp"]), float(costs.at[coin, "slip_bp"])
        half = float(spread[coin]) if spread is not None and coin in spread.index else np.nan
        if need_spread and not (np.isfinite(half) and half <= slip):
            rows.append({**base, "eligible": False, "why": "spread", "half_spread_bp": half})
            continue
        for side, name in ((1, "long"), (-1, "short")):
            t = trade(b, day, side)
            r = {**base, "eligible": True, "why": "", "cell": name, "half_spread_bp": half, "fee_bp": fee, "slip_bp": slip, **t}
            if t["status"] == "traded":
                f, miss = funding_bp(rates(coin), side, t["entry_time"], t["exit_time"])
                cost = 2 * (fee + slip)
                net = t["gross_bp"] - cost + f
                r.update({"cost_bp": cost, "funding_bp": f, "funding_missing_h": miss,
                          "net_bp": net if not miss else np.nan, "net_R": net / t["risk_bp"] if not miss else np.nan})
            rows.append(r)
    return pd.DataFrame(rows)


def day_summary(rows: pd.DataFrame) -> dict:
    tr = rows[rows.get("status", pd.Series(dtype=object)) == "traded"] if "status" in rows else rows.iloc[0:0]
    out = {"universe": len(US_UNIVERSE), "eligible": int(rows.loc[rows["eligible"].astype(bool), "coin"].nunique()) if len(rows) else 0}
    for cell in CELLS:
        t = tr[tr["cell"] == cell] if len(tr) else tr
        out[f"{cell}_trades"] = int(len(t))
        out[f"{cell}_bp"] = (float(t["net_bp"].mean()) if t["net_bp"].notna().all() else np.nan) if len(t) else 0.0
    return out


# ------------------------------------------------------------------------------------------------ forward record
def journal(state: Path = STATE) -> List[dict]:
    p = Path(state) / "journal.jsonl"
    if not p.exists():
        return []
    out = []
    for line in open(p, encoding="utf-8"):
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def _append(state: Path, row: dict) -> None:
    p = Path(state) / "journal.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    previous = p.read_bytes() if p.exists() else b""
    if previous and not previous.endswith(b"\n"):
        raise ValueError("incomplete journal tail; preserve and investigate before scoring")
    fd, name = tempfile.mkstemp(dir=p.parent, suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(previous + (json.dumps(row, default=str) + "\n").encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        replace_retry(temporary, p)
    finally:
        temporary.unlink(missing_ok=True)


def _single_writer(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        from .hl_outcomes import locked
        state = Path(args[1] if len(args) > 1 else kwargs.get("state", STATE))
        with locked(state / "journal.jsonl", wait=0):
            return fn(*args, **kwargs)
    return call


@_single_writer
def forward(day, state: Path = STATE, tape: Path = TAPE, root: Path = x.ROOT, now: Optional[pd.Timestamp] = None,
            fetch: Callable = fetch_candles, funding_fetch: Optional[Callable] = None, costs: Optional[pd.DataFrame] = None,
            listed: Optional[Iterable[str]] = None) -> dict:
    """Score one finished session once. A scored day is never rewritten; a day the tape does not cover is retried, then given up after
    CANDLE_REACH (it does not count as a session for the looks)."""
    day = pd.Timestamp(day).normalize()
    if day < DEFINED_FROM:
        return {"day": str(day.date()), "status": "before_defined_from"}
    if not is_session(day):
        return {"day": str(day.date()), "status": "not_a_session"}
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    st = session_times(day)
    if now < st["close"] + SETTLE:
        return {"day": str(day.date()), "status": "not_finished"}
    done = {j["day"]: j for j in journal(state)}
    if str(day.date()) in done:
        return done[str(day.date())]
    if listed is None:
        meta = json.loads((Path(root) / "universe.json").read_text(encoding="utf-8"))
        listed = [u["name"] for u in meta["xyz"] if not u.get("isDelisted")]
    listed = set(listed)
    spread_coins = [c for c in US_UNIVERSE if c in listed] or list(US_UNIVERSE)
    spread = quote_spread(tape, day, spread_coins)
    if spread is None:
        if now - st["close"] > TAPE_WAIT or now - st["open"] > CANDLE_REACH:
            row = {"day": str(day.date()), "status": "unscored_no_tape", "scored_at": str(now)}
            _append(state, row)
            return row
        return {"day": str(day.date()), "status": "waiting_tape"}
    bars, source = session_bars(day, [c for c in US_UNIVERSE if c in set(listed)], state, tape, fetch, now)
    if not bars:
        return {"day": str(day.date()), "status": "no_bars"}
    costs = costs if costs is not None else cost_table(day, root)

    rate_cache = {}

    def rates(coin: str) -> Optional[pd.Series]:
        if coin in rate_cache:
            return rate_cache[coin]
        r = _rates_file(coin, root)
        hours = pd.date_range(st["or_end"].ceil("h"), st["flat_by"].floor("h"), freq="h")
        if (r is None or not np.isfinite(r.reindex(hours)).all()) and funding_fetch is not None:
            try:
                f = funding_fetch(coin, int(st["open"].timestamp() * 1000))
                f = f["rate"]
                f.index = f.index.floor("h")
                r = f[~f.index.duplicated(keep="last")] if r is None else pd.concat([r, f]).groupby(level=0).last()
            except (KeyError, ValueError, RuntimeError):
                pass
        rate_cache[coin] = r
        return r

    rows = score_day(day, bars, costs, listed, spread, rates)
    if "status" in rows and rows["status"].eq("incomplete_exit").any():
        return {"day": str(day.date()), "status": "waiting_exit_bars"}
    if "funding_missing_h" in rows and rows["funding_missing_h"].fillna(0).gt(0).any():
        return {"day": str(day.date()), "status": "waiting_funding"}
    _write_whole(rows.astype({c: str for c in rows.columns if rows[c].dtype == object}), Path(state) / "trades" / f"{day:%Y-%m-%d}.parquet")
    row = {"day": str(day.date()), "status": "scored", "source": source, "scored_at": str(now), **day_summary(rows)}
    _append(state, row)
    return row


def tick(now: Optional[pd.Timestamp] = None, state: Path = STATE, **kw) -> dict:
    """For the daily pass: every finished session from DEFINED_FROM not yet in the journal, oldest first."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    if now.normalize() < DEFINED_FROM:
        return {"status": "before_defined_from"}
    done = {j["day"] for j in journal(state)}
    out = {}
    for d in sessions(DEFINED_FROM, now):
        if str(d.date()) not in done:
            out[str(d.date())] = forward(d, state=state, now=now, **kw).get("status")
    return {"status": "ok", "days": out}


def verdicts(state: Path = STATE) -> dict:
    """Read only at a look: the first n scored sessions of each cell."""
    records = {r["day"]: r for r in journal(state)}
    # A late retry must not move an already-read checkpoint. Only the resolved
    # chronological prefix can contribute, including terminal unscored sessions.
    j = []
    if records:
        for day in sessions(DEFINED_FROM, max(records)):
            row = records.get(str(day.date()))
            if row is None:
                break
            if row.get("status") == "scored":
                j.append(row)
    n = len(j)
    out = {"scored": n, "looks": {}}
    for k in CHECKPOINTS:
        if n < k:
            continue
        out["looks"][k] = {}
        for cell in CELLS:
            s = np.array([r[f"{cell}_bp"] for r in j[:k]], dtype=float)
            sd = s.std(ddof=1)
            t = float(s.mean() / sd * np.sqrt(k)) if sd > 0 else 0.0
            h1, h2 = s[: k // 2].mean(), s[k // 2:].mean()
            v = "CANDIDATE" if t >= T_BAR and h1 > 0 and h2 > 0 else ("FLAT" if k == CHECKPOINTS[-1] else "NOT_YET")
            out["looks"][k][cell] = {"t": round(t, 2), "verdict": v}
    return out


def status_line(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> str:
    """Counts only: no return is shown before a look."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    j = journal(state)
    scored = [r for r in j if r.get("status") == "scored"]
    nxt = next((k for k in CHECKPOINTS if k > len(scored)), None)
    finished = [d for d in sessions(DEFINED_FROM, now) if now >= session_times(d)["close"] + SETTLE] if now.normalize() >= DEFINED_FROM else []
    pending = len(finished) - len(j)
    lt, stt = sum(r.get("long_trades", 0) for r in scored), sum(r.get("short_trades", 0) for r in scored)
    msg = (f"xyz ORB: {len(scored)} sessions scored from {DEFINED_FROM:%Y-%m-%d} ({lt} long, {stt} short trades)"
           + (f", {sum(1 for r in j if r.get('status') != 'scored')} unscored for want of tape" if len(j) > len(scored) else "")
           + (f"; next look at {nxt} sessions" if nxt else "; all looks reached")
           + "; no figure is read before a look.")
    if pending > 1:
        msg += f" ALERT: {pending} finished sessions not yet scored."
    return msg


# ------------------------------------------------------------------------------------------------ timemachine (diagnostic)
def _pool(state: Path, day, coin: str, n: int) -> List[pd.DataFrame]:
    """Full sessions (all 78 bars, no early closes) before day, newest last, at most n."""
    out = []
    for p in sorted((Path(state) / "bars").glob("*.parquet")):
        d = pd.Timestamp(p.stem)
        if d >= pd.Timestamp(day).normalize() or not is_session(d) or session_times(d)["early"]:
            continue
        b = load_bars(state, d).get(coin)
        if b is None:
            continue
        st = session_times(d)
        grid = pd.date_range(st["open"], st["close"] - BAR, freq="5min")
        if all(t in b.index for t in grid):
            out.append(b.loc[grid])
    return out[-n:]


def timemachine(coin: str, day, state: Path = STATE, bars: Optional[pd.DataFrame] = None, side: int = 1, replays: int = TM_REPLAYS,
                seed: int = TM_SEED, window: int = TM_WINDOW, pool_sessions: int = TM_POOL, min_sessions: int = TM_MIN) -> dict:
    """DIAGNOSTIC, never evidence: the pack's Time Machine on the registered plan for one coin-day. Each remaining bar to the flat-by time is
    drawn from the same time of day (plus or minus `window` bars) in the previous `pool_sessions` full sessions, as four ratios to the bar
    before, scaled to the path's price; stop checked before target in each bar. random.Random(seed): same data, same seed, same numbers."""
    day = pd.Timestamp(day).normalize()
    if bars is None:
        bars = load_bars(state, day).get(coin)
    if bars is None or not len(bars):
        return {"diagnostic": True, "status": "no_bars"}
    plan = trade(bars, day, side)
    if plan["status"] != "traded":
        return {"diagnostic": True, "status": f"no_plan: {plan['status']}"}
    pool = _pool(state, day, coin, pool_sessions)
    if len(pool) < min_sessions:
        return {"diagnostic": True, "status": f"pool too small: {len(pool)} full sessions, needs {min_sessions}"}
    ratios = []
    for s in pool:
        prev = s["c"].shift(1)
        ratios.append(np.column_stack([(s["o"] / prev).to_numpy(), (s["h"] / prev).to_numpy(), (s["l"] / prev).to_numpy(), (s["c"] / prev).to_numpy()]))
    R = np.stack(ratios)                                       # sessions x 78 bars x 4; bar 0 has no ratio and is never drawn
    st = session_times(day)
    first = int((plan["entry_time"] - st["open"]) / BAR)       # index of the first bar after the entry bar
    last = int((st["flat_by"] - st["open"]) / BAR) - 1         # the bar that ends at the flat-by time
    rnd = random.Random(seed)
    entry, stop, target, risk = plan["entry"], plan["stop"], plan["target"], abs(plan["entry"] - plan["stop"])
    n_t = n_s = n_g = 0
    rs = []
    for _ in range(replays):
        p, res = entry, None
        for k in range(first, last + 1):
            j = min(max(k + rnd.randint(-window, window), 1), R.shape[1] - 1)
            o, h, l, c = R[rnd.randrange(len(R)), j] * p
            if (side > 0 and l <= stop) or (side < 0 and h >= stop):
                res = -1.0
                break
            if (side > 0 and h >= target) or (side < 0 and l <= target):
                res = TARGET_R
                break
            p = c
        if res is None:
            res = side * (p - entry) / risk
        else:
            n_t += res > 0
            n_s += res < 0
        n_g += res > 0
        rs.append(res)
    hist = [trade(s.assign(), pd.Timestamp(s.index[0]).normalize(), side) for s in pool]
    fired = [h for h in hist if h["status"] == "traded"]
    return {"diagnostic": True, "status": "ok", "coin": coin, "day": str(day.date()), "side": side, "seed": seed, "replays": replays,
            "pool_sessions": len(pool), "plan": {k: plan[k] for k in ("entry_time", "entry", "stop", "target")},
            "target_first": n_t / replays, "stop_first": n_s / replays, "neither": 1 - (n_t + n_s) / replays, "green": n_g / replays,
            "mean_R": float(np.mean(rs)), "history": {"fired": len(fired), "target": sum(h["reason"] == "target" for h in fired),
                                                       "stop": sum(h["reason"] == "stop" for h in fired), "flat": sum(h["reason"] == "flat" for h in fired),
                                                       "mean_R": float(np.mean([h["gross_R"] for h in fired])) if fired else None}}


# ------------------------------------------------------------------------------------------------ backfill and reality check
def backfill(state: Path = STATE, coins: Iterable[str] = US_UNIVERSE, pause: float = 6.0, now: Optional[pd.Timestamp] = None) -> dict:
    """Every 5-minute bar the venue still serves, cut into finished sessions and stored whole per day where no file exists yet. A full
    request returns about 5,000 bars (weight about 100), so it is paced at one every 6 seconds."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    allb: Dict[str, pd.DataFrame] = {}
    for c in coins:
        try:
            allb[c] = fetch_candles(c, pd.Timestamp("2020-01-01"), now, pause=pause)
        except (KeyError, ValueError, RuntimeError):
            continue
    first = min((b.index.min() for b in allb.values() if len(b)), default=now)
    wrote = []
    for d in sessions(first, now):
        st = session_times(d)
        if now < st["close"] + SETTLE or _bars_path(state, d).exists():
            continue
        day = {c: b[(b.index >= st["open"]) & (b.index < st["close"])] for c, b in allb.items()}
        if any(len(b) for b in day.values()):
            save_bars(state, d, day, "candles_backfill")
            wrote.append(str(d.date()))
    return {"coins": len(allb), "sessions_written": wrote}


def replay(state: Path = STATE, tape: Path = TAPE, root: Path = x.ROOT, end: Optional[pd.Timestamp] = None) -> dict:
    """REALITY CHECK ONLY. The registered rule on stored sessions before DEFINED_FROM. Not evidence, not quoted as such, and no parameter is
    set from it. The spread test applies where the tape covers the range window and is skipped otherwise (said per day)."""
    meta = json.loads((Path(root) / "universe.json").read_text(encoding="utf-8"))
    listed = [u["name"] for u in meta["xyz"] if not u.get("isDelisted")]
    days = [pd.Timestamp(p.stem) for p in sorted((Path(state) / "bars").glob("*.parquet"))]
    days = [d for d in days if d < (end if end is not None else DEFINED_FROM)]
    d_all = x.load(now=pd.Timestamp.now(tz="UTC").tz_localize(None), root=root)
    frames, per_day = [], []
    for d in days:
        st = session_times(d)
        dd = {k: v for k, v in d_all.items()}
        dd["Q"] = d_all["Q"][d_all["Q"].index < d]
        costs = cost_table(d, root, dd)
        spread = quote_spread(tape, d, US_UNIVERSE)
        rows = score_day(d, load_bars(state, d), costs, listed, spread, lambda c: _rates_file(c, root), need_spread=spread is not None)
        frames.append(rows)
        per_day.append({"day": str(d.date()), "spread_test": spread is not None, **day_summary(rows)})
    allr = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    tr = allr[allr.get("status", pd.Series(dtype=object)) == "traded"] if len(allr) and "status" in allr else allr

    def agg(t: pd.DataFrame) -> dict:
        if not len(t):
            return {"trades": 0}
        return {"trades": int(len(t)), "target": round(float((t["reason"] == "target").mean()), 3), "stop": round(float((t["reason"] == "stop").mean()), 3),
                "flat": round(float((t["reason"] == "flat").mean()), 3), "mean_gross_R": round(float(t["gross_R"].mean()), 3),
                "mean_net_R": round(float(t["net_R"].mean()), 3) if t["net_R"].notna().all() else None,
                "mean_gross_bp": round(float(t["gross_bp"].mean()), 2), "missing_funding_trades": int(t["net_bp"].isna().sum()),
                "mean_net_bp": round(float(t["net_bp"].mean()), 2) if t["net_bp"].notna().all() else None,
                "mean_cost_bp": round(float(t["cost_bp"].mean()), 2)}

    out = {"label": "REALITY CHECK, not evidence; no parameter set from it", "sessions": [p["day"] for p in per_day], "per_day": per_day,
           "pooled": {c: agg(tr[tr["cell"] == c]) for c in CELLS} if len(tr) else {},
           "per_coin": {f"{coin} {c}": agg(g) for (coin, c), g in tr.groupby(["coin", "cell"])} if len(tr) else {}}
    p = Path(state) / "reality_check.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(out, indent=1, default=str))
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["forward", "status", "backfill", "replay", "timemachine", "verdicts"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--day")
    a = ap.parse_args()
    if a.cmd == "forward":
        print(json.dumps(forward(a.day, funding_fetch=x._funding) if a.day else tick(funding_fetch=x._funding), default=str))
    elif a.cmd == "status":
        print(status_line())
    elif a.cmd == "backfill":
        print(json.dumps(backfill(), default=str))
    elif a.cmd == "replay":
        r = replay()
        print(r["label"])
        print(json.dumps(r["pooled"], indent=1))
    elif a.cmd == "timemachine":
        print(json.dumps(timemachine(a.args[0], a.args[1], min_sessions=int(a.args[2]) if len(a.args) > 2 else TM_MIN), default=str, indent=1))
    else:
        print(json.dumps(verdicts(), indent=1))


if __name__ == "__main__":
    main()
