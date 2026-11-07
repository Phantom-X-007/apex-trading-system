"""Trial clusters 129 to 131: sharpening carry_wide further. Rules are in docs/HL_EDGE.md section 18, committed before any of this ran.

python -m apex.hl_plus run [--only NAME ...]   development only
python -m apex.hl_plus run --open-holdout NAME opens the locked period, once, for a sleeve that passed development
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import RISK_UNIT
from .hl_angles import HL_DEV, HL_HOLD, hl_net, hl_weights
from .hl_edge import TARGET_VOL, balanced, binance_funding, universe
from .hl_more import SPIKE, Sleeve, random_sides, spike_weights
from .hl_pool import trade_slowly
from .hl_search3 import extended_panel
from .portfolio import vol_target

OPENED = Path("reports/hl_plus_holdouts_opened.txt")
TOP = 100


def filled_funding(fb: pd.DataFrame, fh: pd.DataFrame) -> pd.DataFrame:
    """Binance's funding where it has one, this venue's where it does not, so coins Binance never listed can be ranked too."""
    return fb.where(fb.notna(), fh.reindex_like(fb))


def daily_target(sig: pd.DataFrame, D: Dict[str, pd.DataFrame], top: int = TOP) -> pd.DataFrame:
    """The whole book's target at each close, at inverse volatility and 1 % daily risk, with no weekly hold."""
    P, V = D["P"], D["V"]
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (balanced(sig.where(universe(V, top)[0])) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    return w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * RISK_UNIT


def spike_sides_hl(fb: pd.DataFrame, V: pd.DataFrame, top: int = TOP, btc: str = "BTC") -> Tuple[pd.DataFrame, pd.DataFrame]:
    """funding_spike's rule among this venue's largest coins, read on Binance's funding as carry is."""
    elig = universe(V, top)[0].reindex_like(fb).fillna(False).copy()
    if btc in elig:
        elig[btc] = False
    return (-1.0 * (fb >= SPIKE) + 1.0 * (fb <= -SPIKE)).where(elig, 0.0).fillna(0.0), elig


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def sleeves() -> Tuple[Dict[str, Sleeve], Dict[str, pd.Series]]:
    D = extended_panel(HL_HOLD[1])
    P, V, cols = D["P"], D["V"], list(D["P"].columns)
    fb = binance_funding(cols, P.index).reindex(columns=cols)
    plain = -fb.rolling(7, min_periods=5).sum()
    fill = -filled_funding(fb, D["F"]).rolling(7, min_periods=5).sum()
    target = daily_target(plain, D)
    sides, elig = spike_sides_hl(fb, V)

    def sized(w, c):
        raw, n = hl_net(w, D, c)
        return vol_target(raw, TARGET_VOL, 365), n

    def noise(g):
        return sized(hl_weights(pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns).where(P.notna()), D, top=TOP), 1.0)[0]

    out = {
        "carry_fill": Sleeve("carry_fill", lambda d, c: sized(hl_weights(fill, D, d, top=TOP), c), noise, HL_DEV, HL_HOLD, 365, False, 129),
        "carry_daily": Sleeve("carry_daily", lambda d, c: sized(trade_slowly(target, P, delay=d), c), noise, HL_DEV, HL_HOLD, 365, False, 130),
        "hl_spike": Sleeve("hl_spike", lambda d, c: hl_net(spike_weights(sides, P, d, btc="BTC"), D, c), lambda g: hl_net(spike_weights(random_sides(sides, elig, g), P, btc="BTC"), D)[0], HL_DEV, HL_HOLD, 365, False, 131),
    }
    wide = sized(hl_weights(plain, D, top=TOP), 1.0)[0]
    return out, {"carry_fill": wide, "carry_daily": wide}


def run(open_holdout: Optional[str] = None, only=()) -> None:
    all_, bars = sleeves()
    for name, s in all_.items():
        if (open_holdout and name != open_holdout) or (not open_holdout and only and name not in only):
            continue
        ok = s.judge()
        if name in bars:
            a, b = s.dev
            mine, wide = sharpe(s.book(0, 1.0)[0][a:b], 365), sharpe(bars[name][a:b], 365)
            ok = ok and mine > wide
            print(f"{'':26s} must beat carry_wide on the same dates: {mine:.2f} against {wide:.2f}. {'Beats it' if mine > wide else 'FAILS on this, so its holdout stays locked'}", flush=True)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            s.open_holdout()
            if name in bars:
                a, b = s.hold
                print(f"{'':26s} carry_wide on the same dates: {sharpe(bars[name][a:b], 365):.2f}", flush=True)


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run"])
    a.add_argument("--open-holdout")
    a.add_argument("--only", nargs="*", default=())
    v = a.parse_args()
    run(v.open_holdout, v.only)
