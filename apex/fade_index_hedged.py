"""Cluster `fade_index_hedged`: the weekend fade held at its stress size, with the net of its US single-stock legs hedged in `xyz:XYZ100`
instead of the whole fade being cut by the 0.10 net builder cap, judged on forward weekends.
Registration: docs/pending/fade_index_hedged.md, written 2026-11-21 before any run (audit draft idea 10, docs/pending/audit_fade_index_hedged.md).

python -m apex.fade_index_hedged run                  build checks on the seen dates (returns and positions only) and the forward counts
python -m apex.fade_index_hedged run --open-holdout   the forward verdict, once, refused before 26 counted weekends (15 traded)
Each run writes reports/fade_index_hedged_<UTC time>.json; the opening is recorded in reports/fade_index_hedged_holdout_opened.txt first.

Why. In stack_core the fade is stress-sized (stack_exec.fade_stress_scale: a 15 % move against every leg costs at most 4 %, x 0.267 at the
fade's one times capital) and then cut by stack_exec.net_caps' 0.10 net builder cap, because its legs lean one way: 69 % of the book is sold
after a rise (HL_EDGE 15). On 2026-11-15 the testnet's fade legs summed to about 0.07 gross, about 7 % of the size scored. The cap exists to
bound market exposure, which a hedge can do too while keeping each leg at size. Nothing so far hedges the fade's net exposure.

The books, from the same legs (hl_xyz.fade_event via fade_forward.weekend, one times capital, then x FADE_STRESS scale):
  capped   stack_core's: net_caps on the stress-sized legs (the whole fade scaled so |net builder exposure| <= 0.10).
  hedged   the rule: US single-stock legs kept at stress size; minus their net held in xyz:XYZ100 over the same window (entry Sunday 20:00,
           exit Monday 04:00 UTC), at XYZ100's fee, slippage by rank (twice on the way in, as every leg) and funding; the other legs
           (indices, commodities, FX, ETFs, non-US shares) keep the 0.10 net cap on their own net, as no index perp hedges them. XYZ100's own
           fade leg, if it has one, is netted with the hedge and pays cost on the net position. A weekend without an XYZ100 price at entry and
           exit is held as the capped book (counted, reported).
  stress   reported: the stress-sized legs with no cap and no hedge.
US single stocks: hl_angles.stock_columns (single stocks, not indices, commodities, FX or ETFs), less venue_calendar's NOT_US_STOCK and
hl_xyz.NIGHT_LOCAL (non-US shares and pre-IPO names). Both lists are readings of the names, unverified, as written where they live.
Control: a random side per leg through the hedged construction, DRAWS draws, seed SEED.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from . import fade_forward as ff
from . import hl_xyz as x
from .hl_angles import stock_columns
from .live.stack_exec import FADE_STRESS_LOSS, NET_XYZ_CAP, fade_stress_scale, net_caps
from .venue_calendar import is_us_stock

NAME = "fade_index_hedged"
SEED = 20261127
HEDGE = "xyz:XYZ100"
OPENED = ff.REPORTS / "fade_index_hedged_holdout_opened.txt"


def us_single(c: str) -> bool:
    return bool(stock_columns([c])) and is_us_stock(c) and c not in x.NIGHT_LOCAL


# ------------------------------------------------------------------------------------------------ positions
def hedge_unit(d: Dict[str, object], s: pd.Timestamp, prep: Dict[str, object], cost_mult: float = 1.0, standard_fee: bool = False) -> Optional[dict]:
    """One long unit of XYZ100 over the fade's window: its return net of funding (u) and its cost per unit (as fade_event costs a leg)."""
    st, C = ff.stamps(s), d["H4"]
    if HEDGE not in C.columns or not (pd.notna(C.at[st["entry"], HEDGE]) and pd.notna(C.at[st["exit"], HEDGE])):
        return None
    H = d["H"]
    fund = float(np.nan_to_num(x._held_funding(H, st["entry"] + 4 * ff.HOUR, st["exit"] + 4 * ff.HOUR).get(HEDGE, 0.0))) if HEDGE in H.columns else 0.0
    fee = float(x.fee_bp(d["growth"], [HEDGE], standard_fee)[HEDGE])
    slip = float(prep["slip"].at[st["fri"], HEDGE]) if HEDGE in prep["slip"].columns else 8.0
    return {"u": float(C.at[st["exit"], HEDGE] / C.at[st["entry"], HEDGE] - 1) - fund, "cost": (fee * 2 + slip * 3) * 1e-4 * cost_mult}


def positions(legs: pd.DataFrame, kind: str, hedge: Optional[dict]) -> Tuple[Dict[str, float], float]:
    """Signed positions as a share of equity for one weekend, "stress", "capped" or "hedged" (see the docstring), and the hedge itself."""
    raw = {c: float(r.side * r.w) for c, r in legs.iterrows()}
    k = fade_stress_scale(raw)
    xs = {c: v * k for c, v in raw.items()}
    if kind == "stress":
        return xs, 0.0
    if kind == "capped" or hedge is None:
        cap = net_caps({}, xs)[2]["xyz"]
        return {c: v * cap for c, v in xs.items()}, 0.0
    us = {c: v for c, v in xs.items() if us_single(c)}
    other = {c: v for c, v in xs.items() if c not in us}
    cap = net_caps({}, other)[2]["xyz"] if other else 1.0
    pos = {**us, **{c: v * cap for c, v in other.items()}}
    h = -sum(us.values())
    pos[HEDGE] = pos.get(HEDGE, 0.0) + h
    return pos, h


def weekend_return(pos: Dict[str, float], legs: pd.DataFrame, hedge: Optional[dict]) -> float:
    """sum over markets of position x u - |position| x cost, with XYZ100's unit from hedge_unit when it is not itself a leg."""
    tot = 0.0
    for c, p in pos.items():
        if c in legs.index:
            u, cost = float(legs.at[c, "u"]), float(legs.at[c, "cost"])
        elif c == HEDGE and hedge is not None:
            u, cost = hedge["u"], hedge["cost"]
        else:
            continue
        tot += p * u - abs(p) * cost
    return tot


def book_fn(kind: str, log: Optional[list] = None) -> ff.WeekendFn:
    def fn(d, s, prep, cost_mult: float = 1.0, standard_fee: bool = False, **kw):
        got = ff.weekend(d, s, prep, delist_exit=True, cost_mult=cost_mult, standard_fee=standard_fee, **kw)
        if got is None:
            return None
        _, trades, legs = got
        h = hedge_unit(d, s, prep, cost_mult, standard_fee) if kind == "hedged" else None
        pos, hedge = positions(legs, kind, h)
        if log is not None:
            log.append({"sunday": str(s.date()), "hedged": h is not None, "gross": round(sum(abs(v) for v in pos.values()), 5),
                        "hedge": round(hedge, 6), "net_after": round(sum(pos.values()), 8),
                        "net_us_after": round(sum(v for c, v in pos.items() if us_single(c)) + hedge, 10) if h is not None else None})
        extra = 2 if (h is not None and abs(hedge) > 0 and HEDGE not in legs.index) else 0       # the hedge's own round trip
        return weekend_return(pos, legs, h), trades + extra
    return fn


def books(d: Dict[str, object], start: pd.Timestamp, end: Optional[pd.Timestamp] = None, draws: int = ff.DRAWS) -> dict:
    log: list = []
    hedged = ff.run_book(d, book_fn("hedged", log), start, end)
    capped = ff.run_book(d, book_fn("capped"), start, end)
    out = {"hedged": ff.score(hedged["weekly"], hedged["traded"]), "capped": ff.score(capped["weekly"], capped["traded"]),
           "stress": ff.score(ff.run_book(d, book_fn("stress"), start, end)["weekly"]),
           "hedged_stale": ff.score(ff.run_book(d, book_fn("hedged"), start, end, stale_info=True)["weekly"]),
           "hedged_double_cost": ff.score(ff.run_book(d, book_fn("hedged"), start, end, cost_mult=2.0)["weekly"]),
           "hedged_standard_fee": ff.score(ff.run_book(d, book_fn("hedged"), start, end, standard_fee=True)["weekly"]),
           "control": ff.control(d, book_fn("hedged"), start, end, seed=SEED, draws=draws)}
    out["positions"] = {"weekends_unhedged": int(sum(1 for r in log if not r["hedged"])),
                        "mean_gross_hedged": round(float(np.mean([r["gross"] for r in log])), 4) if log else None,
                        "max_abs_net_after": round(float(max(abs(r["net_after"]) for r in log)), 4) if log else None}
    return out


def verdict(m: dict) -> dict:
    h, c, p = m["hedged"], m["capped"], f"p{ff.CONTROL_PCT}"
    cond = {"sharpe_above_capped": h["sharpe"] > c["sharpe"], "mean_above_capped": h["mean_weekend"] > c["mean_weekend"],
            "sharpe_above_0.5": h["sharpe"] > ff.HOLD_SHARPE, "worst_weekend_within_stress_loss": h["worst_weekend"] >= -FADE_STRESS_LOSS,
            "stale_above_0": m["hedged_stale"]["sharpe"] > 0, "double_cost_above_0": m["hedged_double_cost"]["sharpe"] > 0,
            f"above_control_{p}": m["control"][p] is not None and h["sharpe"] > m["control"][p],
            f"traded_at_least_{ff.MIN_TRADED}": h["traded"] >= ff.MIN_TRADED}
    return {"conditions": cond, "pass": bool(all(cond.values())), "dsr": h["dsr"], "dsr_trials": h["trials"]}


def build_check(d: Dict[str, object]) -> dict:
    """On the seen dates, returns and positions only: the loop equals weekend_fade; the stress book is weekend_fade times the stress scale;
    on every hedged weekend the US single-stock legs plus the hedge net to zero and the other legs' net is within the cap."""
    a, b = (pd.Timestamp(t) for t in ff.SEEN)
    loop = ff.build_check(d)
    stress = ff.run_book(d, book_fn("stress"), a, b)["weekly"]
    plain = ff.plain_fade(d, a, b, delist_exit=True)
    k = fade_stress_scale({"one": 1.0})                       # the legs' weights sum to one, so the stress scale is the same every weekend
    traded = stress[stress != 0]
    scaled = ff.same_returns(traded, plain.reindex(traded.index) * k, tol=1e-12)
    log: list = []
    ff.run_book(d, book_fn("hedged", log), a, b)
    nets = [abs(r["net_us_after"]) for r in log if r["hedged"]]
    others = [abs(r["net_after"]) for r in log if r["hedged"]]
    return {"loop_equals_weekend_fade": loop, "stress_is_scaled_fade": scaled, "stress_scale": round(k, 6),
            "hedged_weekends_seen": len(nets), "max_net_us_after_hedge": max(nets) if nets else 0.0,
            "max_net_after_hedge": max(others) if others else 0.0,
            "pass": bool(loop["pass"] and scaled["pass"] and (not nets or max(nets) <= 1e-9) and (not others or max(others) <= NET_XYZ_CAP + 1e-9))}


# ------------------------------------------------------------------------------------------------ the run
def load_inputs() -> Dict[str, object]:
    from .hl_xyz import load
    return load()


def run(open_holdout: bool = False, load: Callable[[], Dict[str, object]] = load_inputs, reports: Path = ff.REPORTS, opened: Path = OPENED,
        now: Optional[pd.Timestamp] = None, draws: int = ff.DRAWS) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    d = load()
    rep: dict = {"name": NAME, "registration": "docs/pending/fade_index_hedged.md", "ran": now.isoformat(timespec="seconds"),
                 "forward_from": str(ff.FORWARD_FROM.date()), "hedge": HEDGE}
    rep["build_check"] = bc = build_check(d)
    print(f"{NAME} build check (returns and positions only, seen dates {ff.SEEN[0]}..{ff.SEEN[1]}): {json.dumps(bc)}", flush=True)
    fwd = ff.run_book(d, book_fn("hedged"), ff.FORWARD_FROM)
    rep["forward_counts"] = rd = ff.ready(ff.counts(fwd))
    print(f"{NAME} forward weekends since {ff.FORWARD_FROM.date()} (counts only): {json.dumps(rd)}", flush=True)
    rep["holdout_status"] = "locked"
    if open_holdout:
        why = ff.open_guard(NAME, rd, bc["pass"], opened)
        if why:
            rep["holdout_status"] = why
            print(f"{NAME}: {why}", flush=True)
        else:
            ff.note_opened(NAME, opened, now)
            m = books(d, ff.FORWARD_FROM, draws=draws)
            v = verdict(m)
            rep["forward"], rep["verdict"] = m, v
            rep["holdout_status"] = "opened"
            for k in ("hedged", "capped", "stress", "hedged_stale", "hedged_double_cost", "hedged_standard_fee"):
                print(f"  {k:20s} {ff.fmt(m[k])}", flush=True)
            print(f"  control: {json.dumps(m['control'])}; positions {json.dumps(m['positions'])}", flush=True)
            print(f"{NAME} FORWARD VERDICT: {'PASSES' if v['pass'] else 'FAILS'} {json.dumps(v['conditions'])}; DSR {v['dsr']} at "
                  f"{v['dsr_trials']} trials. A pass earns a written proposal (the hedge in stack_exec, OFF behind a flag); any live change is the owner's.",
                  flush=True)
    rep["report"] = str(ff.write_report(NAME, rep, reports, now))
    return rep


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, choices=[NAME],
                    help="open the forward verdict once; the research queue's 'NAME holdout NAME' passes the name after it")
    run(bool(ap.parse_args(argv).open_holdout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
