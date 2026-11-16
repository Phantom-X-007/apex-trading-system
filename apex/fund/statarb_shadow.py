"""Forward paper scores for clusters 254 to 257 (cross-asset spreads and gated same-asset gaps, docs/HL_EDGE.md sections 72 and 74), run whatever their backtests showed.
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
    return {"weeks": weeks, "verdict_weeks": WEEKS, "total_return": round(total, 5), "max_dd": round(dd, 5), "worst_day": round(float(daily.min()), 5),
            "sharpe": round(sr, 2), "days": int(len(daily)), "verdict": v}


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


def score(d: Dict[str, object], now: pd.Timestamp, state: Path = STATE, start: pd.Timestamp = START) -> dict:
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    prep = sa.prepare(d)
    out: dict = {"ran": now.isoformat(timespec="seconds"), "start": str(start.date()), "capital": 0, "rules": "docs/HL_EDGE.md section 72", "books": {}, "holding": {}}
    books = {"xa_pairs": None, "xa_pairs_gated": None, "twin_gated": sa.twin_gated, "lever_gated": sa.lever_gated}     # sections 72 and 74
    for book, fn in books.items():
        try:                                               # one book's fault must not cost the others a day of their record
            tr: list = []
            r = sa.run(prep, gated=book == "xa_pairs_gated", trace=tr)[0] if fn is None else fn(d)[0]
            r = r[(r.index >= start) & (r.index < now.floor("D"))]          # only finished days
            kept = append_days(state / f"{book}_daily.parquet", r)
            out["books"][book] = verdict(kept, now, start)
            if fn is None:
                out["holding"][book] = holding(tr)
        except Exception as e:
            out.setdefault("book_errors", {})[book] = f"{type(e).__name__}: {str(e)[:160]}"
    try:
        out["now"] = sa.now_view(d, prep)
        out["bar"] = str(prep["index"][-1])
    except Exception as e:
        out["now_error"] = f"{type(e).__name__}: {str(e)[:160]}"
    try:
        bt = json.loads(BACKTEST.read_text(encoding="utf-8"))
        out["backtest"] = {b: {k: bt[b].get(k) for k in ("dev_sharpe", "before_cost_sharpe", "late_sharpe", "double_cost_sharpe", "control_mean", "dev_total", "verdict")} for b in bt}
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
