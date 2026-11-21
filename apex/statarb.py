"""Clusters 254 and 255: cross-asset spreads on Hyperliquid's builder markets. Rules: docs/HL_EDGE.md section 72 (registered 2026-11-16).

    python -m apex.statarb            development for both books, controls, late and double cost; a holdout only for a book that passes
    python -m apex.statarb --now      today's spreads: z-score, hedge, eligibility, what each book would hold

Pairs are fixed by economic tie, never picked from data. One chassis for every spread: rolling OLS hedge over 30 days of 4-hour bars,
z-score of the residual, in at |z| 2, out at 0, five days at most, decided on one bar's close and filled at the next, real fees, rank-based
slippage and funding on both legs. `xa_pairs_gated` also needs the expected reversion to pay three round trips and the position not to be
paying funding over the last week.
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .trials import REGISTRY_TRIALS
from . import hl_xyz as x
from .validation.holdout import open_once

MEGACAPS = ("xyz:NVDA", "xyz:AAPL", "xyz:MSFT", "xyz:AMZN", "xyz:GOOGL", "xyz:META", "xyz:TSLA")
SPREADS: Tuple[Tuple[str, Tuple[str, ...], Tuple[str, ...], str], ...] = (
    ("gold_silver", ("xyz:GOLD",), ("xyz:SILVER",), "commodities"),
    ("platinum_palladium", ("xyz:PLATINUM",), ("xyz:PALLADIUM",), "commodities"),
    ("wti_brent", ("xyz:CL",), ("xyz:BRENTOIL",), "commodities"),
    ("platinum_gold", ("xyz:PLATINUM",), ("xyz:GOLD",), "commodities"),
    ("sp500_xyz100", ("xyz:SP500",), ("xyz:XYZ100",), "indices"),
    ("xyz100_megacaps", ("xyz:XYZ100",), MEGACAPS, "indices"),
    ("eur_gbp", ("xyz:EUR",), ("xyz:GBP",), "currencies"),
    ("eur_jpy", ("xyz:EUR",), ("xyz:JPY",), "currencies"),
    ("nvda_amd", ("xyz:NVDA",), ("xyz:AMD",), "sector peers"),
    ("mu_sndk", ("xyz:MU",), ("xyz:SNDK",), "sector peers"),
    ("aapl_msft", ("xyz:AAPL",), ("xyz:MSFT",), "sector peers"),
    ("googl_meta", ("xyz:GOOGL",), ("xyz:META",), "sector peers"),
    ("coin_hood", ("xyz:COIN",), ("xyz:HOOD",), "sector peers"),
    ("mstr_coin", ("xyz:MSTR",), ("xyz:COIN",), "sector peers"),
    ("tsm_nvda", ("xyz:TSM",), ("xyz:NVDA",), "sector peers"),
)
WINDOW, MIN_BARS = 180, 120            # 30 days of 4-hour bars, at least 20
BETA_LO, BETA_HI = 0.2, 5.0
ENTER, MAX_Z, STOP_Z, MAX_BARS = 2.0, 4.0, 4.5, 30
MAX_OPEN, CAPITAL_PER_UNIT = 5, 1.5
GROSS = 2 / (MAX_OPEN * CAPITAL_PER_UNIT)
MIN_USD = 1e5
HURDLE, CARRY_BARS = 3.0, 42           # gated: reversion worth three round trips; funding over the last 7 days (42 bars)
DEV_END, HOLD_START, HOLD_END = "2026-06-30", "2026-07-01", "2026-11-15"
DEV_SHARPE, HOLD_SHARPE = 0.75, 0.5
TRIALS = REGISTRY_TRIALS               # HL_EDGE 95: the registry's count (apex/trials.py); was 247, FIRM_TRIALS 245 plus clusters 254 and 255
CONTROLS = 30
OPENED = Path("reports/statarb_holdouts_opened.txt")
BOOKS = ("xa_pairs", "xa_pairs_gated")


@dataclass
class Leg:
    names: Tuple[str, ...]
    logp: np.ndarray        # the leg's log price (a basket's mean log price from each member's first bar)
    ret: np.ndarray         # the bar's simple return (a basket's mean)
    fund: np.ndarray        # funding paid by a long over the bar (a basket's mean)
    fund7: np.ndarray       # the same over the last CARRY_BARS bars, through this bar
    cost_bp: np.ndarray     # one side's fee plus slippage, in bp (a basket's mean)
    liquid: np.ndarray      # every member at MIN_USD or more


def _leg(names: Sequence[str], C: pd.DataFrame, F: pd.DataFrame, cost: pd.DataFrame, med: pd.DataFrame) -> Optional[Leg]:
    names = tuple(n for n in names if n in C.columns)
    if not names:
        return None
    P = C[list(names)]
    lp = np.log(P / P.apply(lambda s: s.loc[s.first_valid_index()] if s.first_valid_index() is not None else np.nan))
    logp = lp.mean(axis=1, skipna=False)
    r = P.pct_change(fill_method=None).mean(axis=1, skipna=False)
    f = F[list(names)].mean(axis=1)
    return Leg(names, logp.to_numpy(), r.to_numpy(), f.fillna(0.0).to_numpy(), f.fillna(0.0).rolling(CARRY_BARS, min_periods=1).sum().to_numpy(),
               cost[list(names)].mean(axis=1).to_numpy(), med[list(names)].ge(MIN_USD).all(axis=1).to_numpy())


def hedge(la: np.ndarray, lb: np.ndarray, window: int = WINDOW, min_bars: int = MIN_BARS) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Rolling OLS of la on lb through each bar (that bar included): beta held to its limits, the bar's residual and the window's residual sd."""
    a, b = pd.Series(la), pd.Series(lb)
    both = a.notna() & b.notna()
    a, b = a.where(both), b.where(both)
    ma, mb = a.rolling(window, min_periods=min_bars).mean(), b.rolling(window, min_periods=min_bars).mean()
    va, vb = a.rolling(window, min_periods=min_bars).var(), b.rolling(window, min_periods=min_bars).var()
    cov = a.rolling(window, min_periods=min_bars).cov(b)
    beta = (cov / vb).clip(BETA_LO, BETA_HI)
    resid = a - (ma - beta * mb) - beta * b
    var_r = (va - 2 * beta * cov + beta ** 2 * vb).clip(lower=0)
    return beta.to_numpy(), resid.to_numpy(), np.sqrt(var_r).to_numpy()


def prepare(d: Dict[str, object], standard_fee: bool = False) -> dict:
    C = d["H4"]
    F = x._bar_funding(d["H"], C.index)
    medd = x.median_usd(d["Q"])
    med = medd.reindex(C.index, method="ffill").shift(6)                      # a day's volume is known once it has closed
    slip = x.slip_bp(medd).reindex(C.index, method="ffill").shift(6)
    fee = x.fee_bp(d["growth"], C.columns, standard_fee)
    cost = slip.add(fee, axis=1)
    spreads = []
    for name, A, B, family in SPREADS:
        la, lb = _leg(A, C, F, cost, med), _leg(B, C, F, cost, med)
        if la is None or lb is None:
            continue
        beta, resid, sd = hedge(la.logp, lb.logp)
        with np.errstate(divide="ignore", invalid="ignore"):
            z = np.where(sd > 0, resid / sd, np.nan)
        spreads.append({"name": name, "family": family, "a": la, "b": lb, "beta": beta, "resid": resid, "sd": sd, "z": z})
    return {"index": C.index, "spreads": spreads}


def run(prep: dict, gated: bool = False, delay: int = 1, cost_mult: float = 1.0, rng: Optional[np.random.Generator] = None,
        only: Optional[str] = None, trace: Optional[list] = None) -> Tuple[pd.Series, int]:
    """One book's daily returns and its number of leg trades. only: one spread alone (development diagnostics)."""
    idx = prep["index"]
    sp = [s for s in prep["spreads"] if only is None or s["name"] == only]
    pos: Dict[str, dict] = {}
    rows, trades = {}, 0
    for i in range(1, len(idx)):
        t, ret = idx[i], 0.0
        for nm, p in pos.items():
            s = p["s"]
            ra, rb = s["a"].ret[i], s["b"].ret[i]
            if np.isfinite(ra) and np.isfinite(rb):
                ret += p["side"] * (p["wa"] * (ra - s["a"].fund[i]) - p["wb"] * (rb - s["b"].fund[i]))
        seen = i - delay
        leg_cost = lambda s, wa, wb: (wa * s["a"].cost_bp[i] + wb * s["b"].cost_bp[i]) * 1e-4 * cost_mult
        for nm in list(pos):
            p = pos[nm]
            s = p["s"]
            z = s["z"][seen] if seen >= 0 else np.nan
            gone = not (np.isfinite(s["a"].ret[i]) and np.isfinite(s["b"].ret[i]))
            if gone or not np.isfinite(z) or z * p["zsign"] <= 0 or abs(z) > STOP_Z or i - p["opened"] >= MAX_BARS:     # out when the spread is back, whichever side was taken
                c = leg_cost(s, p["wa"], p["wb"])
                ret -= c if np.isfinite(c) else 0.0
                trades += len(s["a"].names) + len(s["b"].names)
                if trace is not None:
                    trace.append({"t": t, "spread": nm, "event": "exit", "z": z})
                del pos[nm]
        if seen >= 0:
            found = []
            for s in sp:
                z = s["z"][seen]
                if s["name"] in pos or not np.isfinite(z) or abs(z) < ENTER or abs(z) > MAX_Z:
                    continue
                if not (s["a"].liquid[i] and s["b"].liquid[i] and np.isfinite(s["a"].ret[i]) and np.isfinite(s["b"].ret[i])):
                    continue
                beta = s["beta"][seen]
                if not np.isfinite(beta):
                    continue
                side = -float(np.sign(z))
                if gated:
                    ca, cb = s["a"].cost_bp[i], s["b"].cost_bp[i]
                    if not (np.isfinite(ca) and np.isfinite(cb)) or abs(s["resid"][seen]) < HURDLE * 2 * (ca + beta * cb) * 1e-4 * cost_mult:
                        continue
                    carry = side * (-s["a"].fund7[seen] + beta * s["b"].fund7[seen])
                    if carry < 0:
                        continue
                found.append((abs(z), s, side, beta, float(np.sign(z))))
            for _, s, side, beta, zsign in sorted(found, key=lambda q: -q[0])[:max(MAX_OPEN - len(pos), 0)]:
                if rng is not None:
                    side = float(rng.choice([-1.0, 1.0]))      # the control: same entries and exits, side at random
                wa, wb = GROSS / (1 + beta), GROSS * beta / (1 + beta)
                pos[s["name"]] = {"s": s, "side": side, "zsign": zsign, "wa": wa, "wb": wb, "opened": i}
                ret -= leg_cost(s, wa, wb)
                trades += len(s["a"].names) + len(s["b"].names)
                if trace is not None:
                    trace.append({"t": t, "spread": s["name"], "event": "enter", "side": side, "z": s["z"][seen], "beta": beta})
        if ret != 0.0 or pos:
            rows[t] = ret
    return x._to_days(rows), trades


def _part(r: pd.Series, start: Optional[str], end: Optional[str]) -> pd.Series:
    r = r.copy()
    if start:
        r = r[r.index >= pd.Timestamp(start)]
    if end:
        r = r[r.index <= pd.Timestamp(end)]
    return r


def _sharpe(r: pd.Series) -> float:
    r = r.dropna()
    return float(r.mean() / r.std() * math.sqrt(365)) if len(r) > 2 and r.std() > 0 else 0.0


def evaluate(d: Dict[str, object], open_holdout: bool = True, controls: int = CONTROLS, seed: int = 254) -> dict:
    from .hl_edge import report
    prep = prepare(d)
    out: Dict[str, dict] = {}
    for book in BOOKS:
        gated = book == "xa_pairs_gated"
        r, n = run(prep, gated)
        dev = _part(r, None, DEV_END)
        late = _part(run(prep, gated, delay=2)[0], None, DEV_END)
        dbl = _part(run(prep, gated, cost_mult=2.0)[0], None, DEV_END)
        rng = np.random.default_rng(seed + (1 if gated else 0))
        ctrl = [_sharpe(_part(run(prep, gated, rng=rng)[0], None, DEV_END)) for _ in range(controls)]
        gross = _part(run(prep, gated, cost_mult=0.0)[0], None, DEV_END)
        rep = report(dev, n, trials=TRIALS) if len(dev) > 5 else {}
        res = {"dev_sharpe": _sharpe(dev), "dev_total": float((1 + dev).prod() - 1), "dev_days": len(dev), "late_sharpe": _sharpe(late), "double_cost_sharpe": _sharpe(dbl),
               "before_cost_sharpe": _sharpe(gross), "control_mean": float(np.mean(ctrl)), "control_p95": float(np.percentile(ctrl, 95)), "leg_trades_all_dates": int(n),
               "dsr": rep.get("dsr"), "max_dd_dev": rep.get("max_dd"), "per_spread_dev": {}}
        for s in prep["spreads"]:
            rs = _part(run(prep, gated, only=s["name"])[0], None, DEV_END)
            res["per_spread_dev"][s["name"]] = {"sharpe": round(_sharpe(rs), 2), "total": round(float((1 + rs).prod() - 1), 4), "days_active": int((rs != 0).sum())}
        res["dev_pass"] = bool(res["dev_sharpe"] >= DEV_SHARPE and res["late_sharpe"] > 0 and res["double_cost_sharpe"] > 0 and res["dev_sharpe"] > res["control_mean"])
        if res["dev_pass"] and open_holdout:
            try:
                open_once(book, OPENED, __file__)              # recorded before the holdout is scored, so a crash still counts (audit S06)
            except SystemExit as e:                          # opened before: not read again; the other book goes on
                res["verdict"] = f"holdout not read: {e}"
                out[book] = res
                continue
            hold = _part(r, HOLD_START, HOLD_END)
            res.update(holdout_sharpe=_sharpe(hold), holdout_total=float((1 + hold).prod() - 1), holdout_days=len(hold))
            res["verdict"] = "PASSES" if res["holdout_sharpe"] >= HOLD_SHARPE else "FAILS on the holdout"
            with open(OPENED, "a", encoding="utf-8") as f:     # the one reading is kept here, since a later run refuses and rewrites the report
                f.write(f"{pd.Timestamp.now(tz='UTC').isoformat()} {book} holdout read: Sharpe {res['holdout_sharpe']:.2f}\n")
        else:
            res["verdict"] = "FAILS development; holdout stays locked" if not res["dev_pass"] else "development passes; holdout not opened"
        out[book] = res
    return out


def now_view(d: Dict[str, object], prep: Optional[dict] = None) -> List[dict]:
    """Each spread at the last closed bar: z, hedge, eligibility, and what each book would do next."""
    prep = prep or prepare(d)
    i = len(prep["index"]) - 1
    rows = []
    for s in prep["spreads"]:
        z, beta, resid = s["z"][i], s["beta"][i], s["resid"][i]
        ca, cb = s["a"].cost_bp[i], s["b"].cost_bp[i]
        side = -float(np.sign(z)) if np.isfinite(z) else 0.0
        enter = bool(np.isfinite(z) and ENTER <= abs(z) <= MAX_Z and s["a"].liquid[i] and s["b"].liquid[i])
        hurdle_ok = bool(np.isfinite(resid) and np.isfinite(ca) and np.isfinite(cb) and abs(resid) >= HURDLE * 2 * (ca + beta * cb) * 1e-4) if np.isfinite(beta) else False
        carry = float(side * (-s["a"].fund7[i] + beta * s["b"].fund7[i])) if np.isfinite(beta) else float("nan")
        rows.append({"spread": s["name"], "family": s["family"], "a": list(s["a"].names), "b": list(s["b"].names), "z": None if not np.isfinite(z) else round(float(z), 3),
                     "beta": None if not np.isfinite(beta) else round(float(beta), 3), "resid_bp": None if not np.isfinite(resid) else round(float(resid) * 1e4, 1),
                     "round_trip_bp": None if not (np.isfinite(ca) and np.isfinite(cb) and np.isfinite(beta)) else round(float(2 * (ca + beta * cb)), 1),
                     "carry_7d_bp": None if not np.isfinite(carry) else round(carry * 1e4, 2), "liquid": bool(s["a"].liquid[i] and s["b"].liquid[i]),
                     "signal": "long a, short b" if enter and side > 0 else "short a, long b" if enter and side < 0 else "none",
                     "plain_would_enter": enter, "gated_would_enter": bool(enter and hurdle_ok and carry >= 0)})
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--now", action="store_true", help="today's spreads only")
    ap.add_argument("--out", type=Path, default=Path("reports/statarb_254.json"))
    ap.add_argument("--gaps", action="store_true", help="clusters 256 and 257 (HL_EDGE section 74)")
    a = ap.parse_args(argv)
    d = x.load()
    if a.gaps:
        res = evaluate_gaps(d)
        Path("reports").mkdir(exist_ok=True)
        Path("reports/statarb_256.json").write_text(json.dumps(res, indent=1, default=float), encoding="utf-8")
        for k, r in res.items():
            print(f"{k:12s} SR {r['sharpe']:5.2f} (before cost {r['before_cost_sharpe']:5.2f}) late {r['late_sharpe']:5.2f} double {r['double_cost_sharpe']:5.2f} control {r['control_mean']:5.2f}/{r['control_p95']:5.2f} "
                  f"total {r['total']:+.2%} days {r['days']} from {r['first']} leg trades {r['leg_trades']} | ungated {r['ungated_fixed_sharpe']:5.2f} (before cost {r['ungated_fixed_before_cost']:5.2f}) -> {r['verdict']}")
        return 0
    if a.now:
        print(json.dumps(now_view(d), indent=1))
        return 0
    res = evaluate(d)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(res, indent=1, default=float), encoding="utf-8")
    for book, r in res.items():
        print(f"{book:16s} dev SR {r['dev_sharpe']:5.2f} (before cost {r['before_cost_sharpe']:5.2f}) late {r['late_sharpe']:5.2f} double {r['double_cost_sharpe']:5.2f} "
              f"control mean {r['control_mean']:5.2f} p95 {r['control_p95']:5.2f} total {r['dev_total']:+.2%} DSR {r['dsr']} leg trades {r['leg_trades_all_dates']} -> {r['verdict']}"
              + (f" | holdout SR {r['holdout_sharpe']:.2f} total {r['holdout_total']:+.2%}" if "holdout_sharpe" in r else ""))
        for nm, v in r["per_spread_dev"].items():
            print(f"   {nm:20s} dev SR {v['sharpe']:6.2f} total {v['total']:+.2%} active days {v['days_active']}")
    return 0



# ------------------------------------------------------------------------------------------------ clusters 256 and 257 (HL_EDGE section 74)
def twin_gated(d: Dict[str, object], delay: int = 1, cost_mult: float = 1.0, gate: bool = True, rng: Optional[np.random.Generator] = None) -> Tuple[pd.Series, int]:
    """Cluster 70's twin_gap with section 72's gate. gate=False is twin_gap with the exit fault fixed (for the before/after comparison)."""
    C = d["H4"]
    F = x._bar_funding(d["H"], C.index)
    F7 = F.fillna(0.0).rolling(CARRY_BARS, min_periods=1).sum()
    pairs = [p for p in list(x.TWINS) + x.pairs_of(C.columns) if p[0] in C.columns and p[1] in C.columns]
    gap = {}
    for a, b in dict.fromkeys(pairs):
        g = np.log(C[a] / C[b])
        gap[(a, b)] = (g - g.rolling(x.TWIN_BASE_BARS, min_periods=60).median().shift(1)).to_numpy()
    med = x.median_usd(d["Q"]).reindex(C.index, method="ffill").shift(6)
    slip = x.slip_bp(x.median_usd(d["Q"])).reindex(C.index, method="ffill").shift(6)
    fee = x.fee_bp(d["growth"], C.columns, False)
    size = 1 / x.GAP_PAIRS / x.GAP_CAPITAL
    pos: Dict[Tuple[str, str], Tuple[float, int, float]] = {}
    rows, trades = {}, 0
    closes = {c: C[c].to_numpy() for c in C.columns}
    for i in range(1, len(C)):
        t, ret = C.index[i], 0.0
        base_side = lambda p: (fee[p[0]] + fee[p[1]] + 2 * (slip.at[t, p[0]] + slip.at[t, p[1]])) * 1e-4      # what the rule assumes a side costs
        side_cost = lambda p: base_side(p) * cost_mult                                                            # what is charged
        for p, (side, _, _) in pos.items():
            ra, rb = closes[p[0]][i] / closes[p[0]][i - 1] - 1, closes[p[1]][i] / closes[p[1]][i - 1] - 1
            if np.isfinite(ra) and np.isfinite(rb):
                ret += size * side * (ra - rb - F.at[t, p[0]] + F.at[t, p[1]])
        seen = i - delay
        for p in list(pos):
            side, opened, gsign = pos[p]
            g = gap[p][seen] if seen >= 0 else np.nan
            if not np.isfinite(closes[p[0]][i]) or not np.isfinite(closes[p[1]][i]) or not np.isfinite(g) or abs(g) <= x.TWIN_LEAVE or g * gsign <= 0 or i - opened >= x.TWIN_MAX_BARS:
                ret -= side_cost(p) * size
                del pos[p]
                trades += 2
        if seen >= 0:
            found = []
            for p in gap:
                g = gap[p][seen]
                if p in pos or not np.isfinite(g) or abs(g) < x.TWIN_ENTER:
                    continue
                if not (med.at[t, p[0]] >= x.GAP_MIN_USD and med.at[t, p[1]] >= x.GAP_MIN_USD and np.isfinite(closes[p[0]][i]) and np.isfinite(closes[p[1]][i])):
                    continue
                side = -float(np.sign(g))
                if gate:
                    rt = 2 * base_side(p)
                    if not np.isfinite(rt) or abs(g) < HURDLE * rt:
                        continue
                    if side * (-F7.at[C.index[seen], p[0]] + F7.at[C.index[seen], p[1]]) < 0:
                        continue
                found.append((abs(g), p, side, float(np.sign(g))))
            for _, p, side, gsign in sorted(found, key=lambda q: -q[0])[:max(x.GAP_PAIRS - len(pos), 0)]:
                if rng is not None:
                    side = float(rng.choice([-1.0, 1.0]))
                pos[p] = (side, i, gsign)
                ret -= side_cost(p) * size
                trades += 2
        if ret != 0.0 or pos:
            rows[t] = ret
    return x._to_days(rows), trades


def lever_gated(d: Dict[str, object], delay: int = 1, cost_mult: float = 1.0, gate: bool = True, rng: Optional[np.random.Generator] = None) -> Tuple[pd.Series, int]:
    """Cluster 71's lever_gap with section 72's gate."""
    C = d["H4"]
    F = x._bar_funding(d["H"], C.index)
    F7 = F.fillna(0.0).rolling(CARRY_BARS, min_periods=1).sum()
    live = [p for p in x.LEVERED if p[0] in C.columns and p[1] in C.columns]
    med = x.median_usd(d["Q"]).reindex(C.index, method="ffill").shift(6)
    slip = x.slip_bp(x.median_usd(d["Q"])).reindex(C.index, method="ffill").shift(6)
    fee = x.fee_bp(d["growth"], C.columns, False)
    rows, trades = {}, 0
    for lev, und, k in live:
        drift = (np.log(C[lev]).diff() - k * np.log(C[und]).diff()).rolling(x.LEVER_BARS, min_periods=x.LEVER_BARS).sum().to_numpy()
        ra, rb = C[lev].pct_change(fill_method=None).to_numpy(), C[und].pct_change(fill_method=None).to_numpy()
        wl, wu = 1 / (1 + k) / len(x.LEVERED), k / (1 + k) / len(x.LEVERED)
        side, opened = 0.0, -1
        for i in range(1, len(C)):
            t = C.index[i]
            ret = 0.0
            one_side = (wl * (fee[lev] + slip.at[t, lev]) + wu * (fee[und] + slip.at[t, und])) * 1e-4
            if side:
                if np.isfinite(ra[i]) and np.isfinite(rb[i]):
                    ret += side * (wl * (ra[i] - F.at[t, lev]) - wu * (rb[i] - F.at[t, und]))
                if i - opened >= x.LEVER_BARS or not np.isfinite(ra[i]) or not np.isfinite(rb[i]):
                    ret -= one_side * cost_mult
                    side = 0.0
                    trades += 2
            seen = i - delay
            if not side and seen >= 0 and np.isfinite(drift[seen]) and abs(drift[seen]) >= x.LEVER_ENTER and np.isfinite(C[lev].iat[i]) and np.isfinite(C[und].iat[i]) \
                    and med.at[t, lev] >= x.GAP_MIN_USD and med.at[t, und] >= x.GAP_MIN_USD:
                want = -float(np.sign(drift[seen]))
                ok = True
                if gate:
                    ok = np.isfinite(one_side) and wl * abs(drift[seen]) >= HURDLE * 2 * one_side and \
                        want * (-wl * F7.at[C.index[seen], lev] + wu * F7.at[C.index[seen], und]) >= 0
                if ok:
                    side = float(rng.choice([-1.0, 1.0])) if rng is not None else want
                    opened = i
                    ret -= one_side * cost_mult
                    trades += 2
            if ret:
                rows[t] = rows.get(t, 0.0) + ret
    return x._to_days(rows), trades


def evaluate_gaps(d: Dict[str, object], controls: int = CONTROLS, seed: int = 256) -> dict:
    """Clusters 256 and 257 on their whole records, as 70 and 71 were judged."""
    out = {}
    for name, fn in (("twin_gated", twin_gated), ("lever_gated", lever_gated)):
        r, n = fn(d)
        r = r[r.index <= pd.Timestamp(HOLD_END)]
        cut = lambda s: s[s.index <= pd.Timestamp(HOLD_END)]
        rng = np.random.default_rng(seed + (name == "lever_gated"))
        ctrl = [_sharpe(cut(fn(d, rng=rng)[0])) for _ in range(controls)]
        res = {"sharpe": _sharpe(r), "total": float((1 + r).prod() - 1), "days": len(r), "first": str(r.index.min().date()) if len(r) else None,
               "leg_trades": int(n), "before_cost_sharpe": _sharpe(cut(fn(d, cost_mult=0.0)[0])), "late_sharpe": _sharpe(cut(fn(d, delay=2)[0])),
               "double_cost_sharpe": _sharpe(cut(fn(d, cost_mult=2.0)[0])), "control_mean": float(np.mean(ctrl)), "control_p95": float(np.percentile(ctrl, 95)),
               "ungated_fixed_sharpe": _sharpe(cut(fn(d, gate=False)[0])), "ungated_fixed_before_cost": _sharpe(cut(fn(d, gate=False, cost_mult=0.0)[0]))}
        res["verdict"] = "PASSES" if (res["sharpe"] > 0.75 and res["late_sharpe"] > 0 and res["double_cost_sharpe"] > 0 and res["sharpe"] > res["control_mean"]) else "FAILS"
        out[name] = res
    return out


if __name__ == "__main__":
    raise SystemExit(main())
