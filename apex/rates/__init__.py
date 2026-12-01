"""APEX Rate Desk (R1–R3): Offline European Box-Spread USD Rate Map, Rate Arb & Financing.

Pure Lane A research and shadow financing package (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`). Zero live keys, zero order paths, zero network I/O.
"""
from __future__ import annotations

from typing import Any

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

__all__ = [
    "AUTO_CUT_SPREAD_MIN_PCT",
    "BOX_STRESS_CRISIS_BP",
    "BOX_STRESS_ELEVATED_BP",
    "BOX_STRESS_THRESHOLD_BP",
    "EXECUTION_MODE",
    "LIVE_ORDER_CAPABLE",
    "MAX_BORROW_TO_EQUITY_RATIO",
    "MAX_OFFSHORE_DERIBIT_EQUITY_FRAC",
    "MIN_COLLATERAL_COVERAGE_RATIO",
    "PAPER_SHADOW_ONLY",
    "RATE_EDGE_MIN_PCT",
    "SCHEMA",
    "AmericanOptionRejectedError",
    "BoxSpreadQuote",
    "BoxSpreadResult",
    "BoxStressSignal",
    "FinancingPlan",
    "OptionLegQuote",
    "RateArbDecision",
    "RateDeskValidationError",
    "RateQuote",
    "SleeveFinancingAllocation",
    "SleeveFinancingRequest",
    "ThreeLegArbDecision",
    "allocate_sleeve_financing",
    "annualize_basis_apr_pct",
    "annualize_funding_apr_pct",
    "build_offline_sample_snapshot",
    "build_rate_desk_full_sealed_snapshot",
    "build_usd_rate_map",
    "evaluate_box_stress_gate",
    "evaluate_deribit_box_vs_hl_funding",
    "evaluate_rate_arbitrage",
    "price_european_box_spread",
    "verify_usd_rate_map_snapshot",
]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from . import usd_rate_map
        return getattr(usd_rate_map, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
