"""Production models for tracks A, C, F/G (pure functions; inputs are the PC-measured figures).

Every input constant names the report table it comes from (docs/research/mev/*). These are models,
not new measurements: they change cost and reaction assumptions and keep the measured opportunity
sets. RESCORE.md states which numbers are measured and which are modelled.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from apex.strategies.production_rescore.fill_model import LATENCIES_MS

# ---------------------------------------------------------------------------------- track A
# A section 4.1 / 8: shadow-bot $/day (raw, all 11 pools) at a Core hedge cost per leg (bp).
A_POINTS_RAW = ((0.0, 103.85), (1.5, 19.43), (4.5, 2.88))
A_HAIRCUT = 0.5            # A: win half the races (the 3.7 bp incumbent trades the 5 bp pools)
A_SIGMA_2S_BP = 1.9        # A section 7: HYPE 2 s return sd, the leg-risk scale of a missed maker hedge


def a_usd_per_day(core_cost_bp: float) -> float:
    """Log-linear interpolation of A's measured $/day-vs-hedge-cost curve (raw, before haircut)."""
    pts = A_POINTS_RAW
    if core_cost_bp <= pts[0][0]:
        return pts[0][1]
    for (c0, v0), (c1, v1) in zip(pts[:-1], pts[1:]):
        if core_cost_bp <= c1:
            w = (core_cost_bp - c0) / (c1 - c0)
            return math.exp(math.log(v0) + w * (math.log(v1) - math.log(v0)))
    (c0, v0), (c1, v1) = pts[-2], pts[-1]
    slope = (math.log(v1) - math.log(v0)) / (c1 - c0)
    return math.exp(math.log(v1) + slope * (core_cost_bp - c1))


def maker_hedge_cost_bp(maker_bp: float, taker_bp: float, fill_prob: float, miss_adverse_bp: float = A_SIGMA_2S_BP) -> float:
    """Expected per-leg cost of a passive hedge that falls back to a taker after a miss.

    A missed maker hedge is adverse-selected (it misses when price runs away), so the fallback pays
    the taker fee plus ~one 2 s sigma.
    """
    return fill_prob * maker_bp + (1 - fill_prob) * (taker_bp + miss_adverse_bp)


@dataclass(frozen=True)
class AScenario:
    name: str
    core_cost_bp: float
    volume_needed: str


def a_scenarios() -> list[AScenario]:
    t1_t, t1_m = 4.0 * 0.85, 1.2 * 0.85
    t3_t, t3_m = 3.0 * 0.85, 0.4 * 0.85
    return [
        AScenario("PC base: T0 taker perp hedge", 4.5, "none"),
        AScenario("prod: T1+Silver taker", t1_t, "> $5M 14d weighted vol + 1,000 HYPE staked"),
        AScenario("prod: T3+Silver taker", t3_t, "> $100M 14d weighted vol + 1,000 HYPE staked"),
        AScenario("prod: T1+Silver maker, p_fill 0.5", maker_hedge_cost_bp(t1_m, t1_t, 0.5), "> $5M 14d"),
        AScenario("prod: T3+Silver maker, p_fill 0.5", maker_hedge_cost_bp(t3_m, t3_t, 0.5), "> $100M 14d"),
        AScenario("prod: T3+Silver maker, p_fill 0.8", maker_hedge_cost_bp(t3_m, t3_t, 0.8), "> $100M 14d"),
    ]


def a_table() -> list[dict]:
    """$/day per scenario, flat across the 1-100 ms grid: the EVM leg lands in block N+1 (1 s small
    blocks) whatever the reaction time, and A's opportunity set was sampled at 2 s."""
    rows = []
    for s in a_scenarios():
        raw = a_usd_per_day(s.core_cost_bp)
        rows.append({"scenario": s.name, "core_cost_bp": round(s.core_cost_bp, 3), "volume_needed": s.volume_needed,
                     "raw_usd_day": raw, "haircut_usd_day": raw * A_HAIRCUT,
                     "by_latency_ms": {L: raw * A_HAIRCUT for L in LATENCIES_MS}})
    return rows


# ---------------------------------------------------------------------------------- track C
C_ECOSYSTEM_GROSS, C_ECOSYSTEM_NET = 1275.86, 815.96   # C section 3.1, 24 h
C_KIT11_GROSS, C_KIT11_NET = 5.42, 0.88                # C section 3.3 (arbs fully inside our 11 pools)
C_TOP10_GROSS, C_TOP10_NET = 333.0, 95.0               # C section 6 coverage curve, callback-compatible +10
C_REVERT_COST_USD = 0.002                              # C section 3.4


def c_atomic_arb(share_of_net: tuple[float, float] = (0.2, 0.4), attempts_per_day: int = 2000) -> dict:
    """APEX $/day for HyperEVM atomic arb with a private node (N+1 every block) and tip bidding.

    Races are decided by burned priority fee (99.0 % of same-pool races, C section 3.4), so latency
    only buys admission to block N+1; the share is then a tip-auction share of the incumbents' net.
    Revert gas for losing attempts is subtracted.
    """
    rev = attempts_per_day * C_REVERT_COST_USD
    lo, hi = share_of_net
    return {
        "kit_11_pools": (max(lo * C_KIT11_NET - rev / 10, 0.0), hi * C_KIT11_NET),
        "top10_callback_pools": (lo * C_TOP10_NET - rev, hi * C_TOP10_NET - rev),
        "revert_cost_usd_day": rev,
    }


# ---------------------------------------------------------------------------------- track F/G
F_MORPHO_PUBLIC_30D = 62_178.0   # F section 5: 30-day public (non-Atom) Morpho bonus, crash month
F_MORPHO_ALL_30D = 314_183.0
F_HYPERLEND_PUBLIC_7D = 64_065.0 - 57_414.0  # C section 4: HyperLend 7 d bonus minus the Atom executor
F_NORMAL_DAY_MARKET = 1_150.0    # F section 8: market-wide bonus on a < 5 % HYPE-drop day (mean)
F_PUBLIC_SHARE = 0.20            # F: public share of bonus (30-day data: 20 %)
F_NET_AFTER_COSTS = 0.8          # F: ~5 % swap cost + ~12 % priority-fee auctions


def f_liquidations(capture: tuple[float, float] = (0.25, 0.5)) -> dict:
    """APEX $/day from public (non-oracle-bundled) liquidations with a private node and pre-armed calldata."""
    lo, hi = capture
    normal = tuple(F_NORMAL_DAY_MARKET * F_PUBLIC_SHARE * c * F_NET_AFTER_COSTS for c in (lo, hi))
    crash_month = tuple(F_MORPHO_PUBLIC_30D * c * F_NET_AFTER_COSTS / 30 for c in (lo, hi))
    return {"normal_day_usd": normal, "crash_month_morpho_usd_day": crash_month,
            "hyperlend_public_7d_usd": F_HYPERLEND_PUBLIC_7D}
