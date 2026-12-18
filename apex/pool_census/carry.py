"""R6 `hl_spot_perp_carry_ext`: long HL spot + short HL perp on pairs the carry book's CC_HL does not hold
(docs/pending/extraction_pool_census_2026_12.md R6, fixed before running).

Why. Longs pay shorts on Hyperliquid: about $0.9M a day on the main dex at current open interest, with most coin-hours at the
0.00125 %/h floor (census 2026-12-09). A short perp is paid that stream only if it is hedged. Binance spot hedges majors (CC_BX). Some
perps can be hedged only on Hyperliquid's own spot book: XMR (HXMR; not on Binance spot), ZEC (UZEC), gold (XAUT0 against the xyz
GOLD perp) and NVIDIA (NVDAX, a wrapped xStock, against the xyz NVDA perp). On a unified account both legs sit on one USDC balance
(GROUND_TRUTH 1.1).

Math spec
  Per pair, per UTC day D (held only if decided at the close of D-1):
    funding(D) = sum over D's hourly settlements of rate x perp notional   (short receives a positive rate; GROUND_TRUTH 1.1)
    basis(D)   = q x [(spot - perp)(close of D) - (spot - perp)(close of D-1)]   on hourly candle closes, q = spot notional / spot price
    cost       = on open and on close, per leg: taker fee + impact, where impact walks the L2 book read once (a stated approximation;
                 historical HL spot books are not public)
  Decision: hold when the perp's trailing 72-hour mean funding x 8760 > 8 %/yr at the close of D-1; else flat. HL spot cannot be
  shorted, so there is no reverse side.
  Size: min($100,000, 5 % of the spot pair's trailing 24-hour volume at the decision), re-read each day; the size change is not traded
  (the position is opened at its first day's size and kept until it is closed).
"""
from __future__ import annotations

import random
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

HOUR_MS = 3_600_000
DAY_MS = 86_400_000
SPOT_TAKER_BP = 7.0
PERP_TAKER_BP = 4.5
HIP3_GROWTH_TAKER_BP = 0.9
ENTRY_ANN = 0.08
SIZE_USD = 100_000.0
MAX_VOL_SHARE = 0.05


def impact_bp(levels: Sequence[Mapping[str, str]], usd: float) -> float:
    """Average fill price vs the touch, in bp, for `usd` of notional walked through one side of an HL l2Book. Inf if too thin."""
    if usd <= 0:
        return 0.0
    left, cost, qty = usd, 0.0, 0.0
    touch = float(levels[0]["px"]) if levels else float("nan")
    for lv in levels:
        px, sz = float(lv["px"]), float(lv["sz"])
        take = min(left, px * sz)
        cost += take
        qty += take / px
        left -= take
        if left <= 1e-9:
            break
    if left > 1e-9 or qty <= 0:
        return float("inf")
    return abs(cost / qty / touch - 1.0) * 1e4


def frame(spot_candles: Sequence[Sequence[float]], perp_candles: Sequence[Sequence[float]], funding: pd.Series) -> pd.DataFrame:
    """Hourly frame: spot close, spot USD volume, perp close, perp funding rate (NaN where missing)."""
    s = pd.DataFrame(spot_candles, columns=["t", "spot", "vol"][: len(spot_candles[0])]).set_index("t")
    p = pd.DataFrame(perp_candles, columns=["t", "perp"]).set_index("t")
    df = s.join(p, how="inner")
    df["usd_vol"] = df["spot"] * df["vol"] if "vol" in df else np.nan
    df["rate"] = funding.reindex(df.index)
    return df.sort_index()


ImpactFn = Callable[[float], float]


def replay(df: pd.DataFrame, fee_spot_bp: float, fee_perp_bp: float, impact_spot: ImpactFn, impact_perp: ImpactFn, *,
           lag_days: int = 0, cost_mult: float = 1.0, shuffle: Optional[random.Random] = None) -> pd.DataFrame:
    """Daily rows: held, notional, funding, basis, cost, pnl. Pure; decisions use only hours <= the close of the previous day.
    impact_x(usd) -> bp at that notional (same book both ways: a stated approximation)."""
    day = df.index // DAY_MS
    trail = df["rate"].rolling(72, min_periods=48).mean() * 8760
    close = df.groupby(day).last()
    sig = trail.groupby(day).last()
    vol24 = df["usd_vol"].rolling(24, min_periods=12).sum().groupby(day).last()
    hold = (sig > ENTRY_ANN).astype(float).shift(1 + lag_days).fillna(0.0)
    if shuffle is not None:
        v = hold.to_numpy().copy()
        shuffle.shuffle(v)
        hold = pd.Series(v, index=hold.index)
    size = np.minimum(SIZE_USD, MAX_VOL_SHARE * vol24.shift(1 + lag_days)).fillna(0.0)
    fund_day = df["rate"].fillna(0.0).groupby(day).sum()
    basis = (close["spot"] - close["perp"])
    rows = []
    notional, qty = 0.0, 0.0
    def leg_cost(usd: float) -> float:
        return (fee_spot_bp + impact_spot(usd) + fee_perp_bp + impact_perp(usd)) / 1e4 * cost_mult

    prev_basis = None
    for d in close.index:
        h = float(hold.get(d, 0.0))
        c = 0.0
        if h and notional == 0.0 and size.get(d, 0.0) > 0:
            notional = float(size[d])
            qty = notional / float(close["spot"].get(d - 1, close["spot"][d]))
            c += notional * leg_cost(notional)
        elif not h and notional > 0:
            c += notional * leg_cost(notional)
            notional, qty = 0.0, 0.0
        f = notional * float(fund_day.get(d, 0.0))
        b = qty * (float(basis[d]) - float(prev_basis)) if (notional > 0 and prev_basis is not None) else 0.0
        rows.append((d, h, notional, f, b, c, f + b - c))
        prev_basis = basis[d]
    return pd.DataFrame(rows, columns=["day", "held", "notional", "funding", "basis", "cost", "pnl"]).set_index("day")


def evaluate(df: pd.DataFrame, fee_spot_bp: float, fee_perp_bp: float, imp_s: ImpactFn, imp_p: ImpactFn, n_controls: int = 200) -> Dict[str, float]:
    base = replay(df, fee_spot_bp, fee_perp_bp, imp_s, imp_p)
    late = replay(df, fee_spot_bp, fee_perp_bp, imp_s, imp_p, lag_days=1)
    dbl = replay(df, fee_spot_bp, fee_perp_bp, imp_s, imp_p, cost_mult=2.0)
    rng = random.Random(3)
    ctrl = [float(replay(df, fee_spot_bp, fee_perp_bp, imp_s, imp_p, shuffle=rng).pnl.sum()) for _ in range(n_controls)]
    days = float(len(base))
    sd = float(base.pnl.std())
    held = base.notional[base.notional > 0]
    avg = float(held.mean()) if len(held) else 0.0
    return {"days": days, "held_days": float(base.held.sum()), "avg_notional": avg,
            "funding": float(base.funding.sum()), "basis": float(base.basis.sum()), "cost": float(base.cost.sum()),
            "pnl": float(base.pnl.sum()), "usd_day": float(base.pnl.sum() / days),
            "sharpe": float(base.pnl.mean() / sd * np.sqrt(365)) if sd > 0 else 0.0,
            "late_pnl": float(late.pnl.sum()), "double_cost_pnl": float(dbl.pnl.sum()),
            "control_mean": float(np.mean(ctrl)), "control_sd": float(np.std(ctrl)),
            "impact_spot_bp_at_avg": imp_s(avg), "impact_perp_bp_at_avg": imp_p(avg)}
