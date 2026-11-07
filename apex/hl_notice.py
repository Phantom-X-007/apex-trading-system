"""Trial cluster 204, `warned_short`: shorting what Binance has publicly warned about, by monitoring tag or spot delisting notice. Rules are in docs/HL_EDGE.md section 30.

Proposed by the idea mill, with the rules written by hand. The floor and the merging of the two kinds were fixed from event counts alone, with no return read.

python -m apex.data.notices                    downloads titles and dates
python -m apex.hl_notice count                 events by date range, reads no return
python -m apex.data.notices leverage           reads the articles behind leverage notices
python -m apex.hl_notice run --name leverage_cut                  development only; cluster 207, section 32
python -m apex.hl_notice run --name leverage_cut --open-holdout   opens the locked period, once
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Iterable

import pandas as pd

from .broad import load_universe
from .data.notices import ROOT
from .hl_more import Sleeve, random_sides, spike_weights
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net

OPENED = Path("reports/hl_notice_holdouts_opened.txt")
NAME, CUT = "warned_short", "leverage_cut"
HOLD_DAYS, MIN_EVENTS, MIN_AGE = 14, 20, 60
FLOOR = 2e6            # dollars a day, 30-day median to the day before
COST_MULT = 2.0        # _net's slippage is flat outside the top 50, which flatters coins this thin
KINDS = ("tag", "delist")


def floor_mask(P: pd.DataFrame, Q: pd.DataFrame, floor: float = FLOOR, age: int = MIN_AGE) -> pd.DataFrame:
    """Known before the day it applies to, as `eligible` is. A level, not a rank, because a rank's list changes as the market grows."""
    return (Q.rolling(30, min_periods=20).median().shift(1) >= floor) & (P.notna().cumsum().shift(1) >= age)


def notice_sides(notices: pd.DataFrame, elig: pd.DataFrame, kinds: Iterable[str] = KINDS) -> pd.DataFrame:
    """-1 at the close of the day a notice was released, for a coin then over the floor. A coin under it, or a day with no bar, is no event."""
    out = pd.DataFrame(0.0, index=elig.index, columns=elig.columns)
    for r in notices[notices["kind"].isin(list(kinds))].itertuples():
        if r.date in out.index and r.coin in out.columns and bool(elig.at[r.date, r.coin]):
            out.at[r.date, r.coin] = -1.0
    return out


def cut_sides(changes: pd.DataFrame, elig: pd.DataFrame) -> pd.DataFrame:
    """Cluster 207. -1 at the close of the day a notice lowering a contract's maximum leverage was released, for a coin then over the floor."""
    cuts = changes[changes["after"] < changes["before"]].assign(kind="cut")
    return notice_sides(cuts, elig, ("cut",))


def counts(sides: pd.DataFrame) -> tuple[int, int]:
    return int((sides != 0).loc[DEV_START:DEV_END].sum().sum()), int((sides != 0).loc[HOLD_START:HOLD_END].sum().sum())


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(name: str = CUT, open_holdout: bool = False, count_only: bool = False) -> None:
    P, Q, F = load_universe()
    elig = floor_mask(P, Q)
    if name == NAME:
        sides, seed = notice_sides(pd.read_parquet(ROOT / "notices.parquet"), elig), 204
    else:
        sides, seed = cut_sides(pd.read_parquet(ROOT / "leverage.parquet"), elig), 207
    dev, hold = counts(sides)
    print(f"{name}: {dev} events on development, {hold} on holdout dates", flush=True)
    if count_only:
        return
    sl = Sleeve(name, lambda d, c: _net(spike_weights(sides, P, d, hold=HOLD_DAYS), P, Q, F, c * COST_MULT),
                lambda g: _net(spike_weights(random_sides(sides, elig, g), P, hold=HOLD_DAYS), P, Q, F, COST_MULT)[0],
                (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, False, seed)
    ok = sl.judge() and dev >= MIN_EVENTS
    if open_holdout:
        if not ok:
            raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
        _note_opened(name)
        sl.open_holdout()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["count", "run"])
    ap.add_argument("--name", choices=[NAME, CUT], default=CUT)
    ap.add_argument("--open-holdout", action="store_true")
    a = ap.parse_args()
    run(a.name, a.open_holdout, a.what == "count")
