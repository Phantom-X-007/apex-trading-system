"""Trial clusters 190 to 193: the netted book, trading less. Rules are in docs/HL_EDGE.md section 28, committed before any of this ran.

python -m apex.hl_turnover run                 development only
python -m apex.hl_turnover run --open-holdout NAME   opens the locked period, once
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .hl_angles import HL_DEV, HL_HOLD, hl_net, hl_weights
from .hl_edge import binance_funding, universe
from .hl_hold import impact_cost, max_dd, vol_scale
from .hl_plus import COIN_CAP, TOP, capped
from .hl_search3 import extended_panel
from .hl_size import load_unlocks
from .hl_supply import blend_signal

OPENED = Path("reports/hl_turnover_holdouts_opened.txt")
BAND_NARROW, BAND_WIDE = 0.0025, 0.005
GLIDE_RATE = 0.2
SCALE_MOVE = 0.2
LARGE_CAPITAL = 1_000_000
BAR = 0.75


def band_path(target: pd.DataFrame, band: float) -> pd.DataFrame:
    """A coin's position moves to target only when it is more than the band away. A target of zero is always traded, so a coin that leaves the book leaves in full."""
    t = target.to_numpy(dtype=float)
    out = np.zeros_like(t)
    now = np.zeros(t.shape[1])
    for i in range(len(t)):
        go = (np.abs(t[i] - now) > band) | (t[i] == 0.0)
        now = np.where(go, t[i], now)
        out[i] = now
    return pd.DataFrame(out, index=target.index, columns=target.columns)


def glide_path(target: pd.DataFrame, gone: pd.DataFrame, rate: float = GLIDE_RATE, snap: float = 1e-4) -> pd.DataFrame:
    """Each day a fifth of the way to target. A coin with no price tomorrow closes in full today, and a gap under snap is closed, so no position lingers at dust."""
    t = target.to_numpy(dtype=float)
    g = gone.reindex_like(target).fillna(False).to_numpy(dtype=bool)
    out = np.zeros_like(t)
    now = np.zeros(t.shape[1])
    for i in range(len(t)):
        step = now + rate * (t[i] - now)
        step = np.where(np.abs(t[i] - step) < snap, t[i], step)
        now = np.where(g[i], 0.0, step)
        out[i] = now
    return pd.DataFrame(out, index=target.index, columns=target.columns)


def sticky_scale(scale: pd.Series, move: float = SCALE_MOVE) -> pd.Series:
    """The book's volatility scale, changed only when it has drifted more than move from the value in use."""
    out, now = [], None
    for x in scale.to_numpy(dtype=float):
        if now is None or abs(x / now - 1.0) > move:
            now = x
        out.append(now)
    return pd.Series(out, index=scale.index, dtype=float)


def sleeves(D: Dict[str, pd.DataFrame], scaler: Callable[[pd.Series], pd.Series] = lambda s: s) -> pd.DataFrame:
    """Carry plus unlock_blend, each sized by its own trailing volatility, capped after netting, as cluster 160's book."""
    P, V, cols = D["P"], D["V"], list(D["P"].columns)
    fund = -binance_funding(cols, P.index).rolling(7, min_periods=5).sum().reindex(columns=cols)
    blend = blend_signal(load_unlocks(P.index, P.columns), universe(V, TOP)[0], P.index, P.columns)
    total = None
    for sig in (fund, blend):
        w0 = hl_weights(sig, D, top=TOP)
        w = capped(w0, scaler(vol_scale(hl_net(w0, D)[0])))
        total = w if total is None else total.add(w, fill_value=0.0)
    return total.clip(-COIN_CAP, COIN_CAP)


def variants(D: Dict[str, pd.DataFrame]) -> Dict[str, Callable[[int], pd.DataFrame]]:
    """Each takes a delay and gives the positions. The delay reaches the target, so what is decided a day late is also traded a day late."""
    base = sleeves(D)
    gone = D["P"].shift(-1).isna()

    def late(x: pd.DataFrame, d: int) -> pd.DataFrame:
        return x.shift(d).fillna(0.0).where(~gone, 0.0) if d else x

    sticky = sleeves(D, sticky_scale)
    return {"base": lambda d: late(base, d),
            "net_band": lambda d: band_path(late(base, d), BAND_NARROW), "net_band_wide": lambda d: band_path(late(base, d), BAND_WIDE),
            "net_glide": lambda d: glide_path(late(base, d), gone), "scale_slow": lambda d: late(sticky, d)}


def costs_at(w: pd.DataFrame, D: Dict[str, pd.DataFrame], capital: float) -> pd.Series:
    """The square-root impact of what is traded, on top of the fee and slippage in hl_net."""
    vol = np.log(D["P"]).diff().rolling(30, min_periods=10).std()
    adv = D["V"].rolling(30, min_periods=10).mean().shift(1)
    return impact_cost(w.diff().abs().fillna(0.0), capital, vol, adv)


def beats(mine: pd.Series, other: pd.Series) -> bool:
    return sharpe(mine, 365) > sharpe(other, 365) and mine.mean() > other.mean()


def _line(label: str, r: pd.Series) -> str:
    return f"{label} SR {sharpe(r, 365):5.2f} {r.mean() * 365:+6.1%} DD {max_dd(r):5.2%}"


def judge(name: str, make: Callable[[int], pd.DataFrame], base: pd.DataFrame, D: Dict[str, pd.DataFrame], dates: Tuple[str, str]) -> bool:
    s, e = dates
    w = make(0)
    r, r0 = hl_net(w, D)[0], hl_net(base, D)[0]
    big, big0 = r - costs_at(w, D, LARGE_CAPITAL).reindex(r.index).fillna(0.0), r0 - costs_at(base, D, LARGE_CAPITAL).reindex(r0.index).fillna(0.0)
    late, double = sharpe(hl_net(make(1), D)[0][s:e], 365), sharpe(hl_net(w, D, 2.0)[0][s:e], 365)
    traded = w.diff().abs().fillna(0.0)[s:e].sum(axis=1).mean() * 365
    print(f"{name:14s} {_line('standard', r[s:e])} | {_line('at $1M', big[s:e])} | traded {traded:.0f}x a year, held {w[s:e].abs().sum(axis=1).mean():.2f}x, late SR {late:.2f}, double cost SR {double:.2f}", flush=True)
    if name == "base":
        return True
    ok = bool(sharpe(r[s:e], 365) > BAR and late > 0 and double > 0 and beats(r[s:e], r0[s:e]) and beats(big[s:e], big0[s:e]))
    print(f"{'':14s} {'PASSES' if ok else 'fails'}", flush=True)
    return ok


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: Optional[str] = None) -> None:
    D = extended_panel(HL_HOLD[1])
    vs = variants(D)
    base = vs["base"](0)
    judge("base", vs["base"], base, D, HL_DEV)
    for name, make in vs.items():
        if name == "base" or (open_holdout and name != open_holdout):
            continue
        ok = judge(name, make, base, D, HL_DEV)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            judge("base", vs["base"], base, D, HL_HOLD)
            judge(name, make, base, D, HL_HOLD)


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run"])
    a.add_argument("--open-holdout")
    v = a.parse_args()
    run(v.open_holdout)
