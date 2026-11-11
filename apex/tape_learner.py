"""Learner: one model of the next hours' cross-section from every signal the system records, refitted each day on finished hours only.

python -m apex.tape_learner        fit the days not yet fitted, predict the hours not yet predicted

Why this exists. The tape lab reads 13 signals one at a time. The open-source ML stacks that are worth copying (qlib's cross-sectional rank
normalisation and RankIC, FreqAI's sliding refit with recency weights, Lopez de Prado's purging) are all ways of combining many weak inputs
without reading the future. This does that on the tape, and nothing else: it is scored forward by apex/fwd_desk.py at the lab's bar.

REGISTERED DESIGN (2026-11-11, docs/HL_EDGE.md section 43, written before any model was fitted)
Inputs   the tape lab's 13 signals, the 12 of apex/tape_micro.py, the wallet book's 3 and the price model's 2 when they exist (missing is allowed).
         Each is ranked across the universe's eligible coins in its hour and scaled to [-0.5, 0.5] (qlib's CSRankNorm). Eligible as in the tape lab.
Target   the return from the hour's closing mid to the closing mid h hours later, ranked the same way, for h = 1, 4 and 24.
Models   ridge  Ridge regression, alpha 100, missing inputs at 0 (the middle rank)
         gbm    sklearn's histogram gradient boosting, 200 trees of depth 3, learning rate 0.05, 40 rows a leaf, L2 1, seed 0, missing left missing
         One of each per universe (crypto, builder markets) and per h.
Refit    at each 00:00 UTC, on every row whose target was complete before then (the row's hour plus h hours plus the hour itself: purged, so no
         label reaches past the fit), at most the last 60 days, each row weighted exp(-age / n) by its place from the newest (FreqAI's weight
         factor 1). No fit under 48 hours or 1,500 rows. A fitted model is saved and never refitted.
Predict  each hour of a day uses the model fitted at that day's 00:00. A prediction is written once and never rewritten.
Not taken, and why: FreqAI's dissimilarity index and outlier removal (rank inputs have no outliers), hyper-parameter search and model selection
(each would be a trial per setting), neural nets (cluster 213 and the 6 days on hand).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

import joblib
import numpy as np
import pandas as pd

from . import tape_lab as tl
from . import tape_micro as tm

STATE = Path("state/tape_learner")
MODELS = ("ridge", "gbm")
HORIZONS = (1, 4, 24)
RIDGE_ALPHA = 100.0
GBM = dict(max_iter=200, max_depth=3, learning_rate=0.05, min_samples_leaf=40, l2_regularization=1.0, random_state=0)
WINDOW_DAYS = 60
MIN_HOURS = 48
MIN_ROWS = 1_500


def cs_rank(f: pd.DataFrame) -> pd.DataFrame:
    """Rank across coins in each hour, scaled to [-0.5, 0.5]. One coin alone is 0."""
    n = f.notna().sum(axis=1)
    return (f.rank(axis=1) - 1).div((n - 1).where(n > 1), axis=0).sub(0.5).where(f.notna())


def inputs(p: Dict[str, pd.DataFrame], extra: Dict[str, pd.DataFrame]) -> Dict[str, pd.DataFrame]:
    """Every input as hour x coin on the tape panel's grid. `extra` holds the micro, wallet and price-model frames by name."""
    close = p["mid_close"]
    out = {k: p[k] for k in tl.FEATURES}
    out.update(extra)
    return {k: v.reindex(index=close.index, columns=close.columns) for k, v in out.items()}


def design(X: Dict[str, pd.DataFrame], close: pd.DataFrame, ok: pd.DataFrame, cols: List[str]) -> pd.DataFrame:
    """Long frame (hour, coin) x inputs for one universe, ranked, eligible rows only."""
    okc = ok[cols]
    long = pd.DataFrame({k: cs_rank(v[cols].where(okc)).stack(future_stack=True) for k, v in X.items()})
    return long[okc.stack(future_stack=True).to_numpy()]


def target(close: pd.DataFrame, ok: pd.DataFrame, cols: List[str], h: int) -> pd.Series:
    c = close[cols]
    return cs_rank((c.shift(-h) / c - 1).where(ok[cols])).stack(future_stack=True)


def _model(name: str):
    from sklearn.ensemble import HistGradientBoostingRegressor
    from sklearn.linear_model import Ridge
    return Ridge(alpha=RIDGE_ALPHA) if name == "ridge" else HistGradientBoostingRegressor(**GBM)


def fit_day(day: pd.Timestamp, D: pd.DataFrame, y: pd.Series, h: int) -> Optional[dict]:
    """Both models for one universe and horizon, on rows whose target was complete before `day`."""
    hours = D.index.get_level_values(0)
    known = (hours + pd.Timedelta(hours=h + 1) <= day) & (hours >= day - pd.Timedelta(days=WINDOW_DAYS))
    Xd, yd = D[known], y.reindex(D.index)[known]
    keep = yd.notna().to_numpy()
    Xd, yd = Xd[keep], yd[keep]
    hrs = Xd.index.get_level_values(0)
    if hrs.nunique() < MIN_HOURS or len(Xd) < MIN_ROWS:
        return None
    age = (len(Xd) - 1 - np.arange(len(Xd)))                   # rows are in time order: the newest row has age 0
    w = np.exp(-age / len(Xd))
    live = [c for c in Xd.columns if Xd[c].notna().any()]
    out = {"cols": live, "rows": int(len(Xd)), "hours": int(hrs.nunique())}
    for name in MODELS:
        m = _model(name)
        m.fit(Xd[live].fillna(0.0) if name == "ridge" else Xd[live], yd, sample_weight=w)
        out[name] = m
    return out


def predict(models: dict, rows: pd.DataFrame) -> pd.DataFrame:
    X = rows.reindex(columns=models["cols"])
    return pd.DataFrame({"ridge": models["ridge"].predict(X.fillna(0.0)), "gbm": models["gbm"].predict(X)}, index=rows.index)


def _model_path(state: Path, day: pd.Timestamp, u: str, h: int) -> Path:
    return Path(state) / "models" / f"{day:%Y-%m-%d}" / f"{u}_{h}.joblib"


def _pred_path(state: Path, hour: pd.Timestamp) -> Path:
    return Path(state) / "preds" / f"{hour:%Y-%m-%d}" / f"{hour:%H}.parquet"


def run(p: Dict[str, pd.DataFrame], extra: Dict[str, pd.DataFrame], state: Path = STATE, now: Optional[pd.Timestamp] = None) -> dict:
    """Fits each day's models once and writes each hour's predictions once. `now` bounds what is called finished."""
    close, ntl = p["mid_close"], p["ntl"]
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    ok = (ntl >= tl.MIN_NTL) & p["spread_bp"].notna() & close.notna()
    X = inputs(p, extra)
    todo = [h for h in close.index if h + pd.Timedelta(hours=1) <= now and not _pred_path(state, h).exists()]
    fitted, written = 0, 0
    if not todo:
        return {"fitted": 0, "predicted": 0}
    per_u = {}
    for u in tl.UNIVERSES:
        cols = [c for c in close.columns if tl.universe_of(c) == u]
        if cols:
            per_u[u] = (design(X, close, ok, cols), {h: target(close, ok, cols, h) for h in HORIZONS})
    out_rows: Dict[pd.Timestamp, list] = {h: [] for h in todo}
    for day in sorted({h.floor("D") for h in todo}):
        for u, (D, ys) in per_u.items():
            for h in HORIZONS:
                mp = _model_path(state, day, u, h)
                if mp.exists():
                    models = joblib.load(mp)
                else:
                    models = fit_day(day, D, ys[h], h) if day <= now else None
                    mp.parent.mkdir(parents=True, exist_ok=True)
                    joblib.dump(models, mp)                    # None is saved too: a day that could not be fitted stays unfitted
                    fitted += int(models is not None)
                if models is None:
                    continue
                hours = D.index.get_level_values(0)
                for hour in [x for x in todo if x.floor("D") == day]:
                    rows = D[hours == hour]
                    if len(rows) >= tl.MIN_COINS:
                        pr = predict(models, rows)
                        out_rows[hour].append(pd.DataFrame({"coin": rows.index.get_level_values(1), "h": h, "ridge": pr["ridge"].to_numpy(), "gbm": pr["gbm"].to_numpy()}))
    for hour, parts in out_rows.items():
        d = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["coin", "h", "ridge", "gbm"])
        d["written"] = pd.Timestamp.now(tz="UTC").tz_localize(None)
        pp = _pred_path(state, hour)
        pp.parent.mkdir(parents=True, exist_ok=True)
        d.to_parquet(pp, index=False)
        written += int(len(d) > 0)
    return {"fitted": fitted, "predicted": written}


def signals(index: pd.DatetimeIndex, state: Path = STATE) -> Dict[str, pd.DataFrame]:
    """{model_h: hour x coin} from the stored predictions."""
    frames = []
    for p in sorted((Path(state) / "preds").glob("*/*.parquet")):
        d = pd.read_parquet(p)
        if len(d):
            frames.append(d.assign(hour=pd.Timestamp(f"{p.parent.name} {p.stem}:00")))
    if not frames:
        return {}
    long = pd.concat(frames, ignore_index=True)
    return {f"{m}_{h}": g.pivot(index="hour", columns="coin", values=m).reindex(index) for h, g in long.groupby("h") for m in MODELS}


def weights(state: Path = STATE) -> Dict[str, float]:
    """The newest crypto 1-hour ridge's coefficients: which inputs it is leaning on today. For the status board, not a result."""
    days = sorted((Path(state) / "models").glob("*/crypto_1.joblib"))
    for mp in reversed(days):
        m = joblib.load(mp)
        if m:
            return dict(sorted(zip(m["cols"], (float(c) for c in m["ridge"].coef_)), key=lambda kv: -abs(kv[1])))
    return {}


def extras(index: pd.DatetimeIndex) -> Dict[str, pd.DataFrame]:
    from . import kronos_fwd, wallet_book
    out = dict(tm.panel())
    out.update(wallet_book.signals(index))
    out.update(kronos_fwd.signals(index))
    return out


def tick() -> dict:
    p = tl.panel()
    if not p:
        return {"fitted": 0, "predicted": 0}
    return run(p, extras(p["mid_close"].index))


if __name__ == "__main__":
    print(json.dumps(tick()))
    print(json.dumps(dict(list(weights().items())[:8]), indent=1))
