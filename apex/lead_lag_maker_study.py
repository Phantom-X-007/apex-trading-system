"""lead_lag_maker_c243: cluster 243's chosen BTC -> alt lead-lag (k = 3, H = 6), costed at maker fees. Rules: docs/pending/lead_lag_maker_c243.md.

python -m apex.lead_lag_maker_study run --data-root <dir holding lab/, funding/, funding_early/>      reports/lead_lag_maker_c243.json and .md

Why. Cluster 243 found that Binance alts under-react to a large BTC hour and catch up over the next hours: gross Sharpe +0.565 on 2020-23 and -0.095 on 2026, but
-0.007 and -0.843 after 4.5 bp a side and funding. 14C (Track F #7) asks whether the same orders sent as resting (maker) orders, 1.5 bp a side, cost little enough to
turn it. The signal, sizing, hold and replacement are cluster 243's own functions (`apex.lead_lag`), imported and not copied. Only the per-side cost changes.

Scenarios (bp per side on turnover): gross 0 (no funding), taker 4.5, maker 1.5 (the verdict scenario), vip_maker 0.0 (information only). Reported beside each: one bar late,
double cost, a 200-draw random-time control, and the break-even fee.

LIMIT, binding on how the answer is read: this is a fee-only model. Every resting order is assumed filled at the open of the bar after the decision, as the taker model filled
it. Hourly bars cannot show queue position, missed fills or the drift while a post-only order waits, so `maker` and `vip_maker` are UPPER BOUNDS on the net result.

Research only. It places no order, reads no key, and writes reports/lead_lag_maker_c243.{json,md} only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

import numpy as np
import pandas as pd

from . import lead_lag as ll

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False

NAME = "lead_lag_maker_c243"
K, HOLD = 3.0, 6                          # cluster 243's chosen variant (reports/lead_lag_243.json "chosen"); no grid here
GROSS_BP, TAKER_BP, MAKER_BP, VIP_MAKER_BP = 0.0, 4.5, 1.5, 0.0       # per side; Hyperliquid base tier, GROUND_TRUTH 1.2
SCENARIOS: Dict[str, Tuple[float, bool]] = {          # name -> (bp per side, funding charged)
    "gross": (GROSS_BP, False), "taker": (TAKER_BP, True), "maker": (MAKER_BP, True), "vip_maker": (VIP_MAKER_BP, True)}
CONTROL_DRAWS = 200
CONTROL_SEED = 243_100                    # + 10,000 for y2026, + i per draw
BAR_SHARPE = {"test": 0.75, "y2026": 0.5}
PERIODS = ("build", "test", "y2026")
JUDGED = ("test", "y2026")                # build is where k and H were chosen: information only
WARM_FROM, SCORE_FROM = pd.Timestamp("2025-10-01"), pd.Timestamp("2026-01-01")     # strat_lab.WARM for y2026
REPORTS = Path("reports")
REF_243 = Path("reports/lead_lag_243.json")


# ------------------------------------------------------------------------------------------------ data
def _load_dir(d: Path) -> Dict[str, pd.DataFrame]:
    return {f.stem: pd.read_parquet(f) for f in sorted(Path(d).glob("*.parquet"))}


def load_period(root: Path, period: str) -> Tuple[Dict[str, pd.DataFrame], Optional[pd.Timestamp]]:
    """(hourly bars by coin, scoring start or None). y2026 is warmed on build's last three months and scored from 2026-01-01, as strat_lab.load_scored does."""
    lab = Path(root) / "lab"
    if period not in PERIODS:
        raise ValueError(f"unknown period {period!r}")
    data = _load_dir(lab / period)
    if "BTC" not in data:
        raise FileNotFoundError(f"no BTC bars under {lab / period}")
    if period != "y2026":
        return data, None
    pre = _load_dir(lab / "build")
    return {c: pd.concat([pre[c][(pre[c].index >= WARM_FROM) & (pre[c].index < SCORE_FROM)], d]) if c in pre else d for c, d in data.items()}, SCORE_FROM


def load_funding(root: Path, coin: str) -> pd.Series:
    """Binance perp funding per settlement, as bayes_v2.funding reads it, from <root>/funding_early and <root>/funding."""
    root = Path(root)
    parts = [pd.read_parquet(f)["rate"] for f in sorted((root / "funding_early").glob(f"{coin}.parquet"))]
    parts += [pd.read_parquet(f)["rate"] for f in sorted((root / "funding").glob(f"binance_{coin}USDT*.parquet"))]
    if not parts:
        return pd.Series(dtype=float)
    s = pd.concat(parts).sort_index()
    s.index = s.index.floor("s")
    return s[~s.index.duplicated(keep="last")]


def fingerprint(data: Dict[str, pd.DataFrame]) -> dict:
    """What was read: bars, first and last stamp, and a hash of BTC's closes, so a report names its data."""
    b = data["BTC"]
    return {"coins": len(data), "btc_bars": int(len(b)), "first": str(b.index[0]), "last": str(b.index[-1]),
            "btc_close_sha256": hashlib.sha256(np.ascontiguousarray(b["close"].to_numpy(dtype="float64")).tobytes()).hexdigest()}


# ------------------------------------------------------------------------------------------------ the rule (cluster 243's functions)
class Prepared(NamedTuple):
    opn: pd.DataFrame
    b: pd.Series
    sd_prev: pd.Series
    w: pd.DataFrame
    rates: dict
    first: pd.Timestamp


def prepare(data: Dict[str, pd.DataFrame], start: Optional[pd.Timestamp], rates: Optional[dict] = None) -> Prepared:
    close, opn = ll.panel(data)
    b, sd_prev, w = ll.features(close)
    first = pd.Timestamp(start) if start is not None else pd.Timestamp(close.index.min())
    return Prepared(opn, b, sd_prev, w, rates or {}, first)


def weights(P: Prepared, k: float = K, hold: int = HOLD) -> pd.DataFrame:
    return ll.book_weights(ll.trigger_hours(P.b, P.sd_prev, k), P.w, hold)


def late(W: pd.DataFrame) -> pd.DataFrame:
    """The same decisions acted on one bar later: the weight decided at close t is held from open t+2, not t+1."""
    return W.shift(1).fillna(0.0)


def daily(P: Prepared, W: pd.DataFrame, side_bp: float, funding: bool = True) -> pd.Series:
    d = ll.daily_pnl(W, P.opn, side_bp, P.rates if funding else None)
    days = pd.date_range(P.first.floor("D"), P.opn.index.max().floor("D"), freq="D")
    return d.reindex(days, fill_value=0.0)


def turnover_hours(P: Prepared, W: pd.DataFrame) -> pd.Series:
    """Sum over coins of |change in held weight| at each hour, inside the scored window (what the per-side cost is charged on)."""
    held = W.shift(1).fillna(0.0)
    turn = held.diff().abs()
    turn.iloc[0] = held.iloc[0].abs()
    t = turn.sum(axis=1)
    return t[t.index >= P.first.floor("D")]


def stats(x: pd.Series) -> dict:
    eq = (1 + x).cumprod()
    return {"sharpe": round(ll.sl.sharpe(x), 3), "annual_pct": round(float(x.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2)}


def breakeven_side_bp(P: Prepared, W: pd.DataFrame) -> Optional[float]:
    """Per-side bp at which net P&L, funding included, is exactly zero: (P&L before fees) / turnover. None when nothing traded."""
    turn = float(turnover_hours(P, W).sum())
    if turn <= 0:
        return None
    return round(float(daily(P, W, 0.0, True).sum()) / turn * 1e4, 3)


def control_sharpes(P: Prepared, k: float, hold: int, side_bp: float, draws: int, seed0: int) -> List[float]:
    """The same number of trigger hours as the real rule has in the scored window, at random hours; the same residual trade, sizing, hold, cost and funding."""
    real = ll.trigger_hours(P.b, P.sd_prev, k)
    ok = (P.b.index >= P.first) & P.sd_prev.notna().to_numpy()
    n = int((real & ok).sum())
    pool = np.flatnonzero(ok)
    if n == 0 or len(pool) < n:
        return []
    out = []
    for i in range(draws):
        trig = np.zeros(len(P.b), dtype=bool)
        trig[np.random.default_rng(seed0 + i).choice(pool, size=n, replace=False)] = True
        out.append(ll.sl.sharpe(daily(P, ll.book_weights(trig, P.w, hold), side_bp, True)))
    return out


def evaluate_period(P: Prepared, controls: int, seed0: int, k: float = K, hold: int = HOLD, with_control: bool = True) -> dict:
    W = weights(P, k, hold)
    scored = P.b.index >= P.first
    days = max(len(daily(P, W, 0.0, False)), 1)
    turn = turnover_hours(P, W)
    out: dict = {"triggers": int((ll.trigger_hours(P.b, P.sd_prev, k) & scored).sum()), "days": days,
                 "turnover_x_capital_a_year": round(float(turn.sum()) / days * 365, 2), "scenarios": {}}
    for name, (bp, fund) in SCENARIOS.items():
        out["scenarios"][name] = stats(daily(P, W, bp, fund))
    out["maker_double_cost"] = stats(daily(P, W, 2 * MAKER_BP, True))
    out["maker_late"] = stats(daily(P, late(W), MAKER_BP, True))
    out["taker_late"] = stats(daily(P, late(W), TAKER_BP, True))
    out["breakeven_side_bp"] = breakeven_side_bp(P, W)
    if with_control:
        c = control_sharpes(P, k, hold, MAKER_BP, controls, seed0)
        out["control"] = {"draws": len(c), "p95": round(float(np.percentile(c, 95)), 3) if c else None,
                          "median": round(float(np.median(c)), 3) if c else None, "seed": seed0}
    return out


# ------------------------------------------------------------------------------------------------ causality (prefix_sha256)
def prefix_sha256(W: pd.DataFrame, cut: pd.Timestamp) -> str:
    """Hash of the decision weights through `cut` (stamps and values, rounded to 12 places)."""
    p = W[W.index <= cut]
    h = hashlib.sha256()
    h.update(",".join(map(str, p.index)).encode())
    h.update(np.ascontiguousarray(np.round(p.to_numpy(dtype="float64"), 12)).tobytes())
    return h.hexdigest()


def causality_proof(data: Dict[str, pd.DataFrame], cut: pd.Timestamp, k: float = K, hold: int = HOLD, seed: int = 7) -> dict:
    """Decision weights through `cut` must hash the same after every bar after `cut` is shuffled in time (the future rows are permuted, their stamps kept), and the
    weights after `cut` must change, or the shuffle proved nothing."""
    close, _ = ll.panel(data)

    def w_of(c: pd.DataFrame) -> pd.DataFrame:
        b, sd_prev, w = ll.features(c)
        return ll.book_weights(ll.trigger_hours(b, sd_prev, k), w, hold)

    W1 = w_of(close)
    fut = np.flatnonzero(close.index > cut)
    perm = np.random.default_rng(seed).permutation(fut)
    shuffled = close.copy()
    shuffled.iloc[fut] = close.iloc[perm].to_numpy()
    W2 = w_of(shuffled)
    a, b2 = prefix_sha256(W1, cut), prefix_sha256(W2, cut)
    after1, after2 = W1[W1.index > cut].to_numpy(), W2[W2.index > cut].to_numpy()
    return {"cut": str(cut), "prefix_sha256": a, "after_future_shuffle": b2, "prefix_equal": bool(a == b2),
            "future_changed_something": bool(after1.shape != after2.shape or not np.allclose(after1, after2))}


# ------------------------------------------------------------------------------------------------ verdict
def verdict(res: dict) -> dict:
    """The registered bar on the `maker` scenario, both judged periods; any missing number (a period or a control that did not run) fails."""
    checks: Dict[str, bool] = {}
    for per in JUDGED:
        r = res.get(per)
        need = BAR_SHARPE[per]
        if not isinstance(r, dict):
            for tag in (f"sharpe_ge_{need}", "above_control_p95", "double_maker_cost_positive", "one_bar_late_positive"):
                checks[f"{per}_{tag}"] = False
            continue
        s = r["scenarios"]["maker"]["sharpe"]
        p95 = (r.get("control") or {}).get("p95")
        checks[f"{per}_sharpe_ge_{need}"] = bool(s >= need)
        checks[f"{per}_above_control_p95"] = bool(p95 is not None and s > p95)
        checks[f"{per}_double_maker_cost_positive"] = bool(r["maker_double_cost"]["sharpe"] > 0)
        checks[f"{per}_one_bar_late_positive"] = bool(r["maker_late"]["sharpe"] > 0)
    return {"checks": checks, "pass": bool(checks) and all(checks.values())}


def reproduction_check(res: dict, ref: Optional[dict], tol: float = 0.005) -> dict:
    """The `taker` scenario is cluster 243's own run: its Sharpe on each held period must equal the recorded one, or this code is not 243's."""
    if not ref:
        return {"checked": False, "reason": "no reference report"}
    out: Dict[str, dict] = {}
    for per in JUDGED:
        try:
            want = float(ref["held"][per]["sharpe"])
        except (KeyError, TypeError, ValueError):
            continue
        got = res[per]["scenarios"]["taker"]["sharpe"] if isinstance(res.get(per), dict) else None
        out[per] = {"recorded_243": want, "this_run": got, "ok": bool(got is not None and abs(got - want) <= tol)}
    return {"checked": bool(out), "periods": out, "ok": bool(out) and all(v["ok"] for v in out.values())}


# ------------------------------------------------------------------------------------------------ run and report
def run(root: Path, controls: int = CONTROL_DRAWS, ref_report: Optional[Path] = REF_243, loader: Optional[Callable] = None,
        funding_fn: Optional[Callable] = None, periods: Tuple[str, ...] = PERIODS) -> dict:
    root = Path(root)
    load = loader or (lambda per: load_period(root, per))
    fund = funding_fn or (lambda coin: load_funding(root, coin))
    res: dict = {"study": NAME, "registered": "docs/pending/lead_lag_maker_c243.md (2026-11-29, before any maker-cost run)", "k": K, "hold": HOLD,
                 "side_bp": {n: v[0] for n, v in SCENARIOS.items()}, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
                 "model": "fee-only: every resting order filled at the next bar's open; maker and vip_maker are UPPER BOUNDS", "data": {}}
    rates_cache: dict = {}
    for per in periods:
        data, start = load(per)
        coins = [c for c in data if c != "BTC"]
        for c in coins:
            if c not in rates_cache:
                rates_cache[c] = fund(c)
        P = prepare(data, start, {c: rates_cache[c] for c in coins})
        res["data"][per] = fingerprint(data)
        res[per] = evaluate_period(P, controls, CONTROL_SEED + (10_000 if per == "y2026" else 0), with_control=per in JUDGED)
        if per == "test":
            res["causality"] = causality_proof(data, pd.Timestamp(data["BTC"].index[len(data["BTC"]) // 2]))
    ref = None
    if ref_report is not None and Path(ref_report).exists():
        try:
            ref = json.loads(Path(ref_report).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            ref = None
    res["reproduces_243"] = reproduction_check(res, ref)
    res["verdict"] = verdict(res)
    return res


def write_report(out: dict, root: Optional[Path] = None) -> Path:
    root = Path(root) if root is not None else REPORTS
    root.mkdir(parents=True, exist_ok=True)
    p = root / f"{NAME}.json"
    p.write_text(json.dumps(out, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    (root / f"{NAME}.md").write_text(to_md(out), encoding="utf-8")
    return p


def to_md(r: dict) -> str:
    L = ["# lead_lag_maker_c243: cluster 243 (k = 3, H = 6) at maker fees", "",
         f"Registered in `docs/pending/lead_lag_maker_c243.md` before the run. {r['model']}.", "",
         "| period | scenario (bp/side) | Sharpe | annual % | max DD % |", "|---|---|---|---|---|"]
    for per in PERIODS:
        if per not in r:
            continue
        for name, s in r[per]["scenarios"].items():
            L.append(f"| {per} | {name} ({r['side_bp'][name]:g}) | {s['sharpe']:+.2f} | {s['annual_pct']:+.2f} | {s['max_dd_pct']:.2f} |")
        for tag in ("maker_double_cost", "maker_late", "taker_late"):
            s = r[per][tag]
            L.append(f"| {per} | {tag} | {s['sharpe']:+.2f} | {s['annual_pct']:+.2f} | {s['max_dd_pct']:.2f} |")
    L += ["", "| period | triggers | turnover x capital/yr | break-even fee (bp/side) | control p95 (maker) | control median |", "|---|---|---|---|---|---|"]
    for per in PERIODS:
        if per in r:
            c = r[per].get("control") or {}
            L.append(f"| {per} | {r[per]['triggers']} | {r[per]['turnover_x_capital_a_year']} | {r[per]['breakeven_side_bp']} | {c.get('p95')} | {c.get('median')} |")
    L += ["", "## Checks (the `maker` scenario)", ""] + [f"- {k}: {'yes' if v else 'NO'}" for k, v in r["verdict"]["checks"].items()]
    L += ["", f"**Verdict: {'PASS' if r['verdict']['pass'] else 'FAIL'}**", "",
          f"Reproduces cluster 243's recorded taker Sharpe: {json.dumps(r['reproduces_243'])}", "",
          f"Causality (prefix_sha256 through the cut, future shuffled): {json.dumps(r['causality'])}", ""]
    return "\n".join(L)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--data-root", default="data", help="directory holding lab/, funding/ and funding_early/")
    ap.add_argument("--controls", type=int, default=CONTROL_DRAWS)
    ap.add_argument("--reports", default=str(REPORTS))
    ap.add_argument("--ref-243", default=str(REF_243))
    a = ap.parse_args(argv)
    out = run(Path(a.data_root), controls=a.controls, ref_report=Path(a.ref_243))
    p = write_report(out, Path(a.reports))
    print(f"{'PASS' if out['verdict']['pass'] else 'FAIL'}: {json.dumps(out['verdict']['checks'])}\nreport: {p}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
