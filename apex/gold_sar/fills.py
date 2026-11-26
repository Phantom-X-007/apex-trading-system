"""Where an order fills. Kept apart from the state machine and from the fee model so a parity test against another engine can swap it.

Rule (registration, "Fill model and costs"):
  - a stop or SL triggers at the first tick at or through its level: sells on the bid, buys on the ask;
  - it fills at that tick's bid (sell) or ask (buy), so a gap through the level fills at the gap price;
  - plus adverse slippage of tick x min(cap, a x max(0, n - n0)) where n is the number of quote updates in the 1 s up to and including the tick
    (the "tick speed"; for Binance aggTrades one aggTrade is one update);
  - stresses: `extra_stop_ticks` more ticks on every stop and SL fill (the +1 tick test), `extra_half_spread` = 1 makes every fill pay half a spread
    more (part of the double-cost test);
  - market orders (session closes, the controls) fill at the touch with the same speed slippage but without the extra stop ticks.

`parity()` is the Strategy Tester's rule: the triggering tick's price, no extra slippage.
"""
from __future__ import annotations

from dataclasses import dataclass, replace

try:
    from numba import njit
except ImportError:                                       # pragma: no cover - numba is on the PC and in requirements.lock
    def njit(*a, **k):
        return (lambda f: f) if not (a and callable(a[0])) else a[0]


@dataclass(frozen=True)
class FillModel:
    tick: float = 0.01
    slip_per_update: float = 0.25    # ticks of slippage per update above the free ones
    free_updates: float = 4.0        # updates in 1 s that cost nothing extra
    cap_ticks: float = 10.0          # cap on the speed slippage
    extra_stop_ticks: float = 0.0    # +1 tick stress
    extra_half_spread: float = 0.0   # double-cost stress

    def plus_one_tick(self) -> "FillModel":
        return replace(self, extra_stop_ticks=self.extra_stop_ticks + 1.0)

    def doubled(self) -> "FillModel":
        return replace(self, extra_half_spread=1.0)

    @staticmethod
    def parity(tick: float) -> "FillModel":
        return FillModel(tick=tick, slip_per_update=0.0, free_updates=0.0, cap_ticks=0.0)


@njit(cache=True)
def slip_ticks(n_updates, a, n0, cap):
    x = a * (n_updates - n0)
    if x < 0.0:
        x = 0.0
    if x > cap:
        x = cap
    return x


@njit(cache=True)
def fill_price(side, bid, ask, n_updates, tick, a, n0, cap, extra_ticks, extra_half, is_stop):
    """side +1 buys at the ask, -1 sells at the bid; returns the fill price including adverse slippage."""
    base = ask if side > 0 else bid
    s = slip_ticks(n_updates, a, n0, cap)
    if is_stop:
        s += extra_ticks
    adverse = s * tick + extra_half * 0.5 * (ask - bid)
    return base + side * adverse
