"""APEX Wave 45-C (Pure Lane A): P05 Unified Event Book, pre-holdout, paper/shadow only.

``estate_verticals_gap_auditor`` P05 ("Token Unlocks, New Listings & Delisting Structural Events", BUILT_BUT_UNDER_EXPLOITED) asks to
"combine unlock, listing and delist signals into one registered event book and run it forward on paper with borrow and funding costs".
This module is that book. It unifies the four on-disk event domains (``data/unlocks``, ``data/listing_long``, ``data/notices``,
``data/futures_delist``) plus the G2 team-wallet CEX-inflow hook into ONE deterministic, cost-aware event book and reports, exactly,
whether each sub-sleeve earns its keep. Nothing here promotes anything: ``promotion_claim`` is always ``"NONE"``;
``PAPER_SHADOW_ONLY = True``; no order path, no network, no key exists in this file.

Math spec (fixed before the first run; nothing below was tuned on the dev window)
----------------------------------------------------------------------------------
Clock. Daily UTC bars labelled by open (the close of bar D is D+1 00:00). A decision at the close of day D uses only data labelled
<= D. Hourly bars are labelled by their open; a price "at hour t" is the OPEN of bar t. A decision is valid only when its timestamp is
STRICTLY after the public notice timestamp it reacts to (the listing/delist notice's exact ``released`` time); an unlock schedule has no
notice time on disk (DefiLlama shows today's schedule), so its vintage is disclosed as unverified, not assumed away.

Windows. Dev window ``2022-01-01 .. 2024-12-31``. The holdout starts ``2025-01-01`` and is NEVER read: every parquet/table read passes one
choke point that refuses sealed path parts (``m1_oos``, ``y2026``, ``mainnet``, ``testnet``, ``.git``) and cuts rows at or after
``2025-01-01`` BEFORE any computation. An event whose exit would fall in the holdout is dropped, not scored. Poisoning every post-cutoff
row of the lake leaves the sealed result digest bit-identical (proved in the tests).

Sub-sleeves (one fixed rule each; no parameter is ever tried twice)
  A  ``A_UNLOCK_SHORT``  (M10 / H9)  A scheduled unlock day T whose single-day step in cumulative unlocked supply is >= 1.0 % of the
     supply already unlocked the day before (the float proxy). Short the Binance perp from the close of T-7 to the close of T+1, on a
     perp with >= 30 daily bars and a 30-day median dollar volume >= $2M known at the decision close. G2 team-wallet CEX inflow is a
     confirmation hook: no inflow history exists, so ``g2_confirmed`` is None for every historical event and the confirmed arm reports
     ``NO_HISTORY`` (never a faked number).
  B  ``B_SPOT_DELIST_SHORT``  (H10)  Binance "Will Delist X" SPOT notices (distinct from the failed futures-delist study 140): short X's
     perp from the first daily close strictly after the notice's ``released`` time for 14 days, same floor. Overlap disclosed: cluster
     204 ``warned_short`` shorted delist+tag notices.
  C  ``C_LISTING_POP_LONG``  (M8 / H8)  Cluster 246's registered direction ONLY: long the instrument from the first full hour after a
     Binance listing notice for 24 h, beta-hedged with the BTC perp. The opposite side (the decay short) was locked by cluster 246's
     registration and is reported as ``LOCKED_BY_CLUSTER_246`` and not run. A sub-hour sniper (M8) needs second-level history that does
     not exist: ``NO_SUB_HOUR_HISTORY_FORWARD_ONLY``.

Costs. HL-style taker 4.5 bp + 2.0 bp slippage = 6.5 bp a side (13 bp a round trip, GROUND_TRUTH 1.1), charged on the hedge too; realized
Binance funding where the lake has it (a short RECEIVES positive funding, observed days only: an unobserved day earns 0, never the
baseline) plus a borrow-equivalent holding cost of 2 bp per short-day (about 7 % a year) for the financing/hedge leg. Stress runs: 2x
cost and one bar late. No mid fills.

Statistics. Event notional 5 % of capital (scaled down when concurrent events would exceed 100 % gross); the daily book realises each
event on its exit day; annualised Sharpe on calendar days (365). DSR against ``apex.trials.REGISTRY_TRIALS`` plus the 3 sleeves (read
only). Control: same instrument, same side, hold and costs, random entry in the 60-20 days (daily) or 30 days-25 hours (hourly) BEFORE the
event; empirical p over seeded draws. Negative control: a hindsight-side variant must be caught by the prefix proof.

Pass bar (per sleeve, dev window only): >= 30 events, mean net > 0 with t >= 1.5, annualised Sharpe >= 0.75, Sharpe > 0 at 2x cost and
one bar late, and control p <= 0.05. A pass is a CANDIDATE for one pre-registered holdout look, never a promotion.

Causality proof. Replacing every row after a cut inside the dev window with independent random data (unlock schedule rows only after the
cut plus the 8-day public-schedule horizon) leaves every pre-cut decision and every realised pre-cut return bit-identical
(``prefix_sha256``); the hindsight-side variant must change them; a proof with no pre-cut activity is vacuous and fails.

Wire. Exact ``Decimal`` strings only (no raw floats), viewer safe, SHA-256 sealed.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex import holdout_guard as HG
from apex.coupled_alpha_discovery_lab import (
    DEV_END,
    FORBIDDEN_PATH_PARTS,
    HOLDOUT_FROM,
    CoupledLabInputError,
    _assert_allowed_path,
    _daily_funding,
    _LoadCounter,
    _max_drawdown,
    _read_pre_holdout,
    deflated_sharpe,
    resolve_lab_data_dir,
    sharpe_of,
)
from apex.features.frontier_feature_store import (
    _assert_viewer_safe,
    _fd,
    _iso_utc,
    _normalize_now_ms,
    _to_json_clean,
    compute_snapshot_sha256,
)
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional flags & identity
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.p05_unified_event_book.v1"
WAVE: str = "45-C"
PROMOTION_CLAIM: str = "NONE"
PILLAR: str = "P05"

ORIGIN_REAL: str = "REAL_DATA_PRE_HOLDOUT"
ORIGIN_SYNTHETIC: str = "SYNTHETIC_FALLBACK"

# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------
DEV_START: pd.Timestamp = pd.Timestamp("2022-01-01")
HOLDOUT_TS: pd.Timestamp = pd.Timestamp(HOLDOUT_FROM)
# Every read is also checked against the sealed DATE windows (apex/holdout_guard.py). The development cut above sits before each
# window, so the check never fires on the registered design; a cut moved into a window raises instead of reading it.
HOLDOUT_GUARD_PURPOSE: str = "p05_unified_event_book"
PROOF_CUT: pd.Timestamp = pd.Timestamp("2023-06-30")

# ---------------------------------------------------------------------------
# Pre-registered parameters (module constants; never fitted)
# ---------------------------------------------------------------------------
SLEEVE_A: str = "A_UNLOCK_SHORT"
SLEEVE_B: str = "B_SPOT_DELIST_SHORT"
SLEEVE_C: str = "C_LISTING_POP_LONG"
SLEEVES: Tuple[str, ...] = (SLEEVE_A, SLEEVE_B, SLEEVE_C)

UNLOCK_MIN_FRAC: float = 0.01
UNLOCK_LEAD_DAYS: int = 7
UNLOCK_EXIT_LAG_DAYS: int = 1
UNLOCK_COOLDOWN_DAYS: int = 30
LEAK_HORIZON_DAYS: int = 120
SCHEDULE_HORIZON_DAYS: int = UNLOCK_LEAD_DAYS + 1
DELIST_HOLD_DAYS: int = 14
LISTING_HOLD_H: int = 24
FLOOR_USD: float = 2.0e6
FLOOR_DAYS: int = 30
MIN_AGE: int = 30
BETA_DAYS: int = 60
BETA_MIN: int = 30
BETA_CLIP: Tuple[float, float] = (0.0, 3.0)
PERP_PREFIXES: Tuple[str, ...] = ("", "1000", "1000000", "1M")

TAKER_FEE_BP: float = 4.5
SLIPPAGE_BP: float = 2.0
COST_SIDE_BP: float = TAKER_FEE_BP + SLIPPAGE_BP
BORROW_BP_PER_DAY: float = 2.0
COST_STRESS_MULT: float = 2.0
EVENT_NOTIONAL: float = 0.05
GROSS_CAP: float = 1.0

SHARPE_MIN: float = 0.75
MIN_EVENTS: int = 30
T_MIN: float = 1.5
CONTROL_DRAWS: int = 100
CONTROL_P_MAX: float = 0.05
CONTROL_SEED: int = 450_501
PROOF_SEED: int = 450_502
ANN_DAYS: float = 365.0
G2_MAX_AGE_MS: int = 6 * 3_600_000

STATUS_NO_HISTORY: str = "NO_HISTORY"
STATUS_LOCKED_246: str = "LOCKED_BY_CLUSTER_246"
STATUS_FORWARD_ONLY: str = "NO_SUB_HOUR_HISTORY_FORWARD_ONLY"


class P05InputError(ValueError):
    """Fail-closed: sealed path, non-finite, malformed or non-causal input."""


# ---------------------------------------------------------------------------
# Data container
# ---------------------------------------------------------------------------
@dataclass
class Lake:
    """Everything the book reads, already cut at the holdout. Mutable only for the perturbation proof."""

    origin: str
    px: Dict[str, pd.DataFrame]                       # perp symbol -> daily (close, qvol)
    spot_px: Dict[str, pd.DataFrame]                  # base coin -> spot USDT daily (close, qvol)
    funding: Dict[str, pd.Series]                     # base coin -> daily realised funding (bucketed)
    unlocked: Dict[str, pd.Series]                    # base coin -> cumulative unlocked supply (daily)
    delists: pd.DataFrame                             # released, coin (perp symbol)
    listings: pd.DataFrame                            # released, arm, coin (base ticker)
    hourly: Dict[Tuple[str, str], pd.DataFrame]       # (kind, symbol) -> hourly (open, close)
    btc_hourly: pd.Series                             # BTCUSDT hourly close
    sources: Tuple[str, ...] = ()
    load_report: Dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Ev:
    sleeve: str
    coin: str
    symbol: str               # instrument traded
    kind: str                 # "D" daily, "H" hourly
    notice_ts: Optional[pd.Timestamp]
    decision_ts: pd.Timestamp
    entry_ts: pd.Timestamp    # D: label of the entry close bar; H: entry hour
    exit_ts: pd.Timestamp     # D: label of the exit close bar; H: exit hour
    side: int                 # +1 long, -1 short
    magnitude: float = 0.0
    beta: float = 0.0
    instrument: str = "perp"
    g2_confirmed: Optional[bool] = None


# ---------------------------------------------------------------------------
# The single read choke point (tables and parquet)
# ---------------------------------------------------------------------------
def _read_table_pre_holdout(base: Path, rel: Sequence[str], time_col: str, counter: _LoadCounter) -> Optional[pd.DataFrame]:
    """Read a column-timestamped table; drop every row at or after the holdout before anything else sees it."""
    for seg in rel:
        for part in str(seg).replace("\\", "/").split("/"):
            if part.lower() in FORBIDDEN_PATH_PARTS or part == "..":
                raise CoupledLabInputError(f"Refused sealed/forbidden sub-path: {seg}")
    path = base.joinpath(*rel)
    _assert_allowed_path(path)
    try:
        if not path.is_file() or path.is_symlink():
            return None
    except OSError:
        return None
    df = pd.read_parquet(path)
    if time_col not in df.columns:
        return None
    counter.files_read += 1
    counter.rows_read += int(len(df))
    keep = pd.to_datetime(df[time_col]) < HOLDOUT_TS
    counter.rows_discarded_after_cutoff += int((~keep).sum())
    out = df.loc[keep].copy()
    out[time_col] = pd.to_datetime(out[time_col])
    out = out.sort_values(time_col, kind="mergesort").reset_index(drop=True)
    return HG.guard_read(out, HOLDOUT_GUARD_PURPOSE, path, root=base, index=out[time_col])


def _read_hourly(base: Path, kind: str, symbol: str, lo: pd.Timestamp, hi: pd.Timestamp, counter: _LoadCounter) -> Optional[pd.DataFrame]:
    """Monthly hourly files of one instrument covering [lo, hi], cut at the dev end. Never opens a month at or after the holdout."""
    frames: List[pd.DataFrame] = []
    cur = pd.Timestamp(lo).to_period("M")
    last = pd.Timestamp(min(hi, DEV_END)).to_period("M")
    while cur <= last:
        df = _read_pre_holdout(base, ("listing_long", "h1", kind, symbol, f"{cur}.parquet"), counter, columns=("open", "close"), purpose=HOLDOUT_GUARD_PURPOSE)
        if df is not None and len(df):
            frames.append(df)
        cur += 1
    if not frames:
        return None
    out = pd.concat(frames).sort_index()
    return out.loc[~out.index.duplicated(keep="last")]


def perp_symbol(coin: str, symbols: Any) -> Optional[str]:
    have = set(symbols)
    for pre in PERP_PREFIXES:
        cand = f"{pre}{coin}USDT"
        if cand in have:
            return cand
    return None


def _has_bar_before(df: Optional[pd.DataFrame], day: pd.Timestamp) -> bool:
    return df is not None and len(df) > 0 and bool((df.index < day).any())


# ---------------------------------------------------------------------------
# Event construction (pure on a Lake)
# ---------------------------------------------------------------------------
def _floor_ok(df: pd.DataFrame, day: pd.Timestamp) -> bool:
    """>= MIN_AGE bars through ``day`` and a 30-day median dollar volume >= FLOOR_USD, all known at the close of ``day``."""
    hist = df.loc[:day]
    if len(hist) < MIN_AGE:
        return False
    q = hist["qvol"].iloc[-FLOOR_DAYS:]
    return bool(q.notna().sum() >= FLOOR_DAYS // 2 and float(q.median()) >= FLOOR_USD)


def _beta(coin_close: pd.Series, btc_close: pd.Series, day: pd.Timestamp) -> float:
    """OLS slope of the coin's daily log returns on BTC's over the BETA_DAYS ending the UTC day BEFORE ``day`` (past only)."""
    end = day - pd.Timedelta(days=1)
    r = np.log(coin_close.loc[:end]).diff().iloc[-BETA_DAYS:]
    b = np.log(btc_close.loc[:end]).diff().reindex(r.index)
    ok = r.notna() & b.notna()
    if int(ok.sum()) < BETA_MIN:
        return 1.0
    rv, bv = r[ok].to_numpy(), b[ok].to_numpy()
    var = float(np.var(bv, ddof=1))
    if var <= 1e-18:
        return 1.0
    return float(np.clip(np.cov(rv, bv, ddof=1)[0, 1] / var, BETA_CLIP[0], BETA_CLIP[1]))


def unlock_events(lake: Lake) -> List[Ev]:
    out: List[Ev] = []
    syms = lake.px.keys()
    for coin in sorted(lake.unlocked):
        sym = perp_symbol(coin, syms)
        s = lake.unlocked[coin]
        if sym is None or s is None or len(s) < 3:
            continue
        s = s[~s.index.duplicated(keep="last")].sort_index()
        prev = s.shift(1)
        step = s - prev
        hit = (prev > 0) & (step >= UNLOCK_MIN_FRAC * prev)
        px = lake.px[sym]
        last_t: Optional[pd.Timestamp] = None
        for t in s.index[hit.to_numpy()]:
            if last_t is not None and (pd.Timestamp(t) - last_t) < pd.Timedelta(days=UNLOCK_COOLDOWN_DAYS):
                continue                      # one event per cluster: a linear daily vest is not 30 separate events
            last_t = pd.Timestamp(t)
            dec_day = pd.Timestamp(t) - pd.Timedelta(days=UNLOCK_LEAD_DAYS)
            exit_day = pd.Timestamp(t) + pd.Timedelta(days=UNLOCK_EXIT_LAG_DAYS)
            if dec_day < DEV_START or exit_day > DEV_END.normalize():
                continue
            if dec_day not in px.index or exit_day not in px.index or not _floor_ok(px, dec_day):
                continue
            c0, c1 = px["close"].get(dec_day), px["close"].get(exit_day)
            if c0 is None or c1 is None or not (np.isfinite(c0) and np.isfinite(c1) and c0 > 0 and c1 > 0):
                continue
            out.append(Ev(SLEEVE_A, coin, sym, "D", None, dec_day + pd.Timedelta(days=1), dec_day, exit_day, -1,
                          magnitude=float(step.loc[t] / prev.loc[t])))
    return out


def delist_events(lake: Lake) -> List[Ev]:
    out: List[Ev] = []
    df = lake.delists
    if df is None or not len(df):
        return out
    seen: set = set()
    for r in df.sort_values("released", kind="mergesort").itertuples(index=False):
        sym = str(r.coin)
        rel = pd.Timestamp(r.released)
        if sym not in lake.px or sym in seen or rel < DEV_START:
            continue
        day = rel.floor("D")                       # the first daily close strictly after the notice is this day's close
        exit_day = day + pd.Timedelta(days=DELIST_HOLD_DAYS)
        px = lake.px[sym]
        if exit_day > DEV_END.normalize() or day not in px.index or exit_day not in px.index or not _floor_ok(px, day):
            continue
        c0, c1 = px["close"].get(day), px["close"].get(exit_day)
        if not (np.isfinite(c0) and np.isfinite(c1) and c0 > 0 and c1 > 0):
            continue
        seen.add(sym)
        out.append(Ev(SLEEVE_B, sym[:-4], sym, "D", rel, day + pd.Timedelta(days=1), day, exit_day, -1))
    return out


def listing_events(lake: Lake) -> List[Ev]:
    out: List[Ev] = []
    df = lake.listings
    btc = lake.px.get("BTCUSDT")
    if df is None or not len(df) or btc is None:
        return out
    seen: set = set()
    for r in df.sort_values("released", kind="mergesort").itertuples(index=False):
        arm, coin, rel = str(r.arm), str(r.coin), pd.Timestamp(r.released)
        if (arm, coin) in seen or rel < DEV_START or arm not in ("spot", "perp"):
            continue
        day = rel.floor("D")
        entry = rel.floor("h") + pd.Timedelta(hours=1)
        exit_h = entry + pd.Timedelta(hours=LISTING_HOLD_H)
        if exit_h >= HOLDOUT_TS:
            continue
        psym = perp_symbol(coin, lake.px.keys())
        spot = lake.spot_px.get(coin)
        if arm == "spot":
            if psym is None or _has_bar_before(spot, day):
                continue
            daily, kind, sym = lake.px[psym], "perp", psym
        else:
            if spot is None or psym is None or _has_bar_before(lake.px[psym], day):
                continue
            daily, kind, sym = spot, "spot", f"{coin}USDT"
        hist = daily.loc[: day - pd.Timedelta(days=1)]
        if len(hist) < MIN_AGE or not _floor_ok(daily, day - pd.Timedelta(days=1)):
            continue
        h = lake.hourly.get((kind, sym))
        if h is None or entry not in h.index or exit_h not in h.index:
            continue
        o0, o1 = h["open"].get(entry), h["open"].get(exit_h)
        if not (np.isfinite(o0) and np.isfinite(o1) and o0 > 0 and o1 > 0):
            continue
        seen.add((arm, coin))
        beta = _beta(daily["close"], btc["close"], day)
        out.append(Ev(SLEEVE_C, coin, sym, "H", rel, entry, entry, exit_h, 1, beta=beta, instrument=kind))
    return out


def _hindsight_side(lake: Lake, ev: Ev) -> int:
    """Side from the event's OWN realised long return (the Sharpe negative control: it must look absurdly good)."""
    r = _raw_return(lake, ev, 0, 0)
    return 1 if (r is not None and r["long_gross"] > 0) else -1


def _daily_for(lake: Lake, ev: Ev) -> Optional[pd.DataFrame]:
    if ev.kind == "D" or ev.instrument == "perp":
        return lake.px.get(ev.symbol)
    return lake.spot_px.get(ev.coin)


def _ahead_side(lake: Lake, ev: Ev) -> int:
    """Side from the instrument's move over the LEAK_HORIZON_DAYS AFTER the decision (the causality negative control)."""
    df = _daily_for(lake, ev)
    if df is None:
        return ev.side
    d0 = ev.decision_ts.floor("D") - pd.Timedelta(days=1)
    d1 = d0 + pd.Timedelta(days=LEAK_HORIZON_DAYS)
    c0 = df["close"].get(d0)
    c1 = df["close"].get(d1)
    if c0 is None or c1 is None or not (np.isfinite(c0) and np.isfinite(c1)):
        return ev.side
    return 1 if c1 > c0 else -1


def build_events(lake: Lake, *, leaky: bool = False) -> List[Ev]:
    """All sleeves' events. ``leaky`` picks each side from prices AFTER the decision (the negative control: must be caught)."""
    evs = unlock_events(lake) + delist_events(lake) + listing_events(lake)
    if leaky:
        evs = [Ev(**{**e.__dict__, "side": _ahead_side(lake, e)}) for e in evs]
    return evs


# ---------------------------------------------------------------------------
# Returns
# ---------------------------------------------------------------------------
def _funding_sum(s: Optional[pd.Series], lo: pd.Timestamp, hi: pd.Timestamp) -> float:
    """Sum of OBSERVED daily funding on labels lo..hi inclusive; unobserved days contribute 0 (never the baseline)."""
    if s is None or not len(s):
        return 0.0
    w = s.loc[lo:hi].dropna()
    return float(w.sum()) if len(w) else 0.0


def _raw_return(lake: Lake, ev: Ev, delay: int, shift: int) -> Optional[Dict[str, float]]:
    """Gross long return and the pieces for one event; ``delay`` bars late, ``shift`` bars earlier (control). None without prices."""
    if ev.kind == "D":
        px = lake.px.get(ev.symbol)
        if px is None:
            return None
        e = ev.entry_ts + pd.Timedelta(days=delay - shift)
        x = ev.exit_ts + pd.Timedelta(days=delay - shift)
        if e not in px.index or x not in px.index:
            return None
        c0, c1 = float(px["close"].loc[e]), float(px["close"].loc[x])
        if not (np.isfinite(c0) and np.isfinite(c1) and c0 > 0 and c1 > 0):
            return None
        days = int((x - e) / pd.Timedelta(days=1))
        fund = _funding_sum(lake.funding.get(ev.coin), e + pd.Timedelta(days=1), x)
        return {"long_gross": c1 / c0 - 1.0, "fund_long": fund, "days": float(days), "hedge": 0.0}
    h = lake.hourly.get((ev.instrument, ev.symbol))
    if h is None:
        return None
    e = ev.entry_ts + pd.Timedelta(hours=delay - shift)
    x = ev.exit_ts + pd.Timedelta(hours=delay - shift)
    if e not in h.index or x not in h.index:
        return None
    o0, o1 = float(h["open"].loc[e]), float(h["open"].loc[x])
    b = lake.btc_hourly
    pe, px_ = e - pd.Timedelta(hours=1), x - pd.Timedelta(hours=1)
    if pe not in b.index or px_ not in b.index or not (np.isfinite(o0) and np.isfinite(o1) and o0 > 0 and o1 > 0):
        return None
    b0, b1 = float(b.loc[pe]), float(b.loc[px_])
    if not (np.isfinite(b0) and np.isfinite(b1) and b0 > 0 and b1 > 0):
        return None
    fund = 0.0
    if ev.instrument == "perp":
        s = lake.funding.get(ev.coin)
        d0 = e.floor("D")
        d1 = x.floor("D")
        day = d0
        while day <= d1:
            lo, hi = max(e, day), min(x, day + pd.Timedelta(days=1))
            frac = max(0.0, (hi - lo) / pd.Timedelta(days=1))
            if s is not None and day in s.index and np.isfinite(s.loc[day]):
                fund += float(s.loc[day]) * frac
            day += pd.Timedelta(days=1)
    return {"long_gross": o1 / o0 - 1.0, "fund_long": fund, "days": float((x - e) / pd.Timedelta(days=1)),
            "hedge": -ev.beta * (b1 / b0 - 1.0)}


def event_return(lake: Lake, ev: Ev, *, cost_mult: float = 1.0, delay: int = 0, shift: int = 0) -> Optional[Dict[str, float]]:
    raw = _raw_return(lake, ev, delay, shift)
    if raw is None:
        return None
    side = float(ev.side)
    gross = side * raw["long_gross"] + (raw["hedge"] * side if ev.kind == "H" else 0.0)
    funding = -side * raw["fund_long"]
    borrow = -(BORROW_BP_PER_DAY * 1e-4 * raw["days"]) if ev.side < 0 else 0.0
    legs = 1.0 + (ev.beta if ev.kind == "H" else 0.0)
    cost = -(2.0 * COST_SIDE_BP * 1e-4 * cost_mult * legs)
    net = gross + funding + borrow + cost
    if not np.isfinite(net):
        return None
    return {"gross": gross, "funding": funding, "borrow": borrow, "cost": cost, "net": net}


# ---------------------------------------------------------------------------
# Book & statistics
# ---------------------------------------------------------------------------
def _exit_day(ev: Ev, delay: int) -> pd.Timestamp:
    if ev.kind == "D":
        return ev.exit_ts + pd.Timedelta(days=delay)
    return (ev.exit_ts + pd.Timedelta(hours=delay)).floor("D")


def _entry_day(ev: Ev, delay: int) -> pd.Timestamp:
    if ev.kind == "D":
        return ev.entry_ts + pd.Timedelta(days=delay)
    return (ev.entry_ts + pd.Timedelta(hours=delay)).floor("D")


def _days_index() -> pd.DatetimeIndex:
    return pd.date_range(DEV_START, DEV_END.normalize(), freq="D")


def daily_book(rows: Sequence[Tuple[Ev, Dict[str, float]]], delay: int = 0) -> np.ndarray:
    """Realised-on-exit-day book; an event's notional is scaled down on the days concurrent events would exceed GROSS_CAP."""
    idx = _days_index()
    n = len(idx)
    active = np.zeros(n)
    spans = []
    for ev, _ in rows:
        a, b = _entry_day(ev, delay), _exit_day(ev, delay)
        ia = max(0, int(idx.searchsorted(a)))
        ib = min(n - 1, int(idx.searchsorted(b)))
        spans.append((ia, ib))
        active[ia:ib + 1] += 1.0
    out = np.zeros(n)
    for (ev, r), (ia, ib) in zip(rows, spans):
        conc = float(active[ia:ib + 1].max()) if ib >= ia else 1.0
        scale = min(1.0, GROSS_CAP / (EVENT_NOTIONAL * conc))
        if 0 <= ib < n:
            out[ib] += EVENT_NOTIONAL * scale * r["net"]
    return out


def _t_stat(x: np.ndarray) -> Optional[float]:
    if x.size < 3:
        return None
    sd = float(np.std(x, ddof=1))
    return None if sd <= 1e-15 else float(np.mean(x) / (sd / math.sqrt(x.size)))


def _priced(lake: Lake, evs: Sequence[Ev], **kw: Any) -> List[Tuple[Ev, Dict[str, float]]]:
    rows = []
    for ev in evs:
        r = event_return(lake, ev, **kw)
        if r is not None:
            rows.append((ev, r))
    return rows


def _sharpe_or_none(x: np.ndarray) -> Optional[float]:
    return sharpe_of(x) if x.size >= 4 else None


def _control_pool(lake: Lake, ev: Ev, rng: np.random.Generator) -> int:
    """A random pre-event shift in bars: 20..60 days (daily events) or 25..720 hours (hourly events)."""
    return int(rng.integers(20, 61)) if ev.kind == "D" else int(rng.integers(25, 721))


def random_date_control(lake: Lake, evs: Sequence[Ev], real_mean: float, *, draws: int, seed: int) -> Dict[str, Any]:
    rng = np.random.default_rng(seed)
    means: List[float] = []
    for _ in range(draws):
        vals = []
        for ev in evs:
            r = event_return(lake, ev, shift=_control_pool(lake, ev, rng))
            if r is not None:
                vals.append(r["net"])
        if vals:
            means.append(float(np.mean(vals)))
    if not means:
        return {"draws": 0, "p": None, "mean_of_means": None, "p95": None}
    arr = np.asarray(means)
    p = (1.0 + float(np.sum(arr >= real_mean))) / (1.0 + arr.size)
    return {"draws": int(arr.size), "p": p, "mean_of_means": float(arr.mean()), "p95": float(np.quantile(arr, 0.95))}


def evaluate_sleeve(lake: Lake, name: str, evs: Sequence[Ev], *, n_trials: int, draws: int = CONTROL_DRAWS, seed: int = CONTROL_SEED) -> Dict[str, Any]:
    rows = _priced(lake, evs)
    book = daily_book(rows)
    nets = np.asarray([r["net"] for _, r in rows], dtype=np.float64)
    res: Dict[str, Any] = {"sleeve": name, "candidates": len(evs), "events": len(rows)}
    if not rows:
        res.update({"status": "NO_EVENTS", "pass_bar": {"enough_events": False}, "pass_bar_cleared": False})
        return res
    mean = float(nets.mean())
    t = _t_stat(nets)
    sh = _sharpe_or_none(book)
    sh2 = _sharpe_or_none(daily_book(_priced(lake, evs, cost_mult=COST_STRESS_MULT)))
    sh_late = _sharpe_or_none(daily_book(_priced(lake, evs, delay=1), delay=1))
    ctrl = random_date_control(lake, evs, mean, draws=draws, seed=seed)
    leaky_rows = _priced(lake, build_leaky_for(lake, evs))
    leaky_sh = _sharpe_or_none(daily_book(leaky_rows))
    dsr = deflated_sharpe(book, n_trials) if np.all(np.isfinite(book)) else None
    res.update({
        "mean_net": mean, "t_stat": t, "hit_rate": float(np.mean(nets > 0)), "total_net_notional": float(book.sum()),
        "sharpe": sh, "max_drawdown": _max_drawdown(book), "dsr": dsr,
        "mean_gross": float(np.mean([r["gross"] for _, r in rows])), "mean_funding": float(np.mean([r["funding"] for _, r in rows])),
        "mean_borrow": float(np.mean([r["borrow"] for _, r in rows])), "mean_cost": float(np.mean([r["cost"] for _, r in rows])),
        "sharpe_2x_cost": sh2, "sharpe_one_bar_late": sh_late, "control": ctrl, "leaky_control_sharpe": leaky_sh,
        "g2_confirmed_events": int(sum(1 for e, _ in rows if e.g2_confirmed is True)),
        "g2_confirmation_status": STATUS_NO_HISTORY,
    })
    bar = {
        "enough_events": len(rows) >= MIN_EVENTS,
        "mean_net_positive_t": bool(mean > 0 and t is not None and t >= T_MIN),
        "sharpe_ge_min": bool(sh is not None and sh >= SHARPE_MIN),
        "positive_at_2x_cost": bool(sh2 is not None and sh2 > 0),
        "positive_one_bar_late": bool(sh_late is not None and sh_late > 0),
        "beats_random_dates": bool(ctrl["p"] is not None and ctrl["p"] <= CONTROL_P_MAX),
    }
    res["pass_bar"] = bar
    res["pass_bar_cleared"] = bool(all(bar.values()))
    res["status"] = "MEASURED"
    res["_book"] = book
    return res


def build_leaky_for(lake: Lake, evs: Sequence[Ev]) -> List[Ev]:
    return [Ev(**{**e.__dict__, "side": _hindsight_side(lake, e)}) for e in evs]


def evaluate_book(lake: Lake, *, draws: int = CONTROL_DRAWS) -> Dict[str, Any]:
    evs = build_events(lake)
    n_trials = int(REGISTRY_TRIALS) + len(SLEEVES)
    sleeves: Dict[str, Dict[str, Any]] = {}
    for k, name in enumerate(SLEEVES):
        sleeves[name] = evaluate_sleeve(lake, name, [e for e in evs if e.sleeve == name], n_trials=n_trials, draws=draws, seed=CONTROL_SEED + k)
    books = [s["_book"] for s in sleeves.values() if "_book" in s]
    combined: Dict[str, Any] = {"sleeves_included": [n for n, s in sleeves.items() if "_book" in s]}
    if books:
        book = np.sum(books, axis=0)
        sh = _sharpe_or_none(book)
        late = None
        rows_late = {n: daily_book(_priced(lake, [e for e in evs if e.sleeve == n], delay=1), delay=1) for n in combined["sleeves_included"]}
        if rows_late:
            late = _sharpe_or_none(np.sum(list(rows_late.values()), axis=0))
        rows_2x = {n: daily_book(_priced(lake, [e for e in evs if e.sleeve == n], cost_mult=COST_STRESS_MULT)) for n in combined["sleeves_included"]}
        sh2 = _sharpe_or_none(np.sum(list(rows_2x.values()), axis=0)) if rows_2x else None
        combined.update({
            "events": int(sum(s["events"] for s in sleeves.values())), "sharpe": sh, "max_drawdown": _max_drawdown(book),
            "dsr": deflated_sharpe(book, n_trials), "sharpe_2x_cost": sh2, "sharpe_one_bar_late": late,
            "total_net_notional": float(book.sum()),
            "pass_bar_cleared": bool(sh is not None and sh >= SHARPE_MIN and sh2 is not None and sh2 > 0 and late is not None and late > 0
                                     and all(s.get("pass_bar_cleared", False) for s in sleeves.values())),
        })
    else:
        combined.update({"events": 0, "pass_bar_cleared": False})
    return {"events": evs, "sleeves": sleeves, "combined": combined}


# ---------------------------------------------------------------------------
# Causality proof (prefix_sha256 + negative control)
# ---------------------------------------------------------------------------
def _digest_events(lake: Lake, evs: Sequence[Ev], cut: pd.Timestamp) -> Tuple[str, str, Dict[str, int]]:
    """(decision digest, realised-return digest, decisions-per-sleeve) over everything decided / realised at or before ``cut``."""
    dec = sorted((e for e in evs if e.decision_ts <= cut), key=lambda e: (e.sleeve, e.symbol, str(e.decision_ts)))
    d_rows = [[e.sleeve, e.symbol, str(e.notice_ts), str(e.decision_ts), str(e.entry_ts), str(e.exit_ts), int(e.side), f"{e.magnitude:.12g}", f"{e.beta:.12g}"] for e in dec]
    realised = [e for e in dec if (_exit_day(e, 0) + pd.Timedelta(days=1)) <= cut]
    r_rows = []
    for e in realised:
        r = event_return(lake, e)
        r_rows.append([e.sleeve, e.symbol, None if r is None else f"{r['net']:.12g}"])
    h1 = hashlib.sha256(json.dumps(d_rows, separators=(",", ":")).encode()).hexdigest()
    h2 = hashlib.sha256(json.dumps(r_rows, separators=(",", ":")).encode()).hexdigest()
    counts = {s: sum(1 for e in dec if e.sleeve == s) for s in SLEEVES}
    return h1, h2, counts


def _poison_series(s: pd.Series, after: pd.Timestamp, rng: np.random.Generator, *, positive: bool = True, cumulative: bool = False) -> pd.Series:
    out = s.copy()
    m = out.index > after
    k = int(m.sum())
    if k:
        base = float(np.nanmean(np.abs(out.to_numpy(dtype=float)))) if len(out) else 1.0
        base = base if np.isfinite(base) and base > 0 else 1.0
        vals = rng.uniform(0.3, 3.0, k) * base
        out.loc[m] = np.cumsum(vals) if cumulative else (vals if positive else vals - base)
    return out


def perturb_lake_after(lake: Lake, cut: pd.Timestamp, seed: int = PROOF_SEED) -> Lake:
    """Independent random data in every row after ``cut`` (the unlock schedule only after cut + the public-schedule horizon)."""
    rng = np.random.default_rng(seed)
    sched = cut + pd.Timedelta(days=SCHEDULE_HORIZON_DAYS)

    def px_frame(df: pd.DataFrame) -> pd.DataFrame:
        o = df.copy()
        m = o.index > cut
        k = int(m.sum())
        if k:
            c = float(np.nanmean(o["close"].to_numpy(dtype=float)))
            o.loc[m, "close"] = rng.uniform(0.4, 2.5, k) * c
            o.loc[m, "qvol"] = rng.uniform(0.2, 5.0, k) * float(np.nanmean(o["qvol"].to_numpy(dtype=float)) or 1.0)
        return o

    def hourly_frame(df: pd.DataFrame) -> pd.DataFrame:
        o = df.copy()
        m = o.index > cut
        k = int(m.sum())
        if k:
            c = float(np.nanmean(o["close"].to_numpy(dtype=float)))
            o.loc[m, "open"] = rng.uniform(0.4, 2.5, k) * c
            o.loc[m, "close"] = rng.uniform(0.4, 2.5, k) * c
        return o

    def table(df: pd.DataFrame) -> pd.DataFrame:
        o = df.copy()
        m = pd.to_datetime(o["released"]) > cut
        k = int(m.sum())
        if k:
            o.loc[m, "released"] = cut + pd.to_timedelta(rng.integers(1, 24 * 400, k), unit="h")
            o.loc[m, "coin"] = list(rng.permutation(o.loc[m, "coin"].to_numpy()))
        return o

    return Lake(
        origin=lake.origin,
        px={k: px_frame(v) for k, v in lake.px.items()},
        spot_px={k: px_frame(v) for k, v in lake.spot_px.items()},
        funding={k: _poison_series(v, cut, rng, positive=False) for k, v in lake.funding.items()},
        unlocked={k: _poison_series(v, sched, rng, cumulative=True) for k, v in lake.unlocked.items()},
        delists=table(lake.delists),
        listings=table(lake.listings),
        hourly={k: hourly_frame(v) for k, v in lake.hourly.items()},
        btc_hourly=_poison_series(lake.btc_hourly, cut, rng),
        sources=lake.sources,
        load_report=dict(lake.load_report),
    )


def prove_causality(lake: Lake, cut: pd.Timestamp = PROOF_CUT, seed: int = PROOF_SEED) -> Dict[str, Any]:
    cut = pd.Timestamp(cut)
    base_ev = build_events(lake)
    d0, r0, counts = _digest_events(lake, base_ev, cut)
    pert = perturb_lake_after(lake, cut, seed)
    d1, r1, _ = _digest_events(pert, build_events(pert), cut)
    leaky_ev = build_events(lake, leaky=True)
    pert_leaky = build_events(pert, leaky=True)
    dl0, rl0, _ = _digest_events(lake, leaky_ev, cut)
    dl1, rl1, _ = _digest_events(pert, pert_leaky, cut)
    activity = int(sum(counts.values()))
    prefix_equal = bool(hmac.compare_digest(d0, d1) and hmac.compare_digest(r0, r1))
    caught = bool(dl0 != dl1 or rl0 != rl1)
    return {
        "cut": str(cut.date()), "prefix_sha256": d0, "realised_sha256": r0, "prefix_equal": prefix_equal,
        "prefix_activity": activity, "decisions_per_sleeve": counts, "negative_control_caught": caught,
        "vacuous": activity == 0, "proof_passed": bool(prefix_equal and caught and activity > 0),
    }


# ---------------------------------------------------------------------------
# G2 hook + forward paper decision (pure; no I/O, no clock)
# ---------------------------------------------------------------------------
def _strict_decimal(value: Any, field_name: str) -> Decimal:
    if isinstance(value, float) or isinstance(value, bool) or value is None:
        raise P05InputError(f"{field_name}: raw float/bool/None refused (pass Decimal, str or int)")
    try:
        d = Decimal(str(value))
    except Exception as exc:  # noqa: BLE001 - fail closed on anything unparsable
        raise P05InputError(f"{field_name}: not a number") from exc
    if not d.is_finite():
        raise P05InputError(f"{field_name}: non-finite")
    return d


def _strict_ms(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise P05InputError(f"{field_name}: must be a non-negative integer epoch ms")
    return value


def forward_event_decision(
    *,
    sleeve: str,
    symbol: str,
    notice_ts_ms: Optional[int],
    decision_ts_ms: int,
    magnitude_pct: Any = None,
    g2_inflow_usd: Any = None,
    g2_observed_ts_ms: Optional[int] = None,
    min_unlock_pct: Any = "1.0",
    min_g2_inflow_usd: Any = "500000",
) -> Dict[str, Any]:
    """Paper-only decision for ONE forward event. Refuses (fail closed) unless the decision is strictly after the public notice and after
    the G2 observation it uses, and the G2 observation is fresh. Never sizes money; never places anything."""
    if sleeve not in SLEEVES:
        raise P05InputError("unknown sleeve")
    dec = _strict_ms(decision_ts_ms, "decision_ts_ms")
    reasons: List[str] = []
    if sleeve != SLEEVE_A and notice_ts_ms is None:
        raise P05InputError("a listing/delist event needs its notice timestamp")
    if notice_ts_ms is not None:
        notice = _strict_ms(notice_ts_ms, "notice_ts_ms")
        if dec <= notice:
            raise P05InputError("decision must be strictly after the public notice timestamp (zero lookahead)")
        reasons.append("DECISION_STRICTLY_AFTER_NOTICE")
    side = "SHORT" if sleeve in (SLEEVE_A, SLEEVE_B) else "LONG"
    if sleeve == SLEEVE_A:
        if magnitude_pct is None:
            raise P05InputError("an unlock needs magnitude_pct")
        if _strict_decimal(magnitude_pct, "magnitude_pct") < _strict_decimal(min_unlock_pct, "min_unlock_pct"):
            return {"sleeve": sleeve, "symbol": symbol, "action": "NO_TRADE", "side": side, "g2_confirmed": None,
                    "reason_codes": ["UNLOCK_BELOW_1PCT_FLOAT"], "paper_only": True}
        reasons.append("UNLOCK_AT_LEAST_1PCT_FLOAT")
    g2: Optional[bool] = None
    if g2_inflow_usd is not None:
        if g2_observed_ts_ms is None:
            raise P05InputError("a G2 inflow needs its observation timestamp")
        obs = _strict_ms(g2_observed_ts_ms, "g2_observed_ts_ms")
        if dec <= obs:
            raise P05InputError("decision must be strictly after the G2 observation")
        if dec - obs > G2_MAX_AGE_MS:
            g2 = None
            reasons.append("G2_OBSERVATION_STALE")
        else:
            g2 = bool(_strict_decimal(g2_inflow_usd, "g2_inflow_usd") >= _strict_decimal(min_g2_inflow_usd, "min_g2_inflow_usd"))
            reasons.append("G2_INFLOW_CONFIRMS" if g2 else "G2_INFLOW_BELOW_MIN")
    if sleeve == SLEEVE_C:
        reasons.append("DIRECTION_FIXED_BY_CLUSTER_246_LONG_ONLY")
    return {"sleeve": sleeve, "symbol": symbol, "action": f"PAPER_{side}", "side": side, "g2_confirmed": g2,
            "reason_codes": reasons, "paper_only": True}


# ---------------------------------------------------------------------------
# Real & synthetic lakes
# ---------------------------------------------------------------------------
def _empty_lake(origin: str) -> Lake:
    z = pd.Series(dtype=np.float64)
    return Lake(origin, {}, {}, {}, {}, pd.DataFrame(columns=["released", "coin"]), pd.DataFrame(columns=["released", "arm", "coin"]), {}, z)


def load_real_lake(base: Optional[Path]) -> Optional[Lake]:
    """Assemble the real pre-holdout lake; None when the lake lacks the needed domains."""
    if base is None:
        return None
    uni = base / "universe_ohlcv"
    try:
        if not uni.is_dir() or uni.is_symlink() or not (base / "notices").is_dir():
            return None
        files = sorted(e.name for e in os.scandir(uni) if e.is_file() and e.name.endswith("USDT.parquet"))
    except OSError:
        return None
    counter = _LoadCounter()
    lake = _empty_lake(ORIGIN_REAL)
    for fn in files:
        df = _read_pre_holdout(base, ("universe_ohlcv", fn), counter, columns=("close", "qvol"), purpose=HOLDOUT_GUARD_PURPOSE)
        if df is not None and len(df) >= MIN_AGE + 1:
            lake.px[fn[: -len(".parquet")]] = df.astype(np.float64)
    if "BTCUSDT" not in lake.px:
        return None
    ud = base / "unlocks"
    try:
        ufiles = sorted(e.name for e in os.scandir(ud) if e.is_file() and e.name.endswith(".parquet")) if ud.is_dir() else []
    except OSError:
        ufiles = []
    for fn in ufiles:
        df = _read_pre_holdout(base, ("unlocks", fn), counter, columns=("unlocked",), purpose=HOLDOUT_GUARD_PURPOSE)
        if df is not None and len(df):
            lake.unlocked[fn[: -len(".parquet")]] = df["unlocked"].astype(np.float64)
    notices = _read_table_pre_holdout(base, ("notices", "notices.parquet"), "released", counter)
    if notices is not None and len(notices):
        d = notices[notices["kind"] == "delist"][["released", "coin"]].copy()
        d["coin"] = d["coin"].astype(str)
        lake.delists = d.reset_index(drop=True)
    listings = _read_table_pre_holdout(base, ("notices", "listings.parquet"), "released", counter)
    if listings is not None and len(listings):
        lake.listings = listings[["released", "arm", "coin"]].astype({"coin": str, "arm": str}).reset_index(drop=True)
    for coin in sorted(set(lake.listings["coin"])):
        sp = _read_pre_holdout(base, ("binance_spot", f"{coin}USDT.parquet"), counter, columns=("close", "qvol"), purpose=HOLDOUT_GUARD_PURPOSE)
        if sp is not None and len(sp):
            lake.spot_px[coin] = sp.astype(np.float64)
    funding_coins = set(lake.unlocked) | {s[:-4] for s in lake.delists["coin"]} | set(lake.listings["coin"])
    for coin in sorted(funding_coins):
        f = _daily_funding(base, coin, counter)
        if f is not None and len(f):
            lake.funding[coin] = f.astype(np.float64)
    btc = _read_pre_holdout(base, ("hourly", "hours", "BTCUSDT.parquet"), counter, columns=("close",), purpose=HOLDOUT_GUARD_PURPOSE)
    if btc is None or not len(btc):
        return None
    lake.btc_hourly = btc["close"].astype(np.float64)
    for ev in listing_candidates(lake):
        frame = _read_hourly(base, ev[0], ev[1], ev[2] - pd.Timedelta(days=32), ev[2] + pd.Timedelta(days=3), counter)
        if frame is not None and len(frame):
            old = lake.hourly.get((ev[0], ev[1]))
            merged = frame.astype(np.float64) if old is None else pd.concat([old, frame.astype(np.float64)]).sort_index()
            lake.hourly[(ev[0], ev[1])] = merged.loc[~merged.index.duplicated(keep="last")]
    lake.sources = ("universe_ohlcv", "unlocks", "notices", "listing_long", "binance_spot", "funding", "hourly")
    lake.load_report = {"files_read": counter.files_read, "rows_read": counter.rows_read,
                        "rows_discarded_after_cutoff": counter.rows_discarded_after_cutoff}
    if not lake.unlocked and not len(lake.delists) and not len(lake.listings):
        return None
    return lake


def listing_candidates(lake: Lake) -> List[Tuple[str, str, pd.Timestamp]]:
    """(instrument kind, symbol, release) for every listing whose hourly bars are worth reading (daily eligibility only)."""
    out = []
    for r in lake.listings.sort_values("released", kind="mergesort").itertuples(index=False):
        arm, coin, rel = str(r.arm), str(r.coin), pd.Timestamp(r.released)
        psym = perp_symbol(coin, lake.px.keys())
        if arm == "spot" and psym is not None:
            out.append(("perp", psym, rel))
        elif arm == "perp" and coin in lake.spot_px:
            out.append(("spot", f"{coin}USDT", rel))
    return out


def synthetic_lake(seed: int = 4505) -> Lake:
    """Deterministic offline fixture: pure noise by construction (no edge anywhere). Plumbing only; never real evidence."""
    rng = np.random.default_rng(seed)
    days = pd.date_range("2021-10-01", "2024-12-31", freq="D")
    hours = pd.date_range("2021-10-01", "2024-12-31 23:00", freq="h")
    coins = [f"C{i:02d}" for i in range(24)] + ["BTC"]
    lake = _empty_lake(ORIGIN_SYNTHETIC)
    for c in coins:
        close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.03, len(days))))
        lake.px[f"{c}USDT"] = pd.DataFrame({"close": close, "qvol": rng.uniform(5e6, 8e7, len(days))}, index=days)
    lake.btc_hourly = pd.Series(100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.004, len(hours)))), index=hours)
    lake.px["BTCUSDT"] = pd.DataFrame({"close": lake.btc_hourly.resample("D").last().reindex(days).ffill().to_numpy(),
                                        "qvol": rng.uniform(1e9, 2e9, len(days))}, index=days)
    for c in coins[:-1]:
        step = np.zeros(len(days))
        for _ in range(5):
            step[int(rng.integers(40, len(days) - 30))] = rng.uniform(1.0, 6.0)
        lake.unlocked[c] = pd.Series(1.0e6 + 1.0e4 * np.arange(len(days)) + np.cumsum(step * 1.0e5), index=days)
        lake.funding[c] = pd.Series(rng.normal(0.0001, 0.0003, len(days)), index=days)
    rel = pd.to_datetime("2022-03-01") + pd.to_timedelta(rng.integers(0, 24 * 800, 30), unit="h") + pd.to_timedelta(rng.integers(0, 3600, 30), unit="s")
    pick = rng.choice(coins[:-1], 30)
    lake.delists = pd.DataFrame({"released": rel, "coin": [f"{c}USDT" for c in pick]})
    rows = []
    for i in range(24):
        coin = f"L{i:02d}"
        arm = "spot" if i % 2 == 0 else "perp"
        released = pd.Timestamp("2022-04-01") + pd.Timedelta(hours=int(rng.integers(0, 24 * 700))) + pd.Timedelta(seconds=int(rng.integers(0, 3600)))
        day = released.floor("D")
        full = pd.DataFrame({"close": 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.03, len(days)))), "qvol": rng.uniform(5e6, 8e7, len(days))}, index=days)
        later = full.loc[day:]
        if arm == "spot":
            lake.px[f"{coin}USDT"] = full
            lake.spot_px[coin] = later
            kind, sym = "perp", f"{coin}USDT"
        else:
            lake.px[f"{coin}USDT"] = later
            lake.spot_px[coin] = full
            kind, sym = "spot", f"{coin}USDT"
        path = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, len(hours))))
        lake.hourly[(kind, sym)] = pd.DataFrame({"open": path, "close": np.roll(path, -1)}, index=hours)
        rows.append({"released": released, "arm": arm, "coin": coin})
    lake.listings = pd.DataFrame(rows)
    lake.sources = ("synthetic",)
    return lake


# ---------------------------------------------------------------------------
# Wire
# ---------------------------------------------------------------------------
_CAVEATS: Tuple[str, ...] = (
    "Unlock schedules are DefiLlama's schedule as published today: a schedule revised later shows its later form, and no notice time exists on disk, so sleeve A's information timing is unverified (SCHEDULE_VINTAGE_UNVERIFIED).",
    "The event notional (5 percent) is a pre-registered presentation constant, not a sizing recommendation; PAPER_SHADOW_ONLY.",
    "Cluster 246 read its build window (2022-2024) of sleeve C and cluster 149/152 read the unlock dev window: these events are SEEN data, so a pass is only a candidate for one pre-registered forward look.",
    "Cluster 204 warned_short already shorted delist+tag notices, so sleeve B overlaps a prior registered trial.",
    "Funding is credited only on observed days (no baseline credit for shorts); a BTC hedge leg pays no funding in sleeve C (hold <= 24 h).",
    "G2 team-wallet CEX inflow has no history on disk: the confirmed arm is NO_HISTORY and is never given a number.",
    "A pass is a CANDIDATE for one pre-registered holdout look, never a promotion; nothing here may be registered in HL_EDGE or trials without owner approval.",
)


def _w(x: Any, places: int = 6) -> Optional[Decimal]:
    return _fd(x, places)


def _wire_sleeve(res: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"sleeve": res["sleeve"], "status": res.get("status"), "candidates": int(res["candidates"]), "events": int(res["events"])}
    if res.get("status") != "MEASURED":
        out["pass_bar"] = dict(res.get("pass_bar", {}))
        out["pass_bar_cleared"] = False
        out["verdict"] = "NO_EVENTS"
        return out
    ctrl = res["control"]
    out.update({
        "mean_net": _w(res["mean_net"], 8), "mean_net_bp": _w(res["mean_net"] * 1e4, 2), "t_stat": _w(res["t_stat"]),
        "hit_rate": _w(res["hit_rate"], 4), "ann_sharpe": _w(res["sharpe"], 4), "max_drawdown": _w(res["max_drawdown"], 6),
        "dsr_registry_plus_sleeves": _w(res["dsr"], 4),
        "mean_gross_bp": _w(res["mean_gross"] * 1e4, 2), "mean_funding_bp": _w(res["mean_funding"] * 1e4, 2),
        "mean_borrow_bp": _w(res["mean_borrow"] * 1e4, 2), "mean_cost_bp": _w(res["mean_cost"] * 1e4, 2),
        "sharpe_2x_cost": _w(res["sharpe_2x_cost"], 4), "sharpe_one_bar_late": _w(res["sharpe_one_bar_late"], 4),
        "control_random_dates": {"draws": int(ctrl["draws"]), "p": _w(ctrl["p"], 4), "mean_of_means_bp": _w(None if ctrl["mean_of_means"] is None else ctrl["mean_of_means"] * 1e4, 2)},
        "leaky_control_sharpe": _w(res["leaky_control_sharpe"], 4),
        "g2_confirmation": {"status": res["g2_confirmation_status"], "confirmed_events": int(res["g2_confirmed_events"])},
        "pass_bar": dict(res["pass_bar"]), "pass_bar_cleared": bool(res["pass_bar_cleared"]),
    })
    failed = sorted(k for k, v in res["pass_bar"].items() if not v)
    out["verdict"] = "CANDIDATE_FOR_ONE_FORWARD_LOOK" if res["pass_bar_cleared"] else "FAILS_BAR:" + ",".join(failed)
    return out


def _pre_registration() -> Dict[str, Any]:
    return {
        "pillar": PILLAR, "wave": WAVE, "dev_window": {"from": str(DEV_START.date()), "to": str(DEV_END.date())}, "holdout_from": HOLDOUT_FROM,
        "unlock": {"min_step_frac_of_unlocked": _w(UNLOCK_MIN_FRAC, 4), "enter_days_before": UNLOCK_LEAD_DAYS, "exit_days_after": UNLOCK_EXIT_LAG_DAYS},
        "spot_delist": {"hold_days": DELIST_HOLD_DAYS, "entry": "first daily close strictly after notice released time"},
        "listing": {"hold_hours": LISTING_HOLD_H, "entry": "first full hour after notice", "direction": "LONG_ONLY_PER_CLUSTER_246",
                    "opposite_side": STATUS_LOCKED_246, "sub_hour_sniper": STATUS_FORWARD_ONLY},
        "floor": {"min_daily_bars": MIN_AGE, "median_usd_30d": _w(FLOOR_USD, 0)},
        "costs_bp": {"taker": _w(TAKER_FEE_BP, 2), "slippage": _w(SLIPPAGE_BP, 2), "side": _w(COST_SIDE_BP, 2), "borrow_per_short_day": _w(BORROW_BP_PER_DAY, 2),
                     "stress_multiplier": _w(COST_STRESS_MULT, 1)},
        "event_notional": _w(EVENT_NOTIONAL, 4), "gross_cap": _w(GROSS_CAP, 2),
        "pass_bar": {"min_events": MIN_EVENTS, "t_min": _w(T_MIN, 2), "sharpe_min": _w(SHARPE_MIN, 2), "control_p_max": _w(CONTROL_P_MAX, 2),
                     "control_draws": CONTROL_DRAWS},
        "registry_trials_read_only": int(REGISTRY_TRIALS),
    }


_DOMAIN_ROLES: Tuple[Tuple[str, str], ...] = (
    ("unlocks", "USED_SLEEVE_A_SCHEDULES"),
    ("notices", "USED_SLEEVES_B_C_NOTICE_TIMES"),
    ("listing_long", "USED_SLEEVE_C_HOURLY_BARS"),
    ("futures_delist", "ON_DISK_NOT_USED_FAILED_STUDY_140_FUNDING_TAPE"),
    ("universe_ohlcv", "USED_DAILY_PERP_BARS"),
    ("binance_spot", "USED_SPOT_BARS_LISTING_ARMS"),
    ("funding", "USED_REALISED_FUNDING"),
    ("hourly", "USED_BTC_HEDGE_BARS"),
    ("recorders", "ON_DISK_NOT_USED_G2_HAS_NO_HISTORY"),
)


def _provenance(base: Optional[Path], lake: Lake) -> Dict[str, Any]:
    rows = []
    for key, role in _DOMAIN_ROLES:
        present = False
        if base is not None and lake.origin == ORIGIN_REAL:
            try:
                present = (base / key).exists()
            except OSError:
                present = False
        row: Dict[str, Any] = {"domain": key, "present": bool(present), "role": role if present else "NOT_AVAILABLE"}
        if role.startswith("ON_DISK"):
            row["bytes_read"] = 0
        rows.append(row)
    rows.append({"domain": "m1_oos", "present": None, "role": "SEALED_NEVER_OPENED", "bytes_read": 0})
    rows.append({"domain": "lab_y2026", "present": None, "role": "SEALED_NEVER_OPENED", "bytes_read": 0})
    return {"domains": rows, "sources_loaded": list(lake.sources), "perp_symbols": len(lake.px), "unlock_schedules": len(lake.unlocked),
            "delist_notices_pre_holdout": int(len(lake.delists)), "listing_notices_pre_holdout": int(len(lake.listings))}


def _contains_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_contains_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_raw_float(v) for v in obj)
    return False


def result_sha256(doc: Mapping[str, Any]) -> str:
    """SHA-256 of the evidence only (no timestamps, no provenance counters): the poison-invariance anchor."""
    body = {k: doc[k] for k in ("sleeves", "combined", "causality", "pre_registration") if k in doc}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def build_p05_unified_event_book_snapshot(data_dir: Any = None, *, now_ms: Optional[int] = None, offline_only: bool = False, draws: int = CONTROL_DRAWS) -> Dict[str, Any]:
    """Run the three registered sub-sleeves and return the sealed ``apex.p05_unified_event_book.v1`` snapshot."""
    ts_ms = _normalize_now_ms(now_ms)
    base = resolve_lab_data_dir(data_dir, offline_only=offline_only)
    lake = load_real_lake(base) if base is not None else None
    if lake is None:
        lake = synthetic_lake()
        base = None
    real = lake.origin == ORIGIN_REAL
    ev = evaluate_book(lake, draws=draws)
    proof = prove_causality(lake)
    sleeves = {n: _wire_sleeve(r) for n, r in ev["sleeves"].items()}
    comb = ev["combined"]
    wire_comb = {"sleeves_included": list(comb["sleeves_included"]), "events": int(comb["events"]), "pass_bar_cleared": bool(comb["pass_bar_cleared"])}
    if comb["events"]:
        wire_comb.update({"ann_sharpe": _w(comb.get("sharpe"), 4), "max_drawdown": _w(comb.get("max_drawdown"), 6), "dsr_registry_plus_sleeves": _w(comb.get("dsr"), 4),
                          "sharpe_2x_cost": _w(comb.get("sharpe_2x_cost"), 4), "sharpe_one_bar_late": _w(comb.get("sharpe_one_bar_late"), 4)})
    cleared = [n for n, s in sleeves.items() if s["pass_bar_cleared"]]
    doc: Dict[str, Any] = {
        "schema": SCHEMA, "wave": WAVE, "pillar": PILLAR, "generated_at_ms": ts_ms, "generated_at_utc": _iso_utc(ts_ms),
        "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "execution_mode": EXECUTION_MODE,
        "promotion_claim": PROMOTION_CLAIM, "data_origin": lake.origin,
        "evidence_grade": "REAL_DATA_DEV_WINDOW_SEEN_EVENTS" if real else "SYNTHETIC_PLUMBING_ONLY",
        "sleeves_evaluated": len(SLEEVES), "sleeves_cleared_count": len(cleared), "sleeves_cleared": cleared,
        "events_total": int(comb["events"]),
        "causal_proof_passed": bool(proof["proof_passed"]), "negative_control_caught": bool(proof["negative_control_caught"]),
        "constitutional": {
            "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "execution_mode": EXECUTION_MODE,
            "sealed_holdouts_respected": True, "holdout_from": HOLDOUT_FROM, "dev_end": str(DEV_END.date()),
            "registry_trials": int(REGISTRY_TRIALS), "registry_files_modified": False,
        },
        "pre_registration": _pre_registration(),
        "data_provenance": _provenance(base, lake),
        "sleeves": sleeves, "combined": wire_comb,
        "g2_hook": {"status": STATUS_NO_HISTORY, "max_age_ms": G2_MAX_AGE_MS, "rule": "decision strictly after the G2 observation, observation fresh, inflow >= 500000 USD"},
        "locked_or_forward_only": {"listing_decay_short": STATUS_LOCKED_246, "sub_hour_listing_sniper_m8": STATUS_FORWARD_ONLY},
        "causality": {k: (v if not isinstance(v, float) else _w(v)) for k, v in proof.items()},
        "caveats": list(_CAVEATS),
    }
    doc["result_sha256"] = result_sha256(doc)
    _assert_viewer_safe(doc)
    clean = _to_json_clean(doc)
    clean["snapshot_sha256"] = compute_snapshot_sha256(clean)
    return clean


def verify_p05_snapshot(doc: Mapping[str, Any]) -> bool:
    """Schema, constitutional flags, zero raw floats, viewer safety and constant-time SHA-256 check."""
    if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
        return False
    if doc.get("promotion_claim") != PROMOTION_CLAIM or doc.get("live_order_capable") is not False or doc.get("paper_shadow_only") is not True:
        return False
    if doc.get("sleeves_evaluated") != len(SLEEVES) or _contains_raw_float(doc):
        return False
    expected = doc.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    try:
        _assert_viewer_safe(doc)
        actual = compute_snapshot_sha256(doc)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(actual, expected)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX P05 unified event book (paper/shadow, pre-holdout)")
    ap.add_argument("--json", action="store_true", help="print the full sealed snapshot")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--offline-only", action="store_true")
    ap.add_argument("--now-ms", type=int, default=None)
    args = ap.parse_args(list(argv) if argv is not None else None)
    snap = build_p05_unified_event_book_snapshot(args.data_dir, now_ms=args.now_ms, offline_only=args.offline_only)
    if args.json:
        sys.stdout.write(json.dumps(snap, indent=1, sort_keys=True) + "\n")
        return 0
    print(f"{SCHEMA} origin={snap['data_origin']} events={snap['events_total']} cleared={snap['sleeves_cleared']} proof={snap['causal_proof_passed']}")
    for name, s in snap["sleeves"].items():
        print(f"  {name}: events={s['events']} sharpe={s.get('ann_sharpe')} verdict={s['verdict']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
