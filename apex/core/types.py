"""Core value types shared by research, backtest and live paths."""
from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict
from enum import IntEnum
from typing import Any, Dict, List, Optional


class Side(IntEnum):
    SHORT = -1
    FLAT = 0
    LONG = 1


@dataclass(frozen=True)
class SymbolSpec:
    """Broker contract metadata. Prices and PnL are in quote currency (USD)."""

    symbol: str
    contract_size: float = 1.0          # units per lot (XAUUSD=100 oz, BTCUSD CFD=1)
    vol_min: float = 0.01
    vol_step: float = 0.01
    vol_max: float = 100.0
    tick_size: float = 0.01
    spread: float = 0.0                 # typical spread in price units
    commission_per_lot: float = 0.0     # round-trip commission per lot
    slippage: float = 0.0               # expected adverse slippage per fill, price units
    swap_long: float = 0.0              # quote ccy per lot per night
    swap_short: float = 0.0

    def floor_volume(self, lots: float) -> float:
        """Round DOWN to the volume step. Never rounds risk up."""
        if lots < self.vol_min:
            return 0.0
        steps = math.floor((lots + 1e-12) / self.vol_step)
        return round(steps * self.vol_step, 10)

    def split_volume(self, lots: float) -> List[float]:
        """Split an order larger than vol_max into broker-acceptable chunks."""
        chunks: List[float] = []
        remaining = lots
        while remaining >= self.vol_min - 1e-12:
            c = self.floor_volume(min(remaining, self.vol_max))
            if c <= 0:
                break
            chunks.append(c)
            remaining = round(remaining - c, 10)
        return chunks

    def round_price(self, px: float) -> float:
        return round(round(px / self.tick_size) * self.tick_size, 10)


@dataclass
class TradeRecord:
    """A closed (or partially closed) trade as journaled by backtest and live."""

    trade_id: int
    symbol: str
    strategy: str
    side: int
    entry_time: Any
    entry_price: float
    lots: float
    initial_stop: float
    exit_time: Any = None
    exit_price: float = float("nan")      # volume-weighted average exit
    pnl: float = 0.0                       # net of all costs
    costs: float = 0.0
    r_multiple: float = 0.0
    exit_reason: str = ""
    bars_held: int = 0
    mfe_r: float = 0.0                     # max favourable excursion in R
    mae_r: float = 0.0                     # max adverse excursion in R
    meta_prob: Optional[float] = None
    session: str = ""
    regime: str = ""
    tags: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        for k in ("entry_time", "exit_time"):
            if d[k] is not None:
                d[k] = str(d[k])
        return d
