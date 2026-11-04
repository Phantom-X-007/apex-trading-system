"""Trade lifecycle state machine, the single exit implementation for backtest, paper and live.

Unifies:
  * MQL TradeBounds: fixed initial stop, N-rung TP ladder, trailing after TP1 that only ratchets
  * FRAMA-V3: break-even after TP1, profit-lock giveback, time exit
  * crypto-bot: staged states (INITIAL → TP_HIT → PROTECTED → RUNNER), thesis decay,
    structure-failure exit, opposite-signal exit/reverse

Price convention: bars are BID. A long enters at ask (= bid + spread) and exits at bid. A short
enters at bid and exits at ask, so its stop/TP triggers compare against (bar price + spread).

Intrabar ordering is conservative: gap at open first, then the ADVERSE extreme (stop), then the
favourable extreme (TPs). The trailing stop is ratcheted from the bar's favourable extreme only
after the bar, so the same bar is never used both to raise a stop and to trigger it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import numpy as np

from ..alpha.base import LifecycleConfig

INITIAL, TP_HIT, PROTECTED, CLOSED = "INITIAL", "TP_HIT", "PROTECTED", "CLOSED"


@dataclass
class Fill:
    lots: float
    price: float
    reason: str
    market: bool  # market fills pay slippage; limit (TP) fills do not


@dataclass
class ManagedTrade:
    side: int
    entry_price: float
    lots: float
    stop_dist: float
    tp_dist: float
    trail_dist: float
    cfg: LifecycleConfig
    spread: float = 0.0
    invalidation: Optional[float] = None
    vol_step: float = 0.01

    # runtime state
    state: str = INITIAL
    stop: float = 0.0
    tps: List[float] = field(default_factory=list)
    tp_idx: int = 0
    remaining: float = 0.0
    trailing: bool = False
    best: float = 0.0
    worst: float = 0.0
    bars: int = 0
    strength_hist: List[float] = field(default_factory=list)

    def __post_init__(self):
        s = self.side
        self.stop = self.entry_price - s * self.stop_dist
        self.tps = [self.entry_price + s * self.tp_dist * m for m in self.cfg.tp_mults]
        self.remaining = self.lots
        self.trailing = self.cfg.trail_after_tp == 0
        self.best = self.entry_price
        self.worst = self.entry_price

    # ------------------------------------------------------------------ helpers
    @property
    def risk_per_unit(self) -> float:
        return self.stop_dist

    def _fav(self, h: float, l: float) -> float:
        """Favourable extreme in the side's exit-price terms."""
        return h if self.side > 0 else l + self.spread

    def _adv(self, h: float, l: float) -> float:
        return l if self.side > 0 else h + self.spread

    def _exit_px(self, bid: float) -> float:
        return bid if self.side > 0 else bid + self.spread

    def _crossed_stop(self, px: float) -> bool:
        return px <= self.stop if self.side > 0 else px >= self.stop

    def _reached(self, px: float, level: float) -> bool:
        return px >= level if self.side > 0 else px <= level

    def r_of(self, px: float) -> float:
        return self.side * (px - self.entry_price) / self.stop_dist if self.stop_dist > 0 else 0.0

    def _qty_for_tp(self, i: int) -> float:
        if i == len(self.tps) - 1:
            return self.remaining
        q = self.lots * self.cfg.tp_fracs[i]
        q = np.floor(q / self.vol_step + 1e-9) * self.vol_step
        q = min(q, self.remaining)
        # do not leave a dangling sub-step remainder (algo.mqh "dangly little amount")
        if self.remaining - q < self.vol_step - 1e-12:
            q = self.remaining
        return round(q, 10)

    def _after_tp(self):
        self.state = TP_HIT
        hits = self.tp_idx
        if self.cfg.trail_after_tp >= 0 and hits >= self.cfg.trail_after_tp:
            self.trailing = True
        if self.cfg.breakeven_after_tp >= 0 and hits >= self.cfg.breakeven_after_tp:
            be = self.entry_price + self.side * self.cfg.be_offset_r * self.stop_dist
            self._ratchet(be)
            self.state = PROTECTED

    def _ratchet(self, new_stop: float):
        if self.side > 0:
            self.stop = max(self.stop, new_stop)
        else:
            self.stop = min(self.stop, new_stop)

    def close_all(self, price: float, reason: str, market: bool = True) -> List[Fill]:
        if self.remaining <= 0:
            return []
        f = Fill(self.remaining, price, reason, market)
        self.remaining = 0.0
        self.state = CLOSED
        return [f]

    # ------------------------------------------------------------------ bar update
    def on_bar(self, o: float, h: float, l: float, c: float) -> List[Fill]:
        """Advance one bar. Returns fills (possibly several partial TPs, or a stop)."""
        if self.state == CLOSED:
            return []
        self.bars += 1
        fills: List[Fill] = []
        eo = self._exit_px(o)
        # 1) gap through the stop at the open
        if self._crossed_stop(eo):
            return self.close_all(eo, "stop_gap")
        # 2) gap through TP levels at the open fills at the (better) open price
        while self.tp_idx < len(self.tps) and self._reached(eo, self.tps[self.tp_idx]):
            q = self._qty_for_tp(self.tp_idx)
            if q > 0:
                fills.append(Fill(q, eo, f"tp{self.tp_idx + 1}", False))
            self.remaining = round(self.remaining - q, 10)
            self.tp_idx += 1
            self._after_tp()
            if self.remaining <= 0:
                self.state = CLOSED
                return fills
        # 3) adverse extreme first
        adv = self._adv(h, l)
        self.worst = min(self.worst, adv) if self.side > 0 else max(self.worst, adv)
        if self._crossed_stop(adv):
            reason = "trail_stop" if self.trailing else ("breakeven" if self.state == PROTECTED else "stop")
            return fills + self.close_all(self.stop, reason)
        # 4) favourable extreme: walk the ladder
        fav = self._fav(h, l)
        while self.tp_idx < len(self.tps) and self._reached(fav, self.tps[self.tp_idx]):
            lvl = self.tps[self.tp_idx]
            q = self._qty_for_tp(self.tp_idx)
            if q > 0:
                fills.append(Fill(q, lvl, f"tp{self.tp_idx + 1}", False))
            self.remaining = round(self.remaining - q, 10)
            self.tp_idx += 1
            self._after_tp()
            if self.remaining <= 0:
                self.state = CLOSED
                return fills
        self.best = max(self.best, fav) if self.side > 0 else min(self.best, fav)
        # 5) end-of-bar management
        if self.trailing:
            self._ratchet(self.best - self.side * self.trail_dist)
        ec = self._exit_px(c)
        g = self.cfg.profit_lock_giveback
        if g > 0:
            peak_r = self.r_of(self.best)
            if peak_r >= self.cfg.profit_lock_min_r and self.r_of(ec) < peak_r * (1 - g):
                return fills + self.close_all(ec, "profit_lock")
        if self.cfg.max_bars and self.bars >= self.cfg.max_bars:
            return fills + self.close_all(ec, "time_stop")
        if self.cfg.structure_exit and self.invalidation is not None and np.isfinite(self.invalidation):
            if (self.side > 0 and c < self.invalidation) or (self.side < 0 and c > self.invalidation):
                return fills + self.close_all(ec, "structure_fail")
        return fills

    def on_tick(self, bid: float) -> List[Fill]:
        """Live path: check stop and TPs against one quote, ratchet the trail immediately (as the EA
        did on every tick). Bar-count logic (time stop, profit lock, structure) stays in on_bar_close."""
        if self.state == CLOSED:
            return []
        px = self._exit_px(bid)
        if self._crossed_stop(px):
            reason = "trail_stop" if self.trailing else ("breakeven" if self.state == PROTECTED else "stop")
            return self.close_all(px, reason)
        fills: List[Fill] = []
        while self.tp_idx < len(self.tps) and self._reached(px, self.tps[self.tp_idx]):
            q = self._qty_for_tp(self.tp_idx)
            if q > 0:  # a rung smaller than the volume step advances the ladder without an order
                fills.append(Fill(q, px, f"tp{self.tp_idx + 1}", True))
            self.remaining = round(self.remaining - q, 10)
            self.tp_idx += 1
            self._after_tp()
            if self.remaining <= 0:
                self.state = CLOSED
                return fills
        self.best = max(self.best, px) if self.side > 0 else min(self.best, px)
        self.worst = min(self.worst, px) if self.side > 0 else max(self.worst, px)
        if self.trailing:
            self._ratchet(self.best - self.side * self.trail_dist)
        return fills

    def on_bar_close(self, c: float) -> List[Fill]:
        """Live path: end-of-bar rules for a bar whose ticks were already fed through on_tick."""
        if self.state == CLOSED:
            return []
        self.bars += 1
        ec = self._exit_px(c)
        g = self.cfg.profit_lock_giveback
        if g > 0:
            peak_r = self.r_of(self.best)
            if peak_r >= self.cfg.profit_lock_min_r and self.r_of(ec) < peak_r * (1 - g):
                return self.close_all(ec, "profit_lock")
        if self.cfg.max_bars and self.bars >= self.cfg.max_bars:
            return self.close_all(ec, "time_stop")
        if self.cfg.structure_exit and self.invalidation is not None and np.isfinite(self.invalidation):
            if (self.side > 0 and c < self.invalidation) or (self.side < 0 and c > self.invalidation):
                return self.close_all(ec, "structure_fail")
        return []

    def snapshot(self) -> dict:
        d = {k: getattr(self, k) for k in ("side", "entry_price", "lots", "stop_dist", "tp_dist", "trail_dist", "spread",
                                            "invalidation", "vol_step", "state", "stop", "tps", "tp_idx", "remaining",
                                            "trailing", "best", "worst", "bars")}
        return d

    @classmethod
    def restore(cls, d: dict, cfg: LifecycleConfig) -> "ManagedTrade":
        t = cls(d["side"], d["entry_price"], d["lots"], d["stop_dist"], d["tp_dist"], d["trail_dist"], cfg,
                d.get("spread", 0.0), d.get("invalidation"), d.get("vol_step", 0.01))
        for k in ("state", "stop", "tps", "tp_idx", "remaining", "trailing", "best", "worst", "bars"):
            setattr(t, k, d[k])
        return t

    def on_signal(self, strength: float, side: int) -> Optional[str]:
        """Feed the latest signal for this symbol. Returns an exit reason if the thesis is dead."""
        if self.state == CLOSED:
            return None
        self.strength_hist.append(side * strength * self.side if side != 0 else (self.strength_hist[-1] if self.strength_hist else 0.0))
        if side == -self.side and self.cfg.exit_on_opposite:
            return "opposite_signal"
        if self.cfg.thesis_decay and self.bars >= self.cfg.decay_min_bars and len(self.strength_hist) >= self.cfg.decay_window:
            y = np.asarray(self.strength_hist[-self.cfg.decay_window:])
            slope = np.polyfit(np.arange(len(y)), y, 1)[0]
            if slope < self.cfg.decay_slope and self.r_of(self.best) < 1.0:
                return "thesis_decay"
        return None

    def mfe_mae_r(self) -> Tuple[float, float]:
        return self.r_of(self.best), self.r_of(self.worst)
