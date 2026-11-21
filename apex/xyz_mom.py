"""Cluster `xyz_mom`: the inverse of `xyz_reversal` (cluster 111), judged only on 111's never-opened holdout. Registration:
docs/pending/xyz_mom.md, written 2026-11-20 before any run.

python -m apex.xyz_mom run                  the build check on 111's development dates (decides nothing about the rule)
python -m apex.xyz_mom run --open-holdout   2026-06-01 to 2026-09-30, once, only if the build check passed
Each run writes reports/xyz_mom_<UTC time>.json.

Why. 111 lost Sharpe -2.24 against a random control of -1.28, about one control spread worse than chance, and its registration did not
rule out the opposite. The rule is hl_angles.rev_weights with the sign reversed through its own `sig` argument (long the best five-day
return, short the worst, among the 30 largest `xyz` single stocks by trailing 30-day median volume, seven weekdays, inverse volatility),
costed and vol-targeted to 10 % by hl_angles.rev_book (10 bp a side, funding charged). Nothing is re-implemented.

111's development dates (2025-10-13 to 2026-05-31) were read for the opposite sign, so here they decide nothing. What runs on them is a
build check only: gross of cost, this book must be the exact mirror of xyz_reversal's (its daily return the negative of 111's). That shows
the rule is the one registered and not a different book; it reads no performance into any decision. The test is the holdout.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .hl_angles import REV_DAYS, XYZ_DEV, XYZ_HOLD, rev_book, rev_weights, stock_columns

NAME = "xyz_mom"
REPORTS = Path("reports")
OPENED = Path("reports/xyz_mom_holdout_opened.txt")
HOLD_SHARPE = 0.75
DRAWS, SEED = 100, 20261123
MIRROR_TOL, MIRROR_SHARE = 1e-9, 0.99        # gross daily returns equal and opposite to this tolerance on at least 99 % of days (ties in rank can differ)


def momentum(P: pd.DataFrame) -> pd.DataFrame:
    """111's signal with its sign reversed: higher means long."""
    return np.log(P) - np.log(P.shift(REV_DAYS))


def weights(P: pd.DataFrame, Q: pd.DataFrame, delay: int = 0, sig: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    return rev_weights(P, Q, delay, sig=momentum(P) if sig is None else sig)


def noise(P: pd.DataFrame, rng: np.random.Generator) -> pd.DataFrame:
    """111's control: a random signal through the same book."""
    return pd.DataFrame(rng.standard_normal(P.shape), index=P.index, columns=P.columns).where(P.notna())


def books(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame) -> Dict[str, object]:
    w = weights(P, Q)
    rule, trades = rev_book(w, P, F)
    return {"w": w, "rule": rule, "trades": trades, "late": rev_book(weights(P, Q, 1), P, F)[0], "double": rev_book(w, P, F, 2.0)[0],
            "gross": rev_book(w, P, F, 0.0)[0], "reversal_gross": rev_book(rev_weights(P, Q), P, F, 0.0)[0]}


def mirror_check(Bk: Dict[str, object], period: Tuple[str, str]) -> dict:
    """The build check: gross of cost this book's daily return is minus xyz_reversal's. Returns, never Sharpes, are compared, so no
    performance is read into it."""
    a, b = period
    x, y = Bk["gross"][a:b], Bk["reversal_gross"][a:b]
    j = pd.concat({"m": x, "r": y}, axis=1).fillna(0.0)
    same = (j["m"] + j["r"]).abs() <= MIRROR_TOL
    return {"period": [a, b], "days": int(len(j)), "mirrored_days": int(same.sum()), "share": round(float(same.mean()), 4) if len(j) else 0.0,
            "pass": bool(len(j) > 0 and same.mean() >= MIRROR_SHARE and (j["m"].abs() > 0).any())}


def passes(sr: float, late: float, double: float, ctrl_mean: float, ctrl_sd: float) -> bool:
    """On the holdout: Sharpe above 0.75, late and double cost positive, above the random-signal control's mean plus 2 sd."""
    return sr > HOLD_SHARPE and late > 0 and double > 0 and sr > ctrl_mean + 2 * ctrl_sd


def evaluate_holdout(Bk: Dict[str, object], P, Q, F, period: Tuple[str, str] = XYZ_HOLD, seed: int = SEED, draws: int = DRAWS) -> dict:
    a, b = period
    rng = np.random.default_rng(seed)
    ctrl = [sharpe(rev_book(weights(P, Q, sig=noise(P, rng)), P, F)[0][a:b], 365) for _ in range(draws)]
    r = Bk["rule"][a:b]
    sr, late, double = sharpe(r, 365), sharpe(Bk["late"][a:b], 365), sharpe(Bk["double"][a:b], 365)
    cm, cs = float(np.mean(ctrl)), float(np.std(ctrl))
    eq = (1 + r.fillna(0.0)).cumprod()
    return {"period": [a, b], "sharpe": round(sr, 3), "late_sharpe": round(late, 3), "double_cost_sharpe": round(double, 3),
            "gross_sharpe": round(sharpe(Bk["gross"][a:b], 365), 3), "total": round(float(eq.iloc[-1] - 1), 4) if len(eq) else 0.0,
            "max_dd": round(float((1 - eq / eq.cummax()).max()), 4) if len(eq) else 0.0, "control_mean": round(cm, 3),
            "control_sd": round(cs, 3), "control_best": round(float(np.max(ctrl)), 3),
            "trades_in_period": int((Bk["w"][a:b].diff().abs() > 0).sum().sum()), "pass": bool(passes(sr, late, double, cm, cs))}


def load_inputs() -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """111's inputs: the `xyz` daily panel (finished bars only), single stocks only."""
    from .hl_xyz import load
    d = load()
    s = stock_columns(d["P"].columns)
    return d["P"][s], d["Q"][s], d["F"][s]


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


def run(open_holdout: bool = False, load: Callable = load_inputs, reports: Path = REPORTS, opened: Path = OPENED,
        now: Optional[pd.Timestamp] = None) -> dict:
    P, Q, F = load()
    Bk = books(P, Q, F)
    rep = {"name": NAME, "registration": "docs/pending/xyz_mom.md",
           "development": {"note": "111's development dates were read for the opposite sign and decide nothing here; this is the build check only",
                           **mirror_check(Bk, XYZ_DEV)}}
    print(f"{NAME} build check on 111's development dates: {json.dumps(rep['development'])}", flush=True)
    if open_holdout:
        if not rep["development"]["pass"]:
            rep["holdout"] = "refused: the build check did not pass, so the holdout stays locked"
            print(f"{NAME}: {rep['holdout']}", flush=True)
            rep["report"] = str(write_report(rep, reports, now))
            raise SystemExit(f"{NAME} did not pass its build check, so its holdout stays locked")
        rep["holdout_opened_before"] = _note_opened(opened)
        rep["holdout"] = evaluate_holdout(Bk, P, Q, F)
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
