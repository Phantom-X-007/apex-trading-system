"""Turn a census snapshot (fetch.snapshot's files, plain or .gz) into every measured figure and the R1..R6 reads.

Inputs in <data>: ctx.json, funding_main.json, funding_hip3.json, tradfi.json, hlp.json, hlp_children.json, r6.json, and r1.json (the
R1 summary; recompute it with --tape <fullrate hl root> while the recorder still holds those days: retention is 10 days).
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from . import carry as C
from . import funding as FU
from . import hlp as HLP

DAY_MS = 86_400_000
TWINS = ["AAPL", "CRCL", "DRAM", "EWY", "INTC", "META", "NBIS", "NVDA", "SKHX", "SNDK",
         "AAOI", "AVGO", "CRWD", "GLW", "IREN", "LRCX", "NET", "RDDT", "SMH", "TTWO", "UNITREE"]
TWIN_OTHER = {n: ("io:" if i < 10 else "para:") + n for i, n in enumerate(TWINS)}


def load(data: Path, name: str) -> Any:
    p = data / name
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    with gzip.open(str(p) + ".gz", "rt", encoding="utf-8") as f:
        return json.load(f)


def hl_funding(ctx: Dict[str, Any], fm: Dict[str, Any]) -> Dict[str, float]:
    hours = FU.hour_grid(*fm["window"])
    oi = {r["coin"]: r["oi_usd"] for r in ctx["main"]}
    rates = {c: FU.hl_hourly(v, hours) for c, v in fm["hl"].items()}
    net, gross = FU.funding_stream_per_day(rates, oi)
    floor = float(np.mean([np.isclose(r.dropna(), 0.0000125).mean() for r in rates.values()]))
    covered = sum(oi.get(c, 0.0) for c in rates) / sum(oi.values())
    return {"net_usd_day": net, "gross_usd_day": gross, "floor_share": floor, "oi_covered": covered, "coins": len(rates)}


def hip3_funding(ctx: Dict[str, Any], fh: Dict[str, Any]) -> Dict[str, float]:
    hours = FU.hour_grid(*fh["window"])
    oi = {r["coin"]: r["oi_usd"] for r in ctx["hip3"]}
    rates = {c: FU.hl_hourly(v, hours) for c, v in fh["hl"].items() if ":" in c}
    net, gross = FU.funding_stream_per_day(rates, oi)
    return {"net_usd_day": net, "gross_usd_day": gross, "oi_usd": sum(oi.get(c, 0.0) for c in rates), "listings": len(rates)}


def r2(ctx: Dict[str, Any], fm: Dict[str, Any], venues=("bybit", "okx", "binance")) -> Dict[str, Any]:
    hours = FU.hour_grid(*fm["window"])
    oi = {r["coin"]: r["oi_usd"] for r in ctx["main"]}
    out: Dict[str, Any] = {}
    for v in venues:
        gaps, cap, cost = {}, {}, {}
        for c, recs in fm.get(v, {}).items():
            if len(recs) < 3:
                continue
            g = FU.hl_hourly(fm["hl"][c], hours) - FU.cex_hourly(recs, hours)
            if g.notna().sum() < 24 * 7:
                continue
            gaps[c], cap[c], cost[c] = g, 0.01 * oi.get(c, 0.0), (4.5 + 2.0) + (5.5 + 2.0)
        if gaps:
            out[v] = FU.evaluate(pd.DataFrame(gaps), pd.Series(cap), cost)
    best = max(out.values(), key=lambda r: r["net_usd_day"])
    return {**{k: best[k] for k in ("pool_usd_day", "net_usd_day", "late_usd_day", "double_cost_usd_day", "sharpe", "passes")}, "by_venue": out}


def r4_r5(ctx: Dict[str, Any], fh: Dict[str, Any], tf: Dict[str, Any]) -> Dict[str, Any]:
    from .fetch import R4_PAIRS
    hours = FU.hour_grid(*fh["window"])
    oi = {r["coin"]: r["oi_usd"] for r in ctx["hip3"] + ctx["main"]}
    gaps, cap, cost = {}, {}, {}
    for c, v, s in R4_PAIRS:
        if c in fh["hl"] and tf[v].get(s):
            k = f"{c}|{v}:{s}"
            gaps[k] = FU.hl_hourly(fh["hl"][c], hours) - FU.cex_hourly(tf[v][s], hours)
            cap[k], cost[k] = 0.01 * oi.get(c, 0.0), (0.9 + 1.0) + (5.5 + 2.0)
    out = {"r4": FU.evaluate(pd.DataFrame(gaps), pd.Series(cap), cost)}
    gaps, cap, cost = {}, {}, {}
    for x, y in [("xyz:GOLD", "PAXG")] + [("xyz:" + n, TWIN_OTHER[n]) for n in TWINS]:
        if x in fh["hl"] and y in fh["hl"]:
            k = f"{x}|{y}"
            gaps[k] = FU.hl_hourly(fh["hl"][x], hours) - FU.hl_hourly(fh["hl"][y], hours)
            cap[k] = 0.05 * min(oi.get(x, 0.0), oi.get(y, 0.0))
            cost[k] = (0.9 + 1.0) + ((4.5 + 2.0) if ":" not in y else (0.9 + 1.0))
    out["r5"] = FU.evaluate(pd.DataFrame(gaps), pd.Series(cap), cost)
    return out


def _impact_fn(deep: Dict[str, List[Any]], side: int):
    def f(usd: float) -> float:
        full = C.impact_bp(deep["None"][side], usd)
        if full != float("inf"):
            return full
        agg = [a for a in (C.impact_bp(deep[k][side], usd) for k in ("4", "3")) if a != float("inf")]
        return max(agg) if agg else 500.0      # cannot fill even on the 3-significant-figure book: charge 5 %
    return f


def r6(fm: Dict[str, Any], fh: Dict[str, Any], d6: Dict[str, Any]) -> Dict[str, Any]:
    per: Dict[str, Any] = {}
    for name, d in d6.items():
        perp = d["perp"]
        recs = (fh["hl"].get(perp) if ":" in perp else fm["hl"].get(perp)) or []
        fs = pd.Series({(int(t) // 3_600_000) * 3_600_000: float(r) for t, r, *_ in recs}, dtype=float)
        df = C.frame(d["cs"], d["cp"], fs)
        fee_p = C.HIP3_GROWTH_TAKER_BP if ":" in perp else C.PERP_TAKER_BP
        per[name] = C.evaluate(df, C.SPOT_TAKER_BP, fee_p, _impact_fn(d["deep"]["spot"], 1), _impact_fn(d["deep"]["perp"], 0))
    return {"usd_day": float(sum(v["usd_day"] for v in per.values())), "per_pair": per,
            "passes": any(v["sharpe"] >= 0.75 and v["late_pnl"] > 0 and v["double_cost_pnl"] > 0 for v in per.values())}


def hlp(vd: Dict[str, Any], kids: Dict[str, Any], end_ms: int) -> Dict[str, Any]:
    av, pn = HLP.portfolio(vd, "allTime")
    series = HLP.nav(av, pn)
    y12 = HLP.annualised(series, end_ms - 365 * DAY_MS)
    y6 = HLP.annualised(series, end_ms - 182 * DAY_MS)
    pnl_12 = [p for t, p in pn if t >= end_ms - 365 * DAY_MS]
    pnl_6 = [p for t, p in pn if t >= end_ms - 182 * DAY_MS]
    holds = HLP.rolling_holds(series, 30, 1, since_ms=end_ms - 365 * DAY_MS)
    liq = {k: v for k, v in kids.items() if "Liquidator" in (v.get("name") or "")}
    liq_30 = sum(float(dict(v["portfolio"])["month"]["pnlHistory"][-1][1]) for v in liq.values())
    liq_all = sum(float(dict(v["portfolio"])["allTime"]["pnlHistory"][-1][1]) for v in liq.values())
    return {"tvl_usd": av[-1][1], "ann_12m": y12["ann"], "ann_6m": y6["ann"], "worst_window_12m": y12["worst_window"],
            "usd_day_12m": (pnl_12[-1] - pnl_12[0]) / 365 if len(pnl_12) > 1 else 0.0,
            "usd_day_6m": (pnl_6[-1] - pnl_6[0]) / 182 if len(pnl_6) > 1 else 0.0,
            "usd_day_per_100k_12m": y12["usd_day_per_100k"], "usd_day_per_100k_6m": y6["usd_day_per_100k"],
            "hold30_n": len(holds), "hold30_worst": min(r for _, r in holds), "hold30_median": float(np.median([r for _, r in holds])),
            "hold30_share_negative": float(np.mean([r < 0 for _, r in holds])), "leader_commission": vd.get("leaderCommission"),
            "liquidators": {"net_usd_30d": liq_30, "all_time_usd": liq_all, "names": sorted(v["name"] for v in liq.values())}}


def run(data: Path, tape: Optional[Path] = None) -> Dict[str, Any]:
    ctx, fm, fh = load(data, "ctx.json"), load(data, "funding_main.json"), load(data, "funding_hip3.json")
    tf, vd, kids, d6 = load(data, "tradfi.json"), load(data, "hlp.json"), load(data, "hlp_children.json"), load(data, "r6.json")
    end_ms = int(ctx["end_ms"])
    h = hlp(vd, kids, end_ms)
    out: Dict[str, Any] = {"end_ms": end_ms, "hl_funding": hl_funding(ctx, fm), "hip3_funding": hip3_funding(ctx, fh), "hlp": h,
                           "hlp_liquidators": h.pop("liquidators"), "r2": r2(ctx, fm), "r6": r6(fm, fh, d6)}
    out.update(r4_r5(ctx, fh, tf))
    out["r1"] = load(data, "r1.json")
    return out
