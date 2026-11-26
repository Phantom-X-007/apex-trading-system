"""Inventory and loss limits with a kill switch, as a pure state machine (no I/O, no wall clock).

Spec (docs/pending/hl_mm_engine.md, "Inventory and risk"): the cap on |inventory| is enforced by the policy (4 quote sizes). This book
watches equity = cash + inventory x mid - fees, and trips when the loss since the UTC hour's start reaches `hour_loss_bp` of the cap's
notional, or the loss since the UTC day's start reaches `day_loss_bp`. A trip asks the engine to cancel everything and flatten, and
blocks quoting until the end of that hour (hour trip) or day (day trip). A halt (the operator's kill switch) blocks until cleared.
The risk book can only take risk off: it never asks for a quote.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

HOUR_MS = 3_600_000
DAY_MS = 86_400_000


@dataclass(frozen=True)
class Limits:
    cap_notional_usd: float           # the inventory cap's notional (inv_max x mid); the base of the loss limits
    hour_loss_bp: float = 50.0
    day_loss_bp: float = 150.0
    stale_ms: int = 2_000             # quotes older than this as seen: both sides pulled

    @property
    def hour_loss_usd(self) -> float:
        return self.cap_notional_usd * self.hour_loss_bp * 1e-4

    @property
    def day_loss_usd(self) -> float:
        return self.cap_notional_usd * self.day_loss_bp * 1e-4


@dataclass
class RiskBook:
    limits: Limits
    hour_start: Optional[int] = None
    day_start: Optional[int] = None
    eq_hour: float = 0.0
    eq_day: float = 0.0
    blocked_until: int = -1
    halted: bool = False
    trips: list = field(default_factory=list)

    def check(self, t: int, equity: float) -> Optional[str]:
        """Called at decisions with the equity as seen. Returns "hour" or "day" when this call trips, else None."""
        h, d = t - t % HOUR_MS, t - t % DAY_MS
        if self.day_start != d:
            self.day_start, self.eq_day = d, equity
        if self.hour_start != h:
            self.hour_start, self.eq_hour = h, equity
        if not math.isfinite(equity) or t < self.blocked_until:
            return None
        if self.eq_day - equity >= self.limits.day_loss_usd:
            self.blocked_until = d + DAY_MS
            self.trips.append((t, "day", round(self.eq_day - equity, 6)))
            return "day"
        if self.eq_hour - equity >= self.limits.hour_loss_usd:
            self.blocked_until = h + HOUR_MS
            self.trips.append((t, "hour", round(self.eq_hour - equity, 6)))
            return "hour"
        return None

    def may_quote(self, t: int) -> bool:
        return not self.halted and t >= self.blocked_until

    def halt(self) -> None:
        """The kill switch: no new quotes until `resume`. Cancels and flattens are the engine's job and are never blocked."""
        self.halted = True

    def resume(self) -> None:
        self.halted = False
