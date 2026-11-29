"""Wave 25-C: `carry_sameday` (137) lag shortfall and Phase-A coverage gate, `carry_timing` (132) seven tranches at 1x, and `bayes_band` x
causal regime gates. Research only.

Registration: docs/pending/carry_sameday_phase_a_and_seven_tranche.md, committed 2026-11-29 before any real-data run. Every constant below is
that file's; a constant that differs from it is a bug here, not a choice. Paper and shadow only: no order, no live file, no key, no network.
This module imports nothing from `apex.live`, `hl_shadow`, `hl_edge`, `hl_data` or `cap_study` (they pull in `requests` and the live
package). The few pure carry functions it needs are copied line for line below, and tests/test_carry_sameday_and_glide_study.py holds each
copy equal to its original on synthetic panels.

python -m apex.carry_sameday_and_glide_study --run-local-data [--root DIR] [--out PATH] [--as-of ISO] [--only s1,gate,s2,s3]

Study 1  audit_carry_sameday_lag_shortfall: the 1x carry sleeve on a signal lag of 0 (same day) or 1 (live) days and a fill 0/6/12/24 h after
         the decision close, on three real panels; the bp a year a same-day signal plus a decision-time fill recovers. A measurement.
Gate     evaluate_phase_a_coverage_gate: READY_FOR_OWNER_LIVE_SWITCH | COLLECTING | BLOCKED from the recorded predictedFundings (BinPerp)
         reads: hourly capture >= 95 %, no gap > 2 h, 28 forward days, coin-universe overlap >= 90 %, and the registered phase A.
Study 2  run_seven_tranche_carry_1x: 132's seven tranches against Monday at 1x (no 3x, no throttle), development NOT EVIDENCE with a build
         check, the 132 holdout read once as a diagnostic only if the fixed dev bar passes; the verdict is forward-only.
Study 3  run_bayes_band_regime_coupling: bayes_band's base book against G1 BTC > SMA200, G2 a BTC realised-vol throttle and G3 S3's US-session
         entry filter, on 2020-24 development with 2025 as the year to cure.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from itertools import combinations
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

if __package__ in (None, ""):                  # run as `python apex/carry_sameday_and_glide_study.py`: make the checkout importable
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apex import bayes_band_audit as bba       # pure: bayes_v2, strat_lab, estate_screen, tv_gold (pandas only)
from apex import bayes_v2 as bv
from apex import trials
from apex.backtest.metrics import deflated_sharpe, probabilistic_sharpe, sharpe as _metrics_sharpe

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
NAME = "carry_sameday_and_glide_study"
REGISTRATION = "docs/pending/carry_sameday_phase_a_and_seven_tranche.md"
SCHEMA = "apex.carry_sameday_and_glide_study.v1"

# ------------------------------------------------------------------------------------------------ shared carry constants (copied)
TOP = 50                       # hl_shadow.TOP
FLOOR = 5e5                    # carry_weights' default, the live floor
RISK_UNIT = 0.01               # factors.RISK_UNIT
MIN_NAMES = 15                 # hl_edge.MIN_NAMES
PERP_TAKER_BP = 4.5            # hl_edge.PERP_TAKER_BP
SLIP_LARGE_BP = 2.0            # hl_edge.SLIP_LARGE_BP (ten largest)
SLIP_SMALL_BP = 6.0            # hl_edge.SLIP_SMALL_BP
DELIST_PENALTY_BP = 6.0        # hl_edge.DELIST_PENALTY_BP
MAKER_BP = 1.5                 # registration: the maker sensitivity, flat, no slippage
TARGET_VOL = 0.10              # hl_shadow.TARGET_VOL via sleeve_scale
VOL_LOOKBACK = 90              # hl_shadow.VOL_LOOKBACK
MIN_LIVE_DAYS = 30             # hl_shadow.MIN_LIVE_DAYS
SLEEVE_SCALE = 3.46            # hl_shadow.SLEEVE_SCALE fallback
SCALE_CLIP = 25.0
FIRM_VAR_SR = 0.91 ** 2 / 365  # hl_edge.FIRM_VAR_SR (FIRM_SR_SD 0.91)
DSR_GATE = 0.90                # portfolio.PORTFOLIO_GATES["dsr"]
MONDAY: Tuple[int, ...] = (0,)
SEVEN: Tuple[int, ...] = tuple(range(7))
NW_LAG = 7
SEAM_DAYS = 90                 # hl_search3.SEAM_DAYS
SEAM_CLIP = (0.25, 4.0)        # hl_search3.SEAM_CLIP

# ------------------------------------------------------------------------------------------------ Study 1
LAGS: Tuple[int, ...] = (0, 1)
DELAYS_H: Tuple[int, ...] = (0, 6, 12, 24)
S1_START = pd.Timestamp("2024-02-01")
S1_END = pd.Timestamp("2026-09-30")
HL_NATIVE_START = pd.Timestamp("2026-05-15")
HOME_PC_DELAYS_H: Tuple[int, ...] = (6, 12, 24)

# ------------------------------------------------------------------------------------------------ Phase-A gate
READY = "READY_FOR_OWNER_LIVE_SWITCH"
COLLECTING = "COLLECTING"
BLOCKED = "BLOCKED"
GATE_COMPLETENESS = Decimal("0.95")
GATE_MAX_GAP_H = Decimal("2")
GATE_MIN_DAYS = 28             # paper_ideas.PHASE_A_DAYS
GATE_OVERLAP = Decimal("0.90")  # paper_ideas.PHASE_A_COVER
GATE_MIN_HOURS = 24
PHASE_A_DAYS = 28
PHASE_A_RHO = 0.95
PHASE_A_COVER = 0.90
MAX_LEAD_H = 2.0               # paper_ideas.MAX_LEAD_H
BINANCE_DEFAULT_H = 8          # paper_ideas.BINANCE_DEFAULT_H
PRED_COLS = ["read_at", "coin", "rate", "settle", "interval_h"]

# ------------------------------------------------------------------------------------------------ Study 2
CT_START = pd.Timestamp("2024-02-01")     # cap_study.START
CT_DEV_END = pd.Timestamp("2025-11-10")   # cap_study.DEV_END
CT_END = pd.Timestamp("2026-09-30")       # cap_study.END
CT_CONTROL_DRAWS = 20
CT_SEED = 20261121
HOLD_SHARPE = 0.5
MAX_DD_BAR = 0.10
BUILD_EXPECT = {"monday": 0.010, "seven": 0.799}   # reports/carry_timing.json development sleeve_1x_raw_sharpe
BUILD_TOL = 0.03
OPENED_NAME = "carry_sameday_and_glide_holdout_opened.txt"

# ------------------------------------------------------------------------------------------------ Study 3
BB_LENGTHS: Tuple[int, ...] = (30, 60, 120)
BB_SIDE_BP = 4.5
BB_DRIFT = 0.25
BB_DEV = (pd.Timestamp("2020-01-01"), pd.Timestamp("2024-12-31"))
BB_CHECK = (pd.Timestamp("2025-01-01"), pd.Timestamp("2025-12-31"))
BB_SEEN = (pd.Timestamp("2026-01-01"), pd.Timestamp("2026-12-31"))
BB_REPRO = {"build": 0.465, "test": 1.067, "y2026": 1.015, "fresh": 1.195}   # reports/bayes_band_audit_236.json reproduce
BB_REPRO_TOL = 0.02
BB_PERIODS = {"test": ("data/lab/test", None), "build": ("data/lab/build", None),
              "y2026": ("data/lab/y2026", ("data/lab/build", pd.Timestamp("2025-10-01"), pd.Timestamp("2026-01-01"))),
              "fresh": ("data/lab/fresh2020", None)}
BTC_SOURCES = ("data/h1_btc_early/BTCUSDT.parquet", "data/lab/build/BTC.parquet", "data/lab/y2026/BTC.parquet")   # regime_gate.BTC_SOURCES
MA_DAYS = 200
VOL_DAYS = 30
VOL_MED_DAYS = 365
VOL_MED_MIN = 180
GATE_SEED = 20261129
GATE_DRAWS = 40
MIN_ROTATE_DAYS = 30
FILL_HOURS: Tuple[int, ...] = (0, 4, 8, 12, 16, 20)
US_FILL_HOURS: Tuple[int, ...] = (12, 16)           # the two 4h bars covering S3's us_13_21_utc


# ================================================================================================ small exact helpers
def dec(x, places: int = 6) -> Optional[str]:
    """A float (or Decimal) as an exact, quantised Decimal string; None for a non-finite value. Floats are research statistics only."""
    if x is None:
        return None
    if isinstance(x, Decimal):
        v = x
    else:
        xf = float(x)
        if not math.isfinite(xf):
            return None
        v = Decimal(repr(xf))
    with localcontext() as ctx:
        ctx.prec = 50
        return str(v.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN))


def ratio(n: int, m: int) -> Optional[Decimal]:
    """n / m from integer counts, exact to 28 significant digits; None when m is 0."""
    if int(m) == 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        return Decimal(int(n)) / Decimal(int(m))


def jsonable(obj):
    """Every float becomes a Decimal string (6 places), so the report is exact and its hash deterministic."""
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (bool, np.bool_)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        return dec(float(obj))
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    return obj


def snapshot_sha256(result: Mapping) -> str:
    """SHA-256 of the canonical JSON of a report without its run time and without the hash itself."""
    body = {k: v for k, v in result.items() if k not in ("ran", "snapshot_sha256", "out")}
    return hashlib.sha256(json.dumps(jsonable(body), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _norm_bytes(a) -> bytes:
    a = np.asarray(a)
    if a.dtype == bool:
        return np.ascontiguousarray(a.astype(np.uint8)).tobytes()
    x = np.asarray(a, np.float64).copy()
    x[~np.isfinite(x)] = np.nan
    x = np.where(np.isnan(x), np.float64(-1.2345e300), x)
    return np.ascontiguousarray(x).tobytes()


def prefix_sha256(frames: Mapping[str, object], last_row: int) -> str:
    """SHA-256 over every frame's rows up to and including last_row, keys sorted: equal hashes mean equal decisions to that row."""
    h = hashlib.sha256()
    for k in sorted(frames):
        h.update(k.encode())
        h.update(_norm_bytes(np.asarray(frames[k])[:last_row + 1]))
    return h.hexdigest()


def shuffle_rows_after(df: pd.DataFrame, cut_row: int, seed: int) -> pd.DataFrame:
    """A copy whose rows after cut_row are permuted in time (all columns together), the index kept."""
    out = df.copy()
    n = len(df)
    if cut_row + 1 < n:
        perm = cut_row + 1 + np.random.default_rng([seed, 7]).permutation(n - cut_row - 1)
        out.iloc[cut_row + 1:] = df.iloc[perm].to_numpy()
    return out


def validate_frame(df: pd.DataFrame, name: str, allow_nan: bool = True) -> pd.DataFrame:
    """Fail closed: a naive, sorted, unique DatetimeIndex and no infinite value (NaN is a missing value where allowed)."""
    if not isinstance(df.index, pd.DatetimeIndex):
        raise TypeError(f"{name}: index must be a DatetimeIndex")
    if df.index.tz is not None:
        raise ValueError(f"{name}: index must be naive UTC, not tz-aware")
    if not df.index.is_monotonic_increasing:
        raise ValueError(f"{name}: index is not sorted")
    if df.index.has_duplicates:
        raise ValueError(f"{name}: index has duplicate timestamps")
    vals = df.to_numpy(dtype=float) if isinstance(df, pd.DataFrame) else np.asarray(df, float)
    if np.isinf(vals).any():
        raise ValueError(f"{name}: infinite value")
    if not allow_nan and np.isnan(vals).any():
        raise ValueError(f"{name}: NaN value")
    return df


def newey_west_t(x, lag: int = NW_LAG) -> float:
    """paper_ideas.newey_west_t: t of the mean with Bartlett-weighted autocovariances to `lag`."""
    x = pd.Series(x).dropna().to_numpy(dtype=float)
    n = len(x)
    if n < lag + 2:
        return 0.0
    e = x - x.mean()
    s = float(e @ e) / n
    for k in range(1, lag + 1):
        s += 2 * (1 - k / (lag + 1)) * float(e[k:] @ e[:-k]) / n
    return float(x.mean() / math.sqrt(s / n)) if s > 0 else 0.0


def sharpe(r: pd.Series) -> float:
    return float(_metrics_sharpe(pd.Series(r).dropna(), 365)) if len(pd.Series(r).dropna()) > 1 else 0.0


def max_drawdown(r: pd.Series) -> float:
    """cap_study.max_drawdown: from the slice's own start (equity 1.0 counts as a peak)."""
    r = pd.Series(r).dropna()
    eq = (1 + r).cumprod()
    return float((1 - eq / np.maximum(eq.cummax(), 1.0)).max()) if len(r) else 0.0


def score(r: pd.Series, n_trials: Optional[int] = None) -> dict:
    r = pd.Series(r).dropna()
    n = trials.REGISTRY_TRIALS if n_trials is None else n_trials
    if not len(r):
        return {"days": 0}
    cagr = float((1 + r).prod() ** (365 / len(r)) - 1) if (1 + r).prod() > 0 else -1.0
    return {"days": int(len(r)), "from": str(r.index[0].date()), "to": str(r.index[-1].date()), "sharpe": sharpe(r),
            "annual_mean": float(r.mean() * 365), "cagr": cagr, "max_dd": max_drawdown(r), "worst_day": float(r.min()),
            "psr": float(probabilistic_sharpe(r)), "dsr": float(deflated_sharpe(r, n, FIRM_VAR_SR)), "trials": int(n)}


def _slice(s, a: Optional[pd.Timestamp] = None, b: Optional[pd.Timestamp] = None):
    m = np.ones(len(s), bool)
    if a is not None:
        m &= s.index >= a
    if b is not None:
        m &= s.index <= b
    return s[m]


# ================================================================================================ the carry, copied line for line
def universe(V: pd.DataFrame, top: int = TOP, floor: float = FLOOR) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """hl_edge.universe."""
    adv = V.fillna(0.0).rolling(30, min_periods=10).mean()
    rk = adv.rank(axis=1, ascending=False)
    return (rk <= top) & (adv >= floor), rk <= 10


def balanced(s: pd.DataFrame, min_names: int = MIN_NAMES) -> pd.DataFrame:
    """hl_edge.balanced: top third long, bottom third short, the same number each side, flat below min_names."""
    n = s.notna().sum(axis=1)
    k = (n // 3).where(n >= min_names, 0)
    up, down = s.rank(axis=1, ascending=False, method="first"), s.rank(axis=1, ascending=True, method="first")
    return (up.le(k, axis=0).astype(float) - down.le(k, axis=0).astype(float)).where(s.notna(), 0.0)


def target_weights(signal: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, top: int = TOP, floor: float = FLOOR) -> pd.DataFrame:
    """hl_shadow.carry_weights' first lines: the full target at every close (NaN rows where nothing is eligible, as there)."""
    elig, _ = universe(V, top, floor)
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (balanced(signal.where(elig)) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    return w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT


def carry_weights(signal: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, days: Tuple[int, ...] = MONDAY, top: int = TOP,
                  floor: float = FLOOR) -> pd.DataFrame:
    """hl_shadow.carry_weights (delist_exit=True): Mondays (0,) is the live book, SEVEN the seven tranches at a seventh each."""
    w = target_weights(signal, P, V, top, floor)
    w = sum(w.where(pd.Series(w.index.dayofweek == day, index=w.index), np.nan).ffill().fillna(0.0) for day in days) / len(days)
    return w.where(P.notna(), 0.0)


def scheduled(target: pd.DataFrame, P: pd.DataFrame, on: pd.Series) -> pd.DataFrame:
    """carry_timing.scheduled: the target taken on the days `on` marks, held until the next, then the forward delisting rule."""
    w = target.where(pd.Series(on.reindex(target.index).fillna(False).to_numpy(bool), index=target.index), np.nan).ffill().fillna(0.0)
    return w.where(P.notna(), 0.0)


def random_schedule(index: pd.DatetimeIndex, draw: int, seed: int = CT_SEED) -> pd.Series:
    """carry_timing.random_schedule: one rebalance a week on a weekday drawn from (seed, draw, the week's Monday) alone."""
    monday = index - pd.to_timedelta(index.dayofweek, unit="D")
    pick = {m: int(np.random.default_rng([seed, draw, m.toordinal()]).integers(7)) for m in monday.unique()}
    return pd.Series([d == pick[m] for d, m in zip(index.dayofweek, monday)], index=index)


def cost_bp_frame(V: pd.DataFrame, mode: str = "taker") -> pd.DataFrame:
    """cap_study.cost_bp (taker 4.5 + 2/6 bp); 'double' doubles it (carry_timing's stress); 'maker' is 1.5 bp flat."""
    if mode == "maker":
        return pd.DataFrame(MAKER_BP, index=V.index, columns=V.columns)
    _, large = universe(V, TOP, FLOOR)
    bp = pd.DataFrame(np.where(large.fillna(False), SLIP_LARGE_BP, SLIP_SMALL_BP), index=V.index, columns=V.columns) + PERP_TAKER_BP
    if mode == "double":
        return bp * 2.0
    if mode != "taker":
        raise ValueError(f"unknown cost mode {mode!r}")
    return bp


def sleeve_net(w: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, cost_mode: str = "taker") -> pd.Series:
    """cap_study.sleeve_net: price less Hyperliquid funding less cost on the decision row, less 6 bp on a held coin whose price stops."""
    held = w.shift(1).fillna(0.0)
    R = P.pct_change(fill_method=None).fillna(0.0)
    change = w.diff().abs().fillna(0.0)
    gone = held.ne(0) & P.isna() & P.shift(1).notna()
    return ((held * R).sum(axis=1) - (held * F.reindex_like(held).fillna(0.0)).sum(axis=1)
            - (change * cost_bp_frame(V, cost_mode).reindex_like(w) * 1e-4).sum(axis=1)
            - (held.abs().where(gone, 0.0) * DELIST_PENALTY_BP * 1e-4).sum(axis=1))


def sleeve_scale(raw: pd.Series, start: pd.Timestamp, fallback: float = SLEEVE_SCALE) -> pd.Series:
    """hl_shadow.sleeve_scale: 10 % vol on the sleeve's own causal 90-day record, the fallback until 30 days."""
    live = raw[raw.index >= start]
    rv = live.rolling(VOL_LOOKBACK, min_periods=MIN_LIVE_DAYS).std().shift(1) * math.sqrt(365)
    return (TARGET_VOL / rv.where(rv > 0)).clip(upper=SCALE_CLIP).fillna(fallback)


def vol_targeted(net: pd.Series) -> pd.Series:
    """The 1x vol-targeted sleeve: net x sleeve_scale on its own record (hl_shadow.core_score's carry part, multiplier 1, no throttle)."""
    if not len(net):
        return net
    return net * sleeve_scale(net, start=net.index[0]).reindex(net.index).fillna(SLEEVE_SCALE)


def sameday_signal(B: pd.DataFrame) -> pd.DataFrame:
    """137's same-day form: minus the 7-day Binance funding sum through day t, at t's close."""
    return -B.rolling(7, min_periods=5).sum()


def lagged_signal(B: pd.DataFrame, lag_days: int) -> pd.DataFrame:
    """lag 0: same day; lag 1: the live form (cap_study.carry_signal, hl_shadow.refresh_carry's shift(1))."""
    return sameday_signal(B).shift(int(lag_days)) if lag_days else sameday_signal(B)


def turnover_stats(w: pd.DataFrame, a: pd.Timestamp, b: pd.Timestamp) -> dict:
    t = _slice(w.diff().abs().fillna(0.0).sum(axis=1), a, b)
    if not len(t):
        return {"days": 0}
    return {"annual": float(t.mean() * 365), "peak_day": float(t.max()), "mean_day": float(t.mean()),
            "share_days_trading": float((t > 1e-12).mean()), "mean_gross": float(_slice(w.abs().sum(axis=1), a, b).mean()),
            "max_coin_weight": float(_slice(w.abs().max(axis=1), a, b).max())}


# ================================================================================================ Study 1: lag shortfall
def hourly_book(w: pd.DataFrame, X: pd.DataFrame, V: pd.DataFrame, Fh: pd.DataFrame, delay_h: int, cost_mode: str = "taker") -> pd.DataFrame:
    """The 1x sleeve on hourly prices with the fill `delay_h` hours after the decision close.

    w: daily decisions (row t decided at t's close = 00:00 UTC of t+1). X: prices at hourly instants (X[tau] is the close of the bar that ends at
    tau). V: daily dollar volume (cost tiers). Fh: Hyperliquid hourly funding by settlement hour. Day D holds w[D-2] from 00:00 to the fill at
    00:00 + d and w[D-1] from the fill to 24:00. d = 0 is sleeve_net's price and funding terms exactly; the trade is charged on the fill's day
    (sleeve_net charges it on the decision row, one day earlier). d >= 24 shifts the decisions by whole days."""
    validate_frame(w, "weights")
    validate_frame(X, "hourly prices")
    validate_frame(Fh, "hourly funding")
    if delay_h < 0:
        raise ValueError("delay_h must be >= 0")
    days, cols = w.index, w.columns
    shift_days, d = divmod(int(delay_h), 24)
    wd = w.shift(shift_days).fillna(0.0) if shift_days else w
    new, old = wd.shift(1).fillna(0.0), wd.shift(2).fillna(0.0)
    Xc = X.reindex(columns=cols)
    t0 = days
    tf = days + pd.Timedelta(hours=d)
    t1 = days + pd.Timedelta(days=1)
    X0, Xf, X1 = (Xc.reindex(t).to_numpy(float) for t in (t0, tf, t1))
    with np.errstate(divide="ignore", invalid="ignore"):
        r2 = X1 / Xf - 1.0
        r1 = Xf / X0 - 1.0 if d else np.zeros_like(r2)
    o, n = old.to_numpy(float), new.to_numpy(float)
    gaps = int(((~np.isfinite(r1)) & (o != 0)).sum() + ((~np.isfinite(r2)) & (n != 0)).sum()) if d else int(((~np.isfinite(r2)) & (n != 0)).sum())
    r1, r2 = np.where(np.isfinite(r1), r1, 0.0), np.where(np.isfinite(r2), r2, 0.0)
    price = (o * r1).sum(axis=1) + (n * r2).sum(axis=1)
    Fc = Fh.reindex(columns=cols)
    day_of = Fc.index.floor("D")
    f_all = Fc.groupby(day_of).sum(min_count=1).reindex(days).fillna(0.0).to_numpy(float)
    before = Fc[Fc.index.hour < d] if d else Fc.iloc[0:0]
    f_old = before.groupby(before.index.floor("D")).sum(min_count=1).reindex(days).fillna(0.0).to_numpy(float) if len(before) else np.zeros_like(f_all)
    funding = -(o * f_old).sum(axis=1) - (n * (f_all - f_old)).sum(axis=1)
    bp = cost_bp_frame(V, cost_mode).reindex(index=days, columns=cols).shift(1).to_numpy(float)
    trade = np.abs(n - o)
    cost = np.nansum(trade * bp * 1e-4, axis=1)
    P = X1
    gone = (n != 0) & ~np.isfinite(P) & np.isfinite(X0)
    pen = (np.abs(n) * gone * DELIST_PENALTY_BP * 1e-4).sum(axis=1)
    out = pd.DataFrame({"price": price, "funding": funding, "cost": cost, "delist": pen}, index=days)
    out["ret"] = out["price"] + out["funding"] - out["cost"] - out["delist"]
    out.attrs["gaps"] = gaps
    return out


def hourly_panel(bars: Mapping[str, pd.DataFrame], hl_rates: Mapping[str, pd.Series], bin_rates: Mapping[str, pd.Series]) -> Dict[str, object]:
    """bars: coin -> hourly close/volume by bar-open time. Returns instants X, daily P/V/B and hourly Hyperliquid funding Fh."""
    coins = sorted(c for c in bars if c in hl_rates and c in bin_rates)
    if not coins:
        raise ValueError("no coin has bars, Hyperliquid funding and Binance funding")
    C, DV = {}, {}
    for c in coins:
        b = bars[c].sort_index()
        b = b[~b.index.duplicated(keep="last")]
        C[c] = b["close"].astype(float)
        DV[c] = (b["close"] * b["volume"]).astype(float)
    close = pd.DataFrame(C).sort_index()
    grid = pd.date_range(close.index[0], close.index[-1], freq="h")
    close = close.reindex(grid)
    X = close.copy()
    X.index = close.index + pd.Timedelta(hours=1)
    days = pd.date_range(close.index[0].floor("D"), close.index[-1].floor("D"), freq="D")
    P = X.reindex(days + pd.Timedelta(days=1))
    P.index = days
    dv = pd.DataFrame(DV).reindex(grid)
    V = dv.groupby(dv.index.floor("D")).sum(min_count=1).reindex(days)
    Bd = {}
    for c in coins:
        s = bin_rates[c].sort_index()
        Bd[c] = s.groupby(s.index.floor("D")).sum()
    B = pd.DataFrame(Bd).reindex(days)
    Fd = {}
    for c in coins:
        s = hl_rates[c].copy()
        s.index = s.index.round("h")
        Fd[c] = s[~s.index.duplicated(keep="last")].sort_index()
    Fh = pd.DataFrame(Fd).reindex(columns=coins)
    Fh = Fh[(Fh.index >= grid[0]) & (Fh.index <= grid[-1] + pd.Timedelta(hours=1))]
    return {"X": X, "P": P, "V": V, "B": B, "Fh": Fh, "coins": coins, "first_bar": str(close.index[0]), "last_bar": str(close.index[-1])}


def _cell_rows(rets: Dict[Tuple[int, int], pd.Series], a: pd.Timestamp, b: pd.Timestamp) -> dict:
    base = _slice(rets[(0, 0)], a, b)
    out = {}
    for (L, d), r in rets.items():
        r = _slice(r, a, b)
        diff = (base - r).dropna()
        row = score(r)
        row["shortfall_bp_a_year_vs_sameday_0h"] = float(diff.mean() * 365 * 1e4) if len(diff) else 0.0
        row["shortfall_nw_t"] = newey_west_t(diff) if (L, d) != (0, 0) else 0.0
        out[f"L{L}_d{d}h"] = row
    return out


def _recovered(rets: Dict[Tuple[int, int], pd.Series], a: pd.Timestamp, b: pd.Timestamp, delays: Sequence[int]) -> dict:
    base = _slice(rets[(0, 0)], a, b)
    out = {}
    for d in delays:
        if (1, d) not in rets:
            continue
        diff = (base - _slice(rets[(1, d)], a, b)).dropna()
        sig = (base - _slice(rets[(1, 0)], a, b)).dropna()
        fill = (_slice(rets[(1, 0)], a, b) - _slice(rets[(1, d)], a, b)).dropna()
        out[f"home_pc_L1_{d}h"] = {"recovered_bp_a_year": float(diff.mean() * 365 * 1e4), "nw_t": newey_west_t(diff),
                                   "of_which_signal_lag_bp": float(sig.mean() * 365 * 1e4),
                                   "of_which_fill_delay_bp": float(fill.mean() * 365 * 1e4),
                                   "sharpe_sameday_0h": sharpe(base), "sharpe_home": sharpe(_slice(rets[(1, d)], a, b))}
    return out


def lag_prefix_proof(P: pd.DataFrame, V: pd.DataFrame, B: pd.DataFrame, cut: pd.Timestamp, seed: int = CT_SEED) -> dict:
    """Weights for L0 and L1, Monday and seven, recomputed with every daily input after `cut` permuted: equal up to cut, different after."""
    idx = P.index
    cut_row = int(idx.searchsorted(cut, side="right") - 1)

    def frames(p, v, b):
        out = {}
        for L in LAGS:
            s = lagged_signal(b, L).reindex(index=p.index, columns=p.columns)
            for nm, days in (("monday", MONDAY), ("seven", SEVEN)):
                out[f"L{L}/{nm}"] = carry_weights(s, p, v, days).to_numpy()
        return out
    fa = frames(P, V, B.reindex(index=idx, columns=P.columns))
    Ps, Vs = shuffle_rows_after(P, cut_row, seed), shuffle_rows_after(V, cut_row, seed + 1)
    Bs = shuffle_rows_after(B.reindex(index=idx, columns=P.columns), cut_row, seed + 2)
    fb = frames(Ps, Vs, Bs)
    ha, hb = prefix_sha256(fa, cut_row), prefix_sha256(fb, cut_row)
    full_differs = prefix_sha256(fa, len(idx) - 1) != prefix_sha256(fb, len(idx) - 1)
    return {"cut": str(idx[cut_row].date()), "prefix_sha256": ha, "prefix_sha256_shuffled": hb, "full_differs": bool(full_differs),
            "ok": bool(ha == hb and full_differs)}


def audit_carry_sameday_lag_shortfall(panel: Mapping[str, object], kind: str, start: pd.Timestamp, end: pd.Timestamp,
                                      schedules: Mapping[str, Tuple[int, ...]] = None, proof_cut: Optional[pd.Timestamp] = None) -> dict:
    """Study 1 on one panel. kind 'daily' (P, V, F, B daily; d in {0, 24}) or 'hourly' (X, P, V, B, Fh; d in DELAYS_H)."""
    schedules = schedules or {"monday": MONDAY, "seven": SEVEN}
    P, V, B = panel["P"], panel["V"], panel["B"]
    for nm, f in (("P", P), ("V", V), ("B", B)):
        validate_frame(f, nm)
    delays = (0, 24) if kind == "daily" else DELAYS_H
    res: dict = {"kind": kind, "scored": [str(start.date()), str(end.date())], "coins": int(P.shape[1]), "delays_h": list(delays)}
    for sname, days in schedules.items():
        rets: Dict[Tuple[int, int], pd.Series] = {}
        gaps: Dict[str, int] = {}
        for L in LAGS:
            w = carry_weights(lagged_signal(B, L).reindex(index=P.index, columns=P.columns), P, V, days)
            for d in delays:
                if kind == "daily":
                    wd = w.shift(d // 24).fillna(0.0) if d else w
                    rets[(L, d)] = sleeve_net(wd, P, V, panel["F"])
                else:
                    hb = hourly_book(w, panel["X"], V, panel["Fh"], d)
                    rets[(L, d)] = hb["ret"]
                    gaps[f"L{L}_d{d}h"] = int(hb.attrs.get("gaps", 0))
            res.setdefault("turnover", {})[f"{sname}/L{L}"] = turnover_stats(w, start, end)
        res[sname] = {"cells": _cell_rows(rets, start, end), "recovered": _recovered(rets, start, end, [d for d in HOME_PC_DELAYS_H if d in delays])}
        if gaps:
            res[sname]["price_gaps_coin_segments"] = gaps
    cut = proof_cut if proof_cut is not None else start + (end - start) / 2
    res["prefix_proof"] = lag_prefix_proof(P, V, B, pd.Timestamp(cut.date()))
    return res


# ================================================================================================ Phase-A coverage gate
def parse_recorder_day(f: Path) -> Tuple[pd.DataFrame, List[pd.Timestamp]]:
    """paper_ideas._parse_day, plus every distinct read time that carried a Binance prediction. A torn line is skipped."""
    rows = []
    try:
        with gzip.open(f, "rt", encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("bin_rate") is not None and r.get("bin_next_ms"):
                    h = r.get("bin_interval_h")
                    rows.append((r["read_at"], str(r["symbol"]), float(r["bin_rate"]), int(r["bin_next_ms"]), float(h) if h is not None else np.nan))
    except (EOFError, OSError):
        pass
    out = pd.DataFrame(rows, columns=PRED_COLS)
    if len(out):
        out["read_at"] = pd.to_datetime(out["read_at"], utc=True).dt.tz_localize(None)
        out["settle"] = pd.to_datetime(out["settle"], unit="ms")
    reads = sorted(set(out["read_at"])) if len(out) else []
    return out, reads


def at_settlement(pred: pd.DataFrame, max_lead_h: float = MAX_LEAD_H) -> pd.DataFrame:
    """paper_ideas.at_settlement: the last read before each (coin, settlement), only if read within max_lead_h of it."""
    if not len(pred):
        return pd.DataFrame(columns=PRED_COLS)
    p = pred[(pred["read_at"] < pred["settle"]) & (pred["settle"] - pred["read_at"] <= pd.Timedelta(hours=max_lead_h))]
    return p.sort_values("read_at").groupby(["coin", "settle"], as_index=False).last()[PRED_COLS]


def predicted_daily(settled: pd.DataFrame) -> pd.DataFrame:
    """paper_ideas.predicted_daily: day x coin sum of predicted-at-settlement rates, NaN unless every settlement of the day has one."""
    if not len(settled):
        return pd.DataFrame()
    s = settled.copy()
    s["day"] = s["settle"].dt.floor("D")
    spacing = {}
    for c, g in s.groupby("coin"):
        gaps = g["settle"].drop_duplicates().sort_values().diff().dropna() / pd.Timedelta(hours=1)
        spacing[c] = float(gaps.median()) if len(gaps) else float(BINANCE_DEFAULT_H)
    out = {}
    for (c, day), g in s.groupby(["coin", "day"]):
        h = pd.to_numeric(g["interval_h"], errors="coerce").dropna()
        h = float(h.iloc[-1]) if len(h) else spacing.get(c, float(BINANCE_DEFAULT_H))
        need = 24 / h if h > 0 and float(24 / h).is_integer() else None
        out[(day, c)] = float(g["rate"].sum()) if need is not None and len(g) == need else np.nan
    ser = pd.Series(out)
    ser.index = pd.MultiIndex.from_tuples(ser.index, names=["day", "coin"])
    return ser.unstack("coin").sort_index()


def phase_a_registered(settled_pred: pd.DataFrame, Bp: pd.DataFrame, settled: Mapping[str, pd.Series], membership: pd.DataFrame,
                       since: pd.Timestamp) -> dict:
    """paper_ideas.phase_a (audit_carry_sameday.md phase A), copied: WAITING until 28 compared days, then PASS or FAIL."""
    out: dict = {"since": str(since.date())}
    m = membership.loc[membership.index >= since]
    if len(Bp) and len(m):
        b = Bp.reindex(index=m.index, columns=m.columns)
        per_day = (b.notna() & m).sum(axis=1) / m.sum(axis=1).replace(0, np.nan)
        out["coverage"] = round(float(per_day.dropna().mean()), 4) if per_day.notna().any() else None
    else:
        out["coverage"] = None
    pairs = []
    for c, s in settled.items():
        p = settled_pred[settled_pred["coin"] == c]
        if not len(p):
            continue
        j = pd.Series(p["rate"].to_numpy(), index=p["settle"].dt.round("min")).groupby(level=0).last()
        pairs.append(pd.concat({"pred": j, "set": s.groupby(level=0).last()}, axis=1, join="inner"))
    if pairs:
        allp = pd.concat(pairs)
        out["settlements_compared"] = int(len(allp))
        out["corr"] = round(float(allp["pred"].corr(allp["set"])), 4) if len(allp) > 2 else None
        out["mae_bp"] = round(float((allp["pred"] - allp["set"]).abs().mean() * 1e4), 3) if len(allp) else None
    else:
        out.update(settlements_compared=0, corr=None, mae_bp=None)
    rhos = {}
    if settled and len(Bp):
        Sd = pd.DataFrame({c: s.groupby(s.index.floor("D")).sum() for c, s in settled.items()}).sort_index()
        last_settled = max(s.index.max() for s in settled.values()).floor("D")
        p7 = Bp.rolling(7, min_periods=7).sum()
        s7 = Sd.rolling(7, min_periods=7).sum()
        for day in m.index:
            if day > last_settled - pd.Timedelta(days=1) or day not in p7.index or day not in s7.index:
                continue
            coins = list(m.columns[m.loc[day]])
            j = pd.concat({"p": p7.loc[day].reindex(coins), "s": s7.loc[day].reindex(coins)}, axis=1).dropna()
            if len(j) >= MIN_NAMES:
                rhos[day] = float(j["p"].rank().corr(j["s"].rank()))
    out["days_compared"] = len(rhos)
    first = sorted(rhos)[:PHASE_A_DAYS]
    out["rho_min"] = round(min(rhos[d] for d in first), 4) if first else None
    if len(first) < PHASE_A_DAYS:
        out["verdict"] = "WAITING"
    else:
        ok = all(rhos[d] >= PHASE_A_RHO for d in first) and (out["coverage"] or 0.0) >= PHASE_A_COVER
        out["verdict"] = "PASS" if ok else "FAIL"
        out["decided_on"] = str(first[-1].date())
    return out


def _gaps(reads: Sequence[pd.Timestamp], max_gap: pd.Timedelta) -> List[Tuple[pd.Timestamp, pd.Timestamp]]:
    return [(a, b) for a, b in zip(reads[:-1], reads[1:]) if b - a > max_gap]


def _validate_reads(reads: Sequence) -> List[pd.Timestamp]:
    out = []
    for r in reads:
        t = pd.Timestamp(r)
        if pd.isna(t):
            raise ValueError("a read time is missing (NaT)")
        if t.tzinfo is not None:
            raise ValueError("read times must be naive UTC; a tz-aware read would mix clocks")
        out.append(t)
    for a, b in zip(out[:-1], out[1:]):
        if b < a:
            raise ValueError("read times are not sorted")
        if b == a:
            raise ValueError("duplicate read time")
    return out


def evaluate_phase_a_coverage_gate(reads: Sequence, as_of, *, Bp: Optional[pd.DataFrame] = None, membership: Optional[pd.DataFrame] = None,
                                   binance_listed: Iterable[str] = (), registered_verdict: Optional[str] = None, restart_after_gap: bool = True,
                                   window_start=None) -> dict:
    """The deterministic Phase-A coverage gate (registration, 'Phase-A coverage gate'). Pure: it reads only what it is given and nothing
    after `as_of`. Returns {'status': READY_FOR_OWNER_LIVE_SWITCH | COLLECTING | BLOCKED, 'reasons': [...], 'conditions': {...}}."""
    reasons: List[str] = []
    max_gap = pd.Timedelta(hours=int(GATE_MAX_GAP_H))
    try:
        as_of = pd.Timestamp(as_of)
        if pd.isna(as_of) or as_of.tzinfo is not None:
            raise ValueError("as_of must be a naive UTC timestamp")
        rd = [t for t in _validate_reads(reads) if t <= as_of]
        if Bp is not None and len(Bp):
            validate_frame(Bp.astype(float), "predicted daily sums")
        if membership is not None and len(membership):
            validate_frame(membership.astype(float), "membership")
        if registered_verdict not in (None, "PASS", "FAIL", "WAITING"):
            raise ValueError(f"unknown registered phase-A verdict {registered_verdict!r}")
    except (TypeError, ValueError) as e:
        return {"status": BLOCKED, "reasons": [f"invalid input: {e}"], "conditions": {}}
    if not rd:
        return {"status": BLOCKED, "reasons": ["no read carrying a Binance prediction at or before as_of"], "conditions": {}}
    all_gaps = _gaps(rd, max_gap)
    start = pd.Timestamp(window_start) if window_start is not None else rd[0]
    restarted_from = None
    if restart_after_gap:
        later = [b for a, b in all_gaps if b > start]
        if later:
            start = restarted_from = later[-1]
    win = [t for t in rd if t >= start]
    if not win:
        return {"status": COLLECTING, "reasons": ["no read in the window yet"], "conditions": {}, "window": [str(start), str(as_of)]}
    in_gaps = _gaps(win, max_gap)
    stale = as_of - win[-1]
    hours = pd.date_range(start.floor("h"), as_of.floor("h"), freq="h", inclusive="left")
    got = set(pd.DatetimeIndex(win).floor("h"))
    captured = sum(1 for h in hours if h in got)
    completeness = ratio(captured, len(hours))
    first_day = start.floor("D") if start == start.floor("D") else start.floor("D") + pd.Timedelta(days=1)
    full_days = pd.date_range(first_day, as_of.floor("D") - pd.Timedelta(days=1), freq="D") if as_of.floor("D") > first_day else pd.DatetimeIndex([])
    listed = set(binance_listed)
    shares, reg_shares = [], []
    if membership is not None and len(membership) and Bp is not None:
        for day in full_days:
            if day not in membership.index:
                continue
            mem = [c for c in membership.columns[membership.loc[day].to_numpy(bool)]]
            if not mem:
                continue
            row = Bp.loc[day] if day in Bp.index else pd.Series(dtype=float)
            have = {c for c in mem if c in row.index and pd.notna(row[c])}
            lst = [c for c in mem if c in listed]
            if lst:
                shares.append(ratio(sum(1 for c in lst if c in have), len(lst)))
            reg_shares.append(ratio(len(have), len(mem)))
    with localcontext() as ctx:
        ctx.prec = 28
        overlap = (sum(shares, Decimal(0)) / Decimal(len(shares))) if shares else None
        reg_cov = (sum(reg_shares, Decimal(0)) / Decimal(len(reg_shares))) if reg_shares else None
    c1_judged = len(hours) >= GATE_MIN_HOURS
    c1 = bool(c1_judged and completeness is not None and completeness >= GATE_COMPLETENESS)
    c2 = bool(not in_gaps and stale <= max_gap)
    c3 = bool(len(full_days) >= GATE_MIN_DAYS)
    c4_judged = overlap is not None
    c4 = bool(c4_judged and overlap >= GATE_OVERLAP)
    cond = {
        "C1_capture_completeness": {"value": completeness, "threshold": GATE_COMPLETENESS, "hours": len(hours), "captured": captured,
                                    "judged": c1_judged, "ok": c1},
        "C2_staleness": {"gaps_over_2h_in_window": len(in_gaps), "stale_hours_at_as_of": ratio(int(stale.total_seconds()), 3600),
                         "threshold_hours": GATE_MAX_GAP_H, "ok": c2},
        "C3_forward_days": {"value": len(full_days), "threshold": GATE_MIN_DAYS, "ok": c3},
        "C4_coin_universe_overlap": {"value": overlap, "threshold": GATE_OVERLAP, "days": len(shares), "judged": c4_judged, "ok": c4,
                                     "registered_all_coin_coverage": reg_cov},
        "C5_registered_phase_a": {"verdict": registered_verdict or "WAITING", "ok": registered_verdict == "PASS"},
    }
    if not c2:
        reasons.append("C2: a gap over 2 h inside the window" if in_gaps else f"C2: recorder stale, last read {win[-1]} is more than 2 h before as_of")
    if c1_judged and not c1:
        reasons.append("C1: hourly capture completeness below 0.95")
    if c4_judged and not c4:
        reasons.append("C4: coin-universe overlap below 0.90")
    if registered_verdict == "FAIL":
        reasons.append("C5: the registered phase A failed")
    if reasons:
        status = BLOCKED
    else:
        wait = []
        if not c1_judged:
            wait.append("C1: fewer than 24 hours in the window")
        if not c3:
            wait.append(f"C3: {len(full_days)} of {GATE_MIN_DAYS} forward days")
        if not c4_judged:
            wait.append("C4: no window day with a frozen list yet")
        if registered_verdict != "PASS":
            wait.append("C5: the registered phase A is WAITING (Binance's archive has not published the window's settlements)")
        status = COLLECTING if wait else READY
        reasons = wait
    return {"status": status, "reasons": reasons, "conditions": cond, "window": [str(start), str(as_of)],
            "restarted_from": str(restarted_from) if restarted_from is not None else None, "reads_in_window": len(win),
            "gaps_over_2h_full_record": [[str(a), str(b)] for a, b in all_gaps], "first_read": str(rd[0]), "last_read": str(rd[-1])}


def gate_prefix_proof(reads: Sequence[pd.Timestamp], as_of: pd.Timestamp, seed: int = CT_SEED, **kw) -> dict:
    """The gate at as_of is unchanged when reads after as_of are added in a random order: it reads nothing from the future."""
    rd = sorted(pd.Timestamp(r) for r in reads)
    base = evaluate_phase_a_coverage_gate(rd, as_of, **kw)
    rng = np.random.default_rng([seed, 11])
    extra = [as_of + pd.Timedelta(minutes=int(m)) for m in sorted(set(rng.integers(1, 60 * 24 * 10, size=50).tolist()))]
    later = [r for r in rd if r > as_of]
    mixed = sorted(set(rd + extra + later))
    other = evaluate_phase_a_coverage_gate(mixed, as_of, **kw)
    h = lambda g: hashlib.sha256(json.dumps(jsonable(g), sort_keys=True).encode()).hexdigest()
    return {"as_of": str(as_of), "prefix_sha256": h(base), "prefix_sha256_with_future_reads": h(other), "ok": h(base) == h(other)}


# ================================================================================================ Study 2: seven tranches at 1x
def cut_panel(data: Mapping[str, pd.DataFrame], end: pd.Timestamp) -> Dict[str, pd.DataFrame]:
    """cap_study.cut: every series to end, so development reads nothing from the locked dates."""
    return {k: v[v.index <= end] for k, v in data.items() if isinstance(v, pd.DataFrame)}


def _books_1x(data: Mapping[str, pd.DataFrame], w: pd.DataFrame, cost_mode: str = "taker",
              scale: Optional[pd.Series] = None) -> Dict[str, pd.Series]:
    """raw_1x (sleeve_net) and vt_1x (x the vol scale). A cost stress keeps the scale of the primary-cost record, as carry_timing's
    double-cost replay kept prep['scale'] and changed only the bp."""
    raw = sleeve_net(w, data["P"], data["V"], data["F"], cost_mode)
    if scale is None:
        return {"raw_1x": raw, "vt_1x": vol_targeted(raw)}
    return {"raw_1x": raw, "vt_1x": raw * scale.reindex(raw.index).fillna(SLEEVE_SCALE)}


def seven_tranche_measure(data: Mapping[str, pd.DataFrame], since: pd.Timestamp, end: pd.Timestamp, draws: int = CT_CONTROL_DRAWS) -> dict:
    P, V, BF = data["P"], data["V"], data["BF"]
    sig = lagged_signal(BF, 1).reindex(index=P.index, columns=P.columns)
    w = {"monday": carry_weights(sig, P, V, MONDAY), "seven": carry_weights(sig, P, V, SEVEN)}
    out: dict = {}
    books = {}
    for nm, wt in w.items():
        base = sleeve_net(wt, P, V, data["F"])
        scale = sleeve_scale(base, start=base.index[0]).reindex(base.index).fillna(SLEEVE_SCALE)
        for mode in ("taker", "double", "maker"):
            b = _books_1x(data, wt, mode, scale)
            for k, r in b.items():
                books[(nm, k, mode)] = r
        out[nm] = {k: score(_slice(books[(nm, k, "taker")], since, end)) for k in ("raw_1x", "vt_1x")}
        out[nm]["double_cost"] = {k: score(_slice(books[(nm, k, "double")], since, end)) for k in ("raw_1x", "vt_1x")}
        out[nm]["maker_1_5bp"] = {k: score(_slice(books[(nm, k, "maker")], since, end)) for k in ("raw_1x", "vt_1x")}
        out[nm]["turnover_raw"] = turnover_stats(wt, since, end)
        out[nm]["vt_scale_mean"] = float(_slice(scale, since, end).mean())
        scaled = wt.mul(scale.shift(-1).reindex(wt.index).fillna(SLEEVE_SCALE), axis=0)
        sw = _slice(scaled.abs(), since, end)
        out[nm]["vt_max_coin_weight"] = float(sw.max(axis=1).max()) if len(sw) else 0.0
        out[nm]["vt_mean_gross"] = float(sw.sum(axis=1).mean()) if len(sw) else 0.0
        out[nm]["vt_days_5pct_cap_binds"] = int((sw.max(axis=1) > 0.05).sum()) if len(sw) else 0
    tgt = target_weights(sig, P, V)
    ctrl = []
    for k in range(draws):
        wk = scheduled(tgt, P, random_schedule(P.index, k))
        ctrl.append(sharpe(_slice(_books_1x(data, wk)["vt_1x"], since, end)))
    c = np.array(ctrl, float)
    out["control_vt_1x"] = {"draws": draws, "seed": CT_SEED, "sharpes": [float(x) for x in c], "mean": float(c.mean()) if draws else None,
                            "sd": float(c.std(ddof=1)) if draws > 1 else None,
                            "monday_share_below": float((c < out["monday"]["vt_1x"]["sharpe"]).mean()) if draws else None}
    for k in ("raw_1x", "vt_1x"):
        a, b = _slice(books[("seven", k, "taker")], since, end), _slice(books[("monday", k, "taker")], since, end)
        d = (a - b).dropna()
        out.setdefault("seven_less_monday", {})[k] = {"mean_bp_a_day": float(d.mean() * 1e4) if len(d) else 0.0, "nw_t": newey_west_t(d),
                                                       "correlation": float(a.corr(b)) if len(d) > 2 else None}
    mt, st = out["monday"]["turnover_raw"], out["seven"]["turnover_raw"]
    out["turnover_reduction"] = {"annual_seven_over_monday": (st["annual"] / mt["annual"]) if mt.get("annual") else None,
                                 "peak_day_seven_over_monday": (st["peak_day"] / mt["peak_day"]) if mt.get("peak_day") else None}
    out["weights"] = w
    return out


def seven_tranche_bar(m: dict) -> dict:
    """The fixed dev bar (registration, Study 2), on vt_1x at the primary cost."""
    s, mon = m["seven"]["vt_1x"], m["monday"]["vt_1x"]
    cond = {"seven_sharpe_above_0.5": s["sharpe"] > HOLD_SHARPE, "seven_above_monday": s["sharpe"] > mon["sharpe"],
            "seven_at_or_above_control_mean": m["control_vt_1x"]["mean"] is not None and s["sharpe"] >= m["control_vt_1x"]["mean"],
            "seven_double_cost_above_0": m["seven"]["double_cost"]["vt_1x"]["sharpe"] > 0,
            "seven_max_dd_within_10pct": s["max_dd"] <= MAX_DD_BAR}
    return {"conditions": cond, "pass": bool(all(cond.values())), "dsr": s["dsr"], "dsr_trials": s["trials"], "firm_dsr_gate_met": bool(s["dsr"] > DSR_GATE)}


def seven_tranche_prefix_proof(data: Mapping[str, pd.DataFrame], cut: pd.Timestamp) -> dict:
    P = data["P"]
    out = lag_prefix_proof(P, data["V"], data["BF"], cut)
    return out


def _opened_before(marker: Path) -> bool:
    return marker.exists() and NAME in marker.read_text(encoding="utf-8").split()


def run_seven_tranche_carry_1x(data: Mapping[str, pd.DataFrame], marker: Optional[Path] = None, draws: int = CT_CONTROL_DRAWS,
                               now: Optional[pd.Timestamp] = None, open_if_passed: bool = True) -> dict:
    """Study 2. Development is NOT EVIDENCE (seen for this question) and gates a single diagnostic read of the already-opened 132 holdout."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None).floor("s")
    for k in ("P", "V", "F", "BF"):
        validate_frame(data[k], k)
    hold_start = CT_DEV_END + pd.Timedelta(days=1)
    dev_data = cut_panel(data, CT_DEV_END)
    dev = seven_tranche_measure(dev_data, CT_START, CT_DEV_END, draws)
    dev.pop("weights")
    build = {k: {"got": dev[k]["raw_1x"]["sharpe"], "expected": v, "ok": bool(abs(dev[k]["raw_1x"]["sharpe"] - v) <= BUILD_TOL)}
             for k, v in BUILD_EXPECT.items()}
    build_ok = all(b["ok"] for b in build.values())
    proof = seven_tranche_prefix_proof(dev_data, pd.Timestamp("2025-01-15"))
    bar = seven_tranche_bar(dev)
    res = {"periods": {"development": [str(CT_START.date()), str(CT_DEV_END.date())], "holdout_132": [str(hold_start.date()), str(CT_END.date())]},
           "development": {"label": "NOT EVIDENCE: 2024-02..2025-11 was looked at for this question (132's weekday table)", **dev},
           "build_check": {"ok": build_ok, "tolerance": BUILD_TOL, **build}, "prefix_proof": proof, "dev_bar": bar,
           "verdict": "FORWARD_ONLY: decided on the first 364 scored days after the owner switches the forward record on; not wired here"}
    res["holdout_status"] = "locked"
    if not (build_ok and proof["ok"]):
        res["holdout_status"] = "locked: build check or prefix proof failed"
    elif not bar["pass"]:
        res["holdout_status"] = "locked: the development bar failed"
    elif open_if_passed and marker is not None:
        if _opened_before(marker):
            res["holdout_status"] = f"refused: opened before ({marker})"
        else:
            marker.parent.mkdir(parents=True, exist_ok=True)
            with open(marker, "a", encoding="utf-8") as f:
                f.write(f"{NAME} {now.isoformat(timespec='seconds')}\n")
            hold = seven_tranche_measure(data, hold_start, CT_END, draws)
            hold.pop("weights")
            res["holdout_diagnostic"] = {"label": "DIAGNOSTIC ONLY: 132's holdout was opened 2026-11-21; this read can pass nothing", **hold,
                                         "bar_as_diagnostic": seven_tranche_bar(hold)}
            res["holdout_status"] = "read once as a diagnostic"
    return res


# ================================================================================================ Study 3: bayes_band x regime gates
def bb_wanted(raw: pd.DataFrame, length: int) -> Tuple[pd.DataFrame, pd.Series]:
    """bayes_band_audit.weights' base design before the sticky rule: (4h bars, wanted weight at each close)."""
    c = bba.BASE
    d = bv.resample(raw, c["clock"])
    post = bv.posterior(d, **bv._params(length))
    w = bba.band_position_p(post, c["up"], c["dn"]) * bba.vol_weight_p(d, pd.Timedelta("1D") / pd.Timedelta(c["clock"]), c["tv"])
    return d, w


def sticky_np(x: np.ndarray, drift: float = BB_DRIFT) -> np.ndarray:
    """bayes_v2.sticky on a finite array: re-size only on a side change or a move of more than `drift` from what is held."""
    vals = np.asarray(x, float)
    if not np.isfinite(vals).all():
        raise ValueError("sticky: non-finite wanted weight")
    out = np.empty(len(vals))
    cur = 0.0
    for i, v in enumerate(vals.tolist()):
        if ((v > 0) - (v < 0)) != ((cur > 0) - (cur < 0)) or (cur != 0 and abs(v / cur - 1) > drift):
            cur = v
        out[i] = cur
    return out


def entry_filter(w: np.ndarray, allowed: np.ndarray) -> np.ndarray:
    """G3: a new position (from flat, or the new side of a flip) only where `allowed`; exits, reductions and same-side resizes always."""
    vals = np.asarray(w, float)
    ok = np.asarray(allowed, bool)
    if len(vals) != len(ok):
        raise ValueError("entry_filter: weights and allowed differ in length")
    out = np.empty(len(vals))
    cur = 0.0
    for i, v in enumerate(vals.tolist()):
        sv, sc = (v > 0) - (v < 0), (cur > 0) - (cur < 0)
        if sv == 0:
            cur = 0.0
        elif sv == sc:
            cur = v
        else:
            cur = v if ok[i] else 0.0
        out[i] = cur
    return out


def btc_daily(root: Path) -> pd.Series:
    """regime_gate.btc_daily: BTC's UTC daily close from the 1h sources."""
    parts = [pd.read_parquet(Path(root) / p, columns=["close"])["close"] for p in BTC_SOURCES if (Path(root) / p).exists()]
    c = pd.concat(parts).sort_index()
    c = c[~c.index.duplicated(keep="last")]
    return c.resample("1D").last().dropna()


def gate_g1(close: pd.Series) -> pd.Series:
    """G1 state per day, known at that day's close: 1 above the 200-day simple mean, 0 at or below, NaN while warming, 0 if non-finite."""
    c = pd.Series(close, dtype=float)
    ma = c.rolling(MA_DAYS, min_periods=MA_DAYS).mean()
    st = pd.Series(np.where(c > ma, 1.0, 0.0), index=c.index)
    st[ma.isna()] = np.nan
    warm = ma.notna()
    st[warm & ~np.isfinite(c.to_numpy(float))] = 0.0
    return st


def gate_g2(close: pd.Series) -> pd.Series:
    """G2 multiplier per day: min(1, median / vol), BTC 30-day realised vol against the median of its last 365 values (min 180)."""
    c = pd.Series(close, dtype=float)
    vol = c.pct_change().rolling(VOL_DAYS).std()
    med = vol.rolling(VOL_MED_DAYS, min_periods=VOL_MED_MIN).median()
    with np.errstate(divide="ignore", invalid="ignore"):
        k = np.minimum(1.0, med / vol)
    k = pd.Series(k, index=c.index)
    warm = med.notna()
    k[~warm] = np.nan
    k[warm & ~np.isfinite(k.to_numpy(float))] = 0.0
    return k.clip(lower=0.0)


def gate_at_decisions(state: pd.Series, bar_index: pd.DatetimeIndex, clock: str = "4h") -> np.ndarray:
    """The daily state that is known at each 4h decision (the bar's close): the state of the last completed UTC day. NaN (warming) -> 1."""
    t = bar_index + pd.Timedelta(clock)
    day = t.floor("D") - pd.Timedelta(days=1)
    v = state.reindex(day).to_numpy(float)
    return np.where(np.isnan(v), 1.0, v)


def rotate_state(state: pd.Series, draw: int, gate_no: int, seed: int = GATE_SEED) -> pd.Series:
    """Control: the warm part of a gate series rotated in time by an offset of at least MIN_ROTATE_DAYS days."""
    s = state.copy()
    warm = s.notna().to_numpy()
    v = s.to_numpy(float)[warm]
    n = len(v)
    if n <= 2 * MIN_ROTATE_DAYS:
        return s
    off = int(np.random.default_rng([seed, gate_no, draw]).integers(MIN_ROTATE_DAYS, n - MIN_ROTATE_DAYS + 1))
    s.iloc[np.flatnonzero(warm)] = np.roll(v, off)
    return s


def slot_daily(index: pd.DatetimeIndex, opens: np.ndarray, w: np.ndarray, rate: Optional[pd.Series], days: pd.DatetimeIndex) -> np.ndarray:
    """bayes_band_audit.components summed for the book, in numpy: rows gross, turnover, funding per day of `days`."""
    held = np.concatenate([[0.0], np.asarray(w, float)[:-1]])
    o = np.asarray(opens, float)
    ret = np.append(o[1:] / o[:-1] - 1.0, 0.0)
    ret = np.where(np.isfinite(ret), ret, 0.0)
    gross = held * ret
    turn = np.abs(np.diff(np.concatenate([[0.0], held])))
    out = np.zeros((3, len(days)))
    d0 = days[0].value
    pos = ((index.floor("D").asi8 - d0) // 86_400_000_000_000).astype(np.int64)
    ok = (pos >= 0) & (pos < len(days))
    np.add.at(out[0], pos[ok], gross[ok])
    np.add.at(out[1], pos[ok], turn[ok])
    if rate is not None and len(rate):
        r = rate[(rate.index >= index[0]) & (rate.index <= index[-1])]
        if len(r):
            tt = (r.index - pd.Timedelta(milliseconds=1)).asi8
            j = np.searchsorted(index.asi8, tt, side="right") - 1
            at = np.where(j >= 0, held[np.clip(j, 0, None)], 0.0)
            f = -at * r.to_numpy(float)
            fp = ((r.index.floor("D").asi8 - d0) // 86_400_000_000_000).astype(np.int64)
            fok = (fp >= 0) & (fp < len(days))
            np.add.at(out[2], fp[fok], f[fok])
    return out


def bb_funding(root: Path, coin: str) -> pd.Series:
    """bayes_v2.funding under `root`: data/funding_early/<coin>.parquet then data/funding/binance_<coin>USDT*.parquet."""
    root = Path(root)
    parts = [pd.read_parquet(f)["rate"] for f in sorted((root / "data/funding_early").glob(f"{coin}.parquet"))]
    parts += [pd.read_parquet(f)["rate"] for f in sorted((root / "data/funding").glob(f"binance_{coin}USDT*.parquet"))]
    if not parts:
        return pd.Series(dtype=float)
    s = pd.concat(parts).sort_index()
    s.index = s.index.floor("s")
    return s[~s.index.duplicated(keep="last")]


def bb_load_period(root: Path, period: str) -> Tuple[Dict[str, pd.DataFrame], Optional[pd.Timestamp]]:
    """bayes_band_audit._load_coin for every coin of a period, under `root`."""
    rel, warm = BB_PERIODS[period]
    folder = Path(root) / rel
    out = {}
    for f in sorted(folder.glob("*.parquet")):
        d = pd.read_parquet(f)
        if warm is not None:
            src, a, start = warm
            p = Path(root) / src / f.name
            if p.exists():
                pre = pd.read_parquet(p)
                d = pd.concat([pre[(pre.index >= a) & (pre.index < start)], d])
        out[f.stem] = d
    return out, (warm[2] if warm is not None else None)


def bb_prepare(bars: Mapping[str, pd.DataFrame], rates: Mapping[str, pd.Series], start: Optional[pd.Timestamp]) -> dict:
    """Every (coin, length) slot's 4h bars and wanted weight, and the period's scored days (bayes_band_audit.books' day range)."""
    slots = []
    lo, hi = [], []
    for coin, raw in bars.items():
        validate_frame(raw[["open", "high", "low", "close", "volume"]], f"bars {coin}")
        lo.append(raw.index.min())
        hi.append(raw.index.max())
        for n in BB_LENGTHS:
            d, w = bb_wanted(raw, n)
            slots.append({"coin": coin, "length": n, "index": d.index, "open": d["open"].to_numpy(float), "wanted": w.to_numpy(float),
                          "rate": rates.get(coin)})
    first = start if start is not None else min(lo)
    days = pd.date_range(first.floor("D"), max(hi).floor("D"), freq="D")
    return {"slots": slots, "days": days, "n_slots": len(slots)}


def bb_book(prep: dict, transform: Optional[Callable[[dict], np.ndarray]] = None) -> np.ndarray:
    """The book's daily gross, turnover and funding (3 x days): the mean over slots of each slot's components."""
    acc = np.zeros((3, len(prep["days"])))
    for s in prep["slots"]:
        w = transform(s) if transform is not None else sticky_np(s["wanted"])
        acc += slot_daily(s["index"], s["open"], w, s["rate"], prep["days"])
    return acc / max(prep["n_slots"], 1)


def bb_net(parts: np.ndarray, days: pd.DatetimeIndex, side_bp: float = BB_SIDE_BP) -> pd.Series:
    return pd.Series(parts[0] - parts[1] * side_bp * 1e-4 + parts[2], index=days)


def g_transform(kind: str, state: Optional[pd.Series] = None, hours: Tuple[int, ...] = US_FILL_HOURS) -> Callable[[dict], np.ndarray]:
    """base | g1 | g2 (state: the daily gate series) | g3 (hours: the allowed fill hours)."""
    def f(s: dict) -> np.ndarray:
        if kind == "base":
            return sticky_np(s["wanted"])
        if kind in ("g1", "g2"):
            k = gate_at_decisions(state, s["index"])
            return sticky_np(s["wanted"] * k)
        if kind == "g3":
            allowed = np.isin((s["index"] + pd.Timedelta("4h")).hour, hours)
            return entry_filter(sticky_np(s["wanted"]), allowed)
        raise ValueError(f"unknown gate kind {kind!r}")
    return f


def _stitched(nets: Mapping[str, pd.Series]) -> Dict[str, pd.Series]:
    dev = pd.concat([_slice(nets["test"], BB_DEV[0], pd.Timestamp("2023-12-31")), _slice(nets["build"], pd.Timestamp("2024-01-01"), BB_DEV[1])])
    return {"dev_2020_2024": dev, "check_2025": _slice(nets["build"], *BB_CHECK), "seen_2026": _slice(nets["y2026"], *BB_SEEN),
            "fresh_2020_2023": nets["fresh"]}


def _years(nets: Mapping[str, pd.Series]) -> Dict[str, float]:
    whole = pd.concat([_slice(nets["test"], None, pd.Timestamp("2023-12-31")), _slice(nets["build"], pd.Timestamp("2024-01-01"), None),
                       _slice(nets["y2026"], pd.Timestamp("2026-01-01"), None)])
    return {str(y): sharpe(g) for y, g in whole.groupby(whole.index.year)}


def bb_prefix_proof(bars: Mapping[str, pd.DataFrame], btc: pd.Series, cut: pd.Timestamp, coins: Optional[Sequence[str]] = None,
                    seed: int = GATE_SEED) -> dict:
    """Every gated weight (base, G1, G2, G3) up to the 4h bar ending at `cut` is unchanged when every 1h bar (and BTC day) after it is
    permuted. `cut` must be the last hour of a 4h bin (03:00, 07:00, ...)."""
    if (cut.hour + 1) % 4:
        raise ValueError("cut must be the last hour of a 4h bin")
    coins = list(coins or bars)
    last_bin = cut - pd.Timedelta(hours=3)

    def frames(bs: Mapping[str, pd.DataFrame], b: pd.Series) -> Dict[str, np.ndarray]:
        g1, g2 = gate_g1(b), gate_g2(b)
        out = {}
        for c in coins:
            for n in BB_LENGTHS:
                d, w = bb_wanted(bs[c], n)
                s = {"index": d.index, "wanted": w.to_numpy(float)}
                keep = d.index <= last_bin
                for nm, tf in (("base", g_transform("base")), ("g1", g_transform("g1", g1)), ("g2", g_transform("g2", g2)), ("g3", g_transform("g3"))):
                    out[f"{c}/{n}/{nm}"] = tf(s)[keep]
        return out

    def full(bs):
        out = {}
        for c in coins:
            d, w = bb_wanted(bs[c], BB_LENGTHS[0])
            out[c] = g_transform("base")({"index": d.index, "wanted": w.to_numpy(float)})
        return out
    sh = {}
    for i, c in enumerate(coins):
        raw = bars[c]
        row = int(raw.index.searchsorted(cut, side="right") - 1)
        sh[c] = shuffle_rows_after(raw, row, seed + i)
    bday = btc.index.searchsorted(cut.floor("D"), side="left")
    btc_s = btc.copy()
    if bday + 1 < len(btc):
        perm = bday + 1 + np.random.default_rng([seed, 99]).permutation(len(btc) - bday - 1)
        btc_s.iloc[bday + 1:] = btc.to_numpy()[perm]
    fa, fb = frames(bars, btc), frames(sh, btc_s)
    ha = hashlib.sha256(b"".join(k.encode() + _norm_bytes(v) for k, v in sorted(fa.items()))).hexdigest()
    hb = hashlib.sha256(b"".join(k.encode() + _norm_bytes(v) for k, v in sorted(fb.items()))).hexdigest()
    xa, xb = full(bars), full(sh)
    differs = any(len(xa[c]) != len(xb[c]) or not np.array_equal(xa[c], xb[c]) for c in coins)
    return {"cut": str(cut), "coins": coins, "prefix_sha256": ha, "prefix_sha256_shuffled": hb, "full_differs": bool(differs),
            "ok": bool(ha == hb and differs)}


def bayes_band_gate_bar(gated: Mapping[str, pd.Series], base: Mapping[str, pd.Series], control_p95: Optional[float], ranks_first: Optional[bool],
                        dev_double: pd.Series) -> dict:
    g, b = gated["dev_2020_2024"], base["dev_2020_2024"]
    cond = {"dev_sharpe_above_ungated": sharpe(g) > sharpe(b),
            "dev_max_dd_no_deeper_than_ungated": max_drawdown(g) <= max_drawdown(b),
            "check_2025_sharpe_above_0_and_ungated": sharpe(gated["check_2025"]) > 0 and sharpe(gated["check_2025"]) > sharpe(base["check_2025"]),
            "dev_double_cost_above_0": sharpe(dev_double) > 0}
    if ranks_first is not None:
        cond["control_us_pair_ranks_first_of_15"] = bool(ranks_first)
    else:
        cond["control_dev_sharpe_above_p95"] = control_p95 is not None and sharpe(g) > control_p95
    return {"conditions": cond, "pass": bool(all(cond.values()))}


def run_bayes_band_regime_coupling(root: Path, draws: int = GATE_DRAWS, periods: Mapping[str, Tuple[Dict[str, pd.DataFrame], Optional[pd.Timestamp]]] = None,
                                   btc: Optional[pd.Series] = None, proof_cut: pd.Timestamp = pd.Timestamp("2022-01-01 03:00")) -> dict:
    """Study 3. `periods` and `btc` may be given (tests); otherwise they are read under `root`."""
    if periods is None:
        periods = {p: bb_load_period(root, p) for p in BB_PERIODS}
    if btc is None:
        btc = btc_daily(root)
    preps = {}
    for p, (bars, start) in periods.items():
        rates = {c: bb_funding(root, c) for c in bars} if root is not None else {}
        preps[p] = bb_prepare(bars, rates, start)
    g1, g2 = gate_g1(btc), gate_g2(btc)
    configs = {"base": g_transform("base"), "g1_btc_ma200": g_transform("g1", g1), "g2_vol_throttle": g_transform("g2", g2),
               "g3_s3_us_entry": g_transform("g3")}
    parts = {nm: {p: bb_book(prep, tf) for p, prep in preps.items()} for nm, tf in configs.items()}
    nets = {nm: {p: bb_net(v, preps[p]["days"]) for p, v in pp.items()} for nm, pp in parts.items()}
    stitched = {nm: _stitched(v) for nm, v in nets.items()}
    res: dict = {"design": {k: v for k, v in bba.BASE.items()}, "lengths": list(BB_LENGTHS), "side_bp": BB_SIDE_BP,
                 "slots": {p: prep["n_slots"] for p, prep in preps.items()},
                 "gate_on_share": {"g1_on_share_warm_days": float(g1.dropna().mean()) if g1.notna().any() else None,
                                   "g2_mean_multiplier_warm_days": float(g2.dropna().mean()) if g2.notna().any() else None}}
    res["build_check"] = {p: {"got": sharpe(nets["base"][p]), "expected": v, "ok": bool(abs(sharpe(nets["base"][p]) - v) <= BB_REPRO_TOL)}
                          for p, v in BB_REPRO.items() if p in nets["base"]}
    res["build_check_ok"] = all(x["ok"] for x in res["build_check"].values())
    res["books"] = {nm: {k: score(v) for k, v in st.items()} for nm, st in stitched.items()}
    res["years"] = {nm: _years(v) for nm, v in nets.items()}
    dev_preps = {p: preps[p] for p in ("test", "build")}
    controls = {}
    for gate_no, (nm, st) in enumerate((("g1_btc_ma200", g1), ("g2_vol_throttle", g2)), start=1):
        sh = []
        for k in range(draws):
            rs = rotate_state(st, k, gate_no)
            tf = g_transform("g1" if gate_no == 1 else "g2", rs)
            nn = {p: bb_net(bb_book(prep, tf), prep["days"]) for p, prep in dev_preps.items()}
            dev = pd.concat([_slice(nn["test"], BB_DEV[0], pd.Timestamp("2023-12-31")), _slice(nn["build"], pd.Timestamp("2024-01-01"), BB_DEV[1])])
            sh.append(sharpe(dev))
        c = np.array(sh, float)
        controls[nm] = {"draws": draws, "seed": GATE_SEED, "mean": float(c.mean()) if draws else None, "p95": float(np.percentile(c, 95)) if draws else None,
                        "sharpes": [float(x) for x in c]}
    pairs = {}
    for hp in combinations(FILL_HOURS, 2):
        tf = g_transform("g3", hours=hp)
        nn = {p: bb_net(bb_book(prep, tf), prep["days"]) for p, prep in dev_preps.items()}
        dev = pd.concat([_slice(nn["test"], BB_DEV[0], pd.Timestamp("2023-12-31")), _slice(nn["build"], pd.Timestamp("2024-01-01"), BB_DEV[1])])
        pairs[f"{hp[0]:02d}+{hp[1]:02d}"] = sharpe(dev)
    us = f"{US_FILL_HOURS[0]:02d}+{US_FILL_HOURS[1]:02d}"
    ranks_first = all(pairs[us] > v for k, v in pairs.items() if k != us)
    controls["g3_s3_us_entry"] = {"pairs_dev_sharpe": pairs, "us_pair": us, "us_rank": int(1 + sum(1 for k, v in pairs.items() if k != us and v >= pairs[us])),
                                  "ranks_first": bool(ranks_first)}
    res["controls"] = controls
    res["bars"] = {}
    for nm in ("g1_btc_ma200", "g2_vol_throttle", "g3_s3_us_entry"):
        dd = {p: bb_net(v, preps[p]["days"], side_bp=2 * BB_SIDE_BP) for p, v in parts[nm].items()}
        dev_double = _stitched(dd)["dev_2020_2024"]
        res["bars"][nm] = bayes_band_gate_bar(stitched[nm], stitched["base"], controls[nm].get("p95"),
                                              controls[nm]["ranks_first"] if nm == "g3_s3_us_entry" else None, dev_double)
        res["bars"][nm]["dsr_dev"] = float(deflated_sharpe(stitched[nm]["dev_2020_2024"], trials.REGISTRY_TRIALS, FIRM_VAR_SR))
    test_bars = periods["test"][0]
    if proof_cut is not None and len(test_bars):
        res["prefix_proof"] = bb_prefix_proof(test_bars, btc, proof_cut)
    return res


# ================================================================================================ real-data loaders (local files only)
def load_cap_panel(root: Path, end: pd.Timestamp = CT_END) -> Dict[str, pd.DataFrame]:
    """cap_study.load_history without the bars: hl_search3.extended_panel (Hyperliquid daily close, volume and funding: the bulk stats to their
    last day, then data/hl/d1 candles and data/hl/funding_recent) and hl_edge.binance_funding (data/universe), copied, under `root`."""
    hl = Path(root) / "data/hl"

    def pivot(name: str, value: str) -> pd.DataFrame:
        d = pd.read_parquet(hl / "stats" / f"{name}.parquet")
        d["time"] = pd.to_datetime(d["time"])
        return d.pivot_table(index="time", columns="coin", values=value, aggfunc="last").sort_index()
    Vb = pivot("daily_usd_volume_by_coin", "daily_usd_volume")
    Fb = pivot("funding_rate", "sum_funding") / 365
    closes, candle_c, candle_v = {}, {}, {}
    for p in sorted((hl / "d1").glob("*.parquet")):
        if "@" in p.stem or "/" in p.stem:
            continue
        k = pd.read_parquet(p)
        candle_c[p.stem], candle_v[p.stem] = k["c"], k["v"] * k["c"]
        if p.stem in Vb.columns:
            closes[p.stem] = k["c"]
    Pn = pd.concat(closes, axis=1).sort_index()
    cols_n = sorted(set(Pn.columns) & set(Vb.columns))
    idx_n = Vb.index
    Pb, Vb, Fb = Pn.reindex(index=idx_n, columns=cols_n), Vb.reindex(index=idx_n, columns=cols_n), Fb.reindex(index=idx_n, columns=cols_n)
    Pb = Pb.where((Vb.fillna(0) > 0).cummax())
    idx = pd.date_range(Pb.index[0], end, freq="D")
    cols = sorted(set(Pb.columns) | set(candle_c))
    P = pd.concat(candle_c, axis=1).reindex(index=idx, columns=cols)
    V = pd.concat(candle_v, axis=1).reindex(index=idx, columns=cols)
    a = Vb.reindex(columns=cols).loc[Pb.index[-1] - pd.Timedelta(days=SEAM_DAYS - 1):Pb.index[-1]]
    b = V.reindex(index=a.index, columns=a.columns)
    rr = pd.Series((a.where(a > 0) / b.where(b > 0)).to_numpy().ravel()).dropna()
    seam = float(np.clip(rr.median(), *SEAM_CLIP)) if len(rr) else 1.0
    V = V * seam
    P.loc[:Pb.index[-1]] = Pb.reindex(columns=cols)
    V.loc[:Pb.index[-1]] = Vb.reindex(columns=cols)
    fr = {}
    for f in sorted((hl / "funding_recent").glob("*.parquet")):
        r = pd.read_parquet(f)["rate"]
        fr[f.stem] = r.groupby(r.index.floor("D")).sum()
    F = pd.concat(fr, axis=1).reindex(index=idx, columns=cols)
    F.loc[:Pb.index[-1]] = Fb.reindex(columns=cols)
    bf = {}
    for c in cols:
        name = f"1000{c[1:]}USDT" if c.startswith("k") else f"{c}USDT"
        p = Path(root) / "data/universe" / f"{name}.parquet"
        if p.exists():
            bf[c] = pd.read_parquet(p)["funding"]
    BF = (pd.concat(bf, axis=1).reindex(idx) if bf else pd.DataFrame(index=idx)).reindex(columns=cols)
    return {"P": P, "V": V, "F": F, "BF": BF, "seam_scale": seam}


def _binance_rates(root: Path, coin: str) -> Optional[pd.Series]:
    name = f"1000{coin[1:]}USDT" if coin.startswith("k") else f"{coin}USDT"
    parts = [pd.read_parquet(f)["rate"] for f in sorted((Path(root) / "data/funding").glob(f"binance_{name}*.parquet"))]
    if not parts:
        return None
    s = pd.concat(parts).sort_index()
    return s[~s.index.duplicated(keep="last")]


def load_hl_native_panel(root: Path) -> Dict[str, object]:
    """Study 1 panel 2: data/live_hl Hyperliquid 1h closes/volume and hourly funding, Binance funding signal from data/funding."""
    lh = Path(root) / "data/live_hl"
    bars, hl, bn = {}, {}, {}
    for f in sorted(lh.glob("*_1h.parquet")):
        c = f.name[:-len("_1h.parquet")]
        fp = lh / f"{c}_funding.parquet"
        b = _binance_rates(root, c)
        if not fp.exists() or b is None:
            continue
        bars[c] = pd.read_parquet(f)[["close", "volume"]]
        hl[c] = pd.read_parquet(fp)["rate"]
        bn[c] = b
    return hourly_panel(bars, hl, bn)


def load_binance_long_panel(root: Path) -> Dict[str, object]:
    """Study 1 panel 3: Binance 1h (data/lab/build then data/lab/y2026_ext) for coins in both folders and in data/funding; Hyperliquid
    funding from data/funding/hyperliquid_<COIN>.parquet; Binance funding signal from data/funding/binance_*."""
    a, b = Path(root) / "data/lab/build", Path(root) / "data/lab/y2026_ext"
    bars, hl, bn = {}, {}, {}
    for f in sorted(a.glob("*.parquet")):
        c = f.stem
        g = b / f.name
        hf = Path(root) / "data/funding" / f"hyperliquid_{c}.parquet"
        br = _binance_rates(root, c)
        if not g.exists() or not hf.exists() or br is None:
            continue
        x = pd.concat([pd.read_parquet(f)[["close", "volume"]], pd.read_parquet(g)[["close", "volume"]]]).sort_index()
        bars[c] = x[~x.index.duplicated(keep="last")]
        hl[c] = pd.read_parquet(hf)["rate"]
        bn[c] = br
    return hourly_panel(bars, hl, bn)


def load_gate_inputs(root: Path, as_of: pd.Timestamp) -> dict:
    """The recorder's Hyperliquid files, the frozen carry lists and Binance's settled archive (data/funding_raw)."""
    root = Path(root)
    preds, reads = [], []
    for f in sorted((root / "data/venues/funding/hyperliquid").glob("????-??-??.jsonl.gz")):
        p, r = parse_recorder_day(f)
        if len(p):
            preds.append(p)
        reads.extend(r)
    pred = pd.concat(preds, ignore_index=True) if preds else pd.DataFrame(columns=PRED_COLS)
    pred = pred[pred["read_at"] <= as_of] if len(pred) else pred
    reads = sorted(set(t for t in reads if t <= as_of))
    settled_pred = at_settlement(pred)
    Bp = predicted_daily(settled_pred)
    days = pd.date_range(reads[0].floor("D"), as_of.floor("D"), freq="D") if reads else pd.DatetimeIndex([])
    lists: Dict[pd.Timestamp, List[str]] = {}
    for day in days:
        p = root / "data/hl/live/carry_universes" / f"{day:%Y-%m-%d}.json"
        if p.exists():
            try:
                lists[day] = list(json.loads(p.read_text(encoding="utf-8")).get("coins") or [])
            except (OSError, ValueError):
                continue
    coins = sorted(set(c for v in lists.values() for c in v) | set(Bp.columns if len(Bp) else []))
    membership = pd.DataFrame(False, index=days, columns=coins)
    for day, v in lists.items():
        membership.loc[day, [c for c in v if c in membership.columns]] = True
    raw = root / "data/funding_raw"
    sym = lambda c: f"1000{c[1:]}USDT" if c.startswith("k") else f"{c}USDT"
    listed = {c for c in coins if (raw / f"{sym(c)}.parquet").exists()}
    settled = {}
    for c in sorted(listed):
        f = pd.read_parquet(raw / f"{sym(c)}.parquet")
        if len(f):
            settled[c] = pd.Series(f["rate"].astype(float).to_numpy(), index=pd.to_datetime(f["t"]).dt.round("min"))
    reg = phase_a_registered(settled_pred, Bp, settled, membership, reads[0].floor("D")) if reads else {"verdict": "WAITING"}
    last_settled = max((s.index.max() for s in settled.values()), default=None)
    return {"reads": reads, "Bp": Bp, "membership": membership, "listed": listed, "registered": reg,
            "settled_archive_last": str(last_settled) if last_settled is not None else None, "prediction_rows": int(len(pred)),
            "list_days": len(lists)}


# ================================================================================================ CLI
def _strip(obj):
    """Drop DataFrames (weights) from a result before it is written."""
    if isinstance(obj, dict):
        return {k: _strip(v) for k, v in obj.items() if not isinstance(v, (pd.DataFrame, pd.Series))}
    if isinstance(obj, list):
        return [_strip(v) for v in obj]
    return obj


def run_local(root: Path, as_of: Optional[pd.Timestamp] = None, only: Sequence[str] = ("s1", "gate", "s2", "s3"), draws_s3: int = GATE_DRAWS,
              marker: Optional[Path] = None, log: Callable[[str], None] = print) -> dict:
    root = Path(root)
    as_of = as_of if as_of is not None else pd.Timestamp.now(tz="UTC").tz_localize(None).floor("s")
    res: dict = {"study": NAME, "schema": SCHEMA, "registration": REGISTRATION, "paper_shadow_only": PAPER_SHADOW_ONLY,
                 "live_order_capable": LIVE_ORDER_CAPABLE, "trials_now": trials.REGISTRY_TRIALS, "as_of": str(as_of)}
    cap = None
    if "s1" in only or "s2" in only:
        log("loading cap_study's panel (data/hl, data/universe) ...")
        cap = load_cap_panel(root)
        res["cap_panel"] = {"days": int(len(cap["P"])), "coins": int(cap["P"].shape[1]), "first": str(cap["P"].index[0].date()),
                            "last": str(cap["P"].index[-1].date()), "seam_scale": cap["seam_scale"]}
    if "s1" in only:
        s1 = {}
        log("study 1: daily_top50 ...")
        s1["daily_top50"] = audit_carry_sameday_lag_shortfall({"P": cap["P"], "V": cap["V"], "F": cap["F"], "B": cap["BF"]}, "daily", S1_START, S1_END)
        log("study 1: hl_native_1h ...")
        hn = load_hl_native_panel(root)
        s1["hl_native_1h"] = {"coins_list": hn["coins"], "bars": [hn["first_bar"], hn["last_bar"]],
                              **audit_carry_sameday_lag_shortfall(hn, "hourly", HL_NATIVE_START, S1_END)}
        log("study 1: binance_1h_long ...")
        bl = load_binance_long_panel(root)
        s1["binance_1h_long"] = {"coins_list": bl["coins"], "bars": [bl["first_bar"], bl["last_bar"]],
                                 **audit_carry_sameday_lag_shortfall(bl, "hourly", S1_START, S1_END)}
        res["study1_lag_shortfall"] = s1
    if "gate" in only:
        log("phase-A coverage gate ...")
        gi = load_gate_inputs(root, as_of)
        kw = dict(Bp=gi["Bp"], membership=gi["membership"], binance_listed=gi["listed"], registered_verdict=gi["registered"].get("verdict"))
        g = {"inputs": {"reads": len(gi["reads"]), "prediction_rows": gi["prediction_rows"], "list_days": gi["list_days"],
                        "binance_listed_coins": len(gi["listed"]), "settled_archive_last": gi["settled_archive_last"]},
             "registered_phase_a": gi["registered"],
             "gate": evaluate_phase_a_coverage_gate(gi["reads"], as_of, restart_after_gap=True, **kw),
             "gate_full_record_no_restart": evaluate_phase_a_coverage_gate(gi["reads"], as_of, restart_after_gap=False, **kw)}
        if gi["reads"]:
            g["prefix_proof"] = gate_prefix_proof(gi["reads"], as_of, **kw)
        res["phase_a_gate"] = g
    if "s2" in only:
        log("study 2: seven tranches at 1x ...")
        mk = marker if marker is not None else root / "reports" / OPENED_NAME
        res["study2_seven_tranche_1x"] = run_seven_tranche_carry_1x(cap, marker=mk, now=as_of)
    if "s3" in only:
        log("study 3: bayes_band x regime gates ...")
        res["study3_bayes_band_regime"] = run_bayes_band_regime_coupling(root, draws=draws_s3)
    res = _strip(res)
    res["snapshot_sha256"] = snapshot_sha256(res)
    return res


def _summary(res: dict) -> List[str]:
    out = [f"{NAME}  as_of {res['as_of']}  trials {res['trials_now']}  snapshot {res['snapshot_sha256'][:16]}"]
    s1 = res.get("study1_lag_shortfall")
    if s1:
        for pn, p in s1.items():
            out.append(f"S1 {pn}: proof {'ok' if p['prefix_proof']['ok'] else 'FAILED'}")
            for k, v in p["monday"]["recovered"].items():
                out.append(f"   monday {k}: recovered {v['recovered_bp_a_year']:.0f} bp/yr (t {v['nw_t']:.2f}; lag {v['of_which_signal_lag_bp']:.0f}, "
                           f"fill {v['of_which_fill_delay_bp']:.0f}); SR {v['sharpe_sameday_0h']:.2f} vs {v['sharpe_home']:.2f}")
    g = res.get("phase_a_gate")
    if g:
        out.append(f"GATE {g['gate']['status']}: " + "; ".join(g["gate"]["reasons"]))
        out.append(f"   full record without restart: {g['gate_full_record_no_restart']['status']}; registered phase A {g['registered_phase_a'].get('verdict')}")
    s2 = res.get("study2_seven_tranche_1x")
    if s2:
        d = s2["development"]
        out.append(f"S2 build {'ok' if s2['build_check']['ok'] else 'FAILED'} (monday {s2['build_check']['monday']['got']:.3f}, seven {s2['build_check']['seven']['got']:.3f}); "
                   f"proof {'ok' if s2['prefix_proof']['ok'] else 'FAILED'}")
        for nm in ("monday", "seven"):
            v = d[nm]["vt_1x"]
            out.append(f"   dev vt_1x {nm}: SR {v['sharpe']:.2f} ann {v['annual_mean']:.1%} maxDD {v['max_dd']:.1%}; raw SR {d[nm]['raw_1x']['sharpe']:.2f}")
        out.append(f"   dev bar {'PASS' if s2['dev_bar']['pass'] else 'FAIL'}: " + ", ".join(f"{k} {'y' if ok else 'n'}" for k, ok in s2["dev_bar"]["conditions"].items()))
        out.append(f"   holdout: {s2['holdout_status']}")
    s3 = res.get("study3_bayes_band_regime")
    if s3:
        out.append(f"S3 build {'ok' if s3['build_check_ok'] else 'FAILED'}; proof {'ok' if s3.get('prefix_proof', {}).get('ok') else 'FAILED'}")
        for nm, b in s3["books"].items():
            out.append(f"   {nm}: dev SR {b['dev_2020_2024']['sharpe']:.2f} DD {b['dev_2020_2024']['max_dd']:.1%}; 2025 SR {b['check_2025']['sharpe']:.2f}; "
                       f"2026 {b['seen_2026']['sharpe']:.2f}")
        for nm, b in s3["bars"].items():
            out.append(f"   {nm}: {'PASS' if b['pass'] else 'FAIL'} " + ", ".join(f"{k} {'y' if ok else 'n'}" for k, ok in b["conditions"].items()))
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--run-local-data", action="store_true", help="run the studies on the real local data under --root")
    ap.add_argument("--root", default=None, help="the APEX checkout whose data/ to read (default: the current directory)")
    ap.add_argument("--out", default="reports/carry_sameday_and_glide_study.json", help="the JSON report (relative to the current directory)")
    ap.add_argument("--as-of", default=None, help="naive UTC time the gate is judged at (default: now)")
    ap.add_argument("--only", default="s1,gate,s2,s3")
    ap.add_argument("--draws", type=int, default=GATE_DRAWS)
    a = ap.parse_args(argv)
    if not a.run_local_data:
        ap.print_help()
        return 2
    out = Path(a.out).resolve()
    root = Path(a.root).resolve() if a.root else Path.cwd()
    as_of = pd.Timestamp(a.as_of) if a.as_of else None
    res = run_local(root, as_of=as_of, only=tuple(x.strip() for x in a.only.split(",") if x.strip()), draws_s3=a.draws)
    res["ran"] = pd.Timestamp.now(tz="UTC").tz_localize(None).isoformat(timespec="seconds")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(jsonable(res), indent=1, sort_keys=True), encoding="utf-8")
    for line in _summary(res):
        print(line, flush=True)
    print(f"written {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
