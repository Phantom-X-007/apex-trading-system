"""Trial clusters 205 and 206: what the resting order book says, a source this system had never read. Rules are in docs/HL_EDGE.md section 31, committed before any of it was downloaded.

python -m apex.data.depth                  downloads
python -m apex.hl_depth run                development only
python -m apex.hl_depth run --open-holdout NAME   opens the locked period, once
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from .broad import load_universe
from .data.depth import BOOK_TOP, ROOT
from .hl_edge import TARGET_VOL
from .hl_more import Sleeve
from .hl_multi import HOLD_END, HOLD_START, _net
from .hl_pool import stagger_weights
from .portfolio import vol_target

OPENED = Path("reports/hl_depth_holdouts_opened.txt")
DEV_START, DEV_END = "2023-04-01", "2024-12-31"     # the files begin 2023-01-01 and the signal needs 15 samples, or 75 days
RECENT, PAST, PAST_MIN = 3, 12, 8
VOLUME_DAYS = 15
STALE = 10          # days a sample can stand for, so a coin whose files stop has no signal
LAG = 1             # the archive publishes a day's file after that day


def panel(field: str, index: pd.DatetimeIndex, columns, root: Path = ROOT) -> pd.DataFrame:
    """Samples as they fell, with no filling, on the daily calendar."""
    out = pd.DataFrame(np.nan, index=index, columns=columns, dtype=float)
    for c in columns:
        p = root / f"{c}.parquet"
        if p.exists():
            s = pd.read_parquet(p)[field]
            s = s[s.index.isin(index)]
            out.loc[s.index, c] = s.to_numpy()
    return out


def _on_samples(x: pd.Series, fn) -> pd.Series:
    """Windows count samples, not days, so a gap in a coin's files cannot shorten one."""
    s = x.dropna()
    return fn(s).reindex(x.index) if len(s) else x * np.nan


def _publish(sig: pd.DataFrame) -> pd.DataFrame:
    return sig.ffill(limit=STALE).shift(LAG)


def mm_exit_signal(depth1: pd.DataFrame, Q: pd.DataFrame) -> pd.DataFrame:
    """Cluster 205. Dollars resting within 1 % over dollars traded a day, so that price and activity cancel. Mean of the last 3 samples against the 12 before them. High is long: market makers adding, against market makers leaving."""
    book = depth1 / Q.rolling(VOLUME_DAYS, min_periods=10).median().where(lambda v: v > 0)

    def one(s: pd.Series) -> pd.Series:
        recent = np.log(s).rolling(RECENT, min_periods=RECENT).mean()
        past = np.log(s).shift(RECENT).rolling(PAST, min_periods=PAST_MIN).mean()
        return recent - past

    return _publish(book.apply(lambda c: _on_samples(c, one))).replace([np.inf, -np.inf], np.nan)


def skew_signal(skew5: pd.DataFrame) -> pd.DataFrame:
    """Cluster 206. Bids less offers over the two within 5 %, mean of the last 3 samples. High is long: more waiting to buy than to sell."""
    return _publish(skew5.apply(lambda c: _on_samples(c, lambda s: s.rolling(RECENT, min_periods=RECENT).mean())))


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: Optional[str] = None) -> None:
    P, Q, F = load_universe()
    depth1, skew5 = panel("depth1", P.index, P.columns), panel("skew5", P.index, P.columns)
    signals = {"mm_exit": (mm_exit_signal(depth1, Q), 205), "depth_skew": (skew_signal(skew5), 206)}

    def bn(w, c=1.0):
        raw, n = _net(w, P, Q, F, c)
        return vol_target(raw, TARGET_VOL, 365), n

    for name, (s, seed) in signals.items():
        if open_holdout and name != open_holdout:
            continue

        def noise(g, s=s):
            return bn(stagger_weights(pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns).where(s.notna()), P, Q, top=BOOK_TOP))[0]

        print(f"{name}: coins with a signal by year {s.notna().sum(axis=1).groupby(P.index.year).median().to_dict()}", flush=True)
        sl = Sleeve(name, lambda d, c, s=s: bn(stagger_weights(s, P, Q, d, top=BOOK_TOP), c), noise, (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, False, seed)
        ok = sl.judge()
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            sl.open_holdout()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", choices=["mm_exit", "depth_skew"])
    a = ap.parse_args()
    run(a.open_holdout)
