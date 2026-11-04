"""SMC/ICT confluence engine: which combinations of concepts make a liquidity-grab -> FVG setup win?

PRE-REGISTERED 2026-11-01, before running. Trial cluster 27 (2 trials: 2R and 3R targets).
Events: every S1 grab -> FVG order (apex.smc definitions) on 5 m and 15 m bars, 10 coins, both sides.
Label: the order's own outcome in R (simulated alone, minute by minute; unfilled orders are dropped),
  costs included, target 2R (trial 1) or 3R (trial 2).
Features at the signal (all known at the FVG-completing bar's close):
  liquidity    swept the Asian range (00-06 UTC) extreme of the day | swept the prior-day high/low |
               equal-highs count (bars within 0.05 % of the swept pool in the prior 4 h) | sweep depth / ATR
  structure    CHoCH: displacement closed beyond the extreme of the 5 bars before the grab |
               order block: entry inside the last opposite-colour candle before displacement |
               bars from grab to FVG
  location     premium/discount: entry's position in the prior 24 h range (signed by side) |
               OTE: entry's retracement of the grab-extreme -> displacement-extreme leg |
               distance to POC / VAH / VAL of the 24 h volume profile (in ATR, signed) | outside-value grab |
               distance to the UTC-day anchored VWAP (ATR, signed)
  order flow   grab-bar volume / 20-bar median | grab-bar taker-buy share (signed) | displacement-bar taker
               share (signed) | CVD over the 12 bars before the grab vs the price change (divergence)
  inter-market SMT: BTC (for alts) / ETH (for BTC) also swept its own 4 h pool within +-2 bars (bool)
  time         hour UTC (sin/cos), session (Asia / London / NY / other), weekday
  context      daily ts_trend score (signed), 4 h return / ATR (signed), ATR / price, FVG size / ATR,
               displacement body / ATR, stop distance in bp, timeframe, coin
Model: HistGradientBoosting on R (clipped -2..4), quarterly walk-forward from 2024-07 (train on events that
  closed before the quarter). Take an event if predicted R > 0.15 (covers model error). The kept orders are
  then traded with the normal one-at-a-time rule (apex.smc.simulate).
Judged on development 2024-07 .. 2025-12; pass = Sharpe >= 1.0, both years positive, avg R > 0.
  The 2026 holdout is then run once. Feature importance is reported (permutation, on development folds).
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from .scalp1m import COINS, trend_direction
from .smc import DEV_END, MAKER, TAKER, THRU, evaluate, simulate, tf_bars, value_area

TFS = (5, 15)


def _events(b: pd.DataFrame, tf: int, rr: float):
    L = 240 // tf
    H, Lo, C, O, atr, qv = (b[k].to_numpy() for k in ("high", "low", "close", "open", "atr", "qvol"))
    tb = b["tbq"].to_numpy()
    n = len(b)
    pool_hi = pd.Series(H).shift(2).rolling(L).max().to_numpy()
    pool_lo = pd.Series(Lo).shift(2).rolling(L).min().to_numpy()
    rng = H - Lo
    disp_dn = (O - C >= atr) & (C <= Lo + rng / 3)
    disp_up = (C - O >= atr) & (C >= H - rng / 3)
    grab_dn = (H > pool_hi) & (C < pool_hi)
    grab_up = (Lo < pool_lo) & (C > pool_lo)
    tc = b["t_close"].to_numpy()
    ev = []
    for i in np.flatnonzero(grab_dn | grab_up):
        if i < L + 6 or i >= n - 3:
            continue
        for side in (-1, 1):
            if not (grab_dn[i] if side < 0 else grab_up[i]):
                continue
            for j in range(i + 1, min(i + 7, n - 1)):
                disp = disp_dn[j] if side < 0 else disp_up[j]
                gap = (H[j + 1] < Lo[j - 1]) if side < 0 else (Lo[j + 1] > H[j - 1])
                if not (disp and gap):
                    continue
                top, bot = (Lo[j - 1], H[j + 1]) if side < 0 else (Lo[j + 1], H[j - 1])
                entry = (top + bot) / 2
                ext = H[i:j + 2].max() if side < 0 else Lo[i:j + 2].min()
                stop = ext * (1 + THRU) if side < 0 else ext * (1 - THRU)
                pool = pool_hi[i] if side < 0 else pool_lo[i]
                # order block: last opposite-colour candle before the displacement
                ob = None
                for k in range(j - 1, max(i - 1, j - 6), -1):
                    if (side < 0 and C[k] > O[k]) or (side > 0 and C[k] < O[k]):
                        ob = (Lo[k], H[k]); break
                prior5 = Lo[i - 5:i].min() if side < 0 else H[i - 5:i].max()
                disp_ext = Lo[j:j + 2].min() if side < 0 else H[j:j + 2].max()
                cvd = (2 * tb[i - 12:i] - qv[i - 12:i]).sum() / max(qv[i - 12:i].sum(), 1e-9)
                eqh = int(np.sum(np.abs((H if side < 0 else Lo)[i - L - 2:i - 2] - pool) <= 5e-4 * pool))
                ev.append({
                    "i": i, "j": j, "t_sig": tc[j + 1], "valid": tc[min(j + 13, n - 1)], "side": side,
                    "entry": entry, "stop": stop, "rr": rr, "pool": pool, "atr": atr[j],
                    "sweep_depth": ((H[i] - pool) if side < 0 else (pool - Lo[i])) / atr[i],
                    "eq_touch": eqh,
                    "choch": float((C[j] < prior5) if side < 0 else (C[j] > prior5)),
                    "in_ob": float(ob is not None and ob[0] <= entry <= ob[1]),
                    "bars_to_fvg": j - i,
                    "ote": (ext - entry) / (ext - disp_ext) if ext != disp_ext else np.nan,
                    "grab_vol": qv[i] / np.median(qv[max(0, i - 20):i]),
                    "grab_tb": side * (tb[i] / qv[i] - 0.5) if qv[i] > 0 else np.nan,
                    "disp_tb": side * (tb[j] / qv[j] - 0.5) if qv[j] > 0 else np.nan,
                    "cvd_div": -side * cvd - side * (C[i - 1] - C[i - 13]) / atr[i],
                    "fvg_size": (top - bot) / atr[j], "disp_body": abs(C[j] - O[j]) / atr[j],
                    "stop_bp": abs(entry - stop) / entry * 1e4, "atr_pct": atr[j] / C[j] * 1e4,
                    "r4h": side * (C[j + 1] - C[max(0, j + 1 - L)]) / atr[j],
                    "tf": tf,
                })
                break
    return ev


def add_context(ev: pd.DataFrame, m1: pd.DataFrame, D: pd.Series, z: pd.Series, other_grabs: dict):
    t = pd.to_datetime(ev["t_sig"])
    day = t.dt.floor("D")
    m1d = m1.assign(tp=(m1["high"] + m1["low"] + m1["close"]) / 3)
    m1d["pv"] = m1d["tp"] * m1d["qvol"]
    g = m1d.groupby(m1d.index.floor("D"))
    vwap = (g["pv"].cumsum() / g["qvol"].cumsum())
    daily = m1.resample("1D").agg({"high": "max", "low": "min"})
    asia = m1[m1.index.hour < 6].resample("1D").agg({"high": "max", "low": "min"})
    rows = []
    for k, r in ev.iterrows():
        ts, s, a = t[k], r["side"], r["atr"]
        poc, val, vah = value_area(m1, ts)
        w = m1.loc[ts - pd.Timedelta(hours=24): ts - pd.Timedelta(minutes=1)]
        hi24, lo24 = w["high"].max(), w["low"].min()
        pdh = daily["high"].shift(1).get(day[k], np.nan); pdl = daily["low"].shift(1).get(day[k], np.nan)
        ah = asia["high"].get(day[k], np.nan) if ts.hour >= 6 else np.nan
        al = asia["low"].get(day[k], np.nan) if ts.hour >= 6 else np.nan
        e = r["entry"]
        ext = r["stop"]
        rows.append({
            "pd_pos": ((e - lo24) / (hi24 - lo24) if s > 0 else (hi24 - e) / (hi24 - lo24)) if hi24 > lo24 else np.nan,
            "d_poc": s * (poc - e) / a, "d_vah": s * (vah - e) / a, "d_val": s * (val - e) / a,
            "outside_value": float((ext > vah) if s < 0 else (ext < val)) if np.isfinite(vah) else np.nan,
            "d_vwap": -s * (e - vwap.asof(ts)) / a if len(vwap) else np.nan,
            "swept_pdh_pdl": float((ext >= pdh) if s < 0 else (ext <= pdl)) if np.isfinite(pdh) else np.nan,
            "swept_asia": float((ext >= ah) if s < 0 else (ext <= al)) if np.isfinite(ah) else 0.0,
            "trend": s * z.asof(ts) if len(z) else np.nan, "htf_agree": float(D.asof(ts) == s),
            "hour_s": math.sin(2 * math.pi * ts.hour / 24), "hour_c": math.cos(2 * math.pi * ts.hour / 24),
            "session": 0 if ts.hour < 7 else 1 if ts.hour < 12 else 2 if ts.hour < 17 else 3,
            "dow": ts.dayofweek,
            "smt": _near(other_grabs.get((int(r["tf"]), int(s))), ts, 2 * 60 * r["tf"]),
        })
    return pd.concat([ev.reset_index(drop=True), pd.DataFrame(rows)], axis=1)


def _near(times, ts, sec) -> float:
    if times is None or len(times) == 0:
        return 0.0
    k = np.searchsorted(times, np.datetime64(ts))
    cand = times[max(0, k - 1):k + 1]
    return float(np.min(np.abs((cand - np.datetime64(ts)) / np.timedelta64(1, "s"))) <= sec)


def grab_times(b: pd.DataFrame, tf: int) -> dict:
    L = 240 // tf
    H, Lo, C = b["high"].to_numpy(), b["low"].to_numpy(), b["close"].to_numpy()
    ph = pd.Series(H).shift(2).rolling(L).max().to_numpy(); pl = pd.Series(Lo).shift(2).rolling(L).min().to_numpy()
    tc = b["t_close"].to_numpy()
    return {(tf, -1): np.sort(tc[(H > ph) & (C < ph)]), (tf, 1): np.sort(tc[(Lo < pl) & (C > pl)])}


def label(ev: pd.DataFrame, m1: pd.DataFrame) -> np.ndarray:
    R = np.full(len(ev), np.nan)
    for k, r in ev.iterrows():
        t = simulate(m1, [(r["t_sig"], int(r["side"]), r["entry"], r["stop"], r["valid"], r["rr"], 0)])
        if len(t):
            R[k] = t["R"].iloc[0]
    return R


FEATS = ["sweep_depth", "eq_touch", "choch", "in_ob", "bars_to_fvg", "ote", "grab_vol", "grab_tb", "disp_tb",
         "cvd_div", "fvg_size", "disp_body", "stop_bp", "atr_pct", "r4h", "tf", "pd_pos", "d_poc", "d_vah", "d_val",
         "outside_value", "d_vwap", "swept_pdh_pdl", "swept_asia", "trend", "htf_agree", "hour_s", "hour_c",
         "session", "dow", "smt", "coin", "side"]


def build(rr: float):
    frames = {c: pd.read_parquet(f"data/m1/{c}.parquet").astype(np.float64) for c in COINS}
    bars = {(c, tf): tf_bars(frames[c], tf) for c in COINS for tf in TFS}
    for (c, tf), b in bars.items():
        b["tbq"] = frames[c]["tbq"].resample(f"{tf}min", label="left", closed="left").sum().reindex(b.index)
    grabs = {c: {} for c in COINS}
    for (c, tf), b in bars.items():
        grabs[c].update(grab_times(b, tf))
    parts = []
    for c in COINS:
        D, z = trend_direction(frames[c].index[::60], c)
        other = grabs["ETH" if c == "BTC" else "BTC"]
        evs = []
        for tf in TFS:
            evs += _events(bars[(c, tf)], tf, rr)
        ev = pd.DataFrame(evs)
        ev = add_context(ev, frames[c], D, z, other)
        ev["coin"] = COINS.index(c)
        ev["R"] = label(ev, frames[c])
        parts.append(ev)
        print(c, len(ev), "filled", int(ev["R"].notna().sum()), flush=True)
    return pd.concat(parts, ignore_index=True), frames


def walk_forward(E: pd.DataFrame, first="2024-07-01", last="2026-01-01", thr=0.15):
    from sklearn.ensemble import HistGradientBoostingRegressor
    E = E.copy()
    E["t_sig"] = pd.to_datetime(E["t_sig"])
    E["pred"] = np.nan
    qs = pd.date_range(first, last, freq="QS")
    for q0, q1 in zip(qs[:-1], qs[1:]):
        tr = E[(E["t_sig"] < q0 - pd.Timedelta(days=1)) & E["R"].notna()]
        m = HistGradientBoostingRegressor(max_iter=200, learning_rate=0.04, max_leaf_nodes=8, min_samples_leaf=80,
                                          l2_regularization=2.0, random_state=0)
        m.fit(tr[FEATS], tr["R"].clip(-2, 4))
        te = (E["t_sig"] >= q0) & (E["t_sig"] < q1)
        E.loc[te, "pred"] = m.predict(E.loc[te, FEATS])
    return E


def trade_kept(E: pd.DataFrame, frames: dict, thr=0.15):
    out = []
    for ci, g in E[E["pred"] > thr].groupby("coin"):
        m1 = frames[COINS[int(ci)]]
        od = [(r.t_sig, int(r.side), r.entry, r.stop, r.valid, r.rr, 0) for r in g.itertuples()]
        t = simulate(m1, od)
        t["coin"] = ci
        out.append(t)
    return pd.concat(out) if out else pd.DataFrame(columns=["t_in", "R"])


def importance(E: pd.DataFrame, start="2024-07-01"):
    """Univariate read: mean R of filled events by feature tercile (development only, descriptive)."""
    d = E[(pd.to_datetime(E["t_sig"]) < DEV_END) & E["R"].notna()]
    rows = []
    for f in FEATS:
        x = d[f].replace([np.inf, -np.inf], np.nan)
        ok = x.notna()
        x, dd = x[ok], d[ok]
        if x.nunique() <= 4:
            g = dd.groupby(x)["R"].agg(["mean", "count"])
        else:
            g = dd.groupby(pd.qcut(x, 3, duplicates="drop"), observed=True)["R"].agg(["mean", "count"])
        rows.append({"feature": f, "spread": round(float(g["mean"].max() - g["mean"].min()), 3),
                     "groups": {str(k): (round(float(v["mean"]), 3), int(v["count"])) for k, v in g.iterrows()}})
    return pd.DataFrame(rows).sort_values("spread", ascending=False)


if __name__ == "__main__":
    import json
    for rr in (2.0, 3.0):
        from pathlib import Path
        cache = Path(f"data/m1/_smc_events_rr{rr:g}.parquet")
        if cache.exists():
            E = pd.read_parquet(cache)
            frames = {c: pd.read_parquet(f"data/m1/{c}.parquet").astype(np.float64) for c in COINS}
        else:
            E, frames = build(rr)
            E.to_parquet(cache)
        E[FEATS] = E[FEATS].replace([np.inf, -np.inf], np.nan)
        imp = importance(E)
        print(imp.head(12).to_string(), flush=True)
        E = walk_forward(E)
        tr = trade_kept(E, frames)
        r = evaluate(tr, pd.Timestamp("2024-07-01"), DEV_END)
        base = E[(E["t_sig"] >= "2024-07-01") & (E["t_sig"] < DEV_END) & E["R"].notna()]
        print("rr", rr, "ALL filled events avg R", round(float(base["R"].mean()), 3), "n", len(base))
        print("rr", rr, "MODEL-KEPT dev", r, flush=True)
        json.dump({"dev": r, "importance": imp.to_dict("records")}, open(f"reports/smc_confluence_rr{rr:g}.json", "w"),
                  indent=1, default=str)
