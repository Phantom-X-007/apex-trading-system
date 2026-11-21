"""Forward paper scores for clusters 254 to 260 (cross-asset spreads, gated same-asset gaps, and the twins on the recorded order book: docs/HL_EDGE.md
sections 72, 74 and 75), run whatever their backtests showed.
No capital and no orders. Reads the builder-market bars that xyz_shadow keeps current, so it runs after that step in the hourly tick.

Writes state/fund/statarb_shadow/: one daily parquet per book (a scored day is never rewritten) and summary.json with each book's verdict,
the backtest it started with, every spread's z-score now, and what each book holds now.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd

from .. import forward_bars
from .. import hl_xyz as x
from .. import statarb as sa

START = pd.Timestamp("2026-11-16")      # registered on this day, before any forward bar was read
STATE = Path("state/fund/statarb_shadow")
WEEKS, MAX_DD, MIN_SHARPE = 12, 0.10, 0.5
RUN_EVERY_H = 4
BACKTEST = Path("reports/statarb_254.json")


def verdict(daily: pd.Series, now: pd.Timestamp, start: pd.Timestamp = START) -> dict:
    """FAILED at any time on a 10 % drawdown; at 12 weeks CANDIDATE with a net gain and Sharpe above 0.5, otherwise FAILED."""
    weeks = max(int((now - start) / pd.Timedelta(days=7)), 0)
    if not len(daily):
        return {"weeks": weeks, "verdict_weeks": WEEKS, "total_return": 0.0, "max_dd": 0.0, "worst_day": 0.0, "days": 0, "verdict": "COLLECTING"}
    eq = (1 + daily).cumprod()
    dd, total = float((1 - eq / eq.cummax().clip(lower=1.0)).max()), float(eq.iloc[-1] - 1)
    sr = float(daily.mean() / daily.std() * np.sqrt(365)) if daily.std() > 0 else 0.0
    v = "COLLECTING"
    if dd >= MAX_DD:
        v = "FAILED"
    elif weeks >= WEEKS:
        v = "CANDIDATE" if total > 0 and sr > MIN_SHARPE else "FAILED"
    out = {"weeks": weeks, "verdict_weeks": WEEKS, "total_return": round(total, 5), "max_dd": round(dd, 5), "worst_day": round(float(daily.min()), 5),
           "sharpe": round(sr, 2), "days": int(len(daily)), "verdict": v}
    return forward_bars.gate(out, daily, lambda w: daily[daily.index < start + pd.Timedelta(weeks=w)])   # audit S07: apex/forward_bars.py


def append_days(path: Path, new: pd.Series) -> pd.Series:
    path = Path(path)
    if path.exists():
        old = pd.read_parquet(path)["net"]
        new = pd.concat([old, new[new.index > old.index.max()]]) if len(old) else new
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    new.to_frame("net").to_parquet(tmp)
    tmp.replace(path)
    return new


def complete_until(root: Path = x.ROOT) -> Optional[pd.Timestamp]:
    """HL_EDGE 95: xyz_shadow.complete_until. Until 2026-11-18 a day was scored once the clock passed midnight, whether or not its bars were in."""
    from .xyz_shadow import complete_until as cu
    return cu(root)


def book_complete_until(bs: dict) -> Optional[pd.Timestamp]:
    """A tape book books a trade on its close day, so a day is complete only when every decision before the next midnight has been taken: the
    first day not complete is the day of last_t (the next decision not yet taken). A trade closing 23:50-24:00 is then kept on its own day
    instead of being dropped by an append that ran before it closed (HL_EDGE 95)."""
    lt = (bs or {}).get("last_t")
    return pd.Timestamp(int(lt), unit="ms").floor("D") if lt is not None else None


def holding(trace: list) -> list:
    """Spreads still open at the last bar, from the run's own entries and exits."""
    open_: Dict[str, dict] = {}
    for e in trace:
        if e["event"] == "enter":
            open_[e["spread"]] = {"spread": e["spread"], "since": str(e["t"]), "side": "long a, short b" if e["side"] > 0 else "short a, long b",
                                  "z_at_entry": round(float(e["z"]), 2), "beta": round(float(e["beta"]), 3)}
        else:
            open_.pop(e["spread"], None)
    return list(open_.values())


TAPE_BOOKS = ("twin_tape", "twin_maker", "twin_tight")       # section 75: the twins on the recorded order book
TAPE_STATE = "tape_books.json"


def tape_books(d: Dict[str, object], now: pd.Timestamp, state: Path, out: dict, start: pd.Timestamp = START,
               until: Optional[pd.Timestamp] = None) -> None:
    """Carries each tape book's open positions and last decision in tape_books.json, so a tick reads only the hours since the last one."""
    from .. import twin_tape as tt
    p = Path(state) / TAPE_STATE
    st = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    t0 = int(start.value // 1_000_000)
    t1 = int((now.floor("h") - pd.Timedelta(minutes=10)).value // 1_000_000)        # leaves room for a 5-minute resting order to finish
    begin = min((st.get(b) or {}).get("last_t") or t0 for b in TAPE_BOOKS)
    if t1 > begin:
        M = tt.load_markets(pd.Timestamp(begin, unit="ms") - pd.Timedelta(hours=1), now.floor("h"))
        base, F = tt.baselines(d["H4"]), tt.funding_rates(d["H"])
        growth = {c: bool(d["growth"].get(c, True)) for c in tt.COINS}
        for b in TAPE_BOOKS:
            try:
                bk = tt.Book(b, growth, st.get(b))
                bk.run(M, base, F, t0, t1)
                st[b] = bk.state
            except Exception as e:
                out.setdefault("book_errors", {})[b] = f"{type(e).__name__}: {str(e)[:160]}"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, default=float), encoding="utf-8")
        tmp.replace(p)
    for b in TAPE_BOOKS:
        bs = st.get(b) or {"trades": [], "open": {}}
        done_to = book_complete_until(bs)
        cut = min(now.floor("D"), until, done_to) if until is not None and done_to is not None else None    # no complete bars or no decisions: wait
        last_day = cut - pd.Timedelta(days=1) if cut is not None else start - pd.Timedelta(days=1)
        path = Path(state) / f"{b}_daily.parquet"
        if last_day >= start:
            r = tt.daily(bs["trades"], start, last_day)
            kept = append_days(path, r)
        else:                                              # nothing new may be scored: the verdict reads what is stored
            kept = pd.read_parquet(path)["net"] if path.exists() else pd.Series(dtype=float)
        out["books"][b] = {**verdict(kept, now, start), "trades": len(bs["trades"])}
        out["holding"][b] = [{"spread": k.replace("xyz:", "").replace("|", "/"), "since": str(pd.Timestamp(v["t"], unit="ms")),
                              "side": "short a, long b" if v["sign"] > 0 else "long a, short b", "gap_at_entry": round(v["gap"] * 100, 2)}
                             for k, v in (bs.get("open") or {}).items()]


def due(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    if not (Path(x.ROOT) / x.COMPLETE).exists():
        return False
    p = Path(state) / "summary.json"
    if not p.exists():
        return True
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    try:
        return now - pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["ran"]) >= pd.Timedelta(hours=RUN_EVERY_H)
    except (ValueError, KeyError):
        return True


def score(d: Dict[str, object], now: pd.Timestamp, state: Path = STATE, start: pd.Timestamp = START, root: Path = x.ROOT) -> dict:
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    prep = sa.prepare(d)
    until = complete_until(root)
    from .xyz_shadow import bars_complete_until
    bars = bars_complete_until(d)                          # lane F, F-1: and the day's last 4-hour bar is on disk for every leg
    until = min(until, bars) if until is not None and bars is not None and not d.get("unreadable") else None
    cut = min(now.floor("D"), until) if until is not None else None
    out: dict = {"ran": now.isoformat(timespec="seconds"), "start": str(start.date()), "capital": 0, "rules": "docs/HL_EDGE.md section 72", "books": {}, "holding": {},
                 "bars_complete_until": str(until.date()) if until is not None else None}
    books = {"xa_pairs": None, "xa_pairs_gated": None, "twin_gated": sa.twin_gated, "lever_gated": sa.lever_gated}     # sections 72 and 74
    for book, fn in books.items():
        try:                                               # one book's fault must not cost the others a day of their record
            tr: list = []
            r = sa.run(prep, gated=book == "xa_pairs_gated", trace=tr)[0] if fn is None else fn(d)[0]
            r = r[(r.index >= start) & (r.index < cut)] if cut is not None else r.iloc[:0]   # only finished days whose bars are all in
            kept = append_days(state / f"{book}_daily.parquet", r)
            out["books"][book] = verdict(kept, now, start)
            if fn is None:
                out["holding"][book] = holding(tr)
        except Exception as e:
            out.setdefault("book_errors", {})[book] = f"{type(e).__name__}: {str(e)[:160]}"
    try:
        tape_books(d, now, state, out, start, until)
    except Exception as e:
        out.setdefault("book_errors", {})["tape"] = f"{type(e).__name__}: {str(e)[:160]}"
    try:
        out["now"] = sa.now_view(d, prep)
        out["bar"] = str(prep["index"][-1])
    except Exception as e:
        out["now_error"] = f"{type(e).__name__}: {str(e)[:160]}"
    try:
        bt = json.loads(BACKTEST.read_text(encoding="utf-8"))
        out["backtest"] = {b: {k: bt[b].get(k) for k in ("dev_sharpe", "before_cost_sharpe", "late_sharpe", "double_cost_sharpe", "control_mean", "dev_total", "verdict")} for b in bt}
        tape = Path("reports/twin_tape_258.json")
        if tape.exists():
            tp = json.loads(tape.read_text(encoding="utf-8"))
            out["backtest"].update({b: {"dev_sharpe": v.get("sharpe"), "before_cost_sharpe": v.get("before_cost"), "late_sharpe": v.get("late"),
                                        "double_cost_sharpe": v.get("double_cost"), "control_mean": v.get("control_mean"), "dev_total": v.get("total"),
                                        "trades": v.get("trades"), "verdict": v.get("read"), "window": f"{tp.get('start', '')[:10]} to {tp.get('end', '')[:10]}"}
                                    for b, v in tp.get("rules", {}).items()})
        gaps = Path("reports/statarb_256.json")
        if gaps.exists():
            g = json.loads(gaps.read_text(encoding="utf-8"))
            out["backtest"].update({b: {"dev_sharpe": v.get("sharpe"), "before_cost_sharpe": v.get("before_cost_sharpe"), "late_sharpe": v.get("late_sharpe"),
                                        "double_cost_sharpe": v.get("double_cost_sharpe"), "control_mean": v.get("control_mean"), "dev_total": v.get("total"),
                                        "verdict": v.get("verdict")} for b, v in g.items()})
    except (OSError, ValueError, KeyError):
        out["backtest"] = None
    tmp = state / "summary.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(out, indent=1, default=str))
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(state / "summary.json")
    return out


def tick(now: Optional[pd.Timestamp] = None, state: Path = STATE) -> object:
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    if not due(state, now):
        return "not_due"
    out = score(x.load(now), now, state)
    return {b: v.get("verdict") for b, v in out["books"].items()} | ({"errors": out["book_errors"]} if "book_errors" in out else {})
