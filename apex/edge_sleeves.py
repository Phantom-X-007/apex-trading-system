"""Edge sleeves: the pushed forms of the profit census's top three edges, as pure causal functions (paper and shadow only).

Each function is a pure function of frames or numbers: no I/O, no clock, no network, no orders. They are what the forward
trials registered in docs/pending/profit_census_edge_scaling.md run; nothing here is wired into a runner, a target file or
a tick (that is the main agent's job after registration).

1. capital_tier_units  (edge 1, the carry core at a larger book). Units = fraction x equity / mid, exactly as
   ledger_verify.step sizes a book; the lever is the book's equity, measured by apex/edge_scaling.py `capacity` on the
   recorded L2 books (x9.8-9.9 net dollars a day at $100,000 with the same drawdown, 2026-11-08..12-09).
2. sliced_entry        (edge 2, the HYPE spot/perp hedge). A hedge change of D dollars is split into N equal child
   orders one hour apart, both legs in the same hour, each with a deterministic client id
   sha256("book|leg|hour|slice")[:32] (the repo's idempotent-id rule, GROUND_TRUTH 0.2). The lever is the entry cost:
   $1,000,000 one-shot 55 bp, in 24 slices 15.6 bp (median over 308 start hours of recorded books, apex/edge_scaling.py
   `hedge-entry`). A reduction is never delayed: a hedge that shrinks is sent as one slice.
3. equal_risk_weights  (edge 3, trend as the crash leg of the carry core). Weight of sleeve i on day t is
   (1 / s_i,t-1) / sum_j (1 / s_j,t-1), s_i,t-1 = sd of sleeve i's daily returns over the WINDOW days ending t-1
   (min MIN_PERIODS), so day t's weight uses nothing from day t or later; before the window fills the weights are equal.
   combine() returns sum_i w_i,t r_i,t. Prefix invariance and a shuffled-future test are in tests/test_edge_sleeves.py.

Math, units and costs: weights are fractions of the combined book's capital; returns are the sleeves' own daily net
returns (their costs are charged by their writers); rebalancing the sleeve weights costs nothing extra here because each
sleeve's own turnover already pays its fees (a weight change is a change of size, charged when the sleeve trades).
"""
from __future__ import annotations

import hashlib
from typing import Dict, List, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
WINDOW = 30
MIN_PERIODS = 10
SLICES = 24


# ------------------------------------------------------------------------------------------------ 1. capital tier
def capital_tier_units(fracs: Mapping[str, float], equity: float, mids: Mapping[str, float]) -> Dict[str, float]:
    """Units for a book of `equity` holding `fracs` (fractions of equity) at `mids`; coins without a mid are left out."""
    if not np.isfinite(equity) or equity <= 0:
        raise ValueError("equity must be a positive finite number")
    out = {}
    for c, w in fracs.items():
        m = mids.get(c)
        if m is None or not np.isfinite(m) or m <= 0 or not np.isfinite(w):
            continue
        if w != 0.0:
            out[c] = float(w) * float(equity) / float(m)
    return out


# ------------------------------------------------------------------------------------------------ 2. sliced hedge entry
def child_id(book: str, leg: str, hour: str, k: int) -> str:
    return "0x" + hashlib.sha256(f"{book}|{leg}|{hour}|{k}".encode()).hexdigest()[:32]


def sliced_entry(book: str, current_usd: float, target_usd: float, start_hour: pd.Timestamp, slices: int = SLICES) -> List[dict]:
    """The hedge's child orders from `current_usd` to `target_usd` of hedge notional (spot long = perp short = that size).
    Growing the hedge: `slices` equal children, one an hour from `start_hour`. Shrinking it: one child at `start_hour`
    (a reduction is never held back). Each child carries both legs and its own deterministic client id."""
    if slices < 1:
        raise ValueError("slices must be >= 1")
    delta = float(target_usd) - float(current_usd)
    if delta == 0.0 or not np.isfinite(delta):
        return []
    n = slices if delta > 0 else 1
    start = pd.Timestamp(start_hour).floor("h")
    out = []
    for k in range(n):
        h = start + pd.Timedelta(hours=k)
        hs = h.strftime("%Y-%m-%dT%H")
        usd = delta / n
        out.append({"hour": hs, "slice": k, "spot_usd": usd, "perp_usd": -usd, "reduce": delta < 0,
                    "spot_cloid": child_id(book, "spot", hs, k), "perp_cloid": child_id(book, "perp", hs, k)})
    return out


# ------------------------------------------------------------------------------------------------ 3. equal-risk carry + trend
def equal_risk_weights(returns: pd.DataFrame, window: int = WINDOW, min_periods: int = MIN_PERIODS) -> pd.DataFrame:
    """Causal (t-1) inverse-volatility weights of the sleeves in `returns` (columns), rows summing to 1."""
    if returns.empty:
        return returns.copy()
    sd = returns.rolling(window, min_periods=min_periods).std().shift(1)
    inv = 1.0 / sd.where(sd > 0)
    w = inv.div(inv.sum(axis=1), axis=0)
    eq = pd.DataFrame(1.0 / returns.shape[1], index=returns.index, columns=returns.columns)
    w = w.where(inv.notna().all(axis=1), eq, axis=0)
    return w.where(w.notna(), eq)


def combine(returns: pd.DataFrame, weights: Optional[pd.DataFrame] = None) -> pd.Series:
    """The combined book's daily return: sum_i w_i,t r_i,t (weights default to equal_risk_weights)."""
    w = equal_risk_weights(returns) if weights is None else weights
    return (w * returns.fillna(0.0)).sum(axis=1)


def prefix_sha256(frame: pd.DataFrame, last_row: int) -> str:
    """sha256 of a frame's first last_row + 1 rows (index, columns, values as float64 bytes): the lookahead proof's hash."""
    part = frame.iloc[: last_row + 1]
    h = hashlib.sha256()
    h.update("|".join(map(str, part.columns)).encode())
    h.update(np.asarray(part.index.astype("int64")).tobytes())
    h.update(np.ascontiguousarray(part.to_numpy(dtype="float64")).tobytes())
    return h.hexdigest()
