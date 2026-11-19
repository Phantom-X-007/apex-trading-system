"""Cluster 271: does tuning a rule to each market help out of sample? (docs/HL_EDGE.md section 100, registered before running).

python -m apex.per_market run

The owner: "optimise the strategies per market, because each moves differently". Tuning per market fits noise as readily as it fits a
real difference, so this asks the question before any running rule is changed: choose each market's setting on its own past, then judge it
on the year after, against two simpler choices made on the same past.

Rule tuned: trend (the sign of the mean of volatility-scaled returns over three lookbacks, `ts_trend`'s and `cfd_trend`'s form), one market
at a time, at 10 % of volatility each. Settings: lookbacks (10, 20, 40), (20, 60, 120) the running one, (60, 120, 250). Markets: the 50 most
traded Binance perps on each date (data/universe; costs as cluster 57) and the MetaTrader 5 terminal's CFDs (data/venues/mt5; costs as
cluster 270's cfd_trend).
Each calendar year from the third year of data: per_market takes, for each market, the setting with the best Sharpe over its previous two
years; pooled takes the one setting with the best Sharpe over all markets' previous two years; fixed keeps (20, 60, 120). Each is then
scored on the year that follows, market by market.
Gate: per_market beats both pooled and fixed on the market-years, paired, with t of 2 or more. If it does not, no running rule is tuned per
market. If it does, the change to a running sleeve is still a separate registered test and the owner's go.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Dict, Tuple

import numpy as np
import pandas as pd

from .broad import eligible

SETS = ((10, 20, 40), (20, 60, 120), (60, 120, 250))
FIXED = (20, 60, 120)
REPORT = Path("reports/per_market.json")
TAKER_BP, SLIP_BP = 5.0, 2.0


def market_returns(P: pd.DataFrame, lookbacks, cost_bp: pd.Series, periods: int, vol_win: int = 60) -> pd.DataFrame:
    """Each market's own trend return, scaled to 10 % a year, net of cost on each change of position."""
    lr = np.log(P)
    dvol = lr.diff().rolling(vol_win, min_periods=vol_win * 2 // 3).std()
    dvol = dvol.where(dvol > 0)
    z = sum(((lr - lr.shift(n)) / (dvol * np.sqrt(n))).clip(-3, 3) for n in lookbacks) / len(lookbacks)
    pos = (np.sign(z) * 0.10 / (dvol * math.sqrt(periods))).clip(-5, 5).where(z.notna(), 0.0).fillna(0.0)
    held = pos.shift(1).fillna(0.0)
    r = held * P.pct_change(fill_method=None).fillna(0.0) - pos.diff().abs().fillna(0.0).shift(1).fillna(0.0) * cost_bp.reindex(P.columns).fillna(9.0).to_numpy() * 1e-4
    return r.where(P.notna())


def ann_sharpe(x: pd.DataFrame, periods: int) -> pd.Series:
    return x.mean() / x.std() * math.sqrt(periods)


def walk(P: pd.DataFrame, cost_bp: pd.Series, periods: int, elig: pd.DataFrame = None) -> pd.DataFrame:
    """Rows: market, year, and the three policies' out-of-sample Sharpe that year."""
    R = {s: market_returns(P, s, cost_bp, periods) for s in SETS}
    if elig is not None:
        R = {s: r.where(elig.shift(1).fillna(False).astype(bool)) for s, r in R.items()}
    years = sorted(set(P.index.year))
    rows = []
    for y in years[2:]:
        past = lambda r: r[(r.index.year >= y - 2) & (r.index.year < y)]
        now = lambda r: r[r.index.year == y]
        per = {s: ann_sharpe(past(R[s]), periods) for s in SETS}
        pooled = max(SETS, key=lambda s: float(past(R[s]).stack().mean() / past(R[s]).stack().std()) if past(R[s]).stack().std() > 0 else -9)
        for m in P.columns:
            cand = {s: per[s].get(m, np.nan) for s in SETS}
            if all(pd.isna(v) for v in cand.values()):
                continue
            pick = max((s for s in SETS if pd.notna(cand[s])), key=lambda s: cand[s])
            out = {s: now(R[s])[m].dropna() for s in SETS}
            if len(out[FIXED]) < periods // 3:
                continue
            sr = lambda x: float(x.mean() / x.std() * math.sqrt(periods)) if x.std() > 0 else 0.0
            rows.append({"market": m, "year": y, "per_market": sr(out[pick]), "pooled": sr(out[pooled]), "fixed": sr(out[FIXED]),
                         "pick": str(pick), "pooled_pick": str(pooled)})
    return pd.DataFrame(rows)


def paired_t(a: pd.Series, b: pd.Series) -> float:
    d = (a - b).dropna()
    return float(d.mean() / (d.std(ddof=1) / math.sqrt(len(d)))) if len(d) > 2 and d.std(ddof=1) > 0 else float("nan")


def summarise(df: pd.DataFrame) -> dict:
    if df.empty:
        return {"error": "no market-years"}
    t_pool, t_fix = paired_t(df["per_market"], df["pooled"]), paired_t(df["per_market"], df["fixed"])
    return {"market_years": int(len(df)), "mean_sharpe": {k: round(float(df[k].mean()), 3) for k in ("per_market", "pooled", "fixed")},
            "t_vs_pooled": t_pool, "t_vs_fixed": t_fix, "picks": df["pick"].value_counts().to_dict(),
            "passes": bool(t_pool >= 2 and t_fix >= 2)}


def run() -> dict:
    from .broad import load_universe
    out = {}
    P, Q, F = load_universe()
    elig, rank = eligible(P, Q, 50)
    cost = pd.Series(TAKER_BP + SLIP_BP + 3.0, index=P.columns)        # mid-tier slippage for every coin: a coin's tier moves with time
    out["crypto"] = summarise(walk(P, cost, 365, elig))
    mt5 = Path("data/venues/mt5")
    if mt5.exists():
        from .cross_venue import CFD_COMMISSION_BP, cfd_panel
        Pc, spread = cfd_panel(mt5)
        out["cfd"] = summarise(walk(Pc, spread + CFD_COMMISSION_BP, 252))
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(json.dumps(out, indent=1, default=str))
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    a = ap.parse_args()
    run()
