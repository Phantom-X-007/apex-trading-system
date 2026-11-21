"""How often each forward bar passes a book with no edge, and how often it passes a book with a real one (audit S07).

Every draw is a record of normal daily returns at the book's own daily sd (the audit's snapshot of 2026-11-21), scored by the verdict
function the book really uses, so a change to a bar or to apex/forward_bars.py shows here at once. Two readings a bar:
  at date   the verdict on the day its registered bar is first read (12 or 26 weeks)
  ever      CANDIDATE at any weekly reading from that day to the last look (52 weeks): the verdict is read again every day, so this is
            the chance that the owner is, at some point, shown a CANDIDATE
"before" is the registered bar alone (apex/forward_bars.py's added bar switched off), "now" is what the code does. Seeded: the same
arguments give the same table.

    python scripts/forward_bar_odds.py                         1,000 draws a cell, true annual Sharpe 0 (no edge), 1, 2 and 3
    python scripts/forward_bar_odds.py --draws 4000 --sharpe 0 --seed 7

Offline, reads no state. Two rows are for reference only and their bars are not changed: dynamic admission (it decides what the
dynamic stack holds, a live decision), and whale_exit (its t bar on acted events also needs the leg it is compared with to be positive,
so a book with no edge passes it about 7 % of the time even on two events, not the 15 % the audit's draft assumed).
"""
from __future__ import annotations

import argparse
import math
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apex import forward_bars, profit_lock, whale_exit                    # noqa: E402
from apex.fund import hl_shadow, statarb_shadow, xyz_shadow               # noqa: E402
from apex.live import dynamic                                             # noqa: E402

ROW_START = pd.Timestamp("2026-01-05")


def _rows(fn: Callable) -> Callable:
    """A verdict whose weeks are its rows // 7: the record as it stood at week w is its first 7 * w rows."""
    return lambda d, w: fn(d.iloc[:7 * w])


def _calendar(fn: Callable, start: pd.Timestamp) -> Callable:
    """A verdict whose weeks run from its registered start: the record at week w is what was scored before start + w weeks."""
    return lambda d, w: fn(d[d.index < start + pd.Timedelta(weeks=w)], start + pd.Timedelta(weeks=w), start=start)


def _xyz(name: str) -> Callable:
    return _calendar(lambda r, now, start: xyz_shadow.verdict(name, r, now, start=start), xyz_shadow.START)


def _dynamic(d: pd.Series, w: int) -> dict:
    st = dynamic.stats(d.iloc[:dynamic.MIN_DAYS])                         # the admission test of dynamic.py, with its own constants
    ok = (st["days"] >= dynamic.MIN_DAYS and st["active"] >= dynamic.ADMIT_ACTIVE and st["sharpe"] >= dynamic.ADMIT_SHARPE and st["total"] > 0
          and st["dd"] < dynamic.ADMIT_DD)
    return {"verdict": "CANDIDATE" if ok else "COLLECTING"}


# name, where, daily sd, first week the registered bar is read, record start, verdict(record, week)
BARS: List[Tuple] = [
    ("hl_core: verdict_core", "hl_shadow.verdict_core", 0.0030, 12, ROW_START, _rows(hl_shadow.verdict_core)),
    ("core_turbo_30: verdict_turbo", "hl_shadow.verdict_turbo", 0.0091, 12, ROW_START, _rows(hl_shadow.verdict_turbo)),
    ("verdict_floor", "hl_shadow.verdict_floor", 0.0030, 12, ROW_START, _rows(hl_shadow.verdict_floor)),
    ("verdict_yield", "hl_shadow.verdict_yield", 0.0030, 12, ROW_START, _rows(hl_shadow.verdict_yield)),
    ("xyz 12 weeks (overnight)", "xyz_shadow.verdict", 0.0100, 12, xyz_shadow.START, _xyz("overnight")),
    ("xyz 26 weeks (weekend_fade)", "xyz_shadow.verdict", 0.0100, 26, xyz_shadow.START, _xyz("weekend_fade")),
    ("statarb_shadow", "statarb_shadow.verdict", 0.0100, 12, statarb_shadow.START, _calendar(statarb_shadow.verdict, statarb_shadow.START)),
    ("profit_lock", "profit_lock.verdict", 0.0100, 12, profit_lock.START, _calendar(profit_lock.verdict, profit_lock.START)),
]
REFERENCE: List[Tuple] = [("dynamic admission (reference, unchanged)", "live/dynamic.py admission", 0.0100, 4, ROW_START, _dynamic)]
EVENTS = (2, 5, 30)                                                       # whale_exit (reference), by how many acted events there are at its date


def _whale(rng: np.random.Generator, n: int, sd: float, sharpe: float) -> dict:
    mu = sharpe / math.sqrt(365) * sd
    scores = [{"a": float(a), "b": float(b), "acted": True} for a, b in zip(rng.normal(mu, sd, n), rng.normal(mu, sd, n))]
    return whale_exit.verdict(scores, whale_exit.START + pd.Timedelta(weeks=whale_exit.WEEKS))


def _cell(task) -> Tuple[int, str, float, float, Optional[float]]:
    """One (bar, mode, Sharpe) cell: (P(CANDIDATE) at its date, P(CANDIDATE) at any weekly reading to the last look or None)."""
    i, mode, sharpe, draws, seed, ever = task
    kept = forward_bars.PSR_MIN
    forward_bars.PSR_MIN = 0.0 if mode == "before" else kept             # PSR >= 0 always holds: the registered bar alone
    try:
        return _count(i, mode, sharpe, draws, seed, ever)
    finally:
        forward_bars.PSR_MIN = kept


def _count(i: int, mode: str, sharpe: float, draws: int, seed: int, ever: bool) -> Tuple[int, str, float, float, Optional[float]]:
    rng = np.random.default_rng([seed, i, int(round(10 * sharpe))])     # the same draws before and now: a paired comparison
    bars = BARS + REFERENCE
    at = hit = 0
    if i < len(bars):
        _, _, sd, first, start, fn = bars[i]
        last = max(max(forward_bars.LOOKS), first) if ever else first
        idx = pd.date_range(start, periods=7 * last, freq="D")
        for _ in range(draws):
            d = pd.Series(rng.normal(sharpe / math.sqrt(365) * sd, sd, len(idx)), index=idx)
            a = fn(d, first)["verdict"] == "CANDIDATE"
            at += a
            hit += a or any(fn(d, w)["verdict"] == "CANDIDATE" for w in range(first + 1, last + 1)) if ever else a
    else:
        k = EVENTS[i - len(bars)]
        at = hit = sum(_whale(rng, k, 0.01, sharpe)["verdict"] == "CANDIDATE" for _ in range(draws))
        ever = False
    return i, mode, sharpe, at / draws, (hit / draws if ever else None)


def odds(draws: int = 1000, seed: int = 251121, sharpes: Sequence[float] = (0.0, 1.0, 2.0, 3.0), before: bool = True, reference: bool = True,
         bars: Optional[Sequence[int]] = None, ever: bool = True, workers: Optional[int] = None) -> List[dict]:
    """One row a bar, with keys "at|now|2" (at its date, now, true Sharpe 2), "ever|before|0" and so on."""
    names = [(b[0], b[1], b[2]) for b in BARS + REFERENCE] + [(f"whale_exit, {k} events (reference)", "whale_exit.verdict", 0.01) for k in EVENTS]
    keep = list(bars) if bars is not None else [i for i in range(len(names)) if reference or i < len(BARS)]
    modes = ["now"] + (["before"] if before else [])
    tasks = [(i, m, s, draws, seed, ever and i < len(BARS)) for i in keep for m in modes for s in sharpes]
    rows = {i: {"bar": names[i][0], "where": names[i][1], "sd": names[i][2]} for i in keep}
    n = workers if workers is not None else min(len(tasks), os.cpu_count() or 1)
    if n <= 1:
        results = map(_cell, tasks)
    else:
        pool = ProcessPoolExecutor(max_workers=n)
        results = pool.map(_cell, tasks)
    for i, mode, s, at, hit in results:
        rows[i][f"at|{mode}|{s:g}"] = at
        rows[i][f"ever|{mode}|{s:g}"] = hit
    if n > 1:
        pool.shutdown()
    return [rows[i] for i in keep]


def table(rows: List[dict], sharpes: Sequence[float]) -> str:
    def cell(r, kind, s):
        b, n = r.get(f"{kind}|before|{s:g}"), r.get(f"{kind}|now|{s:g}")
        return f"{'-' if b is None else format(b, '.2f'):>5} -> {'-' if n is None else format(n, '.2f'):<5}"
    head = f"{'bar':42} {'sd/day':>6}  " + "  ".join(f"{'SR ' + format(s, 'g') + ' at date':>14}  {'SR ' + format(s, 'g') + ' ever':>14}" for s in sharpes)
    out = [head, f"{'':50}" + "  ".join(f"{'before -> now':>14}  {'before -> now':>14}" for _ in sharpes)]
    for r in rows:
        out.append(f"{r['bar']:42} {100 * r['sd']:>5.2f}%  " + "  ".join(f"{cell(r, 'at', s):>14}  {cell(r, 'ever', s):>14}" for s in sharpes))
    return "\n".join(out)


def main(argv: Optional[List[str]] = None) -> int:
    a = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    a.add_argument("--draws", type=int, default=1000)
    a.add_argument("--seed", type=int, default=251121)
    a.add_argument("--sharpe", type=float, nargs="*", default=[0.0, 1.0, 2.0, 3.0], help="true annual Sharpe ratios to test (0 = no edge)")
    x = a.parse_args(argv)
    print(f"P(CANDIDATE) by true annual Sharpe; {x.draws} draws a cell, seed {x.seed}; added bar: PSR >= {forward_bars.PSR_MIN:.3f} at "
          f"weeks {', '.join(map(str, forward_bars.LOOKS))}")
    print(table(odds(x.draws, x.seed, x.sharpe), x.sharpe))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
