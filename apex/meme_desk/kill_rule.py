"""Meme desk module kill rule: a one-sided CUSUM on net P&L per trade, with a one-day cooldown (W62, shadow / paper only).

Why. The registered desk latched a module after five losses in a row, for the rest of the run. At the design target of a 35 % win
rate a module performing exactly as expected loses 65 % of its trades, and five losses in a row somewhere in 100 snipes then has
probability 0.995 (exact run-length recursion; ``p_loss_run``). The latch killed good modules by chance, and for good.

Rule (math spec first, GROUND_TRUTH section 6.6).
  x_n   net P&L of the module's n-th closed trade over the SOL committed to it (``net_sol / budget_sol``): a return on stake.
  mu, sd  the module's registered expectation and standard deviation of x (``ModuleExpectation``). Until a module registers its own,
        every module uses PROVISIONAL_DESIGN_TARGET: 35 % of trades win +1.0x stake, 65 % lose -0.4x stake, so
        mu = 0.35 * 1.0 - 0.65 * 0.4 = +0.09 and sd = sqrt(0.35 * 1 + 0.65 * 0.16 - 0.09^2) = 0.6678.
  z_n   (x_n - mu) / sd.
  S_n   max(0, S_{n-1} - z_n - k), S_0 = 0: the lower one-sided CUSUM, which climbs only on results worse than expected.
  alarm S_n >= h. The module takes no new entry for COOLDOWN_MS (one day) from the closing fill, S is reset to 0, and its open
        positions keep their exits. The desk's daily loss cap (DeskLimits.daily_loss_cap_sol) is unchanged and still the fast stop.
  k     0.22 = delta / 2 for a shift of delta = (mu - mu_1) / sd = 0.434, i.e. from +0.09 to mu_1 = -0.20 a trade.
  h     9.3, chosen for a false-kill rate of at most 5 % over 100 trades of a module performing exactly at its expectation.

Calibration (``simulate``; 400,000 seeded paths of 100 trades from the design-target payoffs, 2026-12-04):
  at expectation (+0.09)     killed within 100 trades 4.7 %   (the five-loss latch: 99.5 %)
  zero edge (0.00)           24.7 %, median > 100 trades: with this payoff variance, 100 trades cannot tell zero from +0.09 at 5 %
  -0.10 a trade              74 %, median 65 trades
  -0.20 a trade              99 %, median 35 trades
  -0.40 a trade              100 %, median 19 trades;  every trade a -0.4x loss: 19 trades
A module whose registered payoffs differ in shape (not just mean and sd) recalibrates h with ``simulate`` before it runs.

Deterministic: Decimal arithmetic, no clock, no I/O. Shadow / paper only: nothing here can place an order.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, Iterable, Mapping, Optional, Tuple

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False

ZERO = Decimal(0)
COOLDOWN_MS = 86_400_000


@dataclass(frozen=True)
class ModuleExpectation:
    """Registered expectation and standard deviation of net P&L per trade, over the stake committed (dimensionless)."""

    mean: Decimal
    sd: Decimal
    source: str = "registered"

    def __post_init__(self):
        if not isinstance(self.mean, Decimal) or not isinstance(self.sd, Decimal) or not self.mean.is_finite() \
                or not self.sd.is_finite() or self.sd <= ZERO:
            raise ValueError("expectation needs a finite Decimal mean and a positive finite Decimal sd")


@dataclass(frozen=True)
class CusumRule:
    k: Decimal = Decimal("0.22")
    h: Decimal = Decimal("9.3")
    cooldown_ms: int = COOLDOWN_MS

    def __post_init__(self):
        if not (isinstance(self.k, Decimal) and isinstance(self.h, Decimal) and self.k >= ZERO and self.h > ZERO):
            raise ValueError("k must be >= 0 and h > 0 (Decimal)")
        if type(self.cooldown_ms) is not int or self.cooldown_ms < 0:
            raise ValueError("cooldown_ms must be a non-negative int")


PROVISIONAL_DESIGN_TARGET = ModuleExpectation(Decimal("0.09"), Decimal("0.6678"), "provisional_design_target_35pct_win")
DEFAULT_RULE = CusumRule()


def cusum_step(s: Decimal, x: Decimal, expectation: ModuleExpectation, rule: CusumRule = DEFAULT_RULE) -> Tuple[Decimal, bool]:
    """(new S, alarm). On an alarm S is returned reset to 0, so monitoring restarts after the cooldown."""
    if not isinstance(x, Decimal) or not x.is_finite():
        raise ValueError("trade result must be a finite Decimal")
    z = (x - expectation.mean) / expectation.sd
    s = max(ZERO, s - z - rule.k)
    if s >= rule.h:
        return ZERO, True
    return s, False


@dataclass
class ModuleMonitor:
    """Per-module CUSUM state and cooldowns for one book. Mutable; the shadow runner owns one per book."""

    expectations: Mapping[str, ModuleExpectation]
    rule: CusumRule = DEFAULT_RULE

    def __post_init__(self):
        self.s: Dict[str, Decimal] = {}
        self.cooldown_until_ms: Dict[str, int] = {}
        self.alarms: Dict[str, int] = {}
        self.trades: Dict[str, int] = {}

    def expectation(self, module: str) -> ModuleExpectation:
        return self.expectations.get(module, PROVISIONAL_DESIGN_TARGET)

    def blocked(self, module: str, at_ms: int) -> bool:
        return at_ms < self.cooldown_until_ms.get(module, -1)

    def record(self, module: str, net: Decimal, stake: Decimal, at_ms: int) -> bool:
        """One closed trade. Returns True when it raised an alarm (the module then cools down from at_ms)."""
        if not isinstance(stake, Decimal) or not stake.is_finite() or stake <= ZERO:
            return False                                  # nothing committed: no return to judge
        self.trades[module] = self.trades.get(module, 0) + 1
        s, alarm = cusum_step(self.s.get(module, ZERO), net / stake, self.expectation(module), self.rule)
        self.s[module] = s
        if alarm:
            self.alarms[module] = self.alarms.get(module, 0) + 1
            self.cooldown_until_ms[module] = max(self.cooldown_until_ms.get(module, -1), at_ms + self.rule.cooldown_ms)
        return alarm

    def any_blocked(self, at_ms: int) -> bool:
        return any(at_ms < until for until in self.cooldown_until_ms.values())

    def snapshot(self, at_ms: Optional[int] = None) -> dict:
        return {
            "rule": {"kind": "one_sided_cusum", "k": str(self.rule.k), "h": str(self.rule.h), "cooldown_ms": self.rule.cooldown_ms},
            "statistic": {m: str(v) for m, v in sorted(self.s.items())},
            "alarms": dict(sorted(self.alarms.items())),
            "trades": dict(sorted(self.trades.items())),
            "cooldown_until_ms": dict(sorted(self.cooldown_until_ms.items())),
            "in_cooldown": sorted(m for m, u in self.cooldown_until_ms.items() if at_ms is not None and at_ms < u),
            "expectation_source": {m: self.expectation(m).source for m in sorted(self.trades)},
        }


# ------------------------------------------------------------------------------------------------ calibration helpers
def p_loss_run(trades: int = 100, run: int = 5, p_loss: float = 0.65) -> float:
    """Probability of at least one run of `run` losses in a row within `trades` independent trades (exact recursion)."""
    state = [1.0] + [0.0] * (run - 1)                     # probability of the current run length, no run completed yet
    hit = 0.0
    for _ in range(trades):
        new = [0.0] * run
        new[0] = sum(state) * (1 - p_loss)
        for j in range(run - 1):
            new[j + 1] += state[j] * p_loss
        hit += state[run - 1] * p_loss
        state = new
    return hit


def simulate(p_win: float, win: Decimal, loss: Decimal, *, paths: int, trades: int = 100, seed: int = 0,
             expectation: ModuleExpectation = PROVISIONAL_DESIGN_TARGET, rule: CusumRule = DEFAULT_RULE) -> Tuple[float, list]:
    """(share of paths alarmed within `trades`, first-alarm trade per path or trades + 1). Two-point payoffs, seeded."""
    rng = random.Random(seed)
    firsts = []
    for _ in range(paths):
        s, first = ZERO, trades + 1
        for t in range(1, trades + 1):
            s, alarm = cusum_step(s, win if rng.random() < p_win else loss, expectation, rule)
            if alarm:
                first = t
                break
        firsts.append(first)
    return sum(f <= trades for f in firsts) / paths, firsts


def p_win_for_mean(mean: float, win: float = 1.0, loss: float = -0.4) -> float:
    return (mean - loss) / (win - loss)


def results_iter(results: Iterable[Decimal], expectation: ModuleExpectation = PROVISIONAL_DESIGN_TARGET,
                 rule: CusumRule = DEFAULT_RULE) -> Optional[int]:
    """The 1-based trade at which a fixed sequence of returns on stake first alarms, or None."""
    s = ZERO
    for i, x in enumerate(results, 1):
        s, alarm = cusum_step(s, x, expectation, rule)
        if alarm:
            return i
    return None
