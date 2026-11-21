"""Cluster `carry_timing`: the live carry book rebalanced as seven tranches of a seventh, one each weekday, instead of all on Monday.

Why it exists
  cap_study's investigation (docs/HL_EDGE.md, "cap_study (119): the loss is real", 2026-11-21) found that the carry leg as it trades live had a
  development Sharpe of about 0.01 on 2024-02-01..2025-11-10. Live trades it on Monday with Binance funding summed over 7 days, read a day late
  (hl_shadow.refresh_carry), so the signal ends on Sunday. A later look by rebalance weekday gave Mon 0.01, Tue 1.42, Wed 1.24, Thu 1.14, Fri 0.84,
  Sat 0.26, Sun 0.14, and 0.80 for all seven staggered. That look was chosen after seeing the data, so it is not evidence. This study tests one
  rule, fixed before any run (docs/pending/carry_timing.md): all seven weekdays at a seventh each. It does not pick Tuesday or any other single
  day, because that is the choice made after looking.

The books (cap_study's stack_core carry leg; only the rebalance day differs)
  monday  cap_study.prepare / simulate as they are: hl_shadow.carry_weights on cap_study.carry_signal (minus 7-day Binance funding, shift 1),
          50 largest at the 5e5 floor, inverse-vol, Mondays; scaled by hl_shadow.sleeve_scale on the sleeve's own causal record; core_targets'
          0.5 and stack_targets' 2; times MAINNET_CORE_CARRY_MULT 3 and dynamic.throttle's rule on the book's own equity; desk/risk.review with
          the pilot's limits (2x gross, 4x turnover) at a 5 % coin cap, mainnet.MAX_COIN on 2026-11-21. No band, hedge or fade: the carry leg alone.
  seven   the same with carry_weights(days=(0, ..., 6)): seven tranches, each the full target computed on its own weekday's close, held a
          week until that weekday comes round again, each at a seventh. On each day only that day's tranche is refreshed. Its vol scale is
          sleeve_scale on its own record, the same rule as Monday's.
  control the same book rebalanced in full once a week on a weekday drawn at random for each week (CONTROL_DRAWS draws, seed SEED, drawn
          from the date alone, never from data): the timing of Monday's turnover, at random weekdays.

Timing and costs (cap_study's, unchanged)
  A weight decided at day t's close (00:00 UTC of t+1) earns t+1's close-to-close return less t+1's funding. The signal at t's close is the sum
  of Binance daily funding over t-7..t-1, exactly live's `known = B.rolling(7, min_periods=5).sum().shift(1)`. Costs: taker 4.5 bp plus 2 bp
  (ten largest) or 6 bp a side on each day's trade from the drifted weights to the targets, per coin (cap_study.simulate). Only the day's own
  tranche changes its target, so each tranche's refresh is charged in full on its own day.

Periods
  development 2024-02-01..2025-11-10 has been looked at for this question. `run` reports it labelled NOT EVIDENCE: it decides nothing and is a
  build check only (the Monday sleeve must reproduce the investigation's 0.01).
  holdout 2025-11-11..2026-09-30 is cap_study's. It was not opened through cap_study, but its dates were seen for this carry signal (clusters
  42/43/45, the stagger with the same-day signal in cluster 98, and the investigation's whole-record 0.69 for the live Monday form). So a pass
  is weak evidence. `run --open-holdout` opens it once and records the opening before it is read; a second opening is refused.

python -m apex.carry_timing run [--open-holdout]   -> stdout and reports/carry_timing.json (and reports/carry_timing_holdout.json when opened).
Research only: no order, no live file, no change to any book.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import cap_study as cs
from . import trials
from .backtest.metrics import deflated_sharpe, probabilistic_sharpe, sharpe
from .fund import hl_shadow as hs
from .hl_edge import FIRM_VAR_SR, RISK_UNIT, balanced, delist_mask, universe
from .live import mainnet as mn
from .portfolio import PORTFOLIO_GATES

NAME = "carry_timing"
MONDAY: Tuple[int, ...] = (0,)
SEVEN: Tuple[int, ...] = tuple(range(7))
CAP = 0.05                                  # mainnet.MAX_COIN when registered (2026-11-21); fixed here so a later change does not move the test
MULT = mn.MAINNET_CORE_CARRY_MULT           # 3.0
FLOOR = 5e5                                 # carry_weights' default, the live floor
CONTROL_DRAWS = 20
SEED = 20261121
HOLD_SHARPE = 0.5                           # the repo's holdout survival bar (hl_xyz.HOLD_SHARPE)
MAX_DD_BAR = float(mn.DEFAULTS["max_dd"])   # the pilot's own 10 % drawdown stop
DSR_GATE = PORTFOLIO_GATES["dsr"]           # 0.90: reported; needed before anything beyond paper is even proposed
BUILD_MONDAY_SR = 0.01                      # the investigation's cap_study raw Monday sleeve, development (review/CAP_STUDY_INVESTIGATION.md)
BUILD_TOL = 0.03
SEEN_AFTER_LOOKING = {"mon": 0.01, "tue": 1.42, "wed": 1.24, "thu": 1.14, "fri": 0.84, "sat": 0.26, "sun": 0.14, "seven": 0.80}
DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
REPORTS = Path("reports")
OPENED = REPORTS / "carry_timing_holdout_opened.txt"
NOT_EVIDENCE = ("NOT EVIDENCE: development 2024-02..2025-11 was looked at for this question (the weekday table in HL_EDGE 'cap_study (119)'); "
                "it decides nothing and is a build check only")


def periods() -> Tuple[pd.Timestamp, pd.Timestamp, pd.Timestamp]:
    """cap_study's dates, read when called: START, DEV_END, END."""
    return cs.START, cs.DEV_END, cs.END


# ------------------------------------------------------------------------------------------------ weights
def signal_of(data: Dict[str, object]) -> pd.DataFrame:
    """The live form's signal on the panel: cap_study.carry_signal, minus the 7-day Binance funding sum known one day late."""
    P = data["P"]
    return cs.carry_signal(data["BF"]).reindex(index=P.index, columns=P.columns)


def tranche_weights(signal: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, days: Tuple[int, ...]) -> pd.DataFrame:
    """hl_shadow.carry_weights itself: Mondays (0,) is the live book, SEVEN the seven tranches."""
    return hs.carry_weights(signal, P, V, days=days)


def target_weights(signal: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, top: int = hs.TOP, floor: float = FLOOR) -> pd.DataFrame:
    """The full target at every close, before any weekday is chosen: hl_shadow.carry_weights' first lines. tests/test_carry_timing.py holds
    scheduled(target_weights(...), Mondays) equal to carry_weights itself, so this copy cannot drift from it unnoticed."""
    elig, _ = universe(V, top, floor)
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (balanced(signal.where(elig)) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    return w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT


def scheduled(target: pd.DataFrame, P: pd.DataFrame, on: pd.Series) -> pd.DataFrame:
    """The target taken on the days `on` marks and held until the next one, then carry_weights' forward delisting rule."""
    w = target.where(pd.Series(on.reindex(target.index).fillna(False).to_numpy(bool), index=target.index), np.nan).ffill().fillna(0.0)
    return w.where(delist_mask(P, True), 0.0)


def random_schedule(index: pd.DatetimeIndex, draw: int, seed: int = SEED) -> pd.Series:
    """One rebalance a week (weeks start Monday) on a weekday drawn from (seed, draw, the week's Monday) alone, so a week gets the same day
    whatever span of dates is loaded and no data can steer it. A drawn day missing from the index means no rebalance that week."""
    monday = index - pd.to_timedelta(index.dayofweek, unit="D")
    pick = {m: int(np.random.default_rng([seed, draw, m.toordinal()]).integers(7)) for m in monday.unique()}
    return pd.Series([d == pick[m] for d, m in zip(index.dayofweek, monday)], index=index)


# ------------------------------------------------------------------------------------------------ the books
def book_prep(data: Dict[str, object], days: Tuple[int, ...] = MONDAY, w: Optional[pd.DataFrame] = None) -> Dict[str, object]:
    """cap_study.prepare for the carry leg alone (no bayes_band bars)."""
    return cs.prepare({**data, "bars": {}}, days=days, w=w)


def replay(prep: Dict[str, object], start: pd.Timestamp, end: pd.Timestamp, cost_mult: float = 1.0,
           weights_out: Optional[dict] = None) -> pd.DataFrame:
    """cap_study.simulate at the pilot's limits with the 5 % cap and the 3x throttled carry. cost_mult 2: the double-cost stress."""
    p = prep if cost_mult == 1.0 else {**prep, "bp": prep["bp"] * cost_mult}
    return cs.simulate(p, CAP, start, end, mult=MULT, weights_out=weights_out)


def score(r: pd.Series, n_trials: Optional[int] = None) -> dict:
    """Sharpe (365), CAGR, drawdown from the slice's own start, PSR, and DSR at the firm-wide trial count (apex/trials.py, read now)."""
    n = trials.REGISTRY_TRIALS if n_trials is None else n_trials
    r = r.dropna()
    return {"days": int(len(r)), "from": str(r.index[0].date()) if len(r) else None, "to": str(r.index[-1].date()) if len(r) else None,
            "sharpe": round(sharpe(r, 365), 3), "annual_return": round(cs.annual(r), 4), "max_dd": round(cs.max_drawdown(r), 4),
            "worst_day": round(float(r.min()), 4) if len(r) else 0.0, "psr": round(probabilistic_sharpe(r), 3),
            "dsr": round(deflated_sharpe(r, n, FIRM_VAR_SR), 3), "trials": int(n)}


def _sim_row(sim: pd.DataFrame, since: pd.Timestamp) -> dict:
    s = sim[sim.index >= since]
    out = score(s["ret"])
    out.update({"turnover_annual": round(float(s["turnover"].mean()) * 365, 1), "avg_gross": round(float(s["gross"].mean()), 3),
                "days_held_by_turnover": int(s["held"].sum()), "days_throttled": int((s["carry_k"] < MULT - 1e-9).sum())})
    return out


def measure(data: Dict[str, object], start: pd.Timestamp, end: pd.Timestamp, since: Optional[pd.Timestamp] = None,
            draws: int = CONTROL_DRAWS, weekday_table: bool = False) -> dict:
    """Every book replayed from start (so the throttle and the vol scale have their whole path) and scored from `since` (default start)."""
    since = since or start
    P, V, F = data["P"], data["V"], data["F"]
    sig = signal_of(data)
    sims, out = {}, {}
    for name, days in (("monday", MONDAY), ("seven", SEVEN)):
        sims[name] = replay(book_prep(data, days), start, end)
        out[name] = _sim_row(sims[name], since)
    out["seven_double_cost"] = _sim_row(replay(book_prep(data, SEVEN), start, end, cost_mult=2.0), since)
    tgt = target_weights(sig, P, V)
    ctrl = []
    for k in range(draws):
        w = scheduled(tgt, P, random_schedule(P.index, k))
        ctrl.append(_sim_row(replay(book_prep(data, w=w), start, end), since)["sharpe"])
    c = np.array(ctrl, float)
    out["control"] = {"draws": draws, "seed": SEED, "sharpes": [round(float(x), 3) for x in c],
                      "mean": round(float(c.mean()), 3) if draws else None, "sd": round(float(c.std(ddof=1)), 3) if draws > 1 else None,
                      "median": round(float(np.median(c)), 3) if draws else None,
                      "monday_share_below": round(float((c < out["monday"]["sharpe"]).mean()), 3) if draws else None}
    a, b = (sims[k][sims[k].index >= since]["ret"] for k in ("seven", "monday"))
    d = (a - b).dropna()
    sd = float(d.std(ddof=1)) if len(d) > 1 else 0.0
    out["seven_less_monday"] = {"mean_bp_a_day": round(float(d.mean()) * 1e4, 3) if len(d) else 0.0,
                                "t": round(float(d.mean() / sd * math.sqrt(len(d))), 2) if sd > 0 else 0.0,
                                "correlation": round(float(a.corr(b)), 3) if len(d) > 2 else None}
    raw = {"monday": tranche_weights(sig, P, V, MONDAY), "seven": tranche_weights(sig, P, V, SEVEN)}
    if weekday_table:                                      # development only: the table already seen, reproduced as a build check
        for j, n in enumerate(DAY_NAMES):
            raw[n] = tranche_weights(sig, P, V, (j,))
    sl = lambda s: s[(s.index >= since) & (s.index <= end)]
    out["sleeve_1x_raw_sharpe"] = {k: round(sharpe(sl(cs.sleeve_net(w, P, V, F)), 365), 3) for k, w in raw.items()}
    return out


# ------------------------------------------------------------------------------------------------ the bar
def verdict(m: dict) -> dict:
    """The registered bar on the holdout (docs/pending/carry_timing.md). `pass` earns a forward paper book at most."""
    s, mon = m["seven"], m["monday"]
    cond = {"seven_sharpe_above_0.5": s["sharpe"] > HOLD_SHARPE,
            "seven_above_monday": s["sharpe"] > mon["sharpe"],
            "seven_at_or_above_control_mean": m["control"]["mean"] is not None and s["sharpe"] >= m["control"]["mean"],
            "seven_double_cost_above_0": m["seven_double_cost"]["sharpe"] > 0,
            "seven_max_dd_within_10pct": s["max_dd"] <= MAX_DD_BAR}
    return {"conditions": cond, "pass": bool(all(cond.values())), "dsr": s["dsr"], "dsr_trials": s["trials"],
            "firm_dsr_gate_met": bool(s["dsr"] > DSR_GATE)}


def build_check(dev: dict) -> dict:
    """The Monday sleeve must reproduce the investigation's development figure, so the data and the code path are the ones it read."""
    got = dev["sleeve_1x_raw_sharpe"]["monday"]
    return {"monday_raw_sharpe": got, "expected": BUILD_MONDAY_SR, "tolerance": BUILD_TOL, "ok": bool(abs(got - BUILD_MONDAY_SR) <= BUILD_TOL)}


# ------------------------------------------------------------------------------------------------ output
def _line(name: str, r: dict) -> str:
    return (f"  {name:18s} SR {r['sharpe']:6.2f}  ann {r['annual_return']:7.1%}  maxDD {r['max_dd']:6.1%}  DSR {r['dsr']:.2f}  "
            f"turn/yr {r['turnover_annual']:6.0f}  held {r['days_held_by_turnover']:3d}")


def summary(title: str, m: dict) -> str:
    c = m["control"]
    lines = [title, _line("monday (live)", m["monday"]), _line("seven tranches", m["seven"]), _line("seven, double cost", m["seven_double_cost"]),
             f"  random-weekday control ({c['draws']} draws): mean {c['mean']}, sd {c['sd']}, median {c['median']}; Monday above {c['monday_share_below']} of draws",
             f"  seven less monday: {m['seven_less_monday']['mean_bp_a_day']} bp a day, t {m['seven_less_monday']['t']}",
             "  sleeve 1x raw Sharpe: " + ", ".join(f"{k} {v:.2f}" for k, v in m["sleeve_1x_raw_sharpe"].items())]
    return "\n".join(lines)


def _opened_before(opened: Path) -> bool:
    return opened.exists() and NAME in opened.read_text(encoding="utf-8").split()


def _note_opened(opened: Path, now: pd.Timestamp) -> None:
    """Written before the holdout is read: a crash after this still counts as the one opening."""
    opened.parent.mkdir(parents=True, exist_ok=True)
    with open(opened, "a", encoding="utf-8") as f:
        f.write(f"{NAME} {now.isoformat(timespec='seconds')}\n")


def run(load: Callable[[], Dict[str, object]] = cs.load_history, open_holdout: bool = False, now: Optional[pd.Timestamp] = None,
        reports: Path = REPORTS, opened: Optional[Path] = None, draws: int = CONTROL_DRAWS) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    opened = opened if opened is not None else OPENED
    start, dev_end, end = periods()
    hold_start = dev_end + pd.Timedelta(days=1)
    data = load()
    res: dict = {"study": NAME, "ran": now.isoformat(timespec="seconds"), "registration": "docs/pending/carry_timing.md",
                 "periods": {"development": [str(start.date()), str(dev_end.date())], "holdout": [str(hold_start.date()), str(end.date())]},
                 "book": {"carry_mult": MULT, "cap": CAP, "max_gross": mn.MAX_GROSS, "max_turnover": mn.MAX_TURNOVER, "floor": FLOOR,
                          "band": False, "hedge": False, "signal": "minus 7-day Binance funding, shift 1 (live form)"},
                 "bar": {"hold_sharpe": HOLD_SHARPE, "max_dd": MAX_DD_BAR, "dsr_gate": DSR_GATE, "control_draws": draws, "seed": SEED},
                 "trials_now": trials.REGISTRY_TRIALS}
    dev = measure(cs.cut(data, dev_end), start, dev_end, draws=draws, weekday_table=True)
    res["development"] = {"label": NOT_EVIDENCE, **dev, "seen_after_looking": SEEN_AFTER_LOOKING}
    res["build_check"] = bc = build_check(dev)
    print(summary(f"carry_timing development {start.date()}..{dev_end.date()} -- {NOT_EVIDENCE}", dev), flush=True)
    print(f"build check: Monday sleeve {bc['monday_raw_sharpe']} against the investigation's {BUILD_MONDAY_SR} -> {'ok' if bc['ok'] else 'FAILED'}"
          f"; seven {dev['sleeve_1x_raw_sharpe']['seven']} against {SEEN_AFTER_LOOKING['seven']} (reported only)", flush=True)
    res["holdout_status"] = "locked"
    if open_holdout:
        if _opened_before(opened):
            res["holdout_status"] = f"refused: opened before ({opened})"
            print(f"REFUSED: {NAME}'s holdout was opened before ({opened}); a second opening would not be new evidence", flush=True)
        elif not bc["ok"]:
            res["holdout_status"] = "refused: build check failed"
            print("REFUSED: the build check failed, so the holdout stays locked and is not recorded as opened", flush=True)
        else:
            _note_opened(opened, now)
            hold = measure(data, start, end, since=hold_start, draws=draws)
            res["holdout"] = hold
            res["verdict"] = v = verdict(hold)
            res["holdout_status"] = "opened"
            print(summary(f"carry_timing HOLDOUT {hold_start.date()}..{end.date()} (opened once; weak evidence, these dates were seen for carry)", hold),
                  flush=True)
            print("bar: " + ", ".join(f"{k} {'yes' if ok else 'no'}" for k, ok in v["conditions"].items()), flush=True)
            print(f"{'PASSES' if v['pass'] else 'FAILS'}: at most a forward paper book, never a live change without the owner's go. "
                  f"DSR {v['dsr']} at {v['dsr_trials']} trials (firm gate {DSR_GATE}: {'met' if v['firm_dsr_gate_met'] else 'not met'})", flush=True)
    reports.mkdir(parents=True, exist_ok=True)
    p = reports / "carry_timing.json"
    p.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    if "holdout" in res:                                    # kept apart, so a later development run cannot overwrite the one opening
        (reports / "carry_timing_holdout.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print(f"written {p}", flush=True)
    return res


def main(argv: Optional[List[str]] = None, load: Callable[[], Dict[str, object]] = cs.load_history) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const="open", default=None, choices=["open", NAME],
                    help="the research queue passes its reading name after it: 'carry_timing holdout carry_timing'")
    a = ap.parse_args(argv)
    run(load, open_holdout=bool(a.open_holdout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
