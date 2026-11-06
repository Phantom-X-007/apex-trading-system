"""Forward paper scores for clusters 62 to 65, run whatever their backtests showed. No capital and no orders. Rules are in docs/HL_EDGE.md section 11.

Each day: refresh the builder markets' data in batches that fit inside an hourly tick, then score. A scored day is never rewritten.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from .. import hl_xyz as x
from ..backtest.metrics import sharpe
from ..hl_data import post
from ..hl_edge import TARGET_VOL
from ..portfolio import vol_target

START = pd.Timestamp("2026-11-07")     # registered before this day, and before any backtest of these books was read
STATE = Path("state/fund/hl_shadow")
RUN_EVERY_H = 20
BUDGET_S = 8 * 60                      # the tick's lock goes stale at 25 minutes and scoring the other books can take 15
LOOK_BACK_DAYS = 5                     # re-reads recent bars, so a bar caught unfinished is always replaced
MAX_DD = 0.10
MIN_SHARPE = 0.5
WEEKS = {"weekend_fade": 26, "dex_gap": 26, "overnight": 12, "xyz_carry": 12, "xyz_crowd": 12, "night_fade": 12, **{n: 26 for n, _ in x.FADE_LEVELS}}      # weekend_fade and dex_gap trade rarely, so 12 weeks would be a handful of events


def due(root: Path = x.ROOT, state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    """Not before the whole history exists: a part-downloaded market would be read as a short one."""
    if not (Path(root) / x.COMPLETE).exists():
        return False
    p = Path(state) / "xyz_summary.json"
    if not p.exists():
        return True
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    return now - pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["ran"]) >= pd.Timedelta(hours=RUN_EVERY_H)


def to_refresh(listed: Dict[str, List[dict]]) -> List[str]:
    """Every live xyz market, and on other dexes only what can pair with one. Delisted markets have no new bars."""
    live = [u["name"] for dex in x.DEXES for u in listed[dex] if not u.get("isDelisted")]
    return [c for c in live if c.startswith("xyz:") or any(c in p for p in x.pairs_of(live))]


def _merge(path: Path, new: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        new = pd.concat([pd.read_parquet(path), new])
    tmp = path.with_suffix(".tmp")
    new[~new.index.duplicated(keep="last")].sort_index().to_parquet(tmp)
    tmp.replace(path)


def refresh(now: pd.Timestamp, root: Path = x.ROOT, budget_s: float = BUDGET_S, fetch_meta: Callable = x.markets, candles: Callable = x._candles, funding: Callable = x._funding, clock: Callable = time.monotonic) -> bool:
    """True once every market has today's data. A tick that runs out of time leaves the rest for the next one. Unfinished bars are cut by load, and replaced here on the next pass."""
    root = Path(root)
    p = root / "refresh.json"
    day = str(now.date())
    state = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    if state.get("day") != day:
        listed = {dex: fetch_meta(dex) for dex in x.DEXES}
        (root / "universe.json").write_text(json.dumps(listed), encoding="utf-8")
        state = {"day": day, "done": []}
    listed = json.loads((root / "universe.json").read_text(encoding="utf-8"))
    since = int((now - pd.Timedelta(days=LOOK_BACK_DAYS)).timestamp() * 1000)
    began = clock()
    ok = True
    for coin in to_refresh(listed):
        if coin in state["done"]:
            continue
        if clock() - began >= budget_s:
            ok = False
            break
        new = not x._file(coin, "d1", root).exists()         # a market listed since yesterday needs its whole short history
        start = 0 if new else since
        for kind, fetch in (("h4", lambda c, s: candles(c, "4h", s)), ("d1", lambda c, s: candles(c, "1d", s)), ("funding", funding)):
            try:
                d = fetch(coin, start)
            except (KeyError, ValueError):                   # no rows for this market in this window
                continue
            if len(d):
                _merge(x._file(coin, kind, root), d)
        state["done"].append(coin)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(p)
    return ok


def verdict(name: str, daily: pd.Series, now: pd.Timestamp, held: Optional[pd.Series] = None, start: pd.Timestamp = START) -> dict:
    """Weeks count from the start, as a book that trades on Mondays has few rows. It fails at any time on a 10 % drawdown, and at its date without Sharpe above 0.5 and a net gain. held is what it must also beat: for overnight simply holding, for multi_fade pm_core alone."""
    weeks = max(int((now - start) / pd.Timedelta(days=7)), 0)
    if not len(daily):
        return {"weeks": weeks, "total_return": 0.0, "max_dd": 0.0, "worst_day": 0.0, "verdict": "COLLECTING"}
    eq = (1 + daily).cumprod()
    dd, total = float((1 - eq / eq.cummax().clip(lower=1.0)).max()), float(eq.iloc[-1] - 1)
    v = "COLLECTING"
    if dd >= MAX_DD:
        v = "FAILED"
    elif weeks >= WEEKS[name]:
        sr = sharpe(daily, 365)
        beat = held is None or sr > sharpe(held, 365)
        v = "CANDIDATE" if total > 0 and sr > MIN_SHARPE and beat else "FAILED"
    return {"weeks": weeks, "total_return": round(total, 5), "max_dd": round(dd, 5), "worst_day": round(float(daily.min()), 5), "verdict": v}


def append_days(path: Path, new: pd.Series) -> pd.Series:
    """A scored day stays as scored: a later revision of a bar, or of a market's fee status, cannot change the record."""
    path = Path(path)
    if path.exists():
        old = pd.read_parquet(path)["net"]
        new = pd.concat([old, new[new.index > old.index.max()]]) if len(old) else new
    tmp = path.with_suffix(".tmp")
    new.to_frame("net").to_parquet(tmp)
    tmp.replace(path)
    return new


def score(d: Dict[str, object], now: pd.Timestamp, state: Path = STATE, start: pd.Timestamp = START) -> dict:
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    books = {"weekend_fade": x.weekend_fade(d)[0], "night_fade": x.night_fade(d)[0], "overnight": x.overnight(d)[0], "xyz_carry": vol_target(x.carry(d)[0], TARGET_VOL, 365), "xyz_crowd": vol_target(x.carry(d, flip=True)[0], TARGET_VOL, 365), "dex_gap": x.dex_gap(d)[0]}
    plain = x.held(d)
    held = append_days(state / "overnight_held_daily.parquet", plain[plain.index >= start])
    out: dict = {"ran": now.isoformat(timespec="seconds"), "start": str(start.date()), "capital": 0}
    for name, r in books.items():
        kept = append_days(state / f"{name}_daily.parquet", r[r.index >= start])
        out[name] = verdict(name, kept, now, held if name == "overnight" else None, start)
    pm = state / "pm_core_10_daily.parquet"
    if pm.exists():                                        # written by the other scoring run. Until it has been, these wait
        core = pd.read_parquet(pm)["net"]
        for name, exposure in x.FADE_LEVELS:
            kept = append_days(state / f"{name}_daily.parquet", x.combine(core, pd.read_parquet(state / "weekend_fade_daily.parquet")["net"], exposure))
            out[name] = verdict(name, kept, now, core, start)
    tmp = state / "xyz_summary.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(out, indent=1))
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(state / "xyz_summary.json")
    return out


def tick(now: Optional[pd.Timestamp] = None, root: Path = x.ROOT, state: Path = STATE) -> object:
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    if not due(root, state, now):
        return "not_due"
    if not refresh(now, root):
        return "refreshing"
    return score(x.load(now, root), now, state)
