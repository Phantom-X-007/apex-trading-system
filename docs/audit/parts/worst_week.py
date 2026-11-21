"""Audit (execution part, 2026-11-21): the worst realistic week for the stack_core book at carry 5x, 3x and 1x.

SYNTHETIC prices and funding (no data/ here); the BOOK is real: the snapshot's state/fund/hl_shadow/hl_core_targets.json (as_of
2026-11-20) and the stack_core runner's last applied bayes_band legs, built through apex.stress_committee.build_book, i.e. the live
net caps, stack_targets and desk/risk.review clipping. The simulator is apex.stress_committee.simulate_shock (with the E01 outage fix):
the PC's 25 %/8 % (testnet limits) or 10 %/3 % (pilot limits) stops via hl_core_exec.check_halt, flatten fills inside the 0.5 % IOC band,
the funding stop, the 25 % drawdown throttle, exchange stops that re-anchor either way, isolated and account liquidation.
Read-only: writes nothing, sends nothing. Run from the repo root:  python docs/audit/parts/worst_week.py
"""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from apex import stress_committee as sc  # noqa: E402

H = 168
EQUITY = 205_000.0                     # the owner's top deployment figure, for the slippage model only


def frames(book, ret_fn, fund_fn):
    coins = sorted(book["weights"])
    return sc._frame(coins, H, ret_fn), sc._frame(coins, H, fund_fn)


def weeks(book):
    w, carry = book["weights"], book["parts"]["carry"]
    side = {c: (1.0 if w[c] > 0 else -1.0) for c in w}
    short = lambda c: carry.get(c, 0.0) < 0          # noqa: E731
    z = lambda c: np.zeros(H)                        # noqa: E731
    out = []
    r, f = frames(book, z, lambda c: np.full(H, side[c] * 0.0005) if sc.kind(c) != "builder" else np.zeros(H))
    out.append(sc.Shock("funding_week", "every crypto leg pays 0.05 %/h for 7 days (half the funding stop), prices flat", r, f, stress=sc.STRESS["normal"]))
    r, f = frames(book, z, lambda c: np.full(H, side[c] * 0.0002) if sc.kind(c) != "builder" else np.zeros(H))
    out.append(sc.Shock("funding_week_02", "every crypto leg pays 0.02 %/h (175 %/yr) for 7 days, prices flat", r, f, stress=sc.STRESS["normal"]))
    r, f = frames(book, lambda c: sc._ramp(0.20 if short(c) else 0.10, H, 24, 96) + sc._ramp(0.10, H, 0, H),
                  lambda c: np.full(H, side[c] * 0.00015) if sc.kind(c) != "builder" else np.zeros(H))
    out.append(sc.Shock("composite_week", "a realistic bad week for a net-short carry book: everything +10 % over the week, carry shorts +20 % "
                        "and longs +10 % more over days 2-4, funding 0.015 %/h against every leg", r, f, stress=sc.STRESS["crash"]))
    r, f = frames(book, lambda c: (sc._ramp(0.30, H, 0, 48) + sc._ramp(-0.12, H, 48, H)) if short(c) else sc._ramp(0.05, H, 0, 48),
                  lambda c: np.r_[np.full(48, 0.0003 * side[c] * (1 if short(c) else 0)), np.zeros(H - 48)])
    out.append(sc.Shock("squeeze_week", "carry shorts +30 % over 2 days (funding 0.03 %/h against them), longs +5 %, then shorts give back 12 %",
                        r, f, stress=sc.STRESS["crash"]))
    big = lambda c: -0.20 if sc.kind(c) == "major" else -0.35   # noqa: E731
    crash = lambda c: sc._ramp(big(c) * 0.4, H, 24, 36) + sc._ramp(big(c) * 0.6, H, 36, H)   # noqa: E731
    r, f = frames(book, crash, lambda c: np.full(H, -0.0001 if sc.kind(c) == "alt" else 0.0))
    out.append(sc.Shock("crash_week", "2022-style: majors -20 %, alts -35 % over the week, 40 % of it in 12 h on day 2; alt funding -0.01 %/h", r, f,
                        stress=sc.STRESS["crash"]))
    rally = lambda c: sc._ramp(0.25 if sc.kind(c) == "major" else 0.40, H, 0, H)   # noqa: E731
    r, f = frames(book, rally, lambda c: np.full(H, 0.0002))
    out.append(sc.Shock("rally_week", "majors +25 %, alts +40 % over the week, funding +0.02 %/h (longs pay)", r, f, stress=sc.STRESS["normal"]))
    up = np.ones(H, bool)
    up[30:34] = False
    pc = np.ones(H, bool)
    pc[34:46] = False
    r, f = frames(book, crash, lambda c: np.full(H, -0.0001 if sc.kind(c) == "alt" else 0.0))
    out.append(sc.Shock("crash_outage_week", "crash_week with the exchange down 4 h inside the 12 h drop, then the PC off 12 h", r, f, up=up, pc=pc,
                        stress=sc.STRESS["reopen"]))
    return out


def main():
    inp = sc.book_inputs(Path("."))
    inp = {**inp, "throttle": 1.0}
    specs = sc.books()
    runs = [("testnet limits", replace(specs["testnet"], mult=m, equity=EQUITY), m) for m in (5.0, 3.0, 1.0)]
    runs += [("pilot limits", replace(specs["mainnet"], mult=m, equity=EQUITY), m) for m in (3.0, 1.0)]
    rows = []
    for label, spec, m in runs:
        book = sc.build_book(spec, inp, with_fade=False)
        summ = sc.summarize_book(book, spec, inp["modes"])
        for shock in weeks(book):
            for exch in (False, True):
                r = sc.simulate_shock(book, spec, shock, sc.Liquidity(), exch=exch, modes=inp["modes"])
                rows.append({"limits": label, "carry": m, "gross": summ["gross"], "net": summ["net"], "week": shock.name, "exch_stops": exch,
                             "loss": r["loss"], "worst": r["worst"], "pc_stop": (r["pc_stop"] or {}).get("why"), "flatten_left": r["flatten_left"],
                             "funding_stops": r["funding_stops"], "exch_fired": r["exch_stops"], "unfilled": r["stops_unfilled"],
                             "liquidated": r["account_liquidated"], "throttle_end": r["throttle_end"]})
    print(json.dumps(rows, indent=0))


if __name__ == "__main__":
    main()
