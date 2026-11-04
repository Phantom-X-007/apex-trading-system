"""Open search: is there ANY minute-level moment with follow-through larger than the cost of trading it?

PRE-REGISTERED 2026-11-01, before running. Trial cluster 25 (3 horizons = 3 trials).
No hand-written entry rule: a model sees every 5th minute of 10 coins (2024-01 .. 2026-09) with a broad
causal feature set and predicts the forward move; then we look only at its most confident calls.

Features at minute t (all causal, scaled by A = 1-hour sigma where they are moves):
  returns 1/5/15/60/240/1440 min; volume ratios 1/5/60 min vs 24 h medians; taker-buy share - 0.5 over
  1/5/60 min; trade-count ratio; average trade size ratio; position in the 60/240/1440-min range;
  distance to the 4 h and 24 h EMA; 60-min / 24 h realised-vol ratio; hour of day (sin, cos), weekday;
  daily trend score; BTC 5/60-min return and 5-min taker share.
Targets: open[t+1] -> close[t+h], h in {15, 60, 240} minutes, in bp.
Development: quarterly walk-forward, train on everything before the quarter (gap = h), test 2024-10 ..
  2025-12. LOCKED HOLDOUT 2026-01 .. 2026-09: one model trained through 2025-12, run once, at the end.
Read-out: realised signed move (in the predicted direction) of the top 1 % / 0.1 % most confident calls,
  vs costs: 13 bp taker round trip, 3 bp maker round trip (best case, no adverse selection).
Pass = the top calls clear 13 bp in development AND in the holdout. Only then is a strategy built.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from .scalp1m import COINS, trend_direction

STEP = 5
HORIZONS = (15, 60, 240)


def _feat(df: pd.DataFrame, coin: str, btc: pd.DataFrame | None) -> pd.DataFrame:
    c, h, l = df["close"], df["high"], df["low"]
    r = np.log(c).diff()
    A = r.rolling(1440, min_periods=720).std().shift(1) * math.sqrt(60) * c
    q, tb, n = df["qvol"], df["tbq"], df["n"]
    med = lambda s, w: s.rolling(1440, min_periods=720).median().shift(1) * w
    f = {}
    for k in (1, 5, 15, 60, 240, 1440):
        f[f"r{k}"] = (c - c.shift(k)) / A
    for k in (1, 5, 60):
        qs = q.rolling(k).sum()
        f[f"v{k}"] = qs / med(q, k)
        f[f"tb{k}"] = tb.rolling(k).sum() / qs - 0.5
    f["nr"] = n / med(n, 1)
    f["size"] = (q / n.replace(0, np.nan)) / med(q / n.replace(0, np.nan), 1)
    for k in (60, 240, 1440):
        hi, lo = h.rolling(k).max(), l.rolling(k).min()
        f[f"pos{k}"] = (c - lo) / (hi - lo)
    f["ema240"] = (c - c.ewm(span=240, adjust=False).mean()) / A
    f["ema1440"] = (c - c.ewm(span=1440, adjust=False).mean()) / A
    f["volr"] = r.rolling(60).std() / r.rolling(1440).std()
    hr = df.index.hour + df.index.minute / 60
    f["hs"], f["hc"], f["dow"] = np.sin(2 * np.pi * hr / 24), np.cos(2 * np.pi * hr / 24), df.index.dayofweek
    f["trend"] = trend_direction(df.index, coin)[1]
    if btc is not None:
        for k in ("r5", "r60", "tb5"):
            f["btc_" + k] = btc[k].reindex(df.index)
    else:
        f["btc_r5"], f["btc_r60"], f["btc_tb5"] = f["r5"], f["r60"], f["tb5"]
    X = pd.DataFrame(f, index=df.index)
    o = df["open"]
    for hz in HORIZONS:
        X[f"y{hz}"] = (c.shift(-hz) / o.shift(-1) - 1) * 1e4
    X["coin"] = COINS.index(coin)
    return X.iloc[1440::STEP].astype(np.float32)


def build(m1: str = "data/m1") -> pd.DataFrame:
    btc = None
    parts = []
    for coin in COINS:
        df = pd.read_parquet(f"{m1}/{coin}.parquet").astype(np.float64)
        X = _feat(df, coin, btc)
        if coin == "BTC":
            c = df["close"]; r = np.log(c).diff()
            A = r.rolling(1440, min_periods=720).std().shift(1) * math.sqrt(60) * c
            btc = pd.DataFrame({"r5": (c - c.shift(5)) / A, "r60": (c - c.shift(60)) / A,
                                "tb5": df["tbq"].rolling(5).sum() / df["qvol"].rolling(5).sum() - 0.5})
        parts.append(X)
        print(coin, len(X), flush=True)
    return pd.concat(parts).sort_index()


def _model():
    from sklearn.ensemble import HistGradientBoostingRegressor
    return HistGradientBoostingRegressor(max_iter=300, learning_rate=0.05, max_leaf_nodes=31,
                                         min_samples_leaf=2000, l2_regularization=1.0, random_state=0)


def readout(pred: np.ndarray, y: np.ndarray) -> dict:
    ok = np.isfinite(y) & np.isfinite(pred)
    pred, y = pred[ok], y[ok]
    out = {"n": int(len(y)), "ic": round(float(pd.Series(pred).corr(pd.Series(y), method="spearman")), 4)}
    a = np.abs(pred)
    for q in (0.99, 0.999):
        sel = a >= np.quantile(a, q)
        mv = np.sign(pred[sel]) * y[sel]
        out[f"top{(1 - q) * 100:g}%_bp"] = round(float(mv.mean()), 2)
        out[f"top{(1 - q) * 100:g}%_hit"] = round(float((mv > 0).mean()), 3)
        out[f"top{(1 - q) * 100:g}%_n"] = int(sel.sum())
    return out


def develop(X: pd.DataFrame):
    feats = [c for c in X.columns if not c.startswith("y")]
    qs = pd.date_range("2024-10-01", "2026-01-01", freq="QS")
    res = {}
    for hz in HORIZONS:
        P, Y = [], []
        for q0, q1 in zip(qs[:-1], qs[1:]):
            tr = X.index < q0 - pd.Timedelta(minutes=hz)
            te = (X.index >= q0) & (X.index < q1)
            d = X[tr].dropna(subset=[f"y{hz}"])
            m = _model().fit(d[feats], d[f"y{hz}"].clip(-500, 500))
            P.append(m.predict(X.loc[te, feats])); Y.append(X.loc[te, f"y{hz}"].to_numpy())
        res[hz] = readout(np.concatenate(P), np.concatenate(Y))
        print("dev", hz, res[hz], flush=True)
    return res


def holdout(X: pd.DataFrame):
    feats = [c for c in X.columns if not c.startswith("y")]
    res = {}
    for hz in HORIZONS:
        d = X[X.index < pd.Timestamp("2026-01-01") - pd.Timedelta(minutes=hz)].dropna(subset=[f"y{hz}"])
        m = _model().fit(d[feats], d[f"y{hz}"].clip(-500, 500))
        te = X[X.index >= "2026-01-01"]
        res[hz] = readout(m.predict(te[feats]), te[f"y{hz}"].to_numpy())
        print("HOLDOUT", hz, res[hz], flush=True)
    return res


def develop_preds(X: pd.DataFrame, hz: int):
    """Walk-forward predictions for the development span plus a causal confidence cutoff per quarter:
    the cutoff for quarter k is the |pred| quantile of quarter k-1's out-of-sample predictions (for the first
    quarter, of the model's own training-set predictions)."""
    feats = [c for c in X.columns if not c.startswith("y")]
    qs = pd.date_range("2024-10-01", "2026-01-01", freq="QS")
    out = []
    prev = None
    for q0, q1 in zip(qs[:-1], qs[1:]):
        d = X[X.index < q0 - pd.Timedelta(minutes=hz)].dropna(subset=[f"y{hz}"])
        m = _model().fit(d[feats], d[f"y{hz}"].clip(-500, 500))
        te = X[(X.index >= q0) & (X.index < q1)]
        p = m.predict(te[feats])
        ref = np.abs(prev) if prev is not None else np.abs(m.predict(d[feats].iloc[::10]))
        cut = {q: float(np.quantile(ref, q)) for q in (0.99, 0.999)}
        out.append(pd.DataFrame({"pred": p, "y": te[f"y{hz}"].to_numpy(), "coin": te["coin"].to_numpy(),
                                 "cut99": cut[0.99], "cut999": cut[0.999]}, index=te.index))
        prev = p
    return pd.concat(out)


def trade_sim(d: pd.DataFrame, hz: int, cutcol: str, cost_bp: float = 13.0) -> dict:
    """Take a call when |pred| >= causal cutoff; one position per coin at a time (hold hz minutes)."""
    d = d[np.abs(d["pred"]) >= d[cutcol]].dropna(subset=["y"]).sort_index()
    rows = []
    for coin, g in d.groupby("coin"):
        free = pd.Timestamp.min
        for t, r in g.iterrows():
            if t < free:
                continue
            rows.append((t, coin, np.sign(r["pred"]) * r["y"] - cost_bp))
            free = t + pd.Timedelta(minutes=hz)
    tr = pd.DataFrame(rows, columns=["t", "coin", "net"]).set_index("t")
    if tr.empty:
        return {"trades": 0}
    daily = tr["net"].resample("1D").sum()
    allday = daily.reindex(pd.date_range(daily.index.min(), "2025-12-31", freq="D"), fill_value=0.0)
    days_active = int((daily != 0).sum())
    top_days = daily.abs().sort_values(ascending=False)
    q = tr["net"].groupby(tr.index.to_period("Q")).agg(["count", "mean"]).round(1)
    return {"trades": int(len(tr)), "mean_net_bp": round(float(tr["net"].mean()), 2),
            "median_net_bp": round(float(tr["net"].median()), 2), "hit": round(float((tr["net"] > 0).mean()), 3),
            "active_days": days_active, "share_pnl_top5_days": round(float(daily[top_days.index[:5]].sum() / daily.sum()), 2) if daily.sum() else None,
            "daily_sharpe": round(float(allday.mean() / allday.std() * math.sqrt(365)), 2) if allday.std() > 0 else None,
            "mean_net_ex_top5_days": round(float(tr.loc[~tr.index.floor("D").isin(top_days.index[:5]), "net"].mean()), 2),
            "by_quarter": {str(k): (int(v["count"]), float(v["mean"])) for k, v in q.iterrows()}}
