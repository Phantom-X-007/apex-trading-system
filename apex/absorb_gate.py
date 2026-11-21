"""Cluster `absorb_gate`: a failed timing signal used as a momentum-crash gate on trend. Registration: docs/pending/absorb_gate.md, written
2026-11-20 before any run.

python -m apex.absorb_gate run                  development, 2022-03-01 to 2024-12-31
python -m apex.absorb_gate run --open-holdout   then 2025-01-01 to 2026-09-30, once, only if development passed
Each run writes reports/absorb_gate_<UTC time>.json.

Why. `absorb_low` (cluster 209) failed as a long-only timer of BTC and ETH. But absorption, the share of the market's movement that is one
movement, is the condition under which trend books crash on a rebound: after a fall, when every coin moves as one trade, the shorts are
all the same short and a bounce hits all of them at once. So the test gates one side of a working book, not the market: `ts_trend`
(apex.broad.sleeves, the Binance perp universe, survivorship-free) with its short legs set to zero while absorption is above its own
trailing 365-day 80th percentile and the 50 largest coins fell over the last 30 days, both known at that day's close. Unlike 249 (the
variance band) and 229 (on and off by rule form), this gates one side on correlation.

Nothing is re-implemented: absorption is hl_absorb.absorption on hl_absorb's own list (broad.eligible's 50 largest, 30 days of returns,
at least 20 coins), the book is broad.sleeves' ts_trend, the costs are hl_multi._net's (209's), and the 365-day history rule follows
hl_absorb.absorb_on (the 365 days before today, at least 180).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import eligible, load_universe, sleeves
from .hl_absorb import PAST, PAST_MIN, TOP, absorption
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net

NAME = "absorb_gate"
REPORTS = Path("reports")
OPENED = Path("reports/absorb_gate_holdout_opened.txt")
DEV, HOLD = (DEV_START, DEV_END), (HOLD_START, HOLD_END)
QUANTILE = 0.8          # absorption above its own trailing 365-day 80th percentile
FALL_DAYS = 30          # the 50 largest fell over the last 30 days
DRAWS, SEED, CONTROL_Q = 100, 20261122, 0.95


# ------------------------------------------------------------------------------------------------ the gate
def high_absorption(share: pd.Series) -> pd.Series:
    """Today's share above the 80th percentile of the 365 days before today, with at least 180 of them. Off when either is missing."""
    past = share.shift(1).rolling(PAST, min_periods=PAST_MIN).quantile(QUANTILE)
    return (share > past).where(past.notna() & share.notna(), False).astype(bool)


def market_fell(P: pd.DataFrame, elig: pd.DataFrame, days: int = FALL_DAYS) -> pd.Series:
    """The mean log return over the last `days` closes of today's 50 largest (broad.eligible's list) is below zero. Through today's close."""
    r = np.log(P) - np.log(P.shift(days))
    m = r.where(elig.reindex_like(r).fillna(False)).mean(axis=1)
    return (m < 0).where(m.notna(), False).astype(bool)


def gate_on(P: pd.DataFrame, Q: pd.DataFrame) -> Tuple[pd.Series, pd.Series]:
    """(gate, share): the gate is on at a close when both hold at that close."""
    elig = eligible(P, Q, TOP)[0]
    share = absorption(np.log(P).diff(), elig)
    return high_absorption(share) & market_fell(P, elig), share


def gated(W: pd.DataFrame, gate: pd.Series) -> pd.DataFrame:
    """ts_trend's weights with every short set to zero on a gated close. The longs are untouched and nothing is given to them."""
    g = gate.reindex(W.index).fillna(False).astype(bool)
    return W.where(~(g.to_numpy()[:, None] & (W.to_numpy() < 0)), 0.0)


def spells_like(gate: pd.Series, a: str, b: str, rng: np.random.Generator) -> pd.Series:
    """The control: the gate's spells inside [a, b], each the same length, placed at random inside [a, b] without overlapping, so the
    number of gated days is exactly the gate's. Outside [a, b] the gate is kept as it is."""
    g = gate.astype(bool)
    inside = (g.index >= pd.Timestamp(a)) & (g.index <= pd.Timestamp(b))
    on = g.to_numpy() & inside
    starts = np.flatnonzero(on & ~np.r_[False, on[:-1]])
    ends = np.flatnonzero(on & ~np.r_[on[1:], False])
    lengths = list(ends - starts + 1)
    pos = np.flatnonzero(inside)
    out = g.to_numpy() & ~inside
    if lengths and len(pos):
        free = len(pos) - int(sum(lengths))
        cuts = np.sort(rng.integers(0, free + 1, len(lengths)))
        gaps = np.diff(np.r_[0, cuts])
        at = pos[0]
        for length, gap in zip(rng.permutation(lengths), gaps):
            at += int(gap)
            out[at:at + int(length)] = True
            at += int(length)
    return pd.Series(out, index=g.index)


# ------------------------------------------------------------------------------------------------ the bar
def max_dd(r: pd.Series) -> float:
    eq = (1 + r.fillna(0.0)).cumprod()
    return float((1 - eq / eq.cummax()).max()) if len(eq) else 0.0


def passes(sr: float, base_sr: float, dd: float, base_dd: float, dd_matched: float, late: float, double: float, ctrl_q: float) -> bool:
    """Sharpe above ts_trend's with a smaller maximum drawdown (as traded, and with the gated book scaled to ts_trend's volatility on the same
    dates, so less exposure alone cannot pass it), late and double cost positive, above the control's 95th percentile."""
    return sr > base_sr and dd < base_dd and dd_matched < base_dd and late > 0 and double > 0 and sr > ctrl_q


def books(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame) -> Dict[str, object]:
    W = sleeves(P, Q, F)["ts_trend"].reindex_like(P).fillna(0.0)
    gate, share = gate_on(P, Q)
    Wg = gated(W, gate)
    return {"W": W, "gate": gate, "share": share, "base": _net(W, P, Q, F)[0], "rule": _net(Wg, P, Q, F)[0],
            "late": _net(gated(W, gate).shift(1).fillna(0.0), P, Q, F)[0], "double": _net(Wg, P, Q, F, 2.0)[0],
            "free": _net(Wg, P, Q, F, 0.0)[0], "trades": _net(Wg, P, Q, F)[1]}


def evaluate(Bk: Dict[str, object], P, Q, F, period: Tuple[str, str], seed: int = SEED, draws: int = DRAWS) -> dict:
    a, b = period
    cut = lambda r: r[a:b]
    rng = np.random.default_rng(seed)
    ctrl = [sharpe(cut(_net(gated(Bk["W"], spells_like(Bk["gate"], a, b, rng)), P, Q, F)[0]), 365) for _ in range(draws)]
    r, base = cut(Bk["rule"]), cut(Bk["base"])
    sr, base_sr = sharpe(r, 365), sharpe(base, 365)
    scale = float(base.std() / r.std()) if r.std() > 0 else 1.0
    dd, base_dd, dd_m = max_dd(r), max_dd(base), max_dd(r * scale)
    late, double = sharpe(cut(Bk["late"]), 365), sharpe(cut(Bk["double"]), 365)
    cq = float(np.quantile(ctrl, CONTROL_Q))
    g = Bk["gate"][a:b]
    return {"period": [a, b], "sharpe": round(sr, 3), "ts_trend_sharpe": round(base_sr, 3), "max_dd": round(dd, 4),
            "ts_trend_max_dd": round(base_dd, 4), "max_dd_at_ts_trend_vol": round(dd_m, 4), "late_sharpe": round(late, 3),
            "double_cost_sharpe": round(double, 3), "cost_free_sharpe": round(sharpe(cut(Bk["free"]), 365), 3),
            "control_mean": round(float(np.mean(ctrl)), 3), "control_p95": round(cq, 3), "control_best": round(float(np.max(ctrl)), 3),
            "gated_days": int(g.sum()), "days": int(len(g)), "spells": int((g & ~g.shift(1, fill_value=False)).sum()),
            "share_median": round(float(Bk["share"][a:b].median()), 3) if Bk["share"][a:b].notna().any() else None,
            "pass": bool(passes(sr, base_sr, dd, base_dd, dd_m, late, double, cq))}


# ------------------------------------------------------------------------------------------------ the run
def write_report(rep: dict, root: Path = REPORTS, now: Optional[pd.Timestamp] = None) -> Path:
    t = (now if now is not None else pd.Timestamp.now(tz="UTC")).strftime("%Y%m%dT%H%M%SZ")
    p = Path(root) / f"{NAME}_{t}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
    return p


def _note_opened(opened: Path) -> bool:
    opened.parent.mkdir(parents=True, exist_ok=True)
    before = opened.exists() and NAME in opened.read_text(encoding="utf-8").split()
    if before:
        print(f"note: {NAME}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(opened, "a", encoding="utf-8") as f:
        f.write(NAME + "\n")
    return before


def run(open_holdout: bool = False, load: Callable = load_universe, reports: Path = REPORTS, opened: Path = OPENED,
        now: Optional[pd.Timestamp] = None) -> dict:
    P, Q, F = load()
    Bk = books(P, Q, F)
    rep = {"name": NAME, "registration": "docs/pending/absorb_gate.md", "development": evaluate(Bk, P, Q, F, DEV)}
    print(f"{NAME} development: {json.dumps(rep['development'])}", flush=True)
    if open_holdout:
        if not rep["development"]["pass"]:
            rep["holdout"] = "refused: development did not pass, so the holdout stays locked"
            print(f"{NAME}: {rep['holdout']}", flush=True)
            rep["report"] = str(write_report(rep, reports, now))
            raise SystemExit(f"{NAME} did not pass development, so its holdout stays locked")
        rep["holdout_opened_before"] = _note_opened(opened)
        rep["holdout"] = evaluate(Bk, P, Q, F, HOLD)
        print(f"{NAME} HOLDOUT: {json.dumps(rep['holdout'])}", flush=True)
    rep["report"] = str(write_report(rep, reports, now))
    return rep


def main(argv: Optional[list] = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, choices=[NAME],
                    help="open the locked period once; the research queue's 'NAME holdout NAME' passes the name after it")
    return run(bool(ap.parse_args(argv).open_holdout))


if __name__ == "__main__":
    main()
