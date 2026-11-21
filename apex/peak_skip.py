"""Cluster `peak_skip`: a failed exit model used as an entry filter. Registration: docs/pending/peak_skip.md, written 2026-11-20 before any run.

python -m apex.peak_skip run                  development, 2022-06-01 to 2024-12-31
python -m apex.peak_skip run --open-holdout   then 2025-01-01 to 2026-09-30, once (never opened for 277 to 280), only if development passed
Each run writes reports/peak_skip_<UTC time>.json.

Why. `exit_learn`'s `exit_peak` (cluster 280) does see tops, out-of-sample AUC 0.61 to 0.62, and failed because closing a leg there and
coming back at the next rebalance cost more than the give-back it avoided. Used the other way it costs nothing: when the sleeve would open
a new leg and the same model says the top is about here, the leg is simply not opened. Nothing held is ever closed.

Same books as 277 to 280 (apex.broad's xs_carry and xs_mom weekly, ts_trend daily, on the Binance perp universe, at broad's costs and
funding), the same model (exit_learn.walk_models, kind "peak": the gradient-boosted trees, the same refits and 30-day embargo, taught on
the same rows), the same features (exit_learn.episode_features: a new leg's row is its first held day), and the same handling of a leg
not held (exit_learn._apply_cut, which is leg_exits._walk: flat until the sleeve's next rebalance that still holds it, Monday for the
weekly sleeves, a change of sign for trend, its weight given to no other leg). Nothing of the model or the books is re-implemented here.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import broad as B
from . import exit_learn as EL
from . import leg_exits as LE

NAME = "peak_skip"
REPORTS = Path("reports")
OPENED = Path("reports/peak_skip_holdout_opened.txt")
DEV, HOLD = LE.DEV, LE.HOLD                  # 2022-06-01 to 2024-12-31, 2025-01-01 to 2026-09-30
DECILE = 0.9                                 # top decile of the model's probabilities on its own training rows
T_BAR = 2.0                                  # 277's bar, as the draft states it
DRAWS, SEED = 20, 20261121


def entry_cells(feats: Dict[str, np.ndarray]) -> np.ndarray:
    """A leg the sleeve newly opens: the first held day of an episode, with every feature known at that close."""
    return (feats["days"] == 1) & np.isfinite(EL.feature_matrix(feats)).all(axis=-1)


def skip_mask(feats: Dict[str, np.ndarray], index: pd.DatetimeIndex, dates: List[pd.Timestamp]) -> Tuple[np.ndarray, np.ndarray, list]:
    """Walk-forward, with exit_peak's own models: at each new entry inside a model's period, skip when the model's probability that the top
    is about here is at or above the DECILE quantile of the probabilities the same model gives the entries of its own training window (every
    entry before the refit less the 30-day embargo, the dates it was taught on). Entries are compared with entries: the model was taught on
    legs 1 sigma or more in profit, so its probability at a fresh entry is an extrapolation, and the decile of the rows it was taught on is
    never reached by some sleeves' entries (found on synthetic data, 2026-11-20, before any run). Returns (skip mask, the entries a model
    judged, one line per period)."""
    X = EL.feature_matrix(feats)
    ent = entry_cells(feats)
    T, N = ent.shape
    tix = np.broadcast_to(np.arange(T)[:, None], (T, N))
    skip, judged, info = np.zeros((T, N), bool), np.zeros((T, N), bool), []
    for a, b, prob, train, _ in EL.walk_models(feats, index, dates, "peak"):
        window = ent & (tix < a - EL.PEAK_AHEAD)
        if not window.any():
            continue
        cut = float(np.quantile(prob(X[window]), DECILE))
        use = ent & (tix >= a) & (tix < b)
        if use.any():
            skip[use] = prob(X[use]) >= cut
            judged |= use
        info.append({"from": str(index[a].date()) if a < T else None, "train_rows": int(train.sum()), "window_entries": int(window.sum()),
                     "threshold": round(cut, 4), "entries": int(use.sum()), "skipped": int(skip[use].sum()) if use.any() else 0})
    return skip, judged, info


def random_skip(judged: np.ndarray, n: int, lo: int, hi: int, rng: np.random.Generator) -> np.ndarray:
    """The control: the same number of skips, drawn at random among the entries the model judged inside the scored period."""
    pool = np.argwhere(judged & (np.arange(judged.shape[0])[:, None] >= lo) & (np.arange(judged.shape[0])[:, None] < hi))
    out = np.zeros(judged.shape, bool)
    if len(pool) and n:
        pick = pool[rng.choice(len(pool), size=min(n, len(pool)), replace=False)]
        out[pick[:, 0], pick[:, 1]] = True
    return out


def passes(diff_mean: float, t: float, sr: float, ctrl_mean: float, ctrl_sd: float, double_diff_mean: float) -> bool:
    """277's bar for one sleeve: the daily difference against the sleeve as it is has a mean above zero with t of T_BAR or more, the rule's
    Sharpe beats the random-skip mean by two of its sd, and the difference stays above zero at double cost."""
    return diff_mean > 0 and t >= T_BAR and sr >= ctrl_mean + 2 * ctrl_sd and double_diff_mean > 0


def sleeve_books(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame) -> Dict[str, dict]:
    """Per sleeve: the sleeve as it is, the rule's weights, and what the control needs. All of it decided from data up to each close."""
    S = B.sleeves(P, Q, F)
    sigma = np.log(P).diff().rolling(30, min_periods=20).std().shift(1)        # exit_learn.evaluate's sigma
    dates = [d for d in EL.refits(P.index) if d - EL.LOOKBACK >= P.index[0]]
    out = {}
    for name, W in S.items():
        W = W.reindex_like(P).fillna(0.0).where(P.notna(), 0.0)
        weekly = name != "ts_trend"
        feats = EL.episode_features(W, P, F, sigma, Q)
        skip, judged, info = skip_mask(feats, P.index, dates)
        Wo, n = EL._apply_cut(W, P, sigma, skip, weekly)
        out[name] = {"W": W, "Wo": Wo, "skip": skip, "judged": judged, "weekly": weekly, "sigma": sigma, "models": info}
    return out


def evaluate(books: Dict[str, dict], P, Q, F, period: Tuple[str, str], seed: int = SEED, draws: int = DRAWS) -> dict:
    a, b = period
    lo, hi = P.index.searchsorted(pd.Timestamp(a)), P.index.searchsorted(pd.Timestamp(b), side="right")
    rng = np.random.default_rng(seed)
    res = {"period": [a, b], "sleeves": {}}
    for name, x in books.items():
        W, Wo = x["W"], x["Wo"]
        base, base2 = LE._net(W, P, Q, F)[a:b], LE._net(W, P, Q, F, 2.0)[a:b]
        r, r2, r0 = LE._net(Wo, P, Q, F)[a:b], LE._net(Wo, P, Q, F, 2.0)[a:b], LE._net(Wo, P, Q, F, 0.0)[a:b]
        n = int(x["skip"][lo:hi].sum())
        ctrl = []
        for _ in range(draws):
            Wr, _n = EL._apply_cut(W, P, x["sigma"], random_skip(x["judged"], n, lo, hi, rng), x["weekly"])
            ctrl.append(LE.sharpe(LE._net(Wr, P, Q, F)[a:b]))
        d, d2 = (r - base).dropna(), (r2 - base2).dropna()
        cm, cs = float(np.mean(ctrl)), float(np.std(ctrl, ddof=1)) if len(ctrl) > 1 else 0.0
        ok = passes(float(d.mean()), LE.t_mean(d), LE.sharpe(r), cm, cs, float(d2.mean()))
        res["sleeves"][name] = {"skipped": n, "judged_entries": int(x["judged"][lo:hi].sum()),
                                "new_legs": new_legs(x["W"], lo, hi),
                                "base_sharpe": round(LE.sharpe(base), 3), "sharpe": round(LE.sharpe(r), 3),
                                "cost_free_sharpe": round(LE.sharpe(r0), 3), "diff_bp_day": round(float(d.mean() * 1e4), 3),
                                "t": round(LE.t_mean(d), 2), "double_cost_diff_bp_day": round(float(d2.mean() * 1e4), 3),
                                "random_skip_mean": round(cm, 3), "random_skip_sd": round(cs, 3), "models": x["models"], "pass": bool(ok)}
    res["pass"] = bool(res["sleeves"]) and all(s["pass"] for s in res["sleeves"].values())
    return res


def new_legs(W: pd.DataFrame, lo: int, hi: int) -> int:
    """New legs the sleeve opened in the period, judged or not."""
    s = np.sign(W.to_numpy())
    new = (s != 0) & (s != np.vstack([np.zeros((1, s.shape[1])), s[:-1]]))
    return int(new[lo:hi].sum())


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


def run(open_holdout: bool = False, load: Callable = LE.load, reports: Path = REPORTS, opened: Path = OPENED,
        now: Optional[pd.Timestamp] = None) -> dict:
    P, Q, F = load()
    books = sleeve_books(P, Q, F)
    rep = {"name": NAME, "registration": "docs/pending/peak_skip.md", "development": evaluate(books, P, Q, F, DEV)}
    print(f"{NAME} development: {json.dumps(rep['development'], default=str)}", flush=True)
    if open_holdout:
        if not rep["development"]["pass"]:
            rep["holdout"] = "refused: development did not pass in every sleeve, so the holdout stays locked"
            print(f"{NAME}: {rep['holdout']}", flush=True)
            rep["report"] = str(write_report(rep, reports, now))
            raise SystemExit(f"{NAME} did not pass development, so its holdout stays locked")
        rep["holdout_opened_before"] = _note_opened(opened)
        rep["holdout"] = evaluate(books, P, Q, F, HOLD)
        print(f"{NAME} HOLDOUT: {json.dumps(rep['holdout'], default=str)}", flush=True)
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
