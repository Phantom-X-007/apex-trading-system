"""Fees per market family, in bp of notional, and the Hyperliquid fee-tier path.

Verified in the repo (GROUND_TRUTH 1.1): the BASE tier only. Core perps 1.5 maker / 4.5 taker; builder (HIP-3) markets in growth mode
0.3 / 0.9 and outside it 3.0 / 9.0 (HL_EDGE 11, hl_xyz.py:34). Whether a builder market is in growth mode is read from the venue
(`data/hl/xyz/universe.json` or the live `meta`); `xyz:GOLD` was not on 2026-11-26.

The tier path below is from docs/research/venues/STRUCTURE_MAP.md section 4 (venue docs read by the research agent, 2026-11-26). It is
NOT verified in code (GROUND_TRUTH 8: "Hyperliquid fee tiers other than the base tier ... not in the repo"), so the study uses it only
to report what a result would be at each tier, never to pass a gate. HIP-3 growth mode scales the protocol fee by 0.1, so a tier's
builder-market maker fee is assumed to scale the same way; that too is unverified.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple


@dataclass(frozen=True)
class FeeSchedule:
    maker_bp: float
    taker_bp: float
    label: str


CORE = FeeSchedule(1.5, 4.5, "core base tier")
GROWTH = FeeSchedule(0.3, 0.9, "HIP-3 growth mode, base tier")
BUILDER_STANDARD = FeeSchedule(3.0, 9.0, "HIP-3 standard, base tier")

# (label, what it needs, core maker bp). Unverified; reporting only.
CORE_TIER_PATH: Tuple[Tuple[str, str, float], ...] = (
    ("base", "none", 1.5),
    ("base + Silver staking (-15 %)", "1,001 HYPE staked (hedged)", 1.275),
    ("tier 4 (0 maker)", "> $500M 14-day weighted volume (~$35.7M a day)", 0.0),
    ("MM1 rebate", "> 0.5 % of venue maker volume (~$40M a day of maker fills)", -0.1),
    ("MM2 rebate", "> 1.5 % of venue maker volume (~$120M a day)", -0.2),
    ("MM3 rebate", "> 3.0 % of venue maker volume (~$240M a day)", -0.3),
)
GROWTH_SCALE = 0.1            # growth mode's protocol-fee scale (STRUCTURE_MAP 4.1); applied to a tier's maker fee for HIP-3 readings


def schedule_for(coin: str, growth: Dict[str, bool]) -> FeeSchedule:
    """The base-tier schedule of a market: builder markets carry a dex prefix ("xyz:"); growth mode from the venue's flag."""
    if ":" in coin:
        return GROWTH if growth.get(coin, False) else BUILDER_STANDARD
    return CORE


def fee_usd(notional_usd: float, bp: float) -> float:
    """Fee in dollars on a notional; a negative bp is a rebate (paid to us)."""
    return float(notional_usd) * float(bp) * 1e-4
