"""Funding pools and the funding-spread replays R2, R4 and R5 (docs/pending/extraction_pool_census_2026_12.md section 2).

Math spec (GROUND_TRUTH 1.1, 1.2, 2)
  Units. A rate is the fraction of notional paid per settlement. Hyperliquid settles hourly; a CEX settles every interval_h hours
  (8, 4 or 1). A rate is never compared raw across venues: a CEX settlement r over interval_h hours is spread evenly as r / interval_h
  over the interval_h hours that END at its settlement (the hours it accrued over). The hour label is floor(time / 1 h), exchange clock.
  Sign. A long pays rate x notional when the rate is positive, so the side that receives funding is the short when rate > 0.
  Gap. g(h) = r_A(h) - r_B(h), per hour, for a pair (A, B) of listings of one underlying. Holding short A / long B earns +g per unit
  notional per hour; holding long A / short B earns -g.
  Pool (descriptive). sum_h |g(h)| x capacity: the most a hedged holder of `capacity` notional could earn with perfect hindsight.
  Funding stream (descriptive). sum_h r(h) x OI: dollars per hour that longs pay shorts (negative: shorts pay longs). Current OI stands
  in for past OI (the API has no OI history); every report says so.
Replay (R2 / R4 / R5, fixed before running).
  At each UTC day close D, m = mean of g over the trailing 72 hours (at least 48 present). side(D+1) = sign(m) when |m| x 8760 > 25 %/yr,
  else 0 (flat). The day D+1 earns side x sum of g over its hours, times capacity. Cost: each unit change of |side| pays the pair's
  round-trip-half cost (both legs, one side each: fee + slippage per leg), so opening or closing is 1 unit and a flip is 2. The
  decision for D+1 uses only hours <= the close of D (test: tests/test_pool_census.py, changing the future leaves earlier PnL unchanged).
"""
from __future__ import annotations

import random
from typing import Dict, Iterable, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

HOUR_MS = 3_600_000
DAY_MS = 86_400_000
THRESHOLD_ANN = 0.25
WINDOW_H = 72
MIN_PRESENT_H = 48


def hour_grid(start_ms: int, end_ms: int) -> np.ndarray:
    """Hour labels (ms) strictly after start and before end."""
    return np.arange((start_ms // HOUR_MS + 1) * HOUR_MS, end_ms, HOUR_MS, dtype=np.int64)


def hl_hourly(recs: Iterable[Sequence[float]], hours: np.ndarray) -> pd.Series:
    """Hyperliquid fundingHistory rows (time_ms, rate, ...) onto the hour grid; the last row in an hour wins."""
    s: Dict[int, float] = {}
    for row in recs:
        s[(int(row[0]) // HOUR_MS) * HOUR_MS] = float(row[1])
    return pd.Series(s, dtype=float).reindex(hours)


def cex_hourly(recs: Iterable[Sequence[float]], hours: np.ndarray) -> pd.Series:
    """A CEX settlement series (time_ms, rate) spread evenly over the hours that end at each settlement.

    The interval of a settlement is the gap to the previous settlement, rounded to whole hours (so a symbol that switches from 8 h to
    1 h after hitting its cap is handled). The first settlement has no known interval and is dropped."""
    out = pd.Series(np.nan, index=hours, dtype=float)
    rows = sorted((int(t), float(r)) for t, r in recs)
    for (t0, _), (t1, r1) in zip(rows[:-1], rows[1:]):
        iv = max(1, int(round((t1 - t0) / HOUR_MS)))
        h1 = (t1 // HOUR_MS) * HOUR_MS
        for k in range(iv):
            h = h1 - k * HOUR_MS
            if h in out.index:
                out.at[h] = r1 / iv
    return out


def funding_stream_per_day(rates: Mapping[str, pd.Series], oi_usd: Mapping[str, float]) -> Tuple[float, float]:
    """(net longs->shorts $/day, gross |.| $/day) over the hours present, using current OI for every hour."""
    net, gross, n_h = 0.0, 0.0, 0
    for c, r in rates.items():
        v = r.fillna(0.0).to_numpy()
        net += float((v * oi_usd.get(c, 0.0)).sum())
        gross += float((np.abs(v) * oi_usd.get(c, 0.0)).sum())
        n_h = max(n_h, len(v))
    days = n_h / 24 if n_h else 1.0
    return net / days, gross / days


def spread_pool_per_day(gaps: pd.DataFrame, cap: pd.Series) -> float:
    """Perfect-hindsight $/day: sum |g| x capacity over the days with any gap present."""
    days = gaps.notna().any(axis=1).sum() / 24
    return float((gaps.abs() * cap).sum().sum() / days) if days else 0.0


def decide(gaps: pd.DataFrame, threshold_ann: float = THRESHOLD_ANN, lag_days: int = 0) -> pd.DataFrame:
    """side[D] for every day D (index = day number = hour_ms // DAY_MS), decided at the close of D-1-lag_days. Pure and causal."""
    trail = gaps.rolling(WINDOW_H, min_periods=MIN_PRESENT_H).mean()
    at_close = trail.groupby(trail.index // DAY_MS).last() * 8760
    side = np.sign(at_close).where(at_close.abs() > threshold_ann, 0.0)
    return side.shift(1 + lag_days)


def replay(gaps: pd.DataFrame, cap: pd.Series, cost_bp: Mapping[str, float], *, threshold_ann: float = THRESHOLD_ANN,
           lag_days: int = 0, cost_mult: float = 1.0, shuffle: Optional[random.Random] = None) -> pd.Series:
    """Daily $ PnL of the R2/R4/R5 rule summed over pairs. cost_bp[pair] = fee + slippage of both legs for ONE side (open or close)."""
    daily = gaps.groupby(gaps.index // DAY_MS).sum(min_count=1)
    side = decide(gaps, threshold_ann, lag_days).reindex(daily.index)
    if shuffle is not None:
        vals = side.to_numpy().copy()
        idx = np.arange(len(vals))
        shuffle.shuffle(idx)
        side = pd.DataFrame(vals[idx], index=side.index, columns=side.columns)
    s = side.fillna(0.0)
    pnl_unit = (s * daily.fillna(0.0))
    turn = s.diff().abs()
    turn.iloc[0] = s.iloc[0].abs()
    cost_unit = turn * pd.Series(cost_bp, dtype=float).reindex(s.columns) / 1e4 * cost_mult
    return ((pnl_unit - cost_unit) * cap.reindex(s.columns)).sum(axis=1)


def sharpe(daily: pd.Series) -> float:
    sd = float(daily.std())
    return float(daily.mean() / sd * np.sqrt(365)) if sd > 0 else 0.0


def evaluate(gaps: pd.DataFrame, cap: pd.Series, cost_bp: Mapping[str, float], n_controls: int = 200, seed: int = 5) -> Dict[str, object]:
    """The registered read: base, one day late, double cost, a day-shuffled control; all $/day over the days with data."""
    days = gaps.notna().any(axis=1).sum() / 24
    if days <= 0:
        return {"days": 0.0}
    base = replay(gaps, cap, cost_bp)
    late = replay(gaps, cap, cost_bp, lag_days=1)
    dbl = replay(gaps, cap, cost_bp, cost_mult=2.0)
    rng = random.Random(seed)
    ctrl = [float(replay(gaps, cap, cost_bp, shuffle=rng).sum() / days) for _ in range(n_controls)]
    per_pair = {c: float(replay(gaps[[c]], cap[[c]], {c: cost_bp[c]}).sum() / days) for c in gaps.columns}
    out = {
        "pairs": int(gaps.shape[1]), "days": float(days), "capacity_usd": float(cap.sum()),
        "pool_usd_day": spread_pool_per_day(gaps, cap),
        "net_usd_day": float(base.sum() / days), "sharpe": sharpe(base),
        "late_usd_day": float(late.sum() / days), "double_cost_usd_day": float(dbl.sum() / days),
        "control_mean_usd_day": float(np.mean(ctrl)), "control_sd_usd_day": float(np.std(ctrl)),
        "per_pair_usd_day": per_pair,
    }
    out["passes"] = bool(out["sharpe"] >= 0.75 and out["late_usd_day"] > 0 and out["double_cost_usd_day"] > 0
                         and out["net_usd_day"] > out["control_mean_usd_day"] + 2 * out["control_sd_usd_day"])
    return out
