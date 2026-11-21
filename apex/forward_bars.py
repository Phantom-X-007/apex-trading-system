"""The extra bar a forward paper book must clear before it reads CANDIDATE, on top of the bar registered for it (audit S07, 2026-11-21).

Why: a book with no edge at all passes the registered forward bars (12 weeks and a 4 % annualised return; or Sharpe above 0.5 and a
net gain) about 40 % of the time at the date, and because the verdict is read again every day after it, about 65 % of such books read
CANDIDATE at some point in their first year (scripts/forward_bar_odds.py simulates both, with the verdict functions themselves).

The added bar: at fixed looks (LOOKS, in the verdict's own weeks), the book's probabilistic Sharpe ratio against zero on its record up
to that look (Bailey and Lopez de Prado, apex.backtest.metrics.probabilistic_sharpe; fewer than 10 rows reads 0) is at least PSR_MIN.
Between looks the reading of the latest look holds, so a book gets len(LOOKS) chances, not one a day, and PSR_MIN splits FALSE_PASS
over them. A book that meets its registered bar but not this one stays COLLECTING, with the reason in "bar_note"; this file never turns
anything into FAILED. Stricter only: no FAILED or COLLECTING verdict changes, and nothing here trades (no runner reads CANDIDATE).

The numbers are the owner's to set. Change them here and run
    python scripts/forward_bar_odds.py
to see, for every bar, how often a book with no edge passes (false CANDIDATEs) and how often one with a real edge does (power).
tests/test_forward_bars.py holds a no-edge book's chance of ever reading CANDIDATE to FALSE_PASS (plus simulation error).
"""
from __future__ import annotations

from typing import Callable, Iterable, Optional

import pandas as pd

FALSE_PASS = 0.05               # the chance, over its whole life, that a book with no edge reads CANDIDATE
LOOKS = (12, 26, 52)            # weeks at which the record is read; after the last, its reading holds
PSR_MIN = 1 - FALSE_PASS / len(LOOKS)       # 0.983 with the numbers above


def psr(daily: Iterable[float]) -> float:
    from .backtest.metrics import probabilistic_sharpe
    r = pd.Series(daily, dtype=float).dropna()
    if len(r) >= 10 and r.std() == 0:                 # a record that never moved: certain if it gains, nothing if not
        return 1.0 if r.mean() > 0 else 0.0
    return float(probabilistic_sharpe(r, 0.0))


def look(weeks: int) -> Optional[int]:
    """The latest look at or before `weeks`, or None before the first."""
    done = [w for w in LOOKS if w <= weeks]
    return max(done) if done else None


def gate(out: dict, daily: pd.Series, upto: Optional[Callable[[int], pd.Series]] = None) -> dict:
    """Apply the added bar to a verdict its registered rule just produced; returns the same dict. upto(w) is the record as it stood at
    week w of the verdict's own count; by default its first 7 * w rows (the verdicts whose weeks are rows // 7)."""
    if out.get("verdict") != "CANDIDATE":
        return out
    w = look(int(out.get("weeks") or 0))
    p = psr((upto or (lambda k: daily.iloc[:7 * k]))(w)) if w else 0.0
    out["psr"], out["psr_look_weeks"] = round(p, 3), w
    if p < PSR_MIN:
        out["verdict"] = "COLLECTING"
        out["bar_note"] = (f"registered bar met; PSR {p:.3f} at the {w}-week look is below {PSR_MIN:.3f} (apex/forward_bars.py)" if w
                           else "registered bar met before the first look (apex/forward_bars.py)")
    return out
