"""Cluster `event_blacklist`: three failed event shorts used as a risk filter on the working carry book. Registration:
docs/pending/event_blacklist.md, written 2026-11-20 before any run.

python -m apex.event_blacklist run                  development (HL_DEV, 2023-06-13 to 2025-06-30) only
python -m apex.event_blacklist run --open-holdout   then HL_HOLD (2025-07-01 to 2026-09-30), once, only if development passed
Each run writes reports/event_blacklist_<UTC time>.json.

Why. `warned_short` (204) and `leverage_cut` (207) failed only because a hedged short on any thin coin earned on those days too, and
`upbit_listing` (197) survived on Binance's list but had too few events here. Read together they say something narrower than "short
these": on these days a long in that coin loses. So the test is not a new short. It is `carry_cap` (cluster 141) exactly, built by
hl_plus.capped_book on hl_angles.hl_weights' seven-weekday carry signal, with the long legs of a coin set to zero for 14 days after any
of the three events on it, and the weight removed given to nobody. Shorts are untouched.

Nothing here is re-implemented: the book is hl_plus.capped_book (its `keep` mask zeroes positions after the vol scale and the 5 % cap),
the events are hl_notice.notice_sides / hl_notice.cut_sides and hl_wide.listing_sides, read onto this venue's coins by hl_flow.to_venue.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .hl_angles import HL_DEV, HL_HOLD, hl_weights
from .hl_flow import to_venue
from .hl_notice import cut_sides, notice_sides
from .hl_plus import TOP, _annual, capped_book
from .hl_wide import listing_sides

NAME = "event_blacklist"
REPORTS = Path("reports")
OPENED = Path("reports/event_blacklist_holdout_opened.txt")
SUSPEND_DAYS = 14                 # as the three event shorts held: closes d to d+13 after an event on day d
CONTROL_DRAWS, SEED = 30, 20261120
CAP_SHARPE = {"development": 1.52, "holdout": 1.96}     # carry_cap as recorded in HL_EDGE section 20, cluster 141
MIN_LEGS = 20                     # suspended long legs needed in a period, as 204 and 207 needed 20 events


# ------------------------------------------------------------------------------------------------ the events and the rule
def event_days(notices: pd.DataFrame, changes: pd.DataFrame, krw: pd.DataFrame, PB: pd.DataFrame, index: pd.DatetimeIndex, columns) -> pd.DataFrame:
    """True on the UTC day of any of the three events for a coin, on this venue's names. Each is public by that day's close: a Binance
    monitoring tag or spot delisting notice (204's titles), a notice cutting the perp's maximum leverage (207's), or the coin's first day on
    Upbit's won market (197's, a market that existed when Upbit's record starts is no event). No liquidity floor or age is applied here:
    those were the shorts' trading rules, and the carry book's own list decides what it holds."""
    every = pd.DataFrame(True, index=PB.index, columns=PB.columns)
    tag = notice_sides(notices, every) != 0
    cut = cut_sides(changes, every) != 0 if len(changes) else pd.DataFrame(False, index=PB.index, columns=PB.columns)
    upbit = listing_sides(krw, PB, every, age=0) != 0
    hit = (tag | cut | upbit).astype(float)
    return to_venue(hit, index, columns).fillna(0.0) > 0


def suspended(events: pd.DataFrame, days: int = SUSPEND_DAYS) -> pd.DataFrame:
    """True at the closes d to d+days-1 after an event on day d. Reads events up to the same day only."""
    return events.astype(float).rolling(days, min_periods=1).max().fillna(0.0) > 0


def keep_mask(w: pd.DataFrame, S: pd.DataFrame) -> pd.DataFrame:
    """Where a position stays: everything but a long leg on a suspended coin."""
    S = S.reindex(index=w.index, columns=w.columns).fillna(False).astype(bool)
    return ~(S & (w > 0))


def legs(w: pd.DataFrame, S: pd.DataFrame) -> list:
    """Each suspension that bites, as (coin column, first close it is long inside the suspension, end of the suspension). A run of suspended
    days on one coin is one leg however many events made it, so two notices a day apart are not counted twice."""
    Wv = w.to_numpy(float)
    Sv = S.reindex(index=w.index, columns=w.columns).fillna(False).to_numpy(bool)
    out = []
    for j in range(Sv.shape[1]):
        on = Sv[:, j]
        starts = np.flatnonzero(on & ~np.r_[False, on[:-1]])
        ends = np.flatnonzero(on & ~np.r_[on[1:], False]) + 1
        for a, b in zip(starts, ends):
            longs = np.flatnonzero(Wv[a:b, j] > 0)
            if len(longs):
                out.append((j, int(a + longs[0]), int(b)))
    return out


def control_keep(w: pd.DataFrame, S: pd.DataFrame, rng: np.random.Generator) -> Tuple[pd.DataFrame, int]:
    """The control: for each real leg, a coin drawn at random among the book's longs at that leg's first long close, not itself suspended
    by an event or already drawn, has its long legs set to zero from that close to the real leg's end. The same number of long legs, on the
    same days, through the same book. Returns (keep mask, legs placed)."""
    Wv = w.to_numpy(float)
    Sv = S.reindex(index=w.index, columns=w.columns).fillna(False).to_numpy(bool)
    out = np.zeros(Wv.shape, bool)
    placed = 0
    for _, t0, end in sorted(legs(w, S), key=lambda x: (x[1], x[0])):
        pool = np.flatnonzero((Wv[t0] > 0) & ~Sv[t0] & ~out[t0])
        if not len(pool):
            continue
        k = int(rng.choice(pool))
        out[t0:end, k] = True
        placed += 1
    return pd.DataFrame(~(out & (Wv > 0)), index=w.index, columns=w.columns), placed


def books(sig: pd.DataFrame, D: Dict[str, pd.DataFrame], events: pd.DataFrame) -> Dict[str, object]:
    """carry_cap, the rule on time, a day late (signal and events both read a day later), and at double cost."""
    w0, w1 = hl_weights(sig, D, top=TOP), hl_weights(sig, D, 1, top=TOP)
    S = suspended(events.reindex(index=w0.index, columns=w0.columns).fillna(False))
    S1 = S.shift(1).fillna(False).astype(bool)
    k0 = keep_mask(w0, S)
    rule, trades = capped_book(w0, D, 1.0, k0)
    return {"w": w0, "S": S, "base": capped_book(w0, D)[0], "rule": rule, "trades": trades,
            "late": capped_book(w1, D, 1.0, keep_mask(w1, S1))[0], "double": capped_book(w0, D, 2.0, k0)[0],
            "free": capped_book(w0, D, 0.0, k0)[0]}


# ------------------------------------------------------------------------------------------------ the bar
def _dd(r: pd.Series) -> float:
    eq = (1 + r.fillna(0.0)).cumprod()
    return float((1 - eq / eq.cummax()).max()) if len(eq) else 0.0


def passes(sr: float, base_sr: float, recorded: float, ann: float, base_ann: float, late: float, double: float, ctrl_mean: float,
           ctrl_sd: float, n_legs: int) -> bool:
    """Sharpe above carry_cap's (as computed here and as recorded, whichever is higher) with return not lower, late and double cost
    positive, above the control's mean plus 2 sd, on at least MIN_LEGS suspended long legs."""
    return (sr > max(base_sr, recorded) and ann >= base_ann and late > 0 and double > 0 and sr > ctrl_mean + 2 * ctrl_sd
            and n_legs >= MIN_LEGS)


def evaluate(B: Dict[str, object], D: Dict[str, pd.DataFrame], period: Tuple[str, str], label: str, seed: int = SEED,
             draws: int = CONTROL_DRAWS) -> dict:
    a, b = period
    cut = lambda r: r[a:b]
    w, S = B["w"], B["S"]
    lo, hi = w.index.searchsorted(pd.Timestamp(a)), w.index.searchsorted(pd.Timestamp(b), side="right")
    n_legs = sum(1 for _, t0, _e in legs(w, S) if lo <= t0 < hi)
    rng = np.random.default_rng(seed)
    ctrl, placed = [], []
    for _ in range(draws):
        k, n = control_keep(w, S, rng)
        ctrl.append(sharpe(cut(capped_book(w, D, 1.0, k)[0]), 365))
        placed.append(n)
    cm, cs = float(np.mean(ctrl)), float(np.std(ctrl))
    sr, base_sr = sharpe(cut(B["rule"]), 365), sharpe(cut(B["base"]), 365)
    ann, base_ann = _annual(cut(B["rule"])), _annual(cut(B["base"]))
    late, double = sharpe(cut(B["late"]), 365), sharpe(cut(B["double"]), 365)
    ok = passes(sr, base_sr, CAP_SHARPE[label], ann, base_ann, late, double, cm, cs, n_legs)
    held_long = (w.loc[a:b] > 0)
    return {"period": [a, b], "sharpe": round(sr, 3), "carry_cap_sharpe": round(base_sr, 3), "carry_cap_recorded": CAP_SHARPE[label],
            "annual": round(ann, 4), "carry_cap_annual": round(base_ann, 4), "max_dd": round(_dd(cut(B["rule"])), 4),
            "carry_cap_max_dd": round(_dd(cut(B["base"])), 4), "late_sharpe": round(late, 3), "double_cost_sharpe": round(double, 3),
            "cost_free_sharpe": round(sharpe(cut(B["free"]), 365), 3), "control_mean": round(cm, 3), "control_sd": round(cs, 3),
            "control_best": round(float(np.max(ctrl)), 3), "control_legs_mean": float(np.mean(placed)), "suspended_long_legs": n_legs,
            "suspended_long_cells": int((held_long & S.loc[a:b]).sum().sum()), "long_cells": int(held_long.sum().sum()), "pass": bool(ok)}


# ------------------------------------------------------------------------------------------------ the run
def load_inputs() -> Tuple[Dict[str, pd.DataFrame], pd.DataFrame, pd.DataFrame]:
    """The PC's files: this venue's panel and Binance funding (as cluster 141), the notices, the leverage changes and Upbit's markets."""
    from .broad import load_universe
    from .data.notices import ROOT
    from .hl_edge import binance_funding
    from .hl_search3 import extended_panel
    from .hl_wide import upbit_panel
    D = extended_panel(HL_HOLD[1])
    P, cols = D["P"], list(D["P"].columns)
    sig = -binance_funding(cols, P.index).rolling(7, min_periods=5).sum().reindex(columns=cols)
    PB = load_universe()[0]
    krw, _ = upbit_panel()
    events = event_days(pd.read_parquet(ROOT / "notices.parquet"), pd.read_parquet(ROOT / "leverage.parquet"), krw, PB, P.index, P.columns)
    return D, sig, events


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
    D, sig, events = load()
    B = books(sig, D, events)
    rep = {"name": NAME, "registration": "docs/pending/event_blacklist.md", "development": evaluate(B, D, HL_DEV, "development")}
    print(f"{NAME} development: {json.dumps(rep['development'])}", flush=True)
    if open_holdout:
        if not rep["development"]["pass"]:
            rep["holdout"] = "refused: development did not pass, so the holdout stays locked"
            print(f"{NAME}: {rep['holdout']}", flush=True)
            rep["report"] = str(write_report(rep, reports, now))
            raise SystemExit(f"{NAME} did not pass development, so its holdout stays locked")
        rep["holdout_opened_before"] = _note_opened(opened)
        rep["holdout"] = evaluate(B, D, HL_HOLD, "holdout")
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
