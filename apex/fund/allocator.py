"""The CIO: sets each funded pod's risk budget. Plain code; it reads no analyst output.

Budgets are the crypto book's own rule: inverse 90-day vol across pods, then the whole book scaled to a target vol.

The pod drawdown rule is trial cluster 35 (rules in docs/FUND_PLAN.md s3b, committed first). `python -m apex.fund.allocator` runs it.
It acts only when DRAWDOWN_RULE_ADOPTED is True; otherwise each cycle only logs what it would have done.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd

from ..backtest.metrics import sharpe
from ..portfolio import risk_parity, vol_target

DRAWDOWN_RULE_ADOPTED = False      # cluster 35 result, see FUND_PLAN s3b
CUT_AT, STOP_AT, RESTORE_AT = 1.0, 1.5, 0.5
RULE_COST_BP = 6.5
TARGET_VOL = 0.10
LOOKBACK = 90
MAX_LEV = 25.0


@dataclass(frozen=True)
class Allocation:
    budgets: Dict[str, float]            # pod -> multiplier on the pod's weights, including the book's leverage
    leverage: float
    drawdown_scale: Dict[str, float]     # what the rule says now
    rule_active: bool
    notes: List[str] = field(default_factory=list)


def drawdown_scales(R: pd.DataFrame, periods: int = 365) -> pd.DataFrame:
    """Each pod's risk scale per day, decided on information up to the day before. Drawdown is in units of trailing annual vol.
    The pod's P&L runs on regardless, so a stopped pod can come back. The first scale is 1 until a year of vol exists."""
    out = pd.DataFrame(1.0, index=R.index, columns=R.columns)
    for c in R:
        r = R[c].fillna(0.0)
        eq = r.cumsum()
        vol = r.rolling(252, min_periods=120).std() * math.sqrt(periods)
        dd = ((eq.cummax() - eq) / vol.replace(0, np.nan)).to_numpy()
        state, s = 1.0, np.ones(len(r))
        for i in range(len(r)):
            s[i] = state                                     # today's scale uses yesterday's close at the latest
            d = dd[i]
            if np.isnan(d):
                continue
            if d >= STOP_AT:
                state = 0.0
            elif d >= CUT_AT:
                state = min(state, 0.5)
            elif d < RESTORE_AT:
                state = 1.0
        out[c] = s
    return out


def allocate(daily: Dict[str, pd.Series], target_vol: float = TARGET_VOL, rule_active: bool = DRAWDOWN_RULE_ADOPTED, periods: int = 365) -> Allocation:
    """Budgets for the next cycle from pods' daily returns. Matches crypto_book.target_weights while the rule is off."""
    R = pd.DataFrame(daily)
    notes: List[str] = []
    if R.empty:
        return Allocation({}, 0.0, {}, rule_active, ["no pod history"])
    sv = R.rolling(LOOKBACK, min_periods=30).std().iloc[-1]
    inv = (1.0 / sv.replace(0, np.nan)).dropna()
    w = inv / inv.sum() if len(inv) else pd.Series(1.0 / R.shape[1], index=R.columns)
    book = (R[w.index] * w).sum(axis=1)
    rv = book.rolling(LOOKBACK, min_periods=30).std().iloc[-1] * math.sqrt(periods)
    lev = float(min(target_vol / rv, MAX_LEV)) if rv and np.isfinite(rv) and rv > 0 else 1.0
    sc = drawdown_scales(R, periods).iloc[-1]
    scale = {k: float(v) for k, v in sc.items()}
    for k, v in scale.items():
        if v < 1.0:
            notes.append(f"{k}: drawdown rule says {v:.1f} ({'acting' if rule_active else 'logged only'})")
    budgets = {k: float(w[k]) * lev * (scale[k] if rule_active else 1.0) for k in w.index}
    return Allocation(budgets, lev, scale, rule_active, notes)


def apply_rule(R: pd.DataFrame, periods: int, gross: Dict[str, float]) -> pd.DataFrame:
    """Pod returns with the rule on, paying for each risk change on the gross notional it moves."""
    s = drawdown_scales(R, periods)
    cost = s.diff().abs().fillna(0.0) * pd.Series(gross) * RULE_COST_BP * 1e-4
    return R.fillna(0.0) * s - cost


def book_stats(R: pd.DataFrame, vol: float, periods: int) -> dict:
    r = vol_target((risk_parity(R) * R.fillna(0.0)).sum(axis=1), vol, periods)
    eq = (1 + r).cumprod()
    return {"sharpe": sharpe(r, periods), "max_dd": float((1 - eq / eq.cummax()).max()), "cagr": float(eq.iloc[-1] ** (periods / len(eq)) - 1)}


def run_group(R: pd.DataFrame, gross: Dict[str, float], vol: float, periods: int) -> dict:
    base = book_stats(R, vol, periods)
    rule = book_stats(apply_rule(R, periods, gross), vol, periods)
    return {"no_rule": base, "rule": rule, "days_cut": {c: int((drawdown_scales(R, periods)[c] < 1).sum()) for c in R},
            "better": bool(rule["sharpe"] > base["sharpe"] and rule["max_dd"] < base["max_dd"])}


def main():
    from ..edges import hourly_vol, load_perp_panel, run_edge
    from ..live.crypto_book import SLEEVES
    from ..perp_book import build_book, load_universe, market_snapshot, venue_from

    P, V, F = load_perp_panel()
    h = hourly_vol(P)
    crypto = pd.DataFrame({s: run_edge(s, P, V, F, h)["daily"] for s in SLEEVES}).dropna(how="all")
    Pm, cls = load_universe()
    parts = build_book(Pm, cls, venue_from(market_snapshot()), {})
    macro = pd.concat({s.name: s.returns for s in parts}, axis=1).sort_index()
    gross = {"xs_carry": 1.0, "xs_mom": 1.0, "ts_trend": 1.0}
    res = {"crypto": run_group(crypto, gross, 0.10, 365), "macro": run_group(macro, {"trend": 1.0, "xs_mom": 1.0, "risk_prem": 1.0}, 0.06, 252)}
    res["adopt"] = bool(res["crypto"]["better"] and res["macro"]["better"])
    print(json.dumps(res, indent=1))
    out = Path("reports/fund")
    out.mkdir(parents=True, exist_ok=True)
    (out / "drawdown_rule.json").write_text(json.dumps(res, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
