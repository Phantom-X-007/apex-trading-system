"""Cluster 280: exits chosen per market, and an exit learned by a model, walk-forward (docs/HL_EDGE.md section 107, registered
2026-11-19 before running).

python -m apex.exit_learn            development, 2022-06-01 to 2024-12-31; writes reports/exit_learn.json
python -m apex.exit_learn holdout    2025-01-01 to 2026-09-30, once, after development passes

The owner, 2026-11-19: "check the smart and dynamic take-profit across all our strategies; each market will have different triggers,
which could be machine learned to optimise". Clusters 277 and 279 ask whether one exit rule helps a whole sleeve. This asks the next
two questions, on the same books (apex.broad's xs_carry, xs_mom and ts_trend on the Binance perp universe, at broad's costs) and the same
eight rules (leg_exits.RULES and leg_exits.SUITE) plus holding as the sleeve does, with nothing chosen on data it is then scored on:

- `pick_coin`: every six months (January and July), for each coin, the rule (or holding) whose daily P&L on that coin was best over the
  previous two years, used for the next six months. Each market gets its own trigger, as the owner expects.
- `pick_pooled`: the same choice made once per sleeve for all coins, the control for "per market": if per-market choice cannot beat one
  choice for all, its extra freedom is fitting noise.
- `exit_meta`: a model decides whether to close. On every day a held leg is 1 sigma or more in profit, what is known that day (FEATURES: the
  gain and its peak in sigma, the give-back, days held and days since the peak, volatility against entry, the coin's 20-day trend, 7-day
  funding and its change, a 14-day RSI, the distance from the 20-day high (low for a short), volume against its 30-day median, Bitcoin's
  trend as the market's, the coin's cross-sectional rank; each signed by the leg's side) against the label "the leg loses over the next 5
  days". Logistic regression (scikit-learn, L2, C 1.0, standardised), refitted every six months on every labelled day before the refit
  less a 5-day embargo. Closed on the first day the loss probability is 0.55 or more.
- `exit_peak`: a model learns the best exit point itself. Same days and features; label "at most 0.5 sigma more gain is reached in this
  episode's next 30 days" (the gain left to take is small: this is about the top). Gradient-boosted trees (scikit-learn
  HistGradientBoosting, 200 rounds, rate 0.05, 15 leaves, at least 100 rows a leaf, L2 1.0, random_state 0), the same refits with a 30-day
  embargo so no label reaches past the refit. Closed on the first day its probability is 0.6 or more.
Controls: for each reading, the same number of exits at random held days (20 draws). Bar on development, per sleeve: the daily
difference against the sleeve held as it is has t of 3.0 or more (twelve ways out are now searched across clusters 277, 279 and 280),
beats the random-exit mean by two of its sd, and stays positive at double cost; `pick_coin` must also beat `pick_pooled` with t of 2 or
more, or per-market choice is not shown. Reported, never gates: which rule each coin chose and how often it changed, each model's
out-of-sample AUC and the share of days it closed, the logistic model's coefficients. A pass changes no stack.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

from . import broad as B
from . import leg_exits as LE

REPORT = Path("reports/exit_learn.json")
DEV, HOLD = LE.DEV, LE.HOLD
LOOKBACK = pd.DateOffset(years=2)
T_BAR, PICK_T = 3.0, 2.0
CANDIDATE_SIGMA = 1.0
HORIZON = 5
THRESHOLD = 0.55
PEAK_AHEAD, PEAK_LEFT, PEAK_THRESHOLD = 30, 0.5, 0.6
SEEDS = 20
FEATURES = ("gain", "peak", "giveback", "days", "days_since_peak", "vol_ratio", "trend", "funding", "funding_change", "rsi", "from_high",
            "volume", "market", "xs_rank")


def rules() -> Dict[str, tuple]:
    out = {"hold": None}
    out.update({k: tuple(v) for k, v in LE.RULES.items()})
    out.update(LE.SUITE)
    return out


def refits(index: pd.DatetimeIndex) -> List[pd.Timestamp]:
    """1 January and 1 July of each year inside the index (the first that has two years behind it is used for choices)."""
    yrs = range(index[0].year, index[-1].year + 1)
    return [pd.Timestamp(f"{y}-{m:02d}-01") for y in yrs for m in (1, 7) if index[0] <= pd.Timestamp(f"{y}-{m:02d}-01") <= index[-1]]


def coin_pnl(W: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, cost_mult: float = 1.0) -> pd.DataFrame:
    """leg_exits._net's arithmetic, per coin (day x coin), so a choice per coin can be scored per coin."""
    W = W.reindex_like(P).fillna(0.0).where(P.notna(), 0.0)
    R = P.pct_change(fill_method=None).fillna(0.0)
    held = W.shift(1).fillna(0.0)
    _, rank = B.eligible(P, Q, 10_000)
    slip = pd.DataFrame(np.select([rank <= 20, rank <= 50], [2.0, 5.0], 10.0), index=P.index, columns=P.columns)
    cost = (W.diff().abs() * (B.TAKER_BP + slip) * 1e-4 * cost_mult).shift(1).fillna(0.0)
    return held * R - held * F.fillna(0.0) - cost


def compose(overlays: Dict[str, pd.DataFrame], choice: pd.DataFrame) -> pd.DataFrame:
    """A weight matrix taking each coin's column, in each period, from the rule chosen for it. choice: period start x coin -> rule."""
    first = next(iter(overlays.values()))
    out = pd.DataFrame(0.0, index=first.index, columns=first.columns)
    starts = list(choice.index) + [first.index[-1] + pd.Timedelta(days=1)]
    for a, b in zip(starts[:-1], starts[1:]):
        rows = (first.index >= a) & (first.index < b)
        for rule in pd.unique(choice.loc[a].to_numpy()):
            cols = choice.columns[choice.loc[a].to_numpy() == rule]
            out.loc[rows, cols] = overlays[rule].loc[rows, cols].to_numpy()
    return out


def pick(pnl: Dict[str, pd.DataFrame], dates: List[pd.Timestamp], pooled: bool) -> pd.DataFrame:
    """At each refit, the rule with the best summed P&L over the two years before it: per coin, or one for all coins."""
    names = list(pnl)
    cols = next(iter(pnl.values())).columns
    rows = {}
    for d in dates:
        win = {k: v[(v.index >= d - LOOKBACK) & (v.index < d)].sum() for k, v in pnl.items()}
        M = pd.DataFrame(win)[names]                              # coin x rule
        if pooled:
            best = M.sum().idxmax()
            rows[d] = pd.Series(best, index=cols)
        else:
            rows[d] = M.idxmax(axis=1).reindex(cols).fillna("hold")
    return pd.DataFrame(rows).T


def episode_features(W: pd.DataFrame, P: pd.DataFrame, F: pd.DataFrame, sigma: pd.DataFrame, Q: pd.DataFrame = None) -> Dict[str, np.ndarray]:
    """Per (day, coin) of a held leg, as the sleeve holds it with no exit: FEATURES, all known at that day's close, and two labels:
    `label` (the leg loses over the next HORIZON days) and `peak_label` (at most PEAK_LEFT sigma more gain is reached in the next PEAK_AHEAD
    days of this episode: the best exit is about now). NaN where the leg is not held."""
    Wv, Pv, Sv = W.to_numpy(float), P.to_numpy(float), sigma.to_numpy(float)
    T, N = Wv.shape
    gain, peak, days, since, side_a, s_entry, epi = (np.full((T, N), np.nan) for _ in range(7))
    n_epi = 0
    for j in range(N):
        side, entry, s0, pk, dh, ds = 0.0, np.nan, np.nan, 0.0, 0, 0
        for t in range(T):
            w = Wv[t, j]
            sg = 0.0 if w == 0 else np.sign(w)
            if sg == 0 or not np.isfinite(Pv[t, j]):
                side = 0.0
                continue
            if sg != side:
                side, entry, s0, pk, dh, ds = sg, Pv[t, j], Sv[t, j], 0.0, 0, 0
                n_epi += 1
            dh += 1
            if not np.isfinite(s0) or s0 <= 0:
                continue
            g = side * (Pv[t, j] / entry - 1) / s0
            if g > pk:
                pk, ds = g, 0
            else:
                ds += 1
            gain[t, j], peak[t, j], days[t, j], since[t, j], side_a[t, j], s_entry[t, j], epi[t, j] = g, pk, dh, ds, side, s0, n_epi
    logp = np.log(P)
    trend = ((logp - logp.shift(20)) / (sigma * np.sqrt(20))).to_numpy(float)
    f7 = F.fillna(0.0).rolling(7, min_periods=1).sum()
    fund, fund_ch = f7.to_numpy(float), (f7 - f7.shift(7)).to_numpy(float)
    d = P.diff()
    up, dn = d.clip(lower=0).rolling(14, min_periods=10).mean(), (-d.clip(upper=0)).rolling(14, min_periods=10).mean()
    rsi = (100 - 100 / (1 + up / dn.replace(0, np.nan))).to_numpy(float)
    hi, lo = P.rolling(20, min_periods=10).max(), P.rolling(20, min_periods=10).min()
    from_hi, from_lo = ((P / hi - 1) / sigma).to_numpy(float), ((P / lo - 1) / sigma).to_numpy(float)
    vol = (np.log(Q / Q.rolling(30, min_periods=10).median())).to_numpy(float) if Q is not None else np.zeros((T, N))
    btc = next((c for c in ("BTCUSDT", "BTC") if c in P.columns), None)
    mkt = np.repeat(trend[:, [list(P.columns).index(btc)]], N, axis=1) if btc else np.zeros((T, N))
    r20 = (logp - logp.shift(20)).rank(axis=1, pct=True).to_numpy(float) - 0.5
    fwd = (P.shift(-HORIZON) / P - 1).to_numpy(float)
    ahead = np.full((T, N), np.nan)                       # the best gain still to come inside this episode, up to PEAK_AHEAD days
    for t in range(T):
        hi_t = np.full(N, -np.inf)
        for k in range(1, PEAK_AHEAD + 1):
            if t + k >= T:
                break
            same = epi[t + k] == epi[t]
            hi_t = np.where(same & np.isfinite(gain[t + k]), np.maximum(hi_t, gain[t + k]), hi_t)
        ahead[t] = np.where(np.isfinite(hi_t), hi_t, gain[t])
    known_peak = np.zeros((T, N), bool)
    known_peak[: max(0, T - PEAK_AHEAD)] = True
    return {"gain": gain, "peak": peak, "giveback": peak - gain, "days": days, "days_since_peak": since, "vol_ratio": Sv / s_entry,
            "trend": trend * side_a, "funding": -fund * side_a, "funding_change": -fund_ch * side_a, "rsi": (rsi - 50) * side_a,
            "from_high": np.where(side_a > 0, from_hi, -from_lo), "volume": vol, "market": mkt * side_a, "xs_rank": r20 * side_a,
            "side": side_a, "label": (side_a * fwd < 0).astype(float), "fwd_known": np.isfinite(fwd),
            "peak_label": ((ahead - gain) <= PEAK_LEFT).astype(float), "peak_known": known_peak}


def feature_matrix(feats: Dict[str, np.ndarray]) -> np.ndarray:
    """FEATURES stacked as (day, coin, feature), the rows every model here reads."""
    return np.stack([feats[k] for k in FEATURES], axis=-1)


def _labels(feats: Dict[str, np.ndarray], kind: str) -> Tuple[np.ndarray, np.ndarray, int, float]:
    return ((feats["label"], feats["fwd_known"], HORIZON, THRESHOLD) if kind == "loss"
            else (feats["peak_label"], feats["peak_known"], PEAK_AHEAD, PEAK_THRESHOLD))


def candidates(feats: Dict[str, np.ndarray]) -> np.ndarray:
    """The cells a model is taught on and asked about: a held leg 1 sigma or more in profit with every feature known."""
    cand = np.isfinite(feats["gain"]) & (feats["gain"] >= CANDIDATE_SIGMA)
    return cand & np.isfinite(feature_matrix(feats)).all(axis=-1)


def walk_models(feats: Dict[str, np.ndarray], index: pd.DatetimeIndex, dates: List[pd.Timestamp], kind: str = "loss"):
    """Each refit's model, walk-forward, exactly as meta_cut fits it. Yields (a, b, prob, train, coefs): the model is used on rows a to b-1,
    prob maps feature rows to its probability, train is the mask it was fitted on (every row before a less the embargo), and coefs are the
    logistic model's (None for the trees). A period with under 500 rows to learn from, or one label only, yields nothing.
    Factored out of meta_cut on 2026-11-20 so cluster `peak_skip` reads the same model rather than a copy of it; meta_cut's cuts are unchanged."""
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler
    label, known, embargo, _ = _labels(feats, kind)
    X_all = feature_matrix(feats)
    ok = candidates(feats)
    T, N = ok.shape
    tix = np.broadcast_to(np.arange(T)[:, None], (T, N))
    bounds = [index.searchsorted(d) for d in dates] + [T]
    for a, b in zip(bounds[:-1], bounds[1:]):
        train = ok & known & (tix < a - embargo)
        if train.sum() < 500 or len(np.unique(label[train])) < 2:
            continue
        coefs = None
        if kind == "loss":
            sc = StandardScaler().fit(X_all[train])
            m = LogisticRegression(C=1.0, max_iter=1000).fit(sc.transform(X_all[train]), label[train])
            prob = (lambda m, sc: lambda X: m.predict_proba(sc.transform(X))[:, 1])(m, sc)
            coefs = {k: round(float(c), 3) for k, c in zip(FEATURES, m.coef_[0])}
        else:
            m = HistGradientBoostingClassifier(max_iter=200, learning_rate=0.05, max_leaf_nodes=15, l2_regularization=1.0,
                                               min_samples_leaf=100, random_state=0).fit(X_all[train], label[train])
            prob = (lambda m: lambda X: m.predict_proba(X)[:, 1])(m)
        yield a, b, prob, train, coefs


def meta_cut(feats: Dict[str, np.ndarray], index: pd.DatetimeIndex, dates: List[pd.Timestamp], kind: str = "loss") -> Tuple[np.ndarray, dict]:
    """The cells where a model closes a leg, walk-forward. kind "loss": logistic regression on `label` (loses over HORIZON days), embargo
    HORIZON, close at THRESHOLD. kind "peak": gradient boosting on `peak_label` (little gain left in the episode), embargo PEAK_AHEAD, close at
    PEAK_THRESHOLD. Returns (cut mask, report with the out-of-sample AUC and, for the logistic model, its last coefficients)."""
    from sklearn.metrics import roc_auc_score
    label, known, _, thr = _labels(feats, kind)
    X_all = feature_matrix(feats)
    ok = candidates(feats)
    T, N = ok.shape
    tix = np.broadcast_to(np.arange(T)[:, None], (T, N))
    cut = np.zeros((T, N), np.bool_)
    aucs, coefs = [], None
    for a, b, prob, train, c in walk_models(feats, index, dates, kind):
        if c is not None:
            coefs = c
        use = ok & (tix >= a) & (tix < b)
        if not use.any():
            continue
        cut[use] = prob(X_all[use]) >= thr
        lab = use & known
        if lab.sum() > 50 and len(np.unique(label[lab])) == 2:
            aucs.append(float(roc_auc_score(label[lab], prob(X_all[lab]))))
    return cut, {"kind": kind, "oos_auc_mean": round(float(np.mean(aucs)), 3) if aucs else None, "periods": len(aucs),
                 "share_closed": round(float(cut.sum() / max(1, ok.sum())), 4), **({"coefficients": coefs} if coefs else {})}


def _apply_cut(W: pd.DataFrame, P: pd.DataFrame, sigma: pd.DataFrame, cut: np.ndarray, weekly: bool) -> Tuple[pd.DataFrame, int]:
    Wv = W.to_numpy(float)
    out, n = LE._walk(Wv, P.reindex_like(W).to_numpy(float), sigma.reindex_like(W).to_numpy(float), np.asarray(W.index.dayofweek == 0),
                      bool(weekly), 0.0, 0.0, 0.0, 0.0, 0.0, cut, True)
    return pd.DataFrame(out, index=W.index, columns=W.columns), int(n)


def _exits(Wo: pd.DataFrame, W: pd.DataFrame) -> int:
    """Exit events: the first day of each stretch on which the sleeve holds a leg and the book does not."""
    z = (W.to_numpy() != 0) & (Wo.to_numpy() == 0)
    prev = np.vstack([np.zeros((1, z.shape[1]), bool), z[:-1]])
    return int((z & ~prev).sum())


def evaluate(P, Q, F, dates, seed: int = 280) -> dict:
    S = B.sleeves(P, Q, F)
    sigma = np.log(P).diff().rolling(30, min_periods=20).std().shift(1)
    a, b = dates
    rng = np.random.default_rng(seed)
    refit = refits(P.index)
    use_dates = [d for d in refit if d - LOOKBACK >= P.index[0]]
    out = {"dates": list(dates), "refits": [str(d.date()) for d in use_dates], "sleeves": {}}
    for name, W in S.items():
        W = W.reindex_like(P).fillna(0.0).where(P.notna(), 0.0)
        weekly = name != "ts_trend"
        overlays = {k: (W if spec is None else LE.overlay(W, P, sigma, spec, weekly)[0]) for k, spec in rules().items()}
        pnl = {k: coin_pnl(v, P, Q, F) for k, v in overlays.items()}
        base = LE._net(W, P, Q, F)[a:b]
        base2 = LE._net(W, P, Q, F, 2.0)[a:b]
        books = {}
        ch_coin, ch_pool = pick(pnl, use_dates, False), pick(pnl, use_dates, True)
        books["pick_coin"] = compose(overlays, ch_coin)
        books["pick_pooled"] = compose(overlays, ch_pool)
        feats = episode_features(W, P, F, sigma, Q)
        cut, meta_rep = meta_cut(feats, P.index, use_dates, "loss")
        books["exit_meta"], _ = _apply_cut(W, P, sigma, cut, weekly)
        cut_p, peak_rep = meta_cut(feats, P.index, use_dates, "peak")
        books["exit_peak"], _ = _apply_cut(W, P, sigma, cut_p, weekly)
        res = {"base_sharpe": round(LE.sharpe(base), 2), "models": {"exit_meta": meta_rep, "exit_peak": peak_rep},
               "coin_choices": {k: int(v) for k, v in pd.Series(ch_coin.to_numpy().ravel()).value_counts().items()},
               "pooled_choices": [str(x) for x in ch_pool.iloc[:, 0].tolist()]}
        rets = {}
        for k, Wb in books.items():
            r, r2 = LE._net(Wb, P, Q, F)[a:b], LE._net(Wb, P, Q, F, 2.0)[a:b]
            rets[k] = r
            n = _exits(Wb, W)
            ctrl = [LE.sharpe(LE._net(LE.overlay(W, P, sigma, None, weekly, rng=rng, n_random=n)[0], P, Q, F)[a:b]) for _ in range(SEEDS)]
            d, d2 = (r - base).dropna(), (r2 - base2).dropna()
            cm, cs = float(np.mean(ctrl)), float(np.std(ctrl, ddof=1))
            ok = d.mean() > 0 and LE.t_mean(d) >= T_BAR and LE.sharpe(r) >= cm + 2 * cs and d2.mean() > 0
            res[k] = {"exits": n, "sharpe": round(LE.sharpe(r), 2), "diff_bp_day": round(float(d.mean() * 1e4), 3), "t": round(LE.t_mean(d), 2),
                      "double_cost_diff_bp_day": round(float(d2.mean() * 1e4), 3), "random_exit_mean": round(cm, 2), "random_exit_sd": round(cs, 2),
                      "pass": bool(ok)}
        vs = (rets["pick_coin"] - rets["pick_pooled"]).dropna()
        res["pick_coin"]["vs_pooled_t"] = round(LE.t_mean(vs), 2)
        res["pick_coin"]["pass"] = bool(res["pick_coin"]["pass"] and LE.t_mean(vs) >= PICK_T)
        out["sleeves"][name] = res
    return out


def run(phase: str = "dev") -> dict:
    P, Q, F = LE.load()
    res = evaluate(P, Q, F, DEV if phase == "dev" else HOLD)
    res["phase"] = phase
    res["verdict"] = {k: all(res["sleeves"][s][k]["pass"] for s in res["sleeves"]) for k in ("pick_coin", "pick_pooled", "exit_meta", "exit_peak")}
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    for s, r in res["sleeves"].items():
        print(s, json.dumps(r))
    print("verdict", res["verdict"])
    return res


if __name__ == "__main__":
    run("holdout" if "holdout" in sys.argv[1:] else "dev")
