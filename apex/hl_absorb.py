"""Trial cluster 209: how much of the market's movement is one movement. Rules are in docs/HL_EDGE.md section 34, committed before any return of it was computed.

python -m apex.hl_absorb run                              development only
python -m apex.hl_absorb run --open-holdout absorb_low    opens the locked period, once
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from .broad import eligible, load_universe
from .hl_more import Sleeve, random_spells
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net
from .hl_supply import timing_weights

NAME = "absorb_low"
OPENED = Path("reports/hl_absorb_holdouts_opened.txt")
TOP = 50
WINDOW = 30         # days of returns behind each day's correlations
MIN_COINS = 20
PAST, PAST_MIN = 365, 180


def absorption(R: pd.DataFrame, mask: pd.DataFrame, window: int = WINDOW, min_coins: int = MIN_COINS) -> pd.Series:
    """Largest eigenvalue of the correlations over the coins on today's list with every return in the window, as a share of all of them. Near 1 is one trade, near 1/n is many. Reads returns through the same day only."""
    out = pd.Series(np.nan, index=R.index, dtype=float)
    a, m = R.to_numpy(dtype=float), mask.reindex(index=R.index, columns=R.columns).fillna(False).to_numpy(dtype=bool)
    for i in range(window - 1, len(R)):
        x = a[i - window + 1:i + 1][:, m[i]]
        x = x[:, np.isfinite(x).all(axis=0)]
        x = x[:, x.std(axis=0) > 0]
        if x.shape[1] >= min_coins:
            out.iloc[i] = np.linalg.eigvalsh(np.corrcoef(x, rowvar=False))[-1] / x.shape[1]
    return out


def absorb_on(share: pd.Series) -> pd.Series:
    """In the market when today's share is below the median of the 365 days before today."""
    past = share.shift(1).rolling(PAST, min_periods=PAST_MIN).median()
    return (share < past).where(past.notna() & share.notna(), False).astype(bool)


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: Optional[str] = None) -> None:
    P, Q, F = load_universe()
    share = absorption(np.log(P).diff(), eligible(P, Q, TOP)[0])
    on = absorb_on(share)
    w0 = timing_weights(on, P)
    print(f"{NAME}: in the market {on[DEV_START:DEV_END].mean():.0%} of development days, share median {share[DEV_START:DEV_END].median():.2f}", flush=True)
    sl = Sleeve(NAME, lambda d, c: _net(timing_weights(on, P, d), P, Q, F, c), lambda g: _net(random_spells(w0, g), P, Q, F)[0], (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, True, 209)
    ok = sl.judge()
    if open_holdout:
        if not ok:
            raise SystemExit(f"{NAME} did not pass development, so its holdout stays locked")
        _note_opened(NAME)
        sl.open_holdout()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", choices=[NAME])
    a = ap.parse_args()
    run(a.open_holdout)
