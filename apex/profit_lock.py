"""A profit lock on stack_combo, scored on paper only: three registered variants beside the stack's own paper book.

The owner, 2026-11-17: "+$800 to -$150 ... surely something should have closed them in profit". No stack has ever had a take-profit, and none
gets one here. This module answers on paper whether one would have helped. It reads stack_combo's paper book (state/hl_core_exec/stack_combo:
paper_venue.json, paper_spot.json, last_watch.json) after each hourly pass and writes only its own files. It holds no venue, no order, no key
and no network read, takes no lock, and nothing a stack reads is written by it, so every stack decides exactly as it did without it
(tests/test_profit_lock.py runs the same passes with and without it and compares the stack's files byte for byte).

The rule, fixed before any hour of it was scored (registered 2026-11-17, first scored day START):
  the day's gain  stack_combo's paper equity over its equity at the first mark of the UTC day, less one (the stack's own day stop measures
                  its day from the same point). The peak is the highest gain seen at any mark of the day so far.
  the condition   the peak has reached the variant's level AND the gain is now at or under FALL_BACK (half) of the peak.
  combo_lock_40      level +0.40 % of equity: flat for the rest of the UTC day
  combo_lock_25      level +0.25 %: flat for the rest of the UTC day
  combo_ratchet_40   level +0.40 %: the book at 50 % for the rest of the UTC day; one cut a day, never flat
Each variant is back at the full book at the first mark of the next UTC day. It decides on a mark and trades at that mark, so nothing is
decided on a price it could not have had. Marks are the paper stack's own (hourly, mainnet mids, funding charged), so a fall between two
marks is seen at the second one, as the paper stack would see it.

Scoring. Between two marks a variant earns its scale (1, 0.5 or 0) times stack_combo's paper return, which carries the stack's price moves,
funding and its own trading costs. Changing scale trades that share of the whole book at the mark and pays what the paper stack pays for
the same orders: PERP_COST_BP on every perp leg's notional (desk.execution.PaperVenue) and SPOT_COST_BP on the HYPE spot (hl_core_exec.PaperSpot).
A lock that goes flat and returns next day therefore pays for the whole book twice: at about 2x gross that is roughly 0.26 % of equity plus
the hedge's spot, which is the hurdle the rule has to clear and the reason it is tested before anything trades it.

Record: one net return per finished UTC day per variant in state/fund/hl_shadow/<variant>_daily.parquet (a stored day is never rewritten),
stack_combo's own paper day beside them in state/fund/profit_lock/stack_combo_daily.parquet as what each variant must beat, and the verdicts
in state/fund/hl_shadow/profit_lock_summary.json. Verdict, as the 12-week builder books (xyz_shadow.verdict): FAILED at any time on a 10 %
drawdown; at 12 weeks CANDIDATE with a net gain, Sharpe above 0.5 and Sharpe above stack_combo's paper book over the same days, else FAILED.
CANDIDATE changes nothing by itself: a profit lock in any stack is a new registration and the owner's decision.

    python -m apex.profit_lock        the table, read only. The hourly tick calls tick() after stack_combo's paper pass.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

from .backtest.metrics import sharpe
from .forward_bars import gate as forward_gate

START = pd.Timestamp("2026-11-18")             # no day before this one is stored. Registered in HL_EDGE on 2026-11-18, before the hourly hook was loaded; a book first marked later scores from the next whole UTC day
BASE = Path("state/hl_core_exec/stack_combo")  # stack_exec.STATE_COMBO, read only (a test holds the two equal)
SHADOW = Path("state/fund/hl_shadow")          # where every forward book's daily record is kept
STATE = Path("state/fund/profit_lock")
SUMMARY = "profit_lock_summary.json"
HELD = "stack_combo_daily.parquet"             # stack_combo's paper day over the same marks: what a variant must beat
HEDGE_COIN = "HYPE"
PERP_COST_BP = 6.5                             # PaperVenue's default (TAKER_BP 4.5 + SLIP_BP 2.0), which the paper stacks trade at
SPOT_COST_BP = 9.0                             # PaperSpot's default
FALL_BACK = 0.5                                # "falls back to half of the day's peak gain"
# name: (the day's gain that arms the lock, the scale held for the rest of the UTC day once it has fallen back). Three, and no more.
VARIANTS: Dict[str, Tuple[float, float]] = {"combo_lock_40": (0.0040, 0.0), "combo_lock_25": (0.0025, 0.0), "combo_ratchet_40": (0.0040, 0.5)}
BOOKS = tuple(VARIANTS)
WEEKS, MAX_DD, MIN_SHARPE = 12, 0.10, 0.5      # xyz_shadow's 12-week rule
TRANSFER = 0.10                                # hl_scoreboard.TRANSFER, kept equal; since HL_EDGE 95 no move is dropped for its size alone
RESET_EVENTS = ("reset", "transfer", "deposit", "withdrawal", "refund")      # hl_scoreboard.RESET_EVENTS, kept equal (a test holds them so)
# HL_EDGE 95 (FOUNDRY audit 2026-11-18): a move between two marks is read as a reset of the paper book only when stack_combo's own journal
# (BASE/journal.jsonl) has an explicit reset or transfer line between them (hl_scoreboard.RESET_EVENTS). Until then any move over 10 % was read
# as a reset, so a real 10 %+ loss in one hour would have vanished from every variant and from the book they must beat. A large move with no such
# line is a return, and is named in the events.


def _load(path: Path) -> dict:
    """{} for a file that is not there or cannot be read as JSON: the caller says what it is waiting for."""
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _save(path: Path, d: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
    tmp.replace(path)


def read_mark(base: Path = BASE) -> Tuple[Optional[dict], str]:
    """stack_combo's paper book as its last pass left it: (mark, "") or (None, why not). Reads three files and writes nothing.
    equity is hl_core_exec._equity's: the perp venue's marked equity plus the HYPE spot at the same price plus the spot's cash.
    turn is what the paper stack would pay to trade the whole book once at these prices, as a share of equity."""
    base = Path(base)
    watch = _load(base / "last_watch.json")
    venue = _load(base / "paper_venue.json")
    if not watch.get("ran") or "equity" not in venue:
        return None, "stack_combo's paper book has not run yet"
    spot = _load(base / "paper_spot.json")
    if _load(base / "last_watch.json").get("ran") != watch["ran"]:       # a pass wrote between the reads (the fast watch): the next hour reads it whole
        return None, "stack_combo's paper book was being written"
    px, qty = venue.get("px") or {}, venue.get("qty") or {}
    hype, held = float(px.get(HEDGE_COIN) or 0.0), float(spot.get("qty") or 0.0)
    if held and not hype:
        return None, "no HYPE price in the paper book to value its spot"
    equity = float(venue["equity"]) + held * hype + float(spot.get("cash") or 0.0)
    if not equity > 0:
        return None, f"paper equity {equity:.2f} is not positive"
    perps = sum(abs(float(q)) * float(px.get(c) or 0.0) for c, q in qty.items())
    turn = (perps * PERP_COST_BP + abs(held) * hype * SPOT_COST_BP) * 1e-4 / equity
    t = pd.Timestamp(watch["ran"])
    t = t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t        # the runners write naive UTC; an offset is taken off, not trusted
    return {"t": t, "equity": equity, "turn": turn, "gross": (perps + abs(held) * hype) / equity}, ""


def reset_between(base: Path, t0: pd.Timestamp, t1: pd.Timestamp) -> bool:
    """True when stack_combo's journal has an explicit reset or transfer line in (t0, t1]. Reads only."""
    p = Path(base) / "journal.jsonl"
    if not p.exists():
        return False
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            j = json.loads(line)
            if j.get("ran") and (str(j.get("event") or "").lower() in RESET_EVENTS or j.get("reset") or j.get("transfer")):
                at = pd.Timestamp(j["ran"])
                at = at.tz_convert("UTC").tz_localize(None) if at.tzinfo is not None else at
                if t0 < at <= t1:
                    return True
        except (ValueError, TypeError, AttributeError):
            continue
    return False


def scored(day: str, st: dict) -> bool:
    """A day is scored, and the lock decides on it, from the first whole UTC day after the trial's first mark and never before START."""
    return pd.Timestamp(day) >= pd.Timestamp(st["start"])


def append_days(path: Path, new: pd.Series) -> pd.Series:
    """As xyz_shadow.append_days: a stored day stays as stored, only later days are added."""
    path = Path(path)
    if path.exists():
        old = pd.read_parquet(path)["net"]
        new = pd.concat([old, new[new.index > old.index.max()]]) if len(old) else new
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    new.to_frame("net").to_parquet(tmp)
    tmp.replace(path)
    return new


def verdict(daily: pd.Series, now: pd.Timestamp, held: Optional[pd.Series] = None, start: pd.Timestamp = START) -> dict:
    """xyz_shadow.verdict at 12 weeks and a 10 % drawdown (a test holds the two equal): FAILED at any time on the drawdown; at 12 weeks
    CANDIDATE with a net gain, Sharpe above 0.5 and Sharpe above held (stack_combo's own paper book over the same days), else FAILED."""
    weeks = max(int((now - start) / pd.Timedelta(days=7)), 0)
    if not len(daily):
        return {"weeks": weeks, "total_return": 0.0, "max_dd": 0.0, "worst_day": 0.0, "verdict": "COLLECTING"}
    eq = (1 + daily).cumprod()
    dd, total = float((1 - eq / eq.cummax().clip(lower=1.0)).max()), float(eq.iloc[-1] - 1)
    v = "COLLECTING"
    if dd >= MAX_DD:
        v = "FAILED"
    elif weeks >= WEEKS:
        sr = sharpe(daily, 365)
        beat = held is None or sr > sharpe(held, 365)
        v = "CANDIDATE" if total > 0 and sr > MIN_SHARPE and beat else "FAILED"
    out = {"weeks": weeks, "total_return": round(total, 5), "max_dd": round(dd, 5), "worst_day": round(float(daily.min()), 5), "verdict": v}
    return forward_gate(out, daily, lambda w: daily[daily.index < start + pd.Timedelta(weeks=w)])   # audit S07: apex/forward_bars.py


def _close_day(st: dict) -> Dict[str, float]:
    """Each book's net return for the day that has ended, from its level at the day's last mark over its level at the day before's."""
    out = {}
    for name, b in [("held", st["held"])] + list(st["variants"].items()):
        out[name] = b["level"] / b["day_open"] - 1
        b["day_open"] = b["level"]
    return out


def step(base: Path = BASE, state: Path = STATE, shadow: Path = SHADOW, start: pd.Timestamp = START) -> dict:
    """One look at stack_combo's paper book. A mark already seen changes nothing, so a second call in the hour, or a retry, is safe.
    The first mark ever only anchors the trial: its UTC day is never scored, as only part of it was seen."""
    state, shadow = Path(state), Path(shadow)
    m, why = read_mark(base)
    if m is None:
        return {"status": "waiting", "reason": why}
    saved = state / "state.json"
    st = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else {}     # a damaged file raises: starting again would move the trial's start
    t, eq = m["t"], m["equity"]
    if not st:
        first = max(pd.Timestamp(start), t.floor("D") + pd.Timedelta(days=1))
        st = {"mark": {"t": t.isoformat(), "equity": eq}, "start": str(first.date()), "day": str(t.date()), "day_start": eq, "peak": 0.0,
              "held": {"level": 1.0, "day_open": 1.0},
              "variants": {n: {"scale": 1.0, "level": 1.0, "day_open": 1.0, "locked": None, "locks": 0, "costs": 0.0} for n in VARIANTS}}
        _save(saved, st)
        return {"status": "anchored", "mark": t.isoformat(), "first_scored_day": st["start"]}
    if t <= pd.Timestamp(st["mark"]["t"]):
        return {"status": "no_new_mark", "mark": st["mark"]["t"]}
    r = eq / float(st["mark"]["equity"]) - 1
    events: List[str] = []
    if reset_between(base, pd.Timestamp(st["mark"]["t"]), t):   # the runner says the paper book was reset or re-funded: not a return
        events.append(f"paper equity moved {r:+.1%} in one mark at a reset recorded in the journal: read as a reset, not a return")
        st["day_start"] = float(st["day_start"]) * (1 + r)
        r = 0.0
    elif abs(r) > TRANSFER:
        events.append(f"paper equity moved {r:+.1%} in one mark with no reset recorded in the journal: kept as a return")
    day, new_day = str(t.date()), str(t.date()) != st["day"]
    if new_day:
        ended, nets = st["day"], _close_day(st)
        if scored(ended, st):                               # stored before the state is saved: a retry finds the day stored and adds nothing
            idx = pd.DatetimeIndex([pd.Timestamp(ended)])
            append_days(state / HELD, pd.Series([nets["held"]], index=idx, dtype=float))
            for n in VARIANTS:
                append_days(shadow / f"{n}_daily.parquet", pd.Series([nets[n]], index=idx, dtype=float))
            events.append(f"stored {ended}")
        st["day"], st["day_start"], st["peak"] = day, eq, 0.0
    gain = eq / float(st["day_start"]) - 1
    st["peak"] = max(float(st["peak"]), gain)
    live = scored(day, st)
    st["held"]["level"] *= 1 + r
    line = {"t": t.isoformat(), "equity": round(eq, 2), "r": r, "gain": gain, "peak": st["peak"], "turn": m["turn"], "gross": m["gross"], "books": {}}
    for n, (arm, to) in VARIANTS.items():
        v = st["variants"][n]
        v["level"] *= 1 + v["scale"] * r                    # the mark's return at the scale held into it
        want = v["scale"]
        if new_day:                                         # "for the rest of the UTC day": the full book again at the day's first mark
            want, v["locked"] = 1.0, None
        if live and v["locked"] is None and st["peak"] >= arm and gain <= FALL_BACK * st["peak"]:
            want, v["locked"] = to, t.isoformat()
            v["locks"] += 1
            events.append(f"{n}: gain {gain:+.2%} is at or under half the day's peak {st['peak']:+.2%}, book to {to:.0%}")
        cost = abs(want - v["scale"]) * m["turn"]           # that share of the whole book traded at this mark, at the paper stack's costs
        v["level"] *= 1 - cost
        v["costs"] += cost
        v["scale"] = want
        line["books"][n] = {"scale": want, "level": v["level"], "cost": cost}
    st["mark"] = {"t": t.isoformat(), "equity": eq}
    _save(saved, st)
    if events:
        line["events"] = events
    with open(state / "journal.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")
    return {"status": "scored" if live else "before_start", "mark": t.isoformat(), "gain": round(gain, 5), "peak": round(st["peak"], 5),
            "scales": {n: st["variants"][n]["scale"] for n in VARIANTS}, "events": events}


def _daily(path: Path) -> pd.Series:
    return pd.read_parquet(path)["net"] if Path(path).exists() else pd.Series(dtype=float)


def summarize(now: pd.Timestamp, state: Path = STATE, shadow: Path = SHADOW) -> dict:
    """The verdicts from the stored days, in xyz_summary.json's shape (ran, start, capital, one entry per book), so the scoreboard and the
    app read it as they read the builder books."""
    state, shadow = Path(state), Path(shadow)
    st = _load(state / "state.json")
    if not st:
        return {}
    start, held = pd.Timestamp(st["start"]), _daily(state / HELD)
    held_total = float((1 + held).prod() - 1) if len(held) else 0.0
    out: dict = {"ran": now.isoformat(timespec="seconds"), "start": st["start"], "capital": 0, "rules": "docs/HL_EDGE.md, the profit lock on stack_combo",
                 "mark": st["mark"]["t"], "day": st["day"], "day_peak": round(float(st["peak"]), 5),
                 "held": {"book": "stack_combo paper", "days": int(len(held)), "total_return": round(held_total, 5), "sharpe": round(sharpe(held, 365), 2) if len(held) else 0.0}}
    for n, (arm, to) in VARIANTS.items():
        d, v = _daily(shadow / f"{n}_daily.parquet"), st["variants"][n]
        out[n] = {**verdict(d, now, held if len(held) else None, start), "verdict_weeks": WEEKS, "days": int(len(d)), "sharpe": round(sharpe(d, 365), 2) if len(d) else 0.0,
                  "against_held": round(float((1 + d).prod() - 1) - held_total, 5) if len(d) else 0.0, "arm": arm, "to": to, "locks": int(v["locks"]),
                  "costs_paid": round(float(v["costs"]), 5), "scale_now": v["scale"], "locked_at": v["locked"]}
    _save(shadow / SUMMARY, out)
    return out


def tick(now: Optional[pd.Timestamp] = None, base: Path = BASE, state: Path = STATE, shadow: Path = SHADOW) -> dict:
    """The hour's call, after stack_combo's paper pass: one step, then the verdicts when a mark was new."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    out = step(base, state, shadow)
    if out["status"] in ("anchored", "scored", "before_start"):
        s = summarize(now, state, shadow)
        out["verdicts"] = {n: s[n]["verdict"] for n in VARIANTS}
    return out


def lines(shadow: Path = SHADOW) -> List[str]:
    s = _load(Path(shadow) / SUMMARY)
    if not s:
        return ["Profit lock on stack_combo: not started"]
    h = s["held"]
    out = [f"Profit lock on stack_combo, paper only, scored from {s['start']} (last mark {s['mark']}); stack_combo's own paper book {h['total_return']:+.2%} over {h['days']} days",
           f"{'Book':18s} {'Days':>5s} {'Return':>9s} {'Against':>9s} {'Max DD':>8s} {'Locks':>6s} {'Costs':>7s}  {'Now':>5s}  Verdict"]
    for n in BOOKS:
        v = s[n]
        out.append(f"{n:18s} {v['days']:5d} {v['total_return']:+9.2%} {v['against_held']:+9.2%} {v['max_dd']:8.2%} {v['locks']:6d} {v['costs_paid']:7.2%}  {v['scale_now']:5.0%}  {v['verdict']}")
    out.append("No orders, no capital. A lock that goes flat pays for the whole book twice; a result under about 12 weeks says almost nothing.")
    return out


if __name__ == "__main__":
    print("\n".join(lines()))
