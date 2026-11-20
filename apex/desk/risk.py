"""The Risk Officer: plain code. It is the only producer of RiskDecision, and the Executioner accepts nothing else.

Takes the good parts of Throne's GlobalRiskManager (a single gate above everything, a reason for every block) and
tighter limits than its defaults, which allowed 156 concurrent positions. It holds no LLM client and reads no
analyst output.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, Iterable, List


@dataclass(frozen=True)
class RiskLimits:
    max_gross: float = 3.0            # sum of |notional| / equity, the book's own cap
    max_coin: float = 0.30            # |notional| / equity for one coin
    max_turnover: float = 2.0         # traded notional / equity in one cycle; above this the whole cycle is held
    max_data_age_h: float = 3.0       # same freshness limit as the paper book


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    targets: Dict[str, float]         # coin -> weight (notional / equity). Empty with approved=True means go flat.
    reason: str = ""
    notes: List[str] = field(default_factory=list)
    cycle_id: str = ""


def flatten_decision(reason: str, cycle_id: str) -> RiskDecision:
    """Operator flatten or kill, and circuit level 5. Reducing risk is never blocked by the checks below."""
    return RiskDecision(True, {}, reason=reason, notes=[f"flatten: {reason}"], cycle_id=cycle_id)


def review(targets: Dict[str, float], current: Dict[str, float], equity: float, data_age_h: float, *, cycle_id: str,
           limits: RiskLimits = RiskLimits(), paused: bool = False, level: int = 0, size_scale: float = 1.0,
           disabled_symbols: Iterable[str] = ()) -> RiskDecision:
    """targets and current are weights of equity. Holding (approved=False) sends no orders, including no exits."""
    hold = lambda why: RiskDecision(False, {}, reason=why, cycle_id=cycle_id)
    if not math.isfinite(equity) or equity <= 0:
        return hold(f"bad equity {equity}")
    if any(not math.isfinite(v) or v < 0 for v in (
            limits.max_gross, limits.max_coin, limits.max_turnover, limits.max_data_age_h)):
        return hold("invalid risk limits")
    if not math.isfinite(size_scale) or size_scale < 0:
        return hold("invalid size scale")
    if any(not math.isfinite(w) for w in current.values()):
        return hold("invalid current positions")
    if paused:
        return hold("operator_paused")
    if not math.isfinite(data_age_h) or data_age_h < 0 or data_age_h > limits.max_data_age_h:
        return hold(f"stale data: {data_age_h:.1f} h old")
    notes, out = [], {}
    disabled = set(disabled_symbols)
    for c, w in targets.items():
        if not math.isfinite(w):
            notes.append(f"{c}: non-finite target dropped, position held")
            out[c] = current.get(c, 0.0)
            continue
        if c in disabled:
            notes.append(f"{c}: disabled by operator, target 0")
            w = 0.0
        w *= size_scale
        if abs(w) > limits.max_coin:
            notes.append(f"{c}: {w:+.3f} clipped to the {limits.max_coin:.2f} coin cap")
            w = math.copysign(limits.max_coin, w)
        out[c] = w
    for c in current:                                         # a holding with no target goes to zero
        if c not in out:
            out[c] = 0.0
    gross = sum(abs(w) for w in out.values())
    if gross > limits.max_gross:
        k = limits.max_gross / gross
        out = {c: w * k for c, w in out.items()}
        notes.append(f"gross {gross:.2f} scaled to {limits.max_gross:.2f}")
    if level >= 4:                                            # circuit level 4: reductions only, no new or larger positions
        for c, w in out.items():
            cur = current.get(c, 0.0)
            if w * cur <= 0:
                out[c] = 0.0
            elif abs(w) > abs(cur):
                out[c] = cur
        notes.append(f"circuit level {level}: reductions only")
    turnover = sum(abs(out.get(c, 0.0) - current.get(c, 0.0)) for c in sorted(set(out) | set(current)))
    if turnover > limits.max_turnover:
        return hold(f"turnover {turnover:.2f} exceeds {limits.max_turnover:.2f}")
    return RiskDecision(True, out, reason="ok", notes=notes, cycle_id=cycle_id)
