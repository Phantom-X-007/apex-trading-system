"""APEX Session Desk (S1–S3) & Maker-Only `hour_season` Research Package.

Pure Lane A offline research package (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`). Zero live keys, zero order paths, zero network I/O.
"""
from __future__ import annotations

from typing import Any

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

__all__ = [
    "BINANCE_TAKER_SIDE_BP",
    "CRYPTO_SESSION_NAMES",
    "EXECUTION_MODE",
    "FIRM_SR_SD",
    "GROSS_SIDE_BP",
    "HL_MAKER_SIDE_BP",
    "HL_TAKER_SIDE_BP",
    "LIVE_ORDER_CAPABLE",
    "MAKER_VIP_ADVERSE_STRESS_BP",
    "MAKER_VIP_SIDE_BP",
    "PAPER_SHADOW_ONLY",
    "SCHEMA",
    "XYZ_GROWTH_MAKER_BP",
    "XYZ_GROWTH_TAKER_BP",
    "XYZ_STANDARD_MAKER_BP",
    "XYZ_STANDARD_TAKER_BP",
    "SessionDeskValidationError",
    "align_funding_to_bars",
    "build_crypto_session_masks",
    "build_s2_overnight_intraday_returns",
    "build_session_desk_sealed_snapshot",
    "classify_us_equity_session",
    "compute_bar_returns",
    "compute_s1_prefix_sha256",
    "compute_s2_prefix_sha256",
    "compute_s2_tug_of_war_weights",
    "evaluate_cost_matrix",
    "is_us_cash_session",
    "learn_hour_season_schedule",
    "run_hour_season_maker_rerun",
    "run_real_local_session_study",
    "run_s1_xyz_overnight",
    "run_s2_tug_of_war",
    "run_s3_crypto_decomposition",
    "simulate_session_schedule",
    "verify_s2_prefix_causality",
    "verify_session_desk_snapshot",
]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from . import session_desk
        return getattr(session_desk, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
