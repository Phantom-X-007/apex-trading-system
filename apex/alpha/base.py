"""Alpha interface.

An alpha turns OHLCV (+ shared context) into an *event* frame: one row per bar, `side != 0`
only on bars where a fresh entry trigger fires at that bar's close. Execution happens at the
next bar's open. Distances are price units and are decided at signal time so the lifecycle
is fully specified before entry.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Dict, List

import numpy as np
import pandas as pd

SIGNAL_COLUMNS = ["side", "strength", "stop_dist", "tp_dist", "trail_dist", "invalidation", "size_mult"]


@dataclass
class LifecycleConfig:
    """How a trade is harvested once open (shared by backtest, paper and live)."""

    tp_mults: List[float] = field(default_factory=lambda: [1.0])   # TP prices = entry ± tp_dist × mult
    tp_fracs: List[float] = field(default_factory=lambda: [1.0])   # fraction of INITIAL lots closed at each TP
    trail_after_tp: int = 1          # start trailing after this many TPs (0 = immediately, -1 = never)
    breakeven_after_tp: int = -1     # move stop to entry (+offset) after this many TPs (-1 = never)
    be_offset_r: float = 0.0
    profit_lock_giveback: float = 0.0   # exit if open profit gives back this fraction of peak (0 = off)
    profit_lock_min_r: float = 1.5
    max_bars: int = 0                # time stop (0 = off)
    exit_on_opposite: bool = True
    reverse_on_opposite: bool = False
    structure_exit: bool = True      # exit on close beyond the signal's invalidation level
    thesis_decay: bool = False       # exit when signal strength decays (crypto-bot thesis engine, simplified)
    decay_window: int = 6
    decay_min_bars: int = 6
    decay_slope: float = -0.03

    def __post_init__(self):
        if len(self.tp_mults) != len(self.tp_fracs):
            raise ValueError("tp_mults and tp_fracs must have equal length")

    @staticmethod
    def weighted_ladder(n: int, interval: float) -> "LifecycleConfig":
        """The MQL TradeBounds ladder: level i at tp×(1+interval·i), closing (n-i)/Σ of the initial size."""
        w = np.arange(n, 0, -1, dtype=float)
        return LifecycleConfig(tp_mults=[1.0 + interval * i for i in range(n)], tp_fracs=list(w / w.sum()))


class Alpha(ABC):
    name: str = "alpha"
    #: multiplier on signal strength per regime, used by the arbiter
    regime_affinity: Dict[str, float] = {"trend_up": 1.0, "trend_down": 1.0, "range": 1.0, "chaos": 0.5, "dead": 0.0}

    def __init__(self, params: Dict | None = None, lifecycle: LifecycleConfig | None = None):
        self.params = {**self.default_params(), **(params or {})}
        self.lifecycle = lifecycle or self.default_lifecycle()

    @classmethod
    def default_params(cls) -> Dict:
        return {}

    def default_lifecycle(self) -> LifecycleConfig:
        return LifecycleConfig()

    @abstractmethod
    def signals(self, df: pd.DataFrame, ctx: pd.DataFrame) -> pd.DataFrame:
        """Return a frame indexed like df with SIGNAL_COLUMNS."""

    def search_space(self) -> Dict[str, tuple]:
        """Parameter ranges for optimisation: name -> (low, high, kind) with kind in {'int','float'}."""
        return {}

    @staticmethod
    def empty(df: pd.DataFrame) -> pd.DataFrame:
        out = pd.DataFrame(index=df.index)
        out["side"] = 0
        out["strength"] = 0.0
        for c in ("stop_dist", "tp_dist", "trail_dist", "invalidation"):
            out[c] = np.nan
        out["size_mult"] = 1.0
        return out
