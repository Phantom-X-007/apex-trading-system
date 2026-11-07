"""Trial cluster 208, `term_carry`: short Binance's dated future and long its perp when the future's premium beats what the perp costs. Rules are in docs/HL_EDGE.md section 33.

python -m apex.hl_term run                 development only
python -m apex.hl_term run --open-holdout  opens the locked period, once
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .broad import load_universe
from .hl_more import Sleeve
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, TAKER_BP
from .hl_wide import load_contracts

OPENED = Path("reports/hl_term_holdouts_opened.txt")
NAME = "term_carry"
MIN_LEFT = 7             # days to expiry. A contract closer than this is given up for the next
EDGE = 0.02              # a year, premium over funding needed to hold
FUNDING_DAYS, FUNDING_MIN = 30, 20
SLIP_BP = 2.0
COINS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}


def chosen(index: pd.DatetimeIndex, contracts: Dict[pd.Timestamp, pd.Series], left: int = MIN_LEFT) -> pd.Series:
    """Each day's nearest contract with a price that day and at least `left` days to run. Blank when there is none."""
    out = pd.Series(pd.NaT, index=index, dtype="datetime64[ns]")
    for expiry in sorted(contracts, reverse=True):
        prices = contracts[expiry].dropna()
        days = prices.index.intersection(index)
        days = days[(expiry - days).days >= left]
        out.loc[days] = expiry
    return out


def premium(index: pd.DatetimeIndex, perp: pd.Series, contracts: Dict[pd.Timestamp, pd.Series], pick: pd.Series) -> pd.Series:
    """The chosen contract's premium over the perp, a year's worth, at each day's close."""
    out = pd.Series(np.nan, index=index, dtype=float)
    for expiry, days in pick.dropna().groupby(pick.dropna()).groups.items():
        left = (expiry - days).days.to_numpy(dtype=float)
        out.loc[days] = (contracts[expiry].reindex(days).to_numpy() / perp.reindex(days).to_numpy() - 1.0) * 365.0 / left
    return out


def carry_on(prem: pd.Series, funding: pd.Series) -> pd.Series:
    """1 when the premium beats the last 30 days' funding, as a year's worth, by EDGE. Funding is what a long pays, per day, known at the close."""
    paid = funding.rolling(FUNDING_DAYS, min_periods=FUNDING_MIN).mean() * 365.0
    return ((prem - paid) >= EDGE).astype(float)


def spread_return(pos: pd.Series, pick: pd.Series, perp: pd.Series, funding: pd.Series, contracts: Dict[pd.Timestamp, pd.Series], delay: int = 0, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    """pos at a close holds through the next day, on the contract picked at that close. 1 is short the future and long the perp. A roll pays the future's leg both ways."""
    pos, pick = pos.fillna(0.0).shift(delay).fillna(0.0), pick.shift(delay)
    index = pos.index
    held, on = pos.shift(1).fillna(0.0), pick.shift(1)
    fut = pd.Series(0.0, index=index)
    for expiry, days in on.dropna().groupby(on.dropna()).groups.items():
        c = contracts[expiry].reindex(index).pct_change(fill_method=None)
        fut.loc[days] = c.reindex(days).fillna(0.0).to_numpy()
    gross = held * (perp.pct_change(fill_method=None).fillna(0.0) - fut - funding.fillna(0.0))
    leg = (TAKER_BP + SLIP_BP) * 1e-4 * cost_mult
    change = pos.diff().abs().fillna(pos.abs())
    roll = ((pick != on) & pick.notna() & on.notna() & (pos != 0) & (held != 0)).astype(float)
    return gross - change * 2 * leg - roll * 2 * leg, int(((change > 0) | (roll > 0)).sum())


def random_pos(pick: pd.Series, rng: np.random.Generator) -> pd.Series:
    """The control: each contract held the whole time it is chosen, on a side drawn at random. It carries the same risk and cost and no view on the premium."""
    out = pd.Series(0.0, index=pick.index)
    for _, days in pick.dropna().groupby(pick.dropna()).groups.items():
        out.loc[days] = rng.choice([-1.0, 1.0])
    return out


def book(P: pd.DataFrame, F: pd.DataFrame, data: Dict[str, Dict[pd.Timestamp, pd.Series]], delay: int = 0, cost_mult: float = 1.0, rng: Optional[np.random.Generator] = None) -> Tuple[pd.Series, int]:
    """Half BTC and half ETH, each at the notional of its half. Not volatility targeted, so this is the return on notional."""
    total, trades = 0.0, 0
    for coin, col in COINS.items():
        pick = chosen(P.index, data[coin])
        pos = carry_on(premium(P.index, P[col], data[coin], pick), F[col]).where(pick.notna(), 0.0) if rng is None else random_pos(pick, rng)
        r, n = spread_return(pos, pick, P[col], F[col], data[coin], delay, cost_mult)
        total, trades = total + 0.5 * r, trades + n
    return total, trades


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: bool = False) -> None:
    P, _, F = load_universe()
    data = {c: load_contracts(c) for c in COINS}
    for coin, col in COINS.items():
        pick = chosen(P.index, data[coin])
        on = carry_on(premium(P.index, P[col], data[coin], pick), F[col]).where(pick.notna(), 0.0)
        print(f"{coin}: {len(data[coin])} contracts, held {on[DEV_START:DEV_END].mean():.0%} of development days", flush=True)
    sl = Sleeve(NAME, lambda d, c: book(P, F, data, d, c), lambda g: book(P, F, data, rng=g)[0], (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, False, 208)
    ok = sl.judge()
    if open_holdout:
        if not ok:
            raise SystemExit(f"{NAME} did not pass development, so its holdout stays locked")
        _note_opened(NAME)
        sl.open_holdout()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", action="store_true")
    run(ap.parse_args().open_holdout)
