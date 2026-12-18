"""HLP, Hyperliquid's protocol vault: the only way an outsider earns HyperCore's backstop-liquidation and market-making pool
(R3 `hlp_hold`, docs/pending/extraction_pool_census_2026_12.md).

Why. HyperCore liquidations that the book cannot absorb are taken by HLP's Liquidator vaults; third parties cannot bid for them at any
latency (docs/research/production/RESCORE.md). HLP pays its depositors pro rata with no leader commission (vaultDetails
leaderCommission = 0, read 2026-12-09). So the HyperCore liquidation pool is captured by depositing, not by racing. This module
measures what a depositor really earned, and plans and replays a deposit with the 4-day lockup. It sends nothing; a deposit moves funds
and is the owner's act (AGENTS.md).

Math spec
  Source: vaultDetails(HLP parent 0xdfc2...f303).portfolio["allTime"]: accountValueHistory [(t_ms, AV)] and pnlHistory [(t_ms, P)],
  the same timestamps, cumulative P. Window i return r_i = (P_i - P_{i-1}) / AV_{i-1} (deposits and withdrawals move AV, not P).
  Windows with AV_{i-1} < $1M (the 2023 launch) or under half a day are dropped. NAV_i = prod (1 + r_j), j <= i.
  Between two points NAV is interpolated geometrically in time (an approximation: the venue publishes ~2-week points for allTime);
  every replay reports that it used interpolated NAV.
  Annualised = NAV_end / NAV_start ^ (365 / days) - 1. A deposit of D at t0 withdrawn at t1 >= t0 + 4 days earns
  D x (NAV(t1) / NAV(t0) - 1); deposits and withdrawals carry no fee on HyperCore (no gas). A withdrawal can be capped by the vault's
  maxDistributable at that moment (read live; history unknown), which the planner checks and the replay cannot.
  Cross-check (2026-12-09): the 100 largest listed depositors earned median 7.3 %/yr, equity-weighted 9.0 %/yr on their cost basis,
  against the vault-level 9.6 %/yr over the trailing 12 months.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

HLP_PARENT = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"
LOCKUP_MS = 4 * 86_400_000
DAY_MS = 86_400_000
MIN_AV_USD = 1_000_000.0


class HlpDataError(ValueError):
    pass


def portfolio(vault_details: Mapping[str, object], key: str = "allTime") -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
    """(accountValueHistory, pnlHistory) for one portfolio window, as (t_ms, float). Refuses mismatched or non-finite series."""
    port = dict(vault_details.get("portfolio") or [])  # type: ignore[arg-type]
    if key not in port:
        raise HlpDataError(f"portfolio window {key!r} missing")
    av = [(int(t), float(v)) for t, v in port[key]["accountValueHistory"]]
    pn = [(int(t), float(v)) for t, v in port[key]["pnlHistory"]]
    if len(av) != len(pn) or any(a[0] != p[0] for a, p in zip(av, pn)):
        raise HlpDataError("accountValueHistory and pnlHistory timestamps differ")
    if not all(math.isfinite(v) for _, v in av + pn):
        raise HlpDataError("non-finite value in HLP history")
    return av, pn


def nav(av: Sequence[Tuple[int, float]], pn: Sequence[Tuple[int, float]]) -> List[Tuple[int, float, float, float]]:
    """[(t_ms, window return, NAV after, days in window)] from the first window with AV >= $1M."""
    out: List[Tuple[int, float, float, float]] = []
    level = 1.0
    for (t0, a0), (t1, a1), (_, p0), (_, p1) in zip(av[:-1], av[1:], pn[:-1], pn[1:]):
        days = (t1 - t0) / DAY_MS
        if a0 < MIN_AV_USD or days < 0.5:
            continue
        r = (p1 - p0) / a0
        level *= 1.0 + r
        out.append((t1, r, level, days))
    if not out:
        raise HlpDataError("no usable HLP windows")
    return out


def nav_at(series: Sequence[Tuple[int, float, float, float]], t_ms: int) -> float:
    """NAV at t, geometric interpolation between published points; refuses outside the published span."""
    ts = np.array([s[0] for s in series], dtype=np.int64)
    lv = np.array([s[2] for s in series], dtype=float)
    first_t = int(ts[0] - series[0][3] * DAY_MS)
    ts = np.r_[first_t, ts]
    lv = np.r_[lv[0] / (1.0 + series[0][1]), lv]
    if t_ms < ts[0] or t_ms > ts[-1]:
        raise HlpDataError("time outside the published HLP history")
    return float(np.exp(np.interp(t_ms, ts, np.log(lv))))


def annualised(series: Sequence[Tuple[int, float, float, float]], since_ms: int) -> Dict[str, float]:
    """Return over windows ending after since_ms: annualised, worst and best window, median window annualised, $/day per $100k."""
    sub = [s for s in series if s[0] > since_ms]
    if not sub:
        raise HlpDataError("no windows after since_ms")
    growth = float(np.prod([1.0 + s[1] for s in sub]))
    days = float(sum(s[3] for s in sub))
    ann = growth ** (365.0 / days) - 1.0
    worst = min(sub, key=lambda s: s[1])
    return {"ann": ann, "days": days, "windows": float(len(sub)), "worst_window": worst[1], "worst_window_end_ms": float(worst[0]),
            "best_window": max(s[1] for s in sub), "median_window_ann": float(np.median([s[1] / s[3] * 365 for s in sub])),
            "usd_day_per_100k": ann * 100_000 / 365}


def rolling_holds(series: Sequence[Tuple[int, float, float, float]], hold_days: int, step_days: int = 1,
                  since_ms: Optional[int] = None) -> List[Tuple[int, float]]:
    """Every deposit start (each step_days) held exactly hold_days (>= the 4-day lockup): [(t0, return)]. Interpolated NAV."""
    if hold_days * DAY_MS < LOCKUP_MS:
        raise ValueError("a hold shorter than the 4-day lockup cannot be withdrawn")
    t_first = int(series[0][0] - series[0][3] * DAY_MS)
    t_start = max(t_first, since_ms or t_first)
    t_end = int(series[-1][0]) - hold_days * DAY_MS
    out = []
    t = t_start
    while t <= t_end:
        out.append((t, nav_at(series, t + hold_days * DAY_MS) / nav_at(series, t) - 1.0))
        t += step_days * DAY_MS
    return out


@dataclass(frozen=True)
class DepositPlan:
    """An unsigned intent: what the owner's signer would be asked to do. Sending it is a Lane B act behind ARMED (AGENTS.md)."""
    action: str          # "deposit" | "withdraw" | "hold" | "refuse"
    usd: float
    reason: str
    lockup_until_ms: Optional[int] = None


def plan(capital_usd: float, held_usd: float, tvl_usd: float, max_distributable_usd: float, now_ms: int, last_deposit_ms: Optional[int], *,
         target_share: float = 1.0, max_share_of_tvl: float = 0.01, allow_deposits: bool = True) -> DepositPlan:
    """Size a deposit toward target_share x capital, never above max_share_of_tvl of HLP's TVL; a withdrawal is planned only after the
    lockup and only up to maxDistributable. Refuses non-finite or negative inputs (fail closed)."""
    vals = (capital_usd, held_usd, tvl_usd, max_distributable_usd, target_share, max_share_of_tvl)
    if not all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in vals):
        return DepositPlan("refuse", 0.0, "non-finite or negative input")
    target = min(capital_usd * target_share, tvl_usd * max_share_of_tvl)
    lock_until = None if last_deposit_ms is None else last_deposit_ms + LOCKUP_MS
    if target > held_usd + 1.0:
        if not allow_deposits:
            return DepositPlan("refuse", 0.0, "vault closed to deposits")
        return DepositPlan("deposit", round(target - held_usd, 2), "below target", now_ms + LOCKUP_MS)
    if target < held_usd - 1.0:
        if lock_until is not None and now_ms < lock_until:
            return DepositPlan("hold", 0.0, "inside the 4-day lockup", lock_until)
        amt = min(held_usd - target, max_distributable_usd)
        if amt <= 0:
            return DepositPlan("hold", 0.0, "vault maxDistributable is 0")
        return DepositPlan("withdraw", round(amt, 2), "above target" + ("" if amt == held_usd - target else " (capped by maxDistributable)"))
    return DepositPlan("hold", 0.0, "at target", lock_until)
