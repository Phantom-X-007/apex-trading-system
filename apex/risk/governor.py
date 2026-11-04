"""Risk governor: position sizing and account-level limits.

Sizing:  risk_$ = equity × risk_pct × session_weight × kelly_scale(p) × dd_throttle
         lots   = floor_to_step(risk_$ / (stop_distance × contract_size))
Limits:  daily loss halt, peak-drawdown kill switch, loss-streak cooldown,
         max lots, same-direction exposure cap across correlated symbols.

Defaults are deliberately conservative (0.5 % base risk). The crypto-bot ran 3.7 %, and
its own "minimum safe" profile asked for 2 %.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, Optional

from ..core.types import SymbolSpec


@dataclass
class RiskConfig:
    risk_pct: float = 0.005
    max_risk_pct: float = 0.015          # hard ceiling after all multipliers
    use_kelly: bool = True               # only applies when a meta probability is supplied
    kelly_fraction: float = 0.25
    min_prob: float = 0.0                # meta-filter: skip trades below this p(win)
    daily_loss_pct: float = 0.03         # stop opening new trades for the day after this loss
    dd_throttle_start: float = 0.05      # start de-risking at this drawdown from peak
    dd_kill: float = 0.20                # stop trading entirely at this drawdown
    loss_streak: int = 5                 # consecutive losers before cooldown
    cooldown_bars: int = 48
    max_lots: float = 50.0
    max_same_dir_risk_pct: float = 0.02  # cap on open risk in one direction across a correlation group


@dataclass
class SizingDecision:
    lots: float
    risk_amount: float
    multiplier: float
    rejected: bool = False
    reason: str = ""


@dataclass
class RiskGovernor:
    cfg: RiskConfig
    peak_equity: float = 0.0
    day: Optional[object] = None
    day_start_equity: float = 0.0
    streak: int = 0
    cooldown_left: int = 0
    killed: bool = False
    open_risk: Dict[str, float] = field(default_factory=dict)  # "group:side" -> risk_$

    def on_bar(self, ts, equity: float):
        self.peak_equity = max(self.peak_equity, equity)
        d = ts.date() if hasattr(ts, "date") else ts
        if d != self.day:
            self.day = d
            self.day_start_equity = equity
        if self.cooldown_left > 0:
            self.cooldown_left -= 1
        if self.peak_equity > 0 and 1 - equity / self.peak_equity >= self.cfg.dd_kill:
            self.killed = True

    def on_trade_closed(self, pnl: float):
        if pnl < 0:
            self.streak += 1
            if self.streak >= self.cfg.loss_streak:
                self.cooldown_left = self.cfg.cooldown_bars
                self.streak = 0
        elif pnl > 0:
            self.streak = 0

    def dd_throttle(self, equity: float) -> float:
        if self.peak_equity <= 0:
            return 1.0
        dd = 1 - equity / self.peak_equity
        s, k = self.cfg.dd_throttle_start, self.cfg.dd_kill
        if dd <= s:
            return 1.0
        return max(0.0, 1 - (dd - s) / max(k - s, 1e-9)) ** 2 * 0.75 + 0.25 if dd < k else 0.0

    def kelly_scale(self, p: Optional[float], payoff: float) -> float:
        """Map meta p(win) and payoff ratio b to a multiplier on base risk.
        Full Kelly f* = p - (1-p)/b; we take kelly_fraction·f* relative to base risk, clamped."""
        if p is None or not self.cfg.use_kelly or not math.isfinite(p):
            return 1.0
        b = max(payoff, 0.1)
        f = p - (1 - p) / b
        if f <= 0:
            return 0.0
        return min(self.cfg.kelly_fraction * f / self.cfg.risk_pct, self.cfg.max_risk_pct / self.cfg.risk_pct)

    def can_open(self, equity: float) -> Optional[str]:
        if self.killed:
            return "dd_kill"
        if self.cooldown_left > 0:
            return "loss_streak_cooldown"
        if self.day_start_equity > 0 and 1 - equity / self.day_start_equity >= self.cfg.daily_loss_pct:
            return "daily_loss_halt"
        return None

    def size(self, spec: SymbolSpec, equity: float, stop_dist: float, size_mult: float = 1.0,
             prob: Optional[float] = None, payoff: float = 1.5, group: str = "", side: int = 0) -> SizingDecision:
        block = self.can_open(equity)
        if block:
            return SizingDecision(0.0, 0.0, 0.0, True, block)
        if not (stop_dist > 0) or not math.isfinite(stop_dist):
            return SizingDecision(0.0, 0.0, 0.0, True, "invalid_stop")
        if prob is not None and prob < self.cfg.min_prob:
            return SizingDecision(0.0, 0.0, 0.0, True, "meta_filter")
        mult = size_mult * self.kelly_scale(prob, payoff) * self.dd_throttle(equity)
        risk_pct = min(self.cfg.risk_pct * mult, self.cfg.max_risk_pct)
        if risk_pct <= 0:
            return SizingDecision(0.0, 0.0, mult, True, "zero_edge")
        risk_amt = equity * risk_pct
        key = f"{group}:{side}"
        if group:
            room = equity * self.cfg.max_same_dir_risk_pct - self.open_risk.get(key, 0.0)
            if room <= 0:
                return SizingDecision(0.0, 0.0, mult, True, "same_dir_exposure")
            risk_amt = min(risk_amt, room)
        lots = spec.floor_volume(min(risk_amt / (stop_dist * spec.contract_size), self.cfg.max_lots))
        if lots <= 0:
            return SizingDecision(0.0, risk_amt, mult, True, "below_min_lot")
        actual = lots * stop_dist * spec.contract_size
        return SizingDecision(lots, actual, mult)

    def register_open(self, group: str, side: int, risk_amt: float):
        if group:
            k = f"{group}:{side}"
            self.open_risk[k] = self.open_risk.get(k, 0.0) + risk_amt

    def register_close(self, group: str, side: int, risk_amt: float):
        if group:
            k = f"{group}:{side}"
            self.open_risk[k] = max(0.0, self.open_risk.get(k, 0.0) - risk_amt)
