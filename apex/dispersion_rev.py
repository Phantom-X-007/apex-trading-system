"""Cluster `dispersion_rev`: a one-day cross-sectional reversal taken only on days when the 30 most liquid Binance perps' returns are unusually
dispersed. Registration: docs/pending/dispersion_rev.md, written 2026-11-21 before any run (the idea generator's `return_spread_rev`, queued
2026-11-21 01:04 UTC in state/ideas/20261121T010414Z_tandem.json).

python -m apex.dispersion_rev run                  development, 2022-03-01..2024-12-31 (every input cut there); reports/dispersion_rev.json
python -m apex.dispersion_rev run --open-holdout   2025-01-01..2026-09-30, once, only after development passed; recorded first in
                                                   reports/dispersion_rev_holdout_opened.txt, kept in reports/dispersion_rev_holdout.json

Why. Short-term reversal is the return to supplying liquidity: whoever takes the other side of a day's extreme demand is paid when it
relaxes, and that pay is largest when liquidity is scarce and dispersion is high (Nagel 2012, "Evaporating Liquidity"). The counterparty is
the trader who chased or dumped a day's extreme mover and pays the spread of the move back. Here that is tested only on the days the theory
says it should be strongest. Not tested before in this form: `weekly_reversal` (53, 7-day, every Monday, failed -0.95), `hl_reversal` (99)
and 7-day reversal inside `alpha_pool` (85) are unconditional and weekly; `alt_weekend` (83, Sunday to Monday on the 50 largest) beat a random
signal but lost to cost (-0.25). That last result is why a pass is not expected; the test is cheap and clean.

The rule (every number a constant below). Data: data/universe (Binance USD-M daily close, quote volume, funding, delisted coins included),
read by broad.load_universe. A bar is labelled by its open; day t's close is the price at 00:00 UTC of t+1.
  universe   broad.eligible(P, Q, TOP): the 30 most liquid by 30-day median quote volume known the day before, with 60 days of prices.
  return     r_t = ln(P_t / P_{t-1}) for each coin in the universe with both closes.
  dispersion D_t = the cross-sectional standard deviation of r_t, with at least MIN_NAMES coins; otherwise undefined.
  trigger    D_t > TRIGGER x the mean of D over the 30 days t-30..t-1 (at least 20 defined).
  position   at day t's close on a trigger day: long the K lowest r_t and short the K highest (ties by column order), each inverse 30-day
             volatility through t-1 (broad's), scaled so summed |w| x daily vol = broad.RISK_UNIT; held for day t+1 only. Not a trigger day:
             flat. A coin with no price on t+1 is not entered (hl_multi.weights' hindsight rule for delistings, as every book on this record).
  accounting hl_multi._net: the weight decided at t's close earns t+1's close-to-close return less t+1's funding sum; taker 5 bp plus 2, 5 or
             10 bp of slippage by liquidity rank on every change of weight.
  late       the same weights a day later (entered at t+1's close, held t+2). double cost: hl_multi._net's cost x 2.
Controls: (i) random picks: on the same trigger days, K long and K short drawn at random from the same candidates, same sizing, RANDOM_DRAWS
draws, seed SEED; (ii) random days: the rule itself on as many days drawn at random from the period's non-trigger days with a defined D,
DAY_DRAWS draws, seed SEED + 1.
Research only: no order, no live file.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import trials
from .backtest.metrics import deflated_sharpe, probabilistic_sharpe, sharpe
from .broad import RISK_UNIT, TAKER_BP, eligible, load_universe
from .hl_edge import FIRM_VAR_SR
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START
from .portfolio import PORTFOLIO_GATES, block_bootstrap_mdd

NAME = "dispersion_rev"
TOP = 30
K = 3
MIN_NAMES = 20
TRIGGER = 1.5
BASE_DAYS, BASE_MIN = 30, 20
DEV_SHARPE, HOLD_SHARPE = 0.75, 0.5            # hl_multi's bars, the repo's standard
MIN_TRIGGERS = 30
MIN_TRADES = PORTFOLIO_GATES["min_trades"]     # 100
MDD_GATE = PORTFOLIO_GATES["mc_mdd_p95"]       # 0.25, at TARGET_VOL with a constant scale fixed on development
TARGET_VOL = 0.10
RANDOM_DRAWS, DAY_DRAWS = 30, 100
SEED = 20261128
CONTROL_PCT = 95
REPORTS = Path("reports")
OPENED = REPORTS / "dispersion_rev_holdout_opened.txt"


# ------------------------------------------------------------------------------------------------ signal
def day_returns(P: pd.DataFrame, elig: pd.DataFrame) -> pd.DataFrame:
    """r_t for coins in day t's universe; NaN elsewhere. Uses closes t-1 and t only."""
    return np.log(P / P.shift(1)).where(elig).replace([np.inf, -np.inf], np.nan)


def dispersion(r: pd.DataFrame) -> pd.Series:
    n = r.notna().sum(axis=1)
    return r.std(axis=1, ddof=1).where(n >= MIN_NAMES)


def triggers(D: pd.Series) -> pd.Series:
    """D_t above TRIGGER times its mean over the BASE_DAYS before t (t itself excluded)."""
    base = D.shift(1).rolling(BASE_DAYS, min_periods=BASE_MIN).mean()
    return (D > TRIGGER * base) & D.notna() & base.notna()


def daily_vol(P: pd.DataFrame) -> pd.DataFrame:
    """broad's 30-day volatility, through t-1."""
    v = np.log(P).diff().rolling(30, min_periods=20).std().shift(1)
    return v.where(v > 0)


def candidates(r: pd.DataFrame, dvol: pd.DataFrame) -> pd.DataFrame:
    return r.notna() & dvol.notna()


def reversal_sides(r: pd.DataFrame, ok: pd.DataFrame, days: pd.Series) -> pd.DataFrame:
    """+1 for the K lowest r_t, -1 for the K highest, on the marked days with at least 2K candidates; 0 elsewhere."""
    x = r.where(ok)
    lo = x.rank(axis=1, ascending=True, method="first")
    hi = x.rank(axis=1, ascending=False, method="first")
    n = ok.sum(axis=1)
    on = days.reindex(r.index).fillna(False).astype(bool) & (n >= 2 * K)
    s = (lo.le(K).astype(float) - hi.le(K).astype(float)).where(x.notna(), 0.0)
    return s.where(on, 0.0, axis=0)


def random_sides(ok: pd.DataFrame, days: pd.Series, rng: np.random.Generator) -> pd.DataFrame:
    """Control (i): K long and K short at random among the same candidates on the same days."""
    out = np.zeros(ok.shape)
    on = days.reindex(ok.index).fillna(False).astype(bool).to_numpy()
    okv = ok.to_numpy()
    for i in np.flatnonzero(on):
        c = np.flatnonzero(okv[i])
        if len(c) < 2 * K:
            continue
        pick = rng.choice(c, 2 * K, replace=False)
        out[i, pick[:K]], out[i, pick[K:]] = 1.0, -1.0
    return pd.DataFrame(out, index=ok.index, columns=ok.columns)


def size(sides: pd.DataFrame, dvol: pd.DataFrame, P: pd.DataFrame, delay: int = 0) -> pd.DataFrame:
    w = (sides / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * RISK_UNIT
    w = w.shift(delay).fillna(0.0)
    return w.where(P.shift(-1).notna(), 0.0)


def prepare(P: pd.DataFrame, Q: pd.DataFrame) -> Dict[str, object]:
    elig, _ = eligible(P, Q, TOP)
    r = day_returns(P, elig)
    D = dispersion(r)
    dvol = daily_vol(P)
    _, rank = eligible(P, Q, 10_000)
    slip = pd.DataFrame(np.select([rank <= 20, rank <= 50], [2.0, 5.0], 10.0), index=P.index, columns=P.columns)
    return {"r": r, "D": D, "trig": triggers(D), "dvol": dvol, "ok": candidates(r, dvol), "slip": slip}


def net(w: pd.DataFrame, P: pd.DataFrame, F: pd.DataFrame, slip: pd.DataFrame, cost_mult: float = 1.0) -> pd.Series:
    """hl_multi._net with its slippage table computed once (tests/test_dispersion_rev.py holds the two equal): the weight decided at t's close
    earns t+1's return less t+1's funding; taker plus slippage on every change of weight, charged on the day it changes."""
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    cost = (change * (TAKER_BP + slip) * 1e-4 * cost_mult).sum(axis=1)
    return (held * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1) - (held * F.fillna(0.0)).sum(axis=1) - cost


def weights(prep: Dict[str, object], P: pd.DataFrame, delay: int = 0, days: Optional[pd.Series] = None) -> pd.DataFrame:
    return size(reversal_sides(prep["r"], prep["ok"], prep["trig"] if days is None else days), prep["dvol"], P, delay)


# ------------------------------------------------------------------------------------------------ scoring
def _slice(r: pd.Series, a, b) -> pd.Series:
    """The period's every day, flat days at zero."""
    return r[(r.index >= pd.Timestamp(a)) & (r.index <= pd.Timestamp(b))].fillna(0.0)


def score(r: pd.Series, scale: float, n_trades: int, n_trials: Optional[int] = None) -> dict:
    n = trials.REGISTRY_TRIALS if n_trials is None else n_trials
    s = r * scale
    eq = (1 + s).cumprod()
    return {"days": int(len(r)), "sharpe": round(sharpe(r, 365), 3), "annual_at_10pct_vol": round(float(s.mean() * 365), 4),
            "max_dd_at_10pct_vol": round(float((1 - eq / eq.cummax()).max()), 4) if len(eq) else 0.0,
            "mc95_dd_at_10pct_vol": round(float(block_bootstrap_mdd(s, block=20).get("mdd_p95", 1.0)), 4),
            "worst_day_at_10pct_vol": round(float(s.min()), 4) if len(s) else 0.0, "trades": int(n_trades),
            "psr": round(probabilistic_sharpe(r), 3), "dsr": round(deflated_sharpe(r, n, FIRM_VAR_SR), 3), "trials": int(n)}


def vol_scale(r: pd.Series) -> float:
    """The constant that puts the development record at TARGET_VOL a year: one number for the whole test, so an event book's sparse days get
    no timing-dependent leverage (cluster 81's reason for not vol-targeting event books)."""
    sd = float(r.fillna(0.0).std(ddof=1))
    return TARGET_VOL / (sd * math.sqrt(365)) if sd > 0 else 1.0


def measure(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, a: str, b: str, scale: Optional[float] = None,
            random_draws: int = RANDOM_DRAWS, day_draws: int = DAY_DRAWS) -> dict:
    prep = prepare(P, Q)
    sl = prep["slip"]
    w = weights(prep, P)
    r = _slice(net(w, P, F, sl), a, b)
    scale = vol_scale(r) if scale is None else scale
    late = _slice(net(weights(prep, P, delay=1), P, F, sl), a, b)
    double = _slice(net(w, P, F, sl, cost_mult=2.0), a, b)
    gross = _slice(net(w, P, F, sl, cost_mult=0.0), a, b)
    trig = prep["trig"]
    in_p = (trig.index >= pd.Timestamp(a)) & (trig.index <= pd.Timestamp(b))
    n_trig = int((trig & in_p).sum())
    trades = int((_slice_frame(w, a, b).diff().abs() > 0).sum().sum())
    rng = np.random.default_rng(SEED)
    ctrl_i = [sharpe(_slice(net(size(random_sides(prep["ok"], trig, rng), prep["dvol"], P), P, F, sl), a, b), 365)
              for _ in range(random_draws)]
    based = prep["D"].shift(1).rolling(BASE_DAYS, min_periods=BASE_MIN).mean().notna()
    pool = prep["D"].index[(prep["D"].notna() & ~trig & in_p & based).to_numpy()]
    rng2 = np.random.default_rng(SEED + 1)
    ctrl_ii = []
    for _ in range(day_draws):
        if len(pool) < n_trig or n_trig == 0:
            break
        days = pd.Series(False, index=trig.index)
        days[rng2.choice(pool, n_trig, replace=False)] = True
        ctrl_ii.append(sharpe(_slice(net(weights(prep, P, days=days), P, F, sl), a, b), 365))
    ci, cii = np.array(ctrl_i, float), np.array(ctrl_ii, float)
    return {"period": [a, b], "trigger_days": n_trig, "scale_to_10pct_vol": round(scale, 6),
            "rule": score(r, scale, trades), "late": score(late, scale, trades), "double_cost": score(double, scale, trades),
            "gross_sharpe": round(sharpe(gross, 365), 3),
            "control_random_picks": {"draws": len(ci), "seed": SEED, "mean": round(float(ci.mean()), 3) if len(ci) else None,
                                     "sd": round(float(ci.std()), 3) if len(ci) else None},
            "control_random_days": {"draws": len(cii), "seed": SEED + 1, "mean": round(float(cii.mean()), 3) if len(cii) else None,
                                    f"p{CONTROL_PCT}": round(float(np.percentile(cii, CONTROL_PCT)), 3) if len(cii) else None},
            "dispersion": {"median": round(float(_slice(prep["D"], a, b).median()), 5) if n_trig else None,
                           "trigger_share": round(n_trig / max(int(in_p.sum()), 1), 4)}}


def _slice_frame(w: pd.DataFrame, a, b) -> pd.DataFrame:
    return w[(w.index >= pd.Timestamp(a)) & (w.index <= pd.Timestamp(b))]


def passes(m: dict, bar: float) -> dict:
    p = f"p{CONTROL_PCT}"
    r, ci, cii = m["rule"], m["control_random_picks"], m["control_random_days"]
    cond = {f"sharpe_above_{bar}": r["sharpe"] > bar, "late_above_0": m["late"]["sharpe"] > 0, "double_cost_above_0": m["double_cost"]["sharpe"] > 0,
            "random_picks_mean_at_or_below_0": ci["mean"] is not None and ci["mean"] <= 0,
            f"above_random_days_{p}": cii[p] is not None and r["sharpe"] > cii[p],
            f"mc95_dd_under_{MDD_GATE}": r["mc95_dd_at_10pct_vol"] < MDD_GATE,
            f"at_least_{MIN_TRIGGERS}_trigger_days": m["trigger_days"] >= MIN_TRIGGERS, f"at_least_{MIN_TRADES}_trades": r["trades"] >= MIN_TRADES}
    return {"conditions": cond, "pass": bool(all(cond.values())), "dsr": r["dsr"], "dsr_trials": r["trials"],
            "firm_dsr_gate_met": bool(r["dsr"] > PORTFOLIO_GATES["dsr"])}


# ------------------------------------------------------------------------------------------------ the run
def cut(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, end: str) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Every input ends at `end`, so a development run reads nothing of the holdout."""
    k = P.index <= pd.Timestamp(end)
    return P[k], Q[k], F[k]


def _opened_before(opened: Path) -> bool:
    return opened.exists() and NAME in opened.read_text(encoding="utf-8").split()


def _note_opened(opened: Path, now: pd.Timestamp) -> None:
    opened.parent.mkdir(parents=True, exist_ok=True)
    with open(opened, "a", encoding="utf-8") as f:
        f.write(f"{NAME} {now.isoformat(timespec='seconds')}\n")


def _line(k: str, r: dict) -> str:
    return (f"  {k:12s} SR {r['sharpe']:6.2f}  at 10% vol: ann {r['annual_at_10pct_vol']:7.2%} maxDD {r['max_dd_at_10pct_vol']:6.2%} "
            f"MC95 {r['mc95_dd_at_10pct_vol']:6.2%}  trades {r['trades']}  DSR {r['dsr']:.2f} at {r['trials']}")


def run(open_holdout: bool = False, load: Callable[[], Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]] = load_universe,
        reports: Path = REPORTS, opened: Optional[Path] = None, now: Optional[pd.Timestamp] = None,
        random_draws: int = RANDOM_DRAWS, day_draws: int = DAY_DRAWS) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    opened = opened if opened is not None else OPENED
    P, Q, F = load()
    res: dict = {"study": NAME, "ran": now.isoformat(timespec="seconds"), "registration": "docs/pending/dispersion_rev.md",
                 "periods": {"development": [DEV_START, DEV_END], "holdout": [HOLD_START, HOLD_END]},
                 "rule": {"top": TOP, "k": K, "trigger": TRIGGER, "base_days": BASE_DAYS, "min_names": MIN_NAMES}, "trials_now": trials.REGISTRY_TRIALS}
    dev = measure(*cut(P, Q, F, DEV_END), DEV_START, DEV_END, random_draws=random_draws, day_draws=day_draws)
    dv = passes(dev, DEV_SHARPE)
    res["development"], res["development_bar"] = dev, dv
    print(f"{NAME} development {DEV_START}..{DEV_END}: {dev['trigger_days']} trigger days, gross SR {dev['gross_sharpe']}", flush=True)
    for k in ("rule", "late", "double_cost"):
        print(_line(k, dev[k]), flush=True)
    print(f"  controls: random picks {json.dumps(dev['control_random_picks'])}; random days {json.dumps(dev['control_random_days'])}", flush=True)
    print(f"{NAME} development {'PASSES' if dv['pass'] else 'FAILS'}: {json.dumps(dv['conditions'])}", flush=True)
    res["holdout_status"] = "locked"
    if open_holdout:
        if _opened_before(opened):
            res["holdout_status"] = f"refused: opened before ({opened})"
        elif not dv["pass"]:
            res["holdout_status"] = "refused: development did not pass, so the holdout stays locked and is not recorded as opened"
        else:
            _note_opened(opened, now)
            hold = measure(*cut(P, Q, F, HOLD_END), HOLD_START, HOLD_END, scale=dev["scale_to_10pct_vol"],
                           random_draws=random_draws, day_draws=day_draws)
            hv = passes(hold, HOLD_SHARPE)
            res["holdout"], res["holdout_bar"] = hold, hv
            res["holdout_status"] = "opened"
            for k in ("rule", "late", "double_cost"):
                print(_line(k, hold[k]), flush=True)
            print(f"{NAME} HOLDOUT {HOLD_START}..{HOLD_END} (opened once): {'SURVIVES' if hv['pass'] else 'FAILS'} {json.dumps(hv['conditions'])}. "
                  "A pass earns a forward paper book at most; any live change needs the owner's go.", flush=True)
        print(f"{NAME}: holdout {res['holdout_status']}", flush=True)
    reports.mkdir(parents=True, exist_ok=True)
    p = reports / f"{NAME}.json"
    p.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    if "holdout" in res:
        (reports / f"{NAME}_holdout.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print(f"written {p}", flush=True)
    return res


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const="open", default=None, choices=["open", NAME],
                    help="the research queue passes its reading name after it: 'dispersion_rev holdout dispersion_rev'")
    a = ap.parse_args(argv)
    run(open_holdout=bool(a.open_holdout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
