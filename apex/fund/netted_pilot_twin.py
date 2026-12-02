"""netted_pilot_twin: a forward paper twin of the netted carry+unlock book at the mainnet pilot's exact caps.

Why (Reality Check 2026-11-22, Point 3):
  `pilot_twin` runs `stack_core` (carry 3x + bayes_band + weekend fade, no HYPE hedge) at the pilot's caps (2x gross, 5 % per coin,
  10 % DD / 3 % day stops). Meanwhile `full_stack_b` / `full_stack_n` (carry + unlock_blend netted) runs at higher gross/caps, so no
  like-for-like forward record existed comparing `stack_core` vs netted carry+unlock at the exact same pilot risk envelope.

What it runs (PAPER ONLY — OFF by default until `python -m apex.fund.paper_ideas enable netted_pilot_twin`):
  - Exact same `TwinVenue`, `mainnet.MAX_GROSS` (2x), `mainnet.MAX_COIN` (5 %), `mainnet.MAX_TURNOVER` (4x), `mainnet.MAINNET_CORE_CARRY_MULT`
    (3x behind this twin's own drawdown throttle), no HYPE hedge, `bayes_band` at `CORE_BAND_WEIGHT`, and the pilot's 10 % / 3 % stops.
  - Only the targets file differs: reads `state/fund/hl_shadow/stack_b_targets.json` (carry + unlock_blend netted, written by
    `hl_shadow.score_blend`), falling back to `state/fund/hl_shadow/full_stack_n_targets.json` if `stack_b_targets.json` is absent.
  - Isolated state in `state/hl_core_exec/netted_pilot_twin` and `state/fund/paper_ideas/netted_pilot_twin_*`; never touches `pilot_twin`,
    `state/mainnet`, keys, or live orders.
  - Base equity (W53 truth fix): daily closes are measured against `pilot_twin.resolve_initial_equity` (persisted start equity, else the
    earliest mark when cap_usd moved after the start), never today's cap_usd. Repair: `python -m apex.fund.pilot_twin --recompute-daily
    --book netted_pilot_twin [--write]`.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from ..desk.execution import NOT_OPENABLE
from ..live import hl_core_exec as hx
from ..live import mainnet as mn
from ..live import stack_exec as se
from . import paper_ideas as pi
from . import pilot_twin as pt

NAME = "netted_pilot_twin"
STATE = Path("state/hl_core_exec/netted_pilot_twin")
TARGETS_PRIMARY = Path("state/fund/hl_shadow/stack_b_targets.json")
TARGETS_FALLBACK = se.TARGETS_N
COMPARE_BOOK = pt.STATE                                    # marks pilot_twin beside it for apples-to-apples paired diff
READ_WEEKS = pt.READ_WEEKS


def targets_path(primary: Path = TARGETS_PRIMARY, fallback: Path = TARGETS_FALLBACK) -> Path:
    """Use full_stack_b's netted carry+unlock_blend targets when present, else full_stack_n's netted targets."""
    p = Path(primary)
    return p if p.exists() else Path(fallback)


def netted_twin_kwargs(cfg: dict, state: Path = STATE, targets: Optional[Path] = None) -> dict:
    """pilot_twin's exact mainnet pilot kwargs (3x carry, 2x gross, 5 % coin cap, no hedge), swapped onto netted carry+unlock targets."""
    kw = pt.twin_kwargs(cfg, state=state)
    kw["targets_path"] = Path(targets) if targets is not None else targets_path()
    return kw


def release_trip(venue: pt.TwinVenue, state: Path, ideas: Path, now: pd.Timestamp) -> Optional[dict]:
    """Same 24h post-trip reset rule as pilot_twin, isolated to netted_pilot_twin_trips.jsonl."""
    trips = pt._lines(Path(ideas) / f"{NAME}_trips.jsonl")
    open_ = [t for t in trips if "at" in t and not any(r.get("cleared_trip") == t["at"] for r in trips)]
    if not open_ or now - pd.Timestamp(open_[-1]["at"]) < pd.Timedelta(hours=pt.TRIP_HOLD_H):
        return None
    st = hx._load(Path(state) / "risk.json")
    if not st.get("tripped"):
        return None
    eq = venue.account()[0]
    hx._save(Path(state) / "risk.json", {"peak": eq, "day": str(now.date()), "day_start": eq, "real": {}})
    rec = {"cleared_trip": open_[-1]["at"], "cleared_at": now.isoformat(), "equity": round(eq, 2), "why": st["tripped"]}
    pt._append(Path(ideas) / f"{NAME}_trips.jsonl", rec)
    return rec


def tick(now: Optional[pd.Timestamp] = None, ideas: Path = pi.STATE, state: Path = STATE, cfg: Optional[dict] = None,
         make: Optional[Callable[[Path, pd.Timestamp, dict], pt.TwinVenue]] = None,
         other: Path = COMPARE_BOOK, targets: Optional[Path] = None) -> dict:
    """One hourly pass, if switched on (`ENABLED_netted_pilot_twin`). Paper only, isolated lock, zero live side effects."""
    now = now or pi._now()
    if not pi.enabled(NAME, ideas):
        return {"status": "off"}
    start = pi.start_record(NAME, ideas, read_weeks=READ_WEEKS, decide_weeks=None)
    first = pd.Timestamp(start["first_day"])
    if now < first:
        return {"status": "waiting", "first_day": start["first_day"]}
    cfg = cfg or mn.config()
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    tp = Path(targets) if targets is not None else targets_path()
    if not tp.exists():
        return {**start, "status": "waiting", "why": f"netted targets missing ({tp})"}
    start = pt.persist_initial_equity(ideas, NAME, start, pt._lines(Path(ideas) / f"{NAME}_marks.jsonl"), cfg["cap_usd"])   # once; never moved
    with se.state_lock(wait_s=pt.LOCK_WAIT_S, path=state / ".lock"):
        venue = (make or pt.build)(state, now, cfg)
        released = release_trip(venue, state, ideas, now)
        rec = se.run(state=state, now=now, built=(venue, mn.NoSpot(state)), **netted_twin_kwargs(cfg, state, targets=tp))
        eq, qty, mids = venue.real_equity(), dict(venue.s["qty"]), venue.mids()
    shape = pt.book_shape(qty, mids, min(eq, venue.cap), venue.cap)
    fills = [f for f in rec.get("fills") or [] if isinstance(f, dict)]
    traded = sum(abs(float(f.get("filled_qty") or 0.0)) * float(f.get("avg_px") or 0.0) for f in fills if f.get("ok"))
    skipped = rec.get("skipped") or {}
    st = hx._load(state / "risk.json")
    mark = {"at": now.isoformat(), "equity": round(eq, 2), "status": rec.get("status"), "targets": tp.name, **shape,
            "turnover": round(traded / max(min(eq, venue.cap), 1e-9), 4),
            "under_min": sum(1 for v in skipped.values() if "minimum" in str(v)),
            "not_openable": sum(1 for v in skipped.values() if str(v).startswith((NOT_OPENABLE, "not listed"))),
            "carry_note": next((n for n in rec.get("notes") or [] if str(n).startswith("carry at")), None),
            "tripped": st.get("tripped"),
            "stack_core_paper": pt.mark_other(other, mids)}
    pt._append(Path(ideas) / f"{NAME}_marks.jsonl", mark)
    trips = pt._lines(Path(ideas) / f"{NAME}_trips.jsonl")
    if st.get("tripped") and not any("at" in t and not any(r.get("cleared_trip") == t["at"] for r in trips) for t in trips):
        pt._append(Path(ideas) / f"{NAME}_trips.jsonl", {"at": now.isoformat(), "why": st["tripped"], "equity": round(eq, 2)})
        trips = pt._lines(Path(ideas) / f"{NAME}_trips.jsonl")
    marks = pt._lines(Path(ideas) / f"{NAME}_marks.jsonl")
    days = pt.daily_closes(marks, first, pt.resolve_initial_equity(marks, start, cfg["cap_usd"]), now)   # the book's own base, never today's cap
    stored = pi._store(ideas, NAME, days)
    return {**start, **pt.summarise(stored, marks, trips, first, now), "status": rec.get("status"), "released": released,
            "targets": tp.name, "gross": shape["gross"], "net": shape["net"], "legs_at_cap": shape["legs_at_cap"], "legs": shape["legs"]}


if __name__ == "__main__":
    import sys

    argv = sys.argv[1:]
    if "--recompute-daily" in argv:                          # the repair lives in pilot_twin; this book is the default here
        raise SystemExit(pt.main(argv if "--book" in argv else argv + ["--book", NAME]))
    print(json.dumps(tick(), indent=1, default=str))
