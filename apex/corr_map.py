"""Which strategies are the same bet: one correlation map of every sleeve with a multi-year record (a measurement, not a trial).

python -m apex.corr_map          writes reports/corr_map.json and reports/corr_map.md

Streams, daily net returns, each as its own research record stores it:
- reports/meta_alloc_240_sleeves.parquet (cluster 240's panel): the carry sleeve, the HYPE hedge, the weekend fade, bayes_band, the crypto
  book, the two chassis rules.
- reports/fund/perp_book_returns.parquet: the macro book, the paper Fund.
- cluster 57's three daily sleeves recomputed on data/universe (xs_carry, xs_mom, ts_trend).
- reports/breadth_219_daily.parquet: superatr_breadth's development record.
- The studies of sections 97 to 100, development periods only (their locked periods are never read here): move_fade, lvn_reject, the hedged
  funding gap and CFD trend, where their data is on this PC.
Read: the full matrix on each pair's shared days (at least 120); the same on stress days (BTC down 5 % or more); each stream's average
correlation to the others; groups that move together (average linkage on 1 - correlation, cut at 0.5); and the diversification ratio of an
equal-risk book of the running sleeves. Correlations from a year or more of shared days; the forward records (two weeks) are too short.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict

import numpy as np
import pandas as pd

REPORT = Path("reports/corr_map.json")
MD = Path("reports/corr_map.md")
MIN_SHARED = 120
RUNNING = ("carry", "hype", "fade", "band", "xs_mom", "ts_trend", "macro")


def streams() -> Dict[str, pd.Series]:
    out: Dict[str, pd.Series] = {}
    p = Path("reports/meta_alloc_240_sleeves.parquet")
    if p.exists():
        d = pd.read_parquet(p)
        for c in d.columns:
            if c.startswith("r_"):
                out[c[2:]] = d[c].astype(float)
    p = Path("reports/fund/perp_book_returns.parquet")
    if p.exists():
        d = pd.read_parquet(p)
        for c in d.columns:
            out[c] = d[c].astype(float)
    try:
        from .broad import load_universe, sleeves
        from .cross_venue import TAKER_BP, costed, vt
        P, Q, F = load_universe()
        for k, W in sleeves(P, Q, F).items():
            out[k] = vt(costed(W, P, F, TAKER_BP["binance"]))
    except Exception as e:
        print(f"cluster 57's sleeves not built: {type(e).__name__}: {e}")
    p = Path("reports/breadth_219_daily.parquet")
    if p.exists():
        d = pd.read_parquet(p)
        out["superatr_breadth"] = (d["net"] if "net" in d else d.iloc[:, 0]).astype(float)
    out.update(new_studies())
    return {k: v.dropna() for k, v in out.items() if len(v.dropna()) >= MIN_SHARED}


def new_studies() -> Dict[str, pd.Series]:
    """Sections 97 to 100's streams, development dates only."""
    out = {}
    try:
        from . import move_fade as M
        frames = {c: M.coin_frame(c) for c in M.COINS if (M.M1 / f"{c}.parquet").exists()}
        if frames:
            out["move_fade"] = M.book(frames, "move_fade", M.DEV)[0]
    except Exception as e:
        print(f"move_fade not read: {type(e).__name__}")
    try:
        from . import lvn_reject as L
        frames = {c: L.coin_frame(c) for c in L.COINS if (L.M1 / f"{c}.parquet").exists()}
        if frames:
            out["lvn_reject"] = L.book(frames, L.DEV)[0]
    except Exception as e:
        print(f"lvn_reject not read: {type(e).__name__}")
    try:
        from . import cross_venue as X
        g = X.funding_gap()
        if len(g):
            out["funding_gap"] = g
        c = X.cfd_trend()
        if len(c):
            out["cfd_trend"] = c
    except Exception as e:
        print(f"cross-venue streams not read: {type(e).__name__}")
    return out


def pair_corr(R: pd.DataFrame, min_shared: int = MIN_SHARED) -> pd.DataFrame:
    return R.corr(min_periods=min_shared)


def groups(C: pd.DataFrame, cut: float = 0.5) -> list:
    """Average-linkage clusters on 1 - correlation, merged while the average distance is under `cut`."""
    names = [n for n in C.columns if C[n].notna().sum() > 1]
    cl = [[n] for n in names]
    dist = lambda a, b: float(np.nanmean([1 - C.loc[x, y] for x in a for y in b if pd.notna(C.loc[x, y])])) if any(
        pd.notna(C.loc[x, y]) for x in a for y in b) else 2.0
    while len(cl) > 1:
        best = min(((i, j) for i in range(len(cl)) for j in range(i + 1, len(cl))), key=lambda ij: dist(cl[ij[0]], cl[ij[1]]))
        if dist(cl[best[0]], cl[best[1]]) >= cut:
            break
        i, j = best
        cl[i] = cl[i] + cl[j]
        del cl[j]
    return sorted(cl, key=len, reverse=True)


def diversification(R: pd.DataFrame) -> float:
    """Equal-risk book's diversification ratio: the average of the parts' volatility over the book's (1 = no diversification)."""
    X = R.dropna()
    if len(X) < MIN_SHARED or X.shape[1] < 2:
        return float("nan")
    Z = X / X.std()
    return float(Z.std().mean() / Z.mean(axis=1).std())


def run() -> dict:
    S = streams()
    R = pd.DataFrame(S).sort_index()
    C = pair_corr(R)
    btc = None
    try:
        from .broad import load_universe
        btc = load_universe()[0]["BTCUSDT"].pct_change(fill_method=None)
    except Exception:
        pass
    stress = pair_corr(R[R.index.isin(btc[btc <= -0.05].index)], 15) if btc is not None else pd.DataFrame()
    avg = C.apply(lambda col: float(col.drop(col.name).mean()), axis=0)
    run_cols = [c for c in RUNNING if c in R]
    out = {"streams": {k: {"from": str(v.index[0].date()), "to": str(v.index[-1].date()), "days": int(len(v)),
                           "sharpe": round(float(v.mean() / v.std() * math.sqrt(365)), 2) if v.std() > 0 else None} for k, v in S.items()},
           "corr": C.round(2).to_dict(), "stress_corr": stress.round(2).to_dict() if len(stress) else {},
           "avg_corr": avg.round(2).to_dict(), "groups": groups(C), "diversification_running": diversification(R[run_cols]) if run_cols else None,
           "stress_days": int(len(R[R.index.isin(btc[btc <= -0.05].index)])) if btc is not None else 0}
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    lines = ["# Correlation map (apex/corr_map.py)", "", f"{len(S)} streams. Pairs need {MIN_SHARED} shared days.", "",
             "| | " + " | ".join(C.columns) + " |", "|---" * (len(C.columns) + 1) + "|"]
    for r in C.index:
        lines.append(f"| {r} | " + " | ".join("" if pd.isna(C.loc[r, c]) else f"{C.loc[r, c]:.2f}" for c in C.columns) + " |")
    lines += ["", "Groups that move together (1 - correlation under 0.5): " + "; ".join(", ".join(g) for g in out["groups"] if len(g) > 1),
              f"Diversification ratio of the running sleeves at equal risk: {out['diversification_running']}"]
    MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return out


if __name__ == "__main__":
    run()
