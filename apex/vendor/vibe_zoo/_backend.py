"""Vibe-Trading's factors/_backend.py, reduced for APEX: bottleneck when installed, else the pandas path (identical results, slower).
Upstream read an env var through its own config module; APEX has none, so that switch is gone."""
from __future__ import annotations

from numpy.lib.stride_tricks import sliding_window_view

try:
    import bottleneck as bn
    HAS_BOTTLENECK = True
except ImportError:
    bn = None
    HAS_BOTTLENECK = False

__all__ = ["HAS_BOTTLENECK", "bn", "sliding_window_view"]
