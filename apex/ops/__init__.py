"""APEX Operations Utilities (Pure Lane A, read-only / paper-shadow kill-switch bridges)."""
from __future__ import annotations

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

__all__ = ["PAPER_SHADOW_ONLY", "LIVE_ORDER_CAPABLE", "EXECUTION_MODE"]
