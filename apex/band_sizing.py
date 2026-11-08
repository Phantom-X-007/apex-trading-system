"""Cluster 234: how much of the bayes_band trend book to hold beside the carry book. A sizing proposal for the owner. It changes no allocation.

Written before computing (2026-11-08). All dates below have been seen; nothing here is a test of either book, only of how they combine.

Records (daily, net of costs as each module scores them)
  carry      apex.hl_search3.binance_carry_record(): binance_carry at its 10 % vol target, 2023-12..2026-09. The funded-on-paper carry book
             (full_stack_c) holds it at full size.
  hype       hype_carry, fixed_with_margin(load_pairs(), ["HYPE"]), 2024-12 onward. Low vol; reported for correlation.
  fade       hl_xyz.weekend_fade(load()), 2025-12 onward. Reported for correlation, and in the secondary base.
  band       bayes_band as scored: mean of bayes_v2._book("band_vt", n, "4h", period) for n in 30/60/120, periods build (2024-25) and y2026
             (2026-01..10, warmed). Its gross exposure per day is rebuilt from bayes_v2.positions with the same 1/N over coins and lengths,
             so weight 1.0 means what it means in stack_lab (BAYES_BAND_WEIGHT).
Shared dates are where carry and band both have a return: 2024-01..2026-09.

1. Correlation matrix of the four records on their shared dates (pairwise), and the range of the rolling 90-day correlation of band with each.
2. Allocations, each carry at 1.0 (as now) with band added on top as a perp overlay (it needs margin, not cash):
     carry_only            band 0
     share_10/20/33        band at k = s/(1-s) * vol_carry / vol_band, so band carries s of the stand-alone risk. Vols are taken from
                           build (2024-25) only and k is then fixed for every date, including 2026.
     risk_parity           portfolio.risk_parity on (carry, band), causal 90-day, scaled by one constant so carry's mean weight is 1.0
     cap_X                 band at 1.0 (stack_lab's size) with its gross cut each day so it never exceeds X of equity (X 0.25, 0.5).
                           (Amended before the final run: the first run put the cap on share_33, whose gross never passes 0.23, so it never bound.)
     stack_lab_1.0         band at 1.0, as the stack_lab paper runner holds it now
   For each: Sharpe, annual (mean x 365) and CAGR, max DD, block-bootstrap 95th pct max DD (portfolio.block_bootstrap_mdd, 20-day blocks),
   worst calendar month, DSR at FIRM_TRIALS (hl_edge.report), on the whole shared record and on 2026 alone. Margin on Hyperliquid with
   stack_exec's own model: margin_use on carry at today's stack_c gross, the HYPE hedge at 1.0, a weekend fade of gross 1.0 on isolated
   margin on weekends (none on weekdays), and band at its maximum daily gross x weight; legs are summed with no netting against carry,
   which overstates need. fit_margin is run on the same to see whether it would trim any part at MARGIN_CAP.
   Kill-rule calibration: block-bootstrap the band record into 26-week (182-day) paths and report how often its drawdown at weight 1.0
   reaches 15/20/25/30 %, i.e. how often a kill level would fire on a book whose edge is as seen (a false kill).
   Secondary base: carry + hype + fade at record size on the fade's dates (about ten months), with the same band weights.
3. Recommend one allocation and a kill rule, written as a proposal. bayes_band's DSR at 231 trials is about 0.01 and it is forward-only until
   its 26-week verdict (2026-11-09 + 26 weeks = 2027-05-10), so real capital, if any, waits for that verdict and the owner.

python -m apex.band_sizing    -> reports/band_sizing_234.json, reports/band_sizing_234.md
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .portfolio import block_bootstrap_mdd, risk_parity

LENGTHS = (30, 60, 120)
SHARES = (0.10, 0.20, 0.33)
CAPS = (0.25, 0.50)
KILL_LEVELS = (0.15, 0.20, 0.25, 0.30)
PICK, PICK_CAP, KILL_DD = "share_20", 0.25, 0.25    # the proposal, set after reading the first run's table
VERDICT_START = pd.Timestamp("2026-11-09")
VERDICT_DAY = VERDICT_START + pd.Timedelta(weeks=26)
BUILD_END = pd.Timestamp("2025-12-31")


# ------------------------------------------------------------------------------------------------ reusable pieces
def share_weight(vol_base: float, vol_add: float, share: float) -> float:
    """Weight on the added book so it carries `share` of the two books' summed stand-alone risk, the base held at 1.0."""
    if not 0 <= share < 1 or vol_add <= 0:
        raise ValueError("share in [0, 1) and a positive vol are needed")
    return share / (1 - share) * vol_base / vol_add


def capped_scale(gross: pd.Series, k: float, cap: Optional[float]) -> pd.Series:
    """Per-day multiplier on the added book's weight k so that k x gross never exceeds cap."""
    if cap is None:
        return pd.Series(k, index=gross.index)
    g = gross.astype(float)
    return pd.Series(np.where(k * g > cap, cap / g.where(g > 0, np.inf), k), index=gross.index)


def overlay(base: pd.Series, add: pd.Series, weight) -> pd.Series:
    """Base at 1.0 plus the added book at a fixed or per-day weight, on the base's dates (a day the added book has no return is cash for it)."""
    a = add.reindex(base.index).fillna(0.0)
    w = weight.reindex(base.index).fillna(0.0) if isinstance(weight, pd.Series) else weight
    return base + w * a


def worst_month(r: pd.Series) -> float:
    m = (1 + r).groupby(r.index.to_period("M")).prod() - 1
    return float(m.min()) if len(m) else 0.0


def rolling_corr_range(a: pd.Series, b: pd.Series, window: int = 90) -> Dict[str, float]:
    j = pd.concat([a, b], axis=1).dropna()
    rc = j.iloc[:, 0].rolling(window, min_periods=window).corr(j.iloc[:, 1]).dropna()
    if not len(rc):
        return {}
    return {"min": round(float(rc.min()), 3), "p05": round(float(rc.quantile(0.05)), 3), "median": round(float(rc.median()), 3),
            "p95": round(float(rc.quantile(0.95)), 3), "max": round(float(rc.max()), 3), "last": round(float(rc.iloc[-1]), 3)}


def stats(r: pd.Series, trials: Optional[int] = None) -> dict:
    r = r.dropna()
    eq = (1 + r).cumprod()
    years = max((r.index[-1] - r.index[0]).days / 365.25, 1e-9)
    out = {"days": int(len(r)), "sharpe": round(sharpe(r, 365), 3), "annual_pct": round(float(r.mean()) * 365 * 100, 2),
           "cagr_pct": round(float(eq.iloc[-1] ** (1 / years) - 1) * 100, 2), "vol_pct": round(float(r.std()) * math.sqrt(365) * 100, 2),
           "max_dd_pct": round(float((1 - eq / eq.cummax()).max()) * 100, 2),
           "mc95_dd_pct": round(block_bootstrap_mdd(r).get("mdd_p95", float("nan")) * 100, 2), "worst_month_pct": round(worst_month(r) * 100, 2)}
    if trials:
        from .hl_edge import FIRM_VAR_SR
        from .backtest.metrics import deflated_sharpe
        out["dsr"] = round(float(deflated_sharpe(r, trials, FIRM_VAR_SR)), 3)
    return out


def dd_hit_prob(r: pd.Series, horizon: int, levels, n_paths: int = 3000, block: int = 20, seed: int = 234) -> Dict[str, float]:
    """Share of block-bootstrapped paths of `horizon` days whose max drawdown reaches each level."""
    x = r.dropna().to_numpy()
    if len(x) < block * 2:
        return {}
    rng = np.random.default_rng(seed)
    nb = int(math.ceil(horizon / block))
    starts = rng.integers(0, len(x) - block, size=(n_paths, nb))
    paths = np.concatenate([x[s:s + block] for s in starts.ravel()]).reshape(n_paths, nb * block)[:, :horizon]
    eq = np.cumprod(1 + paths, axis=1)
    mdd = (1 - eq / np.maximum.accumulate(np.maximum(eq, 1.0), axis=1)).max(axis=1)
    return {f"{lv:.2f}": round(float((mdd >= lv).mean()), 3) for lv in levels}


def margin_check(carry_gross: float, band_gross: float, fade_gross: float = 1.0, hedge: float = 1.0) -> dict:
    """stack_exec's margin model on a book of carry (cross), band (cross) and a weekend fade (isolated), legs summed with no netting."""
    from .live.stack_exec import MARGIN_CAP, fit_margin, margin_use, stack_targets
    base = {"as_of": "model", "binance_sleeve_perps": {"CARRY": carry_gross / 2.0}, "hype_sleeve": {"spot_HYPE": hedge / 3.0, "perp_HYPE": -hedge / 3.0}}
    fade = {"xyz:FADE": fade_gross} if fade_gross else {}
    extra = {"BAND": band_gross} if band_gross else {}
    use = margin_use(stack_targets(base, fade, extra))
    _, kept = fit_margin(base, fade, extra)
    return {"margin_use": round(use, 3), "cap": MARGIN_CAP, "fits": bool(use <= MARGIN_CAP), "fit_margin_kept": {p: round(v, 3) for p, v in kept.items()},
            "gross": round(carry_gross + band_gross + fade_gross + hedge, 3)}


def kill_check(band_forward: pd.Series, dd_limit: float, weeks_verdict: Optional[bool] = None, carry_forward: Optional[pd.Series] = None,
               corr_limit: float = 0.6, corr_window: int = 90) -> dict:
    """The proposed kill rule on the band sleeve's own forward record (at weight 1.0). A drawdown at dd_limit or a failed verdict takes the
    sleeve to zero. A 90-day correlation with carry above corr_limit is a review flag only (it reached 0.64 on the seen record)."""
    r = band_forward.dropna()
    eq = (1 + r).cumprod()
    dd = float((1 - eq / eq.cummax()).max()) if len(r) else 0.0
    why = []
    if dd >= dd_limit:
        why.append(f"forward drawdown {dd:.1%} reached the {dd_limit:.0%} limit")
    if weeks_verdict is False:
        why.append("26-week verdict failed")
    review = None
    if carry_forward is not None:
        j = pd.concat([r, carry_forward], axis=1).dropna()
        if len(j) >= corr_window:
            c = float(j.iloc[-corr_window:].corr().iloc[0, 1])
            if c > corr_limit:
                review = f"90-day correlation with carry {c:.2f} above {corr_limit}"
    return {"kill": bool(why), "reasons": why, "review": review, "forward_dd": round(dd, 4)}


# ------------------------------------------------------------------------------------------------ records
def band_record() -> pd.DataFrame:
    """bayes_band's daily return and gross exposure at weight 1.0, build then 2026."""
    from . import bayes_v2 as b
    from . import strat_lab as sl
    rets, grs = [], []
    for period in ("build", "y2026"):
        rets.append(pd.concat([b._book("band_vt", n, "4h", period) for n in LENGTHS], axis=1).fillna(0.0).mean(axis=1))
        data, start = sl.load_scored(b.PERIODS[period])
        idx = pd.concat(data.values()).index
        first = start if start is not None else idx.min()
        days = pd.date_range(first.floor("D"), idx.max().floor("D"), freq="D")
        tot = pd.Series(0.0, index=days)
        for n in LENGTHS:
            for coin, raw in data.items():
                _, w = b.positions(raw, "band_vt", n, "4h")
                g = w.abs().groupby(w.index.floor("D")).mean().reindex(days, fill_value=0.0)
                tot = tot.add(g, fill_value=0.0)
        grs.append(tot / (len(data) * len(LENGTHS)))
    return pd.DataFrame({"band": pd.concat(rets), "gross": pd.concat(grs)}).sort_index()


def records() -> Dict[str, pd.Series]:
    from . import hl_xyz as x
    from .hl_search2 import fixed_with_margin, load_pairs
    from .hl_search3 import binance_carry_record
    bd = band_record()
    return {"carry": binance_carry_record()[0], "hype": fixed_with_margin(load_pairs(quiet=True), ["HYPE"])[0],
            "fade": x.weekend_fade(x.load())[0], "band": bd["band"], "band_gross": bd["gross"]}


def current_carry_gross() -> float:
    p = Path("state/fund/hl_shadow/stack_c_targets.json")
    t = json.loads(p.read_text(encoding="utf-8"))
    return 2.0 * sum(abs(float(v)) for v in t["binance_sleeve_perps"].values())     # stack_exec doubles the file


# ------------------------------------------------------------------------------------------------ the run
def allocations(carry: pd.Series, band: pd.Series, gross: pd.Series) -> Dict[str, dict]:
    """Each allocation as (band weight per day, description). Vols for the fixed shares come from build only."""
    j = pd.concat({"carry": carry, "band": band}, axis=1).dropna()
    b = j[j.index <= BUILD_END]
    vc, vb = float(b["carry"].std()), float(b["band"].std())
    out = {"carry_only": {"w": pd.Series(0.0, index=j.index), "k": 0.0}}
    for s in SHARES:
        k = share_weight(vc, vb, s)
        out[f"share_{int(round(s * 100))}"] = {"w": pd.Series(k, index=j.index), "k": k}
    w = risk_parity(j[["carry", "band"]])
    lev = 1.0 / float(w["carry"].mean())
    out["risk_parity"] = {"w": (w["band"] / w["carry"].where(w["carry"] > 0)).fillna(0.0) * (w["carry"] * lev), "k": float((w["band"] * lev).mean()),
                          "carry_w": w["carry"] * lev}
    for c in CAPS:
        out[f"cap_{int(c * 100)}"] = {"w": capped_scale(gross.reindex(j.index).fillna(0.0), 1.0, c), "k": 1.0, "cap": c}
    out["stack_lab_1.0"] = {"w": pd.Series(1.0, index=j.index), "k": 1.0}
    return out


def run() -> dict:
    from .hl_edge import FIRM_TRIALS
    rec = records()
    carry, band, gross = rec["carry"], rec["band"], rec["band_gross"]
    shared = pd.concat({"carry": carry, "band": band}, axis=1).dropna()
    carry, band = shared["carry"], shared["band"]
    out: dict = {"cluster": 234, "trials_for_dsr": FIRM_TRIALS, "verdict_day": str(VERDICT_DAY.date()),
                 "records": {k: {"from": str(v.dropna().index[0].date()), "to": str(v.dropna().index[-1].date()), "days": int(v.dropna().shape[0])}
                             for k, v in rec.items()},
                 "shared": {"from": str(shared.index[0].date()), "to": str(shared.index[-1].date()), "days": len(shared)}}
    R = pd.concat({k: rec[k] for k in ("carry", "hype", "fade", "band")}, axis=1)
    out["corr"] = R.corr(min_periods=60).round(3).to_dict()
    out["corr_days"] = {f"{a}~{b}": int(R[[a, b]].dropna().shape[0]) for a in R for b in R if a < b}
    out["rolling90_band"] = {k: rolling_corr_range(rec["band"], rec[k]) for k in ("carry", "hype", "fade")}
    g = gross.reindex(shared.index)
    out["band_gross"] = {"mean": round(float(g.mean()), 3), "p95": round(float(g.quantile(0.95)), 3), "max": round(float(g.max()), 3)}
    out["band_alone"] = {"all": stats(band, FIRM_TRIALS), "y2026": stats(band[band.index.year == 2026], FIRM_TRIALS),
                         "build": stats(band[band.index <= BUILD_END], FIRM_TRIALS)}
    cg = current_carry_gross()
    out["carry_gross_now"] = round(cg, 3)
    allocs = allocations(carry, band, gross)
    rows = {}
    for name, a in allocs.items():
        cw = a.get("carry_w", 1.0)
        r = (carry * cw if isinstance(cw, pd.Series) else carry) + a["w"] * band
        bg = (a["w"] * g)
        rows[name] = {"band_weight_mean": round(float(a["w"].mean()), 3), "band_risk_share_build": None,
                      "band_gross_p95": round(float(bg.quantile(0.95)), 3), "band_gross_max": round(float(bg.max()), 3),
                      "all": stats(r, FIRM_TRIALS), "y2026": stats(r[r.index.year == 2026]), "build": stats(r[r.index <= BUILD_END]),
                      "margin_weekday_max": margin_check(cg, float(bg.max()), fade_gross=0.0), "margin_max": margin_check(cg, float(bg.max())),
                      "corr_with_carry_only": round(float(r.corr(carry)), 3)}
        if "cap" in a:
            rows[name]["capped_days_pct"] = round(float((a["w"] < a["k"] - 1e-12).mean()) * 100, 1)
    b = shared[shared.index <= BUILD_END]
    for name, a in allocs.items():
        k = float(a["w"].mean())
        rows[name]["band_risk_share_build"] = round(k * b["band"].std() / (b["carry"].std() + k * b["band"].std()), 3)
    out["allocations"] = rows
    # secondary base: carry + hype + fade at record size, on the fade's dates
    sec = pd.concat({"carry": rec["carry"], "hype": rec["hype"], "fade": rec["fade"], "band": rec["band"]}, axis=1)
    sec = sec[sec.index >= rec["fade"].index[0]].dropna(subset=["carry", "band"]).fillna(0.0)
    base2 = sec["carry"] + sec["hype"] + sec["fade"]
    out["secondary"] = {"dates": f"{sec.index[0].date()}..{sec.index[-1].date()}", "rows": {}}
    for name in ("carry_only", "share_20", "share_33", "cap_50", "stack_lab_1.0"):
        w = allocs[name]["w"].reindex(sec.index).fillna(0.0)
        out["secondary"]["rows"][name] = stats(base2 + w * sec["band"])
    out["band_kill_reference"] = {"band_alone_mc95_dd_pct": out["band_alone"]["all"]["mc95_dd_pct"],
                                  "band_alone_max_dd_pct": out["band_alone"]["all"]["max_dd_pct"],
                                  "p_dd_within_26w_all": dd_hit_prob(band, 182, KILL_LEVELS),
                                  "p_dd_within_26w_y2026": dd_hit_prob(band[band.index.year == 2026], 182, KILL_LEVELS)}
    return out


def markdown(r: dict, pick: str = PICK, cap: float = PICK_CAP, kill_dd: float = KILL_DD) -> str:
    A, K = r["allocations"], r["band_kill_reference"]
    c0, p = A["carry_only"], A[pick]

    def pct(v):
        return f"{v:.1f} %"
    L = ["# Cluster 234: sizing bayes_band beside the carry book", "",
         "A proposal for the owner. It changes no allocation, registry status or live config.", "",
         f"Shared record {r['shared']['from']} to {r['shared']['to']} ({r['shared']['days']} days), every date seen. binance_carry at its 10 % vol "
         "target is the base, held at 1.0 as full_stack_c holds it; bayes_band (band_vt, 4h, lengths 30/60/120) is added on top as a perp overlay. "
         f"Fixed-share weights use 2024-25 vols only. DSR at {r['trials_for_dsr']} trials.", "",
         "## Correlation (daily, pairwise shared dates)", "", "| | carry | hype | fade | band |", "|---|---|---|---|---|"]
    for a in ("carry", "hype", "fade", "band"):
        L.append(f"| {a} | " + " | ".join(f"{r['corr'][b][a]:.2f}" for b in ("carry", "hype", "fade", "band")) + " |")
    L += ["", "Days per pair: " + ", ".join(f"{k} {v}" for k, v in r["corr_days"].items()) + ".", "",
          "Rolling 90-day correlation of band with " + "; ".join(f"{k}: {v['min']} to {v['max']} (median {v['median']})" for k, v in r["rolling90_band"].items() if v) + ".", "",
          "## Allocations (carry at 1.0, band on top)", "",
          "| Allocation | band wt | band risk share | Sharpe | annual | max DD | MC95 DD | worst month | DSR | 2026 Sharpe | 2026 annual | band gross max | margin weekday | margin weekend |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for n, x in A.items():
        a, y = x["all"], x["y2026"]
        mw, me = x["margin_weekday_max"], x["margin_max"]
        L.append(f"| {n} | {x['band_weight_mean']:.2f} | {x['band_risk_share_build']:.0%} | {a['sharpe']:.2f} | {pct(a['annual_pct'])} | {pct(a['max_dd_pct'])} | "
                 f"{pct(a['mc95_dd_pct'])} | {pct(a['worst_month_pct'])} | {a['dsr']:.3f} | {y['sharpe']:.2f} | {pct(y['annual_pct'])} | "
                 f"{x['band_gross_max']:.2f} | {mw['margin_use']:.2f} | {me['margin_use']:.2f} (fade kept {me['fit_margin_kept']['fade']:.2f}) |")
    sec = r["secondary"]["rows"]
    L += ["", "risk_parity is causal 90-day inverse vol, scaled so carry's mean weight is 1.0 (carry's weight then varies). cap_X is band at 1.0, as "
          "stack_lab holds it, with gross cut to X. Margin is stack_exec.margin_use: carry gross "
          f"{r['carry_gross_now']} (today's stack_c targets), HYPE hedge 1.0, band at its largest seen daily gross, legs not netted; weekend adds a "
          "weekend fade of gross 1.0 on isolated margin at 3x. MARGIN_CAP is 0.90; 'fade kept' is what fit_margin would leave of the fade.", "",
          "What the table says:", "",
          f"- Adding band raises Sharpe only a little at any size ({c0['all']['sharpe']:.2f} alone, {A['share_20']['all']['sharpe']:.2f} at 20 %, "
          f"{A['risk_parity']['all']['sharpe']:.2f} at risk parity). Return rises with size, and so does the bootstrap drawdown: "
          f"{A['risk_parity']['all']['mc95_dd_pct']:.1f} % at risk parity, at the 25 % gate, and {A['stack_lab_1.0']['all']['mc95_dd_pct']:.1f} % at stack_lab's 1.0.",
          f"- Capping band's gross is worse than a smaller fixed weight: cap_25 holds about the same average weight as risk parity "
          f"({A['cap_25']['band_weight_mean']:.2f} against {A['risk_parity']['band_weight_mean']:.2f}) at Sharpe {A['cap_25']['all']['sharpe']:.2f} against "
          f"{A['risk_parity']['all']['sharpe']:.2f}. The book's gross is highest when most coins agree on a trend, which is when it earns; a gross cap cuts exactly that.",
          f"- Weekdays every allocation fits (worst {max(x['margin_weekday_max']['margin_use'] for x in A.values()):.2f}). On a weekend with a full fade the "
          f"carry book alone is already over the cap in this model ({c0['margin_max']['margin_use']:.2f}; fit_margin keeps "
          f"{c0['margin_max']['fit_margin_kept']['fade']:.2f} of the fade), and fit_margin cuts the fade before any added sleeve, so every unit of band "
          f"takes weekend fade size: {p['margin_max']['fit_margin_kept']['fade']:.2f} kept at {pick}, {A['stack_lab_1.0']['margin_max']['fit_margin_kept']['fade']:.2f} at 1.0.",
          f"- On the secondary base (carry + hype_carry + weekend fade at record size, {r['secondary']['dates']}), band lowers Sharpe "
          f"({sec['carry_only']['sharpe']:.2f} to {sec['share_20']['sharpe']:.2f} at 20 %) and lifts the worst month "
          f"({pct(sec['carry_only']['worst_month_pct'])} to {pct(sec['share_20']['worst_month_pct'])}).", "",
          "## Proposal for the owner to approve or reject", "",
          f"1. **Until the verdict ({r['verdict_day']}): no real capital in bayes_band.** Its own DSR at {r['trials_for_dsr']} trials is "
          f"{r['band_alone']['all']['dsr']:.3f} on these dates (0.01 in cluster 232). The backtest cannot prove it. stack_lab keeps it on paper at 1.0 "
          "and the estate shadow scores it on its registered rule (Sharpe >= 0.75 and above its shifted-timing control's 95th pct at 26 weeks).",
          f"2. **If that verdict passes: hold band at {p['band_weight_mean']:.2f} of equity ({pick}, about {p['band_risk_share_build']:.0%} of the "
          f"book's risk), carry unchanged at 1.0, with a hard gross cap on the band sleeve of {cap:.2f} of equity** (a guard on the vol sizing, "
          f"not a return choice: at this weight the seen gross never passed {p['band_gross_max']:.2f}). On the seen record: Sharpe "
          f"{p['all']['sharpe']:.2f} against {c0['all']['sharpe']:.2f}, {pct(p['all']['annual_pct'])} a year against {pct(c0['all']['annual_pct'])}, "
          f"MC95 drawdown {pct(p['all']['mc95_dd_pct'])} against {pct(c0['all']['mc95_dd_pct'])}, worst month {pct(p['all']['worst_month_pct'])}, weekday margin "
          f"{p['margin_weekday_max']['margin_use']:.2f}. Why not more: the Sharpe gain is flat from 20 % to risk parity while the tail grows, and "
          "band's evidence is one forward record against a carry book with years of it. Why not less: 10 % adds under 1 % a year, too little "
          "to tell from noise. A step to risk-parity size (about 0.47) is a separate decision after 52 forward weeks.",
          f"3. **Kill rule: band sleeve to zero, carry untouched, on any one of:** (a) the band sleeve's own forward record at weight 1.0 (the estate "
          f"shadow's) falls {kill_dd:.0%} from its peak. Its seen max DD is {pct(K['band_alone_max_dd_pct'])}; resampling its record into 26-week paths, a "
          f"{kill_dd:.0%} drawdown happens in {K['p_dd_within_26w_all'][f'{kill_dd:.2f}']:.1%} of them ({K['p_dd_within_26w_y2026'][f'{kill_dd:.2f}']:.1%} on "
          "2026's returns), so it rarely fires on a book as good as seen; 20 % would fire in "
          f"{K['p_dd_within_26w_all']['0.20']:.0%} to {K['p_dd_within_26w_y2026']['0.20']:.0%}. (b) Its registered 26-week verdict fails. "
          "Re-entry only through a new registered test. Not a kill, a review: if its 90-day correlation with carry goes above 0.6, the band "
          f"weight drops to share_10 until the owner looks (seen range {r['rolling90_band']['carry']['min']} to {r['rolling90_band']['carry']['max']}, "
          "so this has happened before; a kill there would have fired on the seen record).", "",
          "## Caveats", "",
          "- Every date here was seen, including 2026, which chose the band mode (cluster 230). This sizes; it is not evidence for either book.",
          "- The shared record is 2024-01..2026-09. band's best unseen period (2020-23, Sharpe 1.07) has no carry record beside it; its weakest "
          f"(2024-25, Sharpe {r['band_alone']['build']['sharpe']:.2f}, 8 of 31 coins without a funding file) is 731 of the {r['shared']['days']} days.",
          "- 2026 here stops at 2026-09-30 with carry's record, so band's 2026 reads higher than cluster 231's 1.02; its weak October is not in the comparison.",
          "- Margin is the stack_exec model, not an account. Band and carry legs on the same coin would net, lowering need. The weekend squeeze on "
          "the fade exists without band and is worth checking against a real account.",
          "- hype_carry and weekend fade records are short (about 690 and 335 days); their correlations rest on few independent days.",
          "- fit_margin cuts the fade before added sleeves; with band funded, a forward-only sleeve would rank ahead of the fade on weekends. If the "
          "owner funds band, that order deserves its own decision.", ""]
    return "\n".join(L)


if __name__ == "__main__":
    res = run()
    Path("reports").mkdir(exist_ok=True)
    Path("reports/band_sizing_234.json").write_text(json.dumps({**res, "proposal": {"pick": PICK, "band_gross_cap": PICK_CAP, "kill_dd": KILL_DD}}, indent=1, default=str), encoding="utf-8")
    Path("reports/band_sizing_234.md").write_text(markdown(res), encoding="utf-8")
    for n, x in res["allocations"].items():
        print(f"{n:14s} k={x['band_weight_mean']:.2f} rs={x['band_risk_share_build']:.2f}", x["all"], "| 2026", x["y2026"]["sharpe"], x["y2026"]["annual_pct"],
              "| margin", x["margin_weekday_max"]["margin_use"], x["margin_max"]["margin_use"], x["margin_max"]["fit_margin_kept"])
