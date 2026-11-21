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

from apex.tape_io import hour_path, read_path

from .. import hl_xyz as x
from .. import forward_bars
from ..backtest.metrics import sharpe
from ..hl_data import post
from ..hl_edge import TARGET_VOL
from ..portfolio import vol_target

START = pd.Timestamp("2026-11-07")     # registered before this day, and before any backtest of these books was read
STATE = Path("state/fund/hl_shadow")
RUN_EVERY_H = 20
BUDGET_S = 8 * 60                      # the tick's lock goes stale at 25 minutes and scoring the other books can take 15
LOOK_BACK_DAYS = 5                     # re-reads recent bars, so a bar caught unfinished is always replaced
TAPE = Path("data/hl/tape")
COST_SIZES = (10_000.0, 100_000.0)     # the size whose real cost goes beside the record is the first
MAX_DD = 0.10
MIN_SHARPE = 0.5
DD_LIMIT = {"full_stack": 0.25, "full_stack_7": 0.25, "full_stack_w": 0.25, "full_stack_c": 0.25, "full_stack_c2": 0.25, "full_stack_u": 0.25, "full_stack_u30": 0.25, "full_stack_n": 0.25, "full_stack_m": 0.25, "full_stack_b": 0.25, "full_stack_90": 0.25, "full_stack_max": 0.25, "stack_guard": 0.25}        # this book is registered to take more risk, so it has its own limit
WEEKS = {"weekend_fade": 26, "dex_gap": 26, "overnight": 12, "xyz_carry": 12, "xyz_crowd": 12, "night_fade": 12, "full_stack": 26, "full_stack_7": 26, "full_stack_w": 26, "full_stack_c": 26, "full_stack_c2": 26, "full_stack_u": 26, "full_stack_u30": 26, "full_stack_n": 26, "full_stack_m": 26, "full_stack_b": 26, "full_stack_90": 26, "full_stack_max": 26, "stack_guard": 26, "twin_gap": 12, "lever_gap": 12, "premium_fade": 12, "weekend_nh": 26, **{n: 26 for n, _ in x.FADE_LEVELS}}      # weekend_fade and dex_gap trade rarely, so 12 weeks would be a handful of events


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


BAR_LENGTH = {"h4": pd.Timedelta(hours=4), "d1": pd.Timedelta(days=1)}


def moved_aside(coin: str, root: Path) -> bool:
    """A file of this market was moved aside (unreadable) and none has replaced it: it must be fetched whole again."""
    for kind in ("h4", "d1", "funding"):
        f = x._file(coin, kind, root)
        if not f.exists() and any(f.parent.glob(f"{f.name}.bad-*")):
            return True
    return False


def stored_from(path: Path, notes: Optional[list] = None) -> int:
    """Where a refresh of this file must start (ms): its last stored row, or 0 (the whole history) when it has none. Lane F, F-7: re-reading
    only LOOK_BACK_DAYS left a permanent hole after a longer outage. A file that does not parse is moved aside, noted, and fetched whole
    (fsutil.read_parquet_or_aside); one that cannot be opened now (OSError) is raised, so this market is skipped this pass."""
    from ..fsutil import read_parquet_or_aside
    old = read_parquet_or_aside(path, notes)
    return int(old.index.max().timestamp() * 1000) if old is not None and len(old) else 0


BAR_STOP_DAYS = 2                      # a market whose last 4-hour bar is this far behind the newest market's has stopped (delisted)


BAR_MIN_USD = 1e5                      # the lowest volume floor any builder book trades at (statarb.MIN_USD; hl_xyz.MIN_USD is 1e6)


def bars_complete_until(d: Dict[str, object], min_usd: float = BAR_MIN_USD) -> Optional[pd.Timestamp]:
    """Lane F, F-1: the first day whose bars are not all on disk. A day is complete once its last 4-hour bar (20:00) is stored for every leg:
    every market in H4 that a book can trade (trailing median daily volume at least min_usd, when volumes are given; a thin market no book
    may trade does not hold the others, review of lane F item 7) and that has not stopped (last bar within BAR_STOP_DAYS of the newest).
    None when there are no bars."""
    C = d.get("H4")
    if C is None or not len(C):
        return None
    Q = d.get("Q")
    if Q is not None and len(Q):
        med = x.median_usd(Q).ffill().iloc[-1]
        C = C[[c for c in C.columns if c in med.index and med[c] >= min_usd]]
        if not C.shape[1]:
            return None
    last = C.apply(lambda c: c.last_valid_index()).dropna()
    if not len(last):
        return None
    last = pd.to_datetime(last)
    live = last[last >= last.max() - pd.Timedelta(days=BAR_STOP_DAYS)]
    return (live.min() + pd.Timedelta(hours=4)).floor("D")


def _merge(path: Path, new: pd.DataFrame, last_open: Optional[pd.Timestamp] = None) -> None:
    """last_open: the newest bar that has closed. A stored bar after it was saved while forming by an older version, and is dropped."""
    from ..fsutil import read_parquet_or_aside, write_parquet
    old = read_parquet_or_aside(path)                         # lane F review: a torn file is moved aside, not concatenated or raised every hour
    if old is not None:
        new = pd.concat([old, new])
    new = new[~new.index.duplicated(keep="last")].sort_index()
    if last_open is not None:
        new = new[new.index <= last_open]
    write_parquet(new, path)


def refresh(now: pd.Timestamp, root: Path = x.ROOT, budget_s: float = BUDGET_S, fetch_meta: Callable = x.markets, candles: Callable = x._candles, funding: Callable = x._funding, clock: Callable = time.monotonic) -> bool:
    """True once every market has today's data. A tick that runs out of time leaves the rest for the next one.
    A bar still forming when it is fetched is not stored. Until 2026-11-11 it was, with its price so far as its close, and load admitted it once
    its four hours had passed although nothing had fetched it again: the 2026-11-09 fade was scored on a Monday 00:00 bar read minutes after it
    opened (docs/HL_EDGE.md section 45)."""
    root = Path(root)
    p = root / "refresh.json"
    day = str(now.date())
    state = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    if state.get("day") != day:
        listed = {dex: fetch_meta(dex) for dex in x.DEXES}
        (root / "universe.json").write_text(json.dumps(listed), encoding="utf-8")
        state = {"day": day, "done": [], **({"complete": state["complete"]} if state.get("complete") else {})}
    listed = json.loads((root / "universe.json").read_text(encoding="utf-8"))
    since = int((now - pd.Timedelta(days=LOOK_BACK_DAYS)).timestamp() * 1000)
    began = clock()
    ok = True
    notes: list = []
    for coin in to_refresh(listed):
        if coin in state["done"] and not moved_aside(coin, root):          # a file moved aside since is fetched again the same day
            continue
        if clock() - began >= budget_s:
            ok = False
            break
        new = not x._file(coin, "d1", root).exists()         # a market listed since yesterday (or whose file was moved aside) needs its whole history
        skip = False
        for kind, fetch in (("h4", lambda c, s: candles(c, "4h", s)), ("d1", lambda c, s: candles(c, "1d", s)), ("funding", funding)):
            try:
                start = 0 if new else min(since, stored_from(x._file(coin, kind, root), notes))   # lane F, F-7: from the last stored row
            except OSError as e:                             # cannot be opened now: this market waits for the next pass, the day is not complete
                notes.append(f"{coin} {kind}: {type(e).__name__}, skipped this pass")
                skip, ok = True, False
                break
            try:
                d = fetch(coin, start)
            except (KeyError, ValueError):                   # no rows for this market in this window
                continue
            last_open = now - BAR_LENGTH[kind] if kind in BAR_LENGTH else None
            if last_open is not None and len(d):
                d = d[d.index <= last_open]                  # only bars that have closed: a forming bar's close is not a close
            if len(d):
                try:
                    _merge(x._file(coin, kind, root), d, last_open)
                except OSError as e:                         # held by another process now: tried again next pass, the day is not complete
                    notes.append(f"{coin} {kind}: {type(e).__name__} writing, skipped this pass")
                    skip, ok = True, False
                    break
        if skip:
            continue
        if coin not in state["done"]:
            state["done"].append(coin)
    if ok:                                                    # every market read on `day`, after its midnight: bars through that midnight (HL_EDGE 95)
        state["complete"] = day
    state["notes"] = notes[-20:]                              # files moved aside or skipped this pass (lane F review)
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
    if dd >= DD_LIMIT.get(name, MAX_DD):
        v = "FAILED"
    elif weeks >= WEEKS[name]:
        sr = sharpe(daily, 365)
        beat = held is None or sr > sharpe(held, 365)
        v = "CANDIDATE" if total > 0 and sr > MIN_SHARPE and beat else "FAILED"
    out = {"weeks": weeks, "total_return": round(total, 5), "max_dd": round(dd, 5), "worst_day": round(float(daily.min()), 5), "verdict": v}
    return forward_bars.gate(out, daily, lambda w: daily[daily.index < start + pd.Timedelta(weeks=w)])   # audit S07: apex/forward_bars.py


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


def record_fade_costs(d: Dict[str, object], now: pd.Timestamp, state: Path = STATE, tape: Path = TAPE, start: pd.Timestamp = START) -> List[dict]:
    """Each finished weekend once: weekend_fade's positions walked through the recorded books at entry and exit. A weekend with no tape is written as such, and is never read as cheap."""
    p = Path(state) / "fade_costs.jsonl"
    rows = [json.loads(line) for line in open(p, encoding="utf-8")] if p.exists() else []
    seen = {(r["sunday"], r["size"]) for r in rows}
    C = d["H4"]
    for s in pd.date_range(start, now.floor("D"), freq="W-SUN"):
        entry_at, exit_at = s + 20 * x.HOUR, s + 28 * x.HOUR
        needed = (s - 28 * x.HOUR, s + 16 * x.HOUR, s + 24 * x.HOUR)
        if now < exit_at + x.HOUR or not all(t in C.index for t in needed) or (s - pd.Timedelta(days=2)) not in d["Q"].index or all((str(s.date()), z) in seen for z in COST_SIZES):
            continue
        legs = x.fade_legs(d, s)
        files = [hour_path(tape, "book", t.strftime("%Y-%m-%d"), t.strftime("%H")) for t in (entry_at, exit_at)]
        for size in COST_SIZES:
            if not len(legs):
                r = {"size": size, "legs": 0, "measured": 0, "weight_measured": 0.0, "real_bp": None, "assumed_bp": None}
            elif not all(f.exists() for f in files):
                r = {"size": size, "legs": len(legs), "measured": 0, "weight_measured": 0.0, "real_bp": None, "assumed_bp": None, "no_tape": True}
            else:
                r = x.reopen_costs(legs, read_path(files[0]), read_path(files[1]), entry_at, exit_at, size)
                r = {k: (None if isinstance(v, float) and np.isnan(v) else v) for k, v in r.items()}
            rows.append({"sunday": str(s.date()), **r})
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(rows[-1]) + "\n")
    return rows


def after_real_costs(daily: pd.Series, rows: List[dict], size: float = COST_SIZES[0]) -> pd.Series:
    """The record with each weekend's assumed slippage swapped for what the tape shows, on the share of the book that was measured."""
    out = daily.copy()
    for r in rows:
        monday = pd.Timestamp(r["sunday"]) + pd.Timedelta(days=1)
        if r["size"] == size and r.get("real_bp") is not None and monday in out.index:
            out[monday] -= (r["real_bp"] - r["assumed_bp"]) * r["weight_measured"] * 1e-4
    return out


def watch_growth(growth: pd.Series, state: Path) -> List[str]:
    """Markets that have left growth mode since first seen. Their fee is ten times higher, and the books assume today's fee on all dates. Kept until cleared by hand, as the change is permanent for the book's costs."""
    p = Path(state) / "growth_seen.json"
    seen = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"on": [], "lost": []}
    now_on = {c for c, on in growth.items() if on}
    lost = sorted(set(seen["lost"]) | (set(seen["on"]) - now_on))
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"on": sorted(set(seen["on"]) | now_on), "lost": lost}), encoding="utf-8")
    tmp.replace(p)
    return lost


def complete_until(root: Path = x.ROOT) -> Optional[pd.Timestamp]:
    """HL_EDGE 95 (FOUNDRY audit 2026-11-18): the first day not yet safe to score from the builder bars. refresh() records in refresh.json the
    last day on which every market was read (`complete`), after that day's midnight, so days before it have all their bars. A file from before
    the key: its `day` counts when every market of universe.json is in `done`. None: no complete refresh recorded, so nothing is scored yet."""
    p = Path(root) / "refresh.json"
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if st.get("complete"):
        return pd.Timestamp(st["complete"])
    try:
        listed = json.loads((Path(root) / "universe.json").read_text(encoding="utf-8"))
        if st.get("day") and set(to_refresh(listed)) <= set(st.get("done", [])):
            return pd.Timestamp(st["day"])
    except (OSError, ValueError, KeyError):
        pass
    return None


STOP_DAYS = 5                    # HL_EDGE 95: a composite's component this many days behind the newest has stopped: it adds 0, flagged


def held_back(r: pd.Series, *parts: Optional[pd.Series], until: Optional[pd.Timestamp] = None, names=None,
              flags: Optional[dict] = None) -> pd.Series:
    """HL_EDGE 95: a composite book's days only through the last day every started component has stored, and before `until`. Until then a
    component that lagged was read as 0 for that day (fillna), and the day was frozen so; now the day waits for it. A component that has not
    started (no file, or no day yet) adds nothing, as before. A component more than STOP_DAYS behind the newest has stopped: it no longer holds
    the composite back (it adds 0 from its last day, as the caller's fillna gives) and is named in flags[name] = its last day."""
    ends = [(i, p.index.max()) for i, p in enumerate(parts) if p is not None and len(p)]
    if ends:
        newest = max(e for _, e in ends)
        live = []
        for i, e in ends:
            if newest - e > pd.Timedelta(days=STOP_DAYS):
                if flags is not None:
                    flags[names[i] if names else f"part {i}"] = str(e.date())
            else:
                live.append(e)
        r = r[r.index <= min(live)]
    if until is not None:
        r = r[r.index < until]
    return r


FADE_OK = "weekend_fade_ok.json"   # when weekend_fade was last scored without a fault


def fade_until(state: Path, root: Optional[Path], now: pd.Timestamp, fade_ok: bool, out: dict) -> Optional[pd.Timestamp]:
    """The first day the fade composites may not store yet (HL_EDGE 95). With the fade scored this run: the first day whose builder bars are not
    complete (complete_until). With the fade not scored this run, or no complete refresh: hold everything (Timestamp.min). But a fade more
    than STOP_DAYS without a complete scoring has stopped: the composites no longer wait for it (it adds 0, as a weekend with no fade does)
    and it is named in out["stopped_components"]. root None (a direct call): no cut."""
    if root is None:
        return None
    p = Path(state) / FADE_OK
    until = complete_until(root)
    if fade_ok and until is not None:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ran": now.isoformat(timespec="seconds"), "complete_until": str(until.date())}), encoding="utf-8")
        tmp.replace(p)
        if now.floor("D") - until <= pd.Timedelta(days=STOP_DAYS):
            return until
    else:
        try:
            last_ok = pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["ran"])
        except (OSError, ValueError, KeyError):
            last_ok = None
        if last_ok is None or now - last_ok <= pd.Timedelta(days=STOP_DAYS):
            return pd.Timestamp.min                        # a fault or a late refresh: wait for it (a first run with no record waits too)
    out.setdefault("stopped_components", {})["fade composites"] = {"weekend_fade": str(until.date()) if until is not None else "no complete refresh"}
    return None


def score_stack_core(book: str, core_file: str, state: Path, now: pd.Timestamp, start: pd.Timestamp = START,
                     until: Optional[pd.Timestamp] = None) -> Optional[dict]:
    """Clusters 98 and 126. The core is written by the other scoring run, so until it has been, this waits. until (HL_EDGE 95): the first day
    whose weekend fade may not be scored yet (complete_until); the core's days from it wait rather than be read as a weekend with no fade."""
    pm, fade = state / core_file, state / "weekend_fade_daily.parquet"
    if not (pm.exists() and fade.exists()):
        return None
    core = held_back(pd.read_parquet(pm)["net"], until=until)
    return verdict(book, append_days(state / f"{book}_daily.parquet", x.stack_return(core, pd.read_parquet(fade)["net"])), now, core, start)


TREND_SCALE = 0.97               # ts_trend's median vol scale over its record, for its raw forward score


STACK_CORES = (("full_stack_7", "pm_core_7_daily.parquet"), ("full_stack_w", "pm_core_w_daily.parquet"), ("full_stack_c", "pm_core_c_daily.parquet"), ("full_stack_c2", "pm_core_c2_daily.parquet"), ("full_stack_n", "pm_core_n_daily.parquet"), ("full_stack_m", "pm_core_m_daily.parquet"), ("full_stack_b", "pm_core_b_daily.parquet"), ("full_stack_90", "pm_core_90_daily.parquet"))
UNLOCK_STACKS = (("full_stack_u", "unlock_hl_daily.parquet"), ("full_stack_u30", "unlock_30_hl_daily.parquet"))


def score_stack_u(state: Path, now: pd.Timestamp, start: pd.Timestamp = START, book: str = "full_stack_u", unlock_file: str = "unlock_hl_daily.parquet") -> Optional[dict]:
    """Clusters 150 and 152. full_stack_c plus one whole unit of an unlock book. Both must have run."""
    base, u = state / "full_stack_c_daily.parquet", state / unlock_file
    if not (base.exists() and u.exists()):
        return None
    b = pd.read_parquet(base)["net"]
    un = pd.read_parquet(u)["net"]
    flags: dict = {}
    r = held_back(b + un.reindex(b.index).fillna(0.0), b, un, names=("full_stack_c", unlock_file), flags=flags)   # a lagging unlock book holds the day back (HL_EDGE 95)
    out = verdict(book, append_days(state / f"{book}_daily.parquet", r), now, b, start)
    return {**out, "stopped_components": flags} if flags else out


def score_stack_max(state: Path, now: pd.Timestamp, start: pd.Timestamp = START) -> Optional[dict]:
    """Cluster 138. full_stack_w plus each added book at its own volatility. A book with no record that day adds nothing. Margin use is not measured here."""
    base = state / "full_stack_w_daily.parquet"
    if not base.exists():
        return None
    b = pd.read_parquet(base)["net"]
    r, parts, names = b.copy(), [b], ["full_stack_w"]
    for path, scale in ((state / "trend_daily.parquet", TREND_SCALE), (state / "xs_ml_net_daily.parquet", 1.0), (state.parent / "macro_shadow" / "daily.parquet", 1.0)):
        if path.exists():
            p = pd.read_parquet(path)["net"]
            parts.append(p)
            names.append(path.parent.name if path.name == "daily.parquet" else path.stem.replace("_daily", ""))
            r = r + scale * p.reindex(r.index).fillna(0.0)        # before a book's first day it adds nothing; after a stopped one's last, nothing
    flags: dict = {}
    out = verdict("full_stack_max", append_days(state / "full_stack_max_daily.parquet", held_back(r, *parts, names=names, flags=flags)), now, b, start)
    return {**out, "stopped_components": flags} if flags else out


NEEDS_NEXT_DAY = ("xyz_carry", "xyz_crowd")          # their newest day has no next price yet, so the book reads as closed and is charged for it
SUMMED_BY_DAY = ("twin_gap", "lever_gap", "premium_fade")   # 4-hour bars summed per UTC day: a day still running holds only part of its bars


def settled(name: str, r: pd.Series, now: pd.Timestamp) -> pd.Series:
    """Only the days that can no longer change. Until 2026-11-11 the run day was appended as it stood and then frozen (section 45)."""
    if name in NEEDS_NEXT_DAY:
        return r.iloc[:-1]
    if name in SUMMED_BY_DAY:
        return r[r.index < now.floor("D")]
    return r


def score(d: Dict[str, object], now: pd.Timestamp, state: Path = STATE, start: pd.Timestamp = START, tape: Path = TAPE,
          root: Optional[Path] = None) -> dict:
    """root: the builder bars' folder, whose refresh.json says which days are complete (HL_EDGE 95); None for a direct call, which cuts nothing."""
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    # delist_exit (HL_EDGE 95): the forward records close a market whose data stops on the day it stops, at its last price plus slip_bp's max
    books = {"weekend_fade": lambda: x.weekend_fade(d, delist_exit=True)[0], "night_fade": lambda: x.night_fade(d)[0], "overnight": lambda: x.overnight(d)[0],
             "xyz_carry": lambda: vol_target(x.carry(d, delist_exit=True)[0], TARGET_VOL, 365),
             "xyz_crowd": lambda: vol_target(x.carry(d, flip=True, delist_exit=True)[0], TARGET_VOL, 365), "dex_gap": lambda: x.dex_gap(d)[0],
             "weekend_nh": lambda: x.weekend_fade(d, skip_holidays=True, delist_exit=True)[0],
             "twin_gap": lambda: x.twin_gap(d)[0], "lever_gap": lambda: x.lever_gap(d)[0], "premium_fade": lambda: x.premium_fade(d)[0]}
    bars_until = bars_complete_until(d)                    # lane F, F-1: a day whose last 4-hour bar is not on disk for every leg waits
    if d.get("unreadable"):                                # lane F review: a market file was unreadable and moved aside: nothing is stored
        bars_until = None                                  # until the refresh has fetched it again
    plain = x.held(d)
    plain = plain[plain.index < bars_until] if bars_until is not None else plain.iloc[:0]
    held = append_days(state / "overnight_held_daily.parquet", plain[plain.index >= start])
    out: dict = {"ran": now.isoformat(timespec="seconds"), "start": str(start.date()), "capital": 0,
                 "bars_complete_until": str(bars_until.date()) if bars_until is not None else None,
                 **({"unreadable": d["unreadable"]} if d.get("unreadable") else {})}
    for name, fn in books.items():
        try:                                               # one book's fault must not cost the others a day of their record
            r = settled(name, fn(), now)
            r = r[r.index < bars_until] if bars_until is not None else r.iloc[:0]
            kept = append_days(state / f"{name}_daily.parquet", r[r.index >= start])
            out[name] = verdict(name, kept, now, held if name == "overnight" else None, start)
        except Exception as e:
            out.setdefault("book_errors", {})[name] = f"{type(e).__name__}: {str(e)[:160]}"
    try:
        out["growth_lost"] = watch_growth(d["growth"], state)
    except Exception as e:                                 # a watch must not stop the record
        out.setdefault("book_errors", {})["growth_watch"] = f"{type(e).__name__}: {str(e)[:160]}"
    try:
        rows = record_fade_costs(d, now, state, tape, start)
        fade = pd.read_parquet(state / "weekend_fade_daily.parquet")["net"]
        real = [r for r in rows if r["size"] == COST_SIZES[0] and r.get("real_bp") is not None]
        out["weekend_fade_cost"] = {"weekends_measured": len(real), "no_tape": sum(1 for r in rows if r.get("no_tape") and r["size"] == COST_SIZES[0]), "latest": {str(int(r["size"])): r for r in rows[-len(COST_SIZES):]} if rows else {},
                                    "return_assumed": round(float((1 + fade).prod() - 1), 5), "return_real": round(float((1 + after_real_costs(fade, rows)).prod() - 1), 5)}
    except Exception as e:                                 # a measurement must not stop the scores above from being saved
        out["fade_cost_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    until = fade_until(state, root, now, "weekend_fade" not in out.get("book_errors", {}), out)
    pm = state / "pm_core_10_daily.parquet"
    if pm.exists():                                        # written by the other scoring run. Until it has been, these wait
        core = held_back(pd.read_parquet(pm)["net"], until=until)
        for name, exposure in x.FADE_LEVELS:
            kept = append_days(state / f"{name}_daily.parquet", x.combine(core, pd.read_parquet(state / "weekend_fade_daily.parquet")["net"], exposure))
            out[name] = verdict(name, kept, now, core, start)
        fade_days = pd.read_parquet(state / "weekend_fade_daily.parquet")["net"]
        out["full_stack"] = verdict("full_stack", append_days(state / "full_stack_daily.parquet", x.stack_return(core, fade_days)), now, core, start)
        out["stack_guard"] = verdict("stack_guard", append_days(state / "stack_guard_daily.parquet", x.stack_guard(core, fade_days)), now, core, start)
    for book, core_file in STACK_CORES:
        done = score_stack_core(book, core_file, state, now, start, until)
        if done:
            out[book] = done
    for book, unlock_file in UNLOCK_STACKS:
        with_unlocks = score_stack_u(state, now, start, book, unlock_file)
        if with_unlocks:
            out[book] = with_unlocks
    most = score_stack_max(state, now, start)
    if most:
        out["full_stack_max"] = most
    stopped = {b: v["stopped_components"] for b, v in out.items() if isinstance(v, dict) and v.get("stopped_components")}
    if stopped:                                            # read by hl_status as a health line
        out["stopped_components"] = {**out.get("stopped_components", {}), **stopped}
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
    return score(x.load(now, root), now, state, root=root)
