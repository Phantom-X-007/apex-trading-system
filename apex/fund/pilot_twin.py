"""pilot_twin: a forward paper record of exactly the book the mainnet pilot would hold (docs/pending/audit_pilot_twin.md; audit S01).

Why (audit of 2026-11-21, S01): at the pilot's 5 % coin cap, 27 of the 32 carry legs sit at the cap, so the pilot holds an equal-weight,
dollar-neutral book at about 1.5x gross, while the testnet's stack_core holds the same targets at 5x, inverse-vol, 4.2x gross and 46 % net
short. Nothing recorded the pilot's own book. This does, from the day it is switched on, before the pilot is ever armed.

The book is built by the code the mainnet loop runs and nothing else:
  - mainnet.run_kwargs(mainnet.config()): the runner in state/mainnet/config.json (stack_core today), its targets file, its added sleeve,
    mainnet.MAX_GROSS / MAX_COIN / MAX_TURNOVER, the carry at mainnet.MAINNET_CORE_CARRY_MULT behind the drawdown throttle, no hedge, the
    config's 10 % and 3 % stops. Only one thing is changed: the carry hook's book folder, so the throttle reads THIS book's drawdown and not
    the real pilot's (state/mainnet/book). Every figure is read from mainnet.py when the pass runs: nothing is copied here.
  - stack_exec.run, as mainnet.one_pass calls it (built=(venue, NoSpot)), every hour, in its own folder state/hl_core_exec/pilot_twin
    (risk.json, journal, paper book), so the app lists it beside the other runners.
  - TwinVenue: stack_exec.FundedPaperVenue (fills at the mid, Hyperliquid's settled funding charged) at the tiered cost
    (execution.tiered_cost_bp: 4.5 bp plus 2 or 6 bp, builder 9 + 1) and refusing what MainnetVenue refuses: an opening order in an
    isolated-only or delisted market, a builder market the account may not open (mainnet.builder_markets, read as for a unified account,
    which builder markets need; BUILDER_OFF is honoured), and an opening order under mainnet.MIN_ORDER_USD. It sizes on min(equity, cap) and
    states its own uncapped value to the limits (limit_equity), as MainnetVenue does. It starts at the config's cap_usd.
What it does not model: the price band and the IOC's 0.5 % limit (fills are at the mid plus the tiered cost), the 80 % real-margin ceiling
(the account's leverage per market is not known on paper), the exchange-side stops, the five-minute limit passes (this runs hourly), and
HALT (as the dry run, it shows what the pilot would hold once armed).

A trip of the 10 % or 3 % stop flattens it and holds it flat as live would; after TRIP_HOLD_H it is cleared here (the owner clears the real
one by hand) and starts again from a fresh peak. Every trip is kept in state/fund/paper_ideas/pilot_twin_trips.jsonl.
The record: each pass writes a mark (pilot_twin_marks.jsonl: equity, gross, net, legs at the cap, the testnet stack_core paper book marked at
the same prices). A finished UTC day's close is the last mark before 00:00 UTC, if within MARK_MAX_LAG_H of it; its net is close over the
previous close (span > 1 when a close is missing, so no move is lost and none is invented). pilot_twin_daily.parquet, never rewritten.

PAPER ONLY: no exchange object exists here, nothing signs, no key is read, and the real pilot's files (state/mainnet) are read, never written.

Base equity (W53 truth fix): the first close is measured against the book's OWN starting equity, never against whatever cap_usd the config
holds today. On 2026-11-22 the twin started at $5,000; cap_usd was later raised to $30,000 and every first close then read $5,201.89 /
$30,000 - 1 = -82.66 % on a book that had made +4 %. resolve_initial_equity() picks the persisted start equity (written once into the
start record), else the earliest mark when it is more than INITIAL_EQUITY_DRIFT away from today's cap (the cap moved after the start),
else the cap. `python -m apex.fund.pilot_twin --recompute-daily` re-derives the stored daily record from the marks (dry run unless
--write, which keeps a .pre_recompute backup); nothing does that on import or in a tick.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

import pandas as pd

from ..desk.execution import NOT_OPENABLE, Fill, Order, tiered_cost_bp
from ..live import hl_core_exec as hx
from ..live import mainnet as mn
from ..live import stack_exec as se
from . import paper_ideas as pi

NAME = "pilot_twin"
STATE = Path("state/hl_core_exec/pilot_twin")
PILOT_LEDGER_TARGETS = Path("state/fund/hl_shadow/pilot_core_targets.json")
TESTNET_BOOK = Path("state/hl_core_exec/stack_core")      # the testnet stack_core's paper runner, marked beside it (read only)
TRIP_HOLD_H = 24.0               # the draft: flat 24 hours after a trip, then a fresh peak
MARK_MAX_LAG_H = 3.0             # a day's close is its last mark before midnight only if it is at most this old
READ_WEEKS = 8                   # the draft: the owner reads at least 8 weeks before arming
MIN_COVER = 0.90                 # fewer scored days than this share of calendar days is a short record (copy_book's S05 rule)
LOCK_WAIT_S = 60.0
INITIAL_EQUITY_DRIFT = 0.25      # earliest mark this far from today's cap_usd proves the cap changed after the book started
RECOMPUTE_BACKUP_SUFFIX = ".pre_recompute"


class TwinVenue(se.FundedPaperVenue):
    """The paper venue that refuses what the pilot's venue refuses (module docstring). No exchange, no key."""
    min_order_usd = mn.MIN_ORDER_USD                          # read by the planner (hx.planner_min) and stack_exec.run, as of MainnetVenue

    def __init__(self, state_dir: Path, now: pd.Timestamp, cap_usd: float, builder: Optional[set] = None, modes: Optional[Dict[str, dict]] = None,
                 mids_fn: Callable = se.all_mids, rates_fn: Callable = se.hourly_rates, history_fn: Optional[Callable] = None):
        super().__init__(state_dir, mids_fn, rates_fn, now, equity=float(cap_usd), history_fn=history_fn, cost_fn=tiered_cost_bp)
        self.cap = float(cap_usd)
        self.builder = set(builder or ())
        self.modes = modes or {}

    def _shut(self, coin: str) -> bool:
        m = self.modes.get(coin)
        return isinstance(m, dict) and bool(m.get("delisted") or m.get("mode") in se.ISOLATED)

    def openable(self) -> set:
        """MainnetVenue._listed_open's rule on the venue's own lists: cross-margin, not delisted; builder markets only those allowed."""
        m = self.mids()
        return {c for c in m if ":" not in c and not self._shut(c)} | {c for c in self.builder if c in m and not self._shut(c)}

    def tradable(self) -> set:
        return self.openable() | {c for c, q in self.s["qty"].items() if q}

    def submit(self, o: Order) -> Fill:
        if not o.reduce_only:
            if o.coin not in self.openable():
                return Fill(o.coin, False, error=NOT_OPENABLE + " (isolated-only, delisted or inactive)")
            if abs(o.qty) * o.mid < mn.MIN_ORDER_USD:
                return Fill(o.coin, False, error=f"below venue minimum {mn.MIN_ORDER_USD:g}")
        return super().submit(o)

    def real_equity(self) -> float:
        return float(se.FundedPaperVenue.account(self)[0])

    def account(self):
        eq, pos = super().account()
        return min(eq, self.cap), pos

    def limit_equity(self) -> float:
        return self.real_equity()


def twin_kwargs(cfg: dict, state: Path = STATE) -> dict:
    """mainnet.run_kwargs(cfg) with the carry hook's book folder set to this one, so the drawdown throttle reads this book's peak."""
    kw = mn.run_kwargs(cfg)
    hook = kw["carry_scale"]
    folder = Path(state)

    def carry(now, state: Path = folder, equity=None, book=None):
        return hook(now, state=state, equity=equity, book=book)
    kw["carry_scale"] = carry
    return kw


def build(state: Path, now: pd.Timestamp, cfg: dict) -> TwinVenue:
    modes = se.margin_modes()
    return TwinVenue(state, now, float(cfg["cap_usd"]), builder=mn.builder_markets(mn.UNIFIED, cfg, modes), modes=modes)


# ------------------------------------------------------------------------------------------------ records
def _lines(p: Path) -> List[dict]:
    if not Path(p).exists():
        return []
    out = []
    for line in Path(p).read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _append(p: Path, rec: dict) -> None:
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, default=str) + "\n")


def book_shape(qty: Dict[str, float], mids: Dict[str, float], equity: float, cap: float) -> dict:
    """Gross, net, legs at the coin cap (mainnet.MAX_COIN, read now) and legs held, as shares of equity."""
    w = {c: q * mids[c] / equity for c, q in qty.items() if q and mids.get(c) and equity > 0}
    return {"gross": round(sum(abs(x) for x in w.values()), 4), "net": round(sum(w.values()), 4), "legs": len(w),
            "legs_at_cap": sum(abs(x) >= mn.MAX_COIN * 0.98 for x in w.values())}


def mark_other(folder: Path, mids: Dict[str, float]) -> Optional[dict]:
    """Another paper runner's book (paper_venue.json: equity, qty, px), marked at these prices. Read only; None when it cannot be read."""
    try:
        s = json.loads((Path(folder) / "paper_venue.json").read_text(encoding="utf-8"))
        eq = float(s["equity"]) + sum(float(q) * (mids[c] - float(s["px"][c])) for c, q in s["qty"].items() if q and mids.get(c) and c in s["px"])
        return {"equity": round(eq, 2), **book_shape({c: float(q) for c, q in s["qty"].items()}, mids, eq, 0.0)}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def daily_closes(marks: List[dict], first_day: pd.Timestamp, base: Optional[float], now: pd.Timestamp) -> pd.DataFrame:
    """One row per finished UTC day from first_day with a close (the last finite positive mark before its midnight, within
    MARK_MAX_LAG_H): net over the previous close, which is `base` (the starting equity, flat) before the first; span is the
    days that move covers. Non-finite (NaN/Inf), non-positive, or unparseable-timestamp marks are quarantined before selection.
    base=None is the explicit "no starting equity" mode for comparison series (the stack_core paper book, gross): the first close then
    has net NaN (unscored, never invented). Any other base must be finite and positive or this raises (fail closed)."""
    if base is None:
        base_val = float("nan")
    else:
        base_val = _finite_positive(base)
        if base_val is None:
            raise ValueError(f"base equity must be finite and positive, got {base!r}")
    clean_marks: List[tuple] = []
    for x in marks or ():
        if not isinstance(x, Mapping):
            continue
        eq = _finite_positive(x.get("equity"))
        if eq is None:
            continue
        try:
            t = pd.Timestamp(x.get("at"))
        except (TypeError, ValueError):
            continue
        if pd.isna(t):
            continue
        clean_marks.append((t, eq))
    m = sorted(clean_marks, key=lambda t: t[0])
    rows, prev, prev_day = {}, base_val, first_day - pd.Timedelta(days=1)
    day = first_day
    while day + pd.Timedelta(days=1) <= now:
        end = day + pd.Timedelta(days=1)
        before = [e for t, e in m if end - pd.Timedelta(hours=MARK_MAX_LAG_H) <= t < end]
        if before:
            rows[day] = {"net": before[-1] / prev - 1, "equity": before[-1], "span": int((day - prev_day).days)}
            prev, prev_day = before[-1], day
        day = end
    return pd.DataFrame.from_dict(rows, orient="index", columns=["net", "equity", "span"]) if rows else pd.DataFrame(columns=["net", "equity", "span"])


# ------------------------------------------------------------------------------------------------ base equity (W53 truth fix)
def _finite_positive(x: Any) -> Optional[float]:
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def earliest_mark_equity(marks: List[dict]) -> Optional[float]:
    """Pure. The equity of the earliest mark with a readable time and a finite positive equity; None when there is none."""
    best: Optional[tuple] = None
    for m in marks or ():
        if not isinstance(m, Mapping):
            continue
        eq = _finite_positive(m.get("equity"))
        if eq is None:
            continue
        try:
            t = pi._naive(m.get("at"))
        except (TypeError, ValueError):
            continue
        if pd.isna(t):
            continue
        if best is None or t < best[0]:
            best = (t, eq)
    return best[1] if best else None


def _legacy_start_base(start_rec: Mapping[str, Any]) -> Optional[float]:
    """Read legacy base fields (`cap_usd`, `start_equity`, `base_equity`) persisted on pre-Wave-53 start records."""
    if not isinstance(start_rec, Mapping):
        return None
    for key in ("cap_usd", "start_equity", "base_equity"):
        val = _finite_positive(start_rec.get(key))
        if val is not None:
            return val
    return None


def _cap_drifted_from_first(first: float, cap: float) -> bool:
    """Symmetric drift check so both cap increases and cap decreases beyond INITIAL_EQUITY_DRIFT preserve historical base."""
    ratio = max(first / cap, cap / first)
    return (ratio - 1.0) > INITIAL_EQUITY_DRIFT


def resolve_initial_equity(marks: List[dict], start_rec: Mapping[str, Any], cfg_cap_usd: float) -> float:
    """Pure. The equity the record's first close is measured against:
      1. the start record's persisted `initial_equity` (finite, positive), written once on the first run;
      2. else a legacy start record base (`cap_usd` / `start_equity` / `base_equity`) when present;
      3. else the earliest valid mark's equity when it differs from today's cap_usd by more than INITIAL_EQUITY_DRIFT
         (the cap was changed after the book started: a changed cap must never rewrite the book's historical base);
      4. else cap_usd (the venue starts at the cap)."""
    if isinstance(start_rec, Mapping):
        persisted = _finite_positive(start_rec.get("initial_equity"))
        if persisted is not None:
            return persisted
        legacy_base = _legacy_start_base(start_rec)
        if legacy_base is not None:
            return legacy_base
    cap = _finite_positive(cfg_cap_usd)
    first = earliest_mark_equity(marks)
    if first is not None and (cap is None or _cap_drifted_from_first(first, cap)):
        return first
    if cap is not None:
        return cap
    raise ValueError("no usable initial equity: start record, marks and cap_usd are all missing or not finite and positive")


def initial_equity_source(marks: List[dict], start_rec: Mapping[str, Any], cfg_cap_usd: float) -> str:
    """Which branch of resolve_initial_equity applies (for the record and the repair report)."""
    if isinstance(start_rec, Mapping) and _finite_positive(start_rec.get("initial_equity")) is not None:
        return "persisted_start_record"
    if isinstance(start_rec, Mapping) and _legacy_start_base(start_rec) is not None:
        return "legacy_start_record_base"
    cap = _finite_positive(cfg_cap_usd)
    first = earliest_mark_equity(marks)
    if first is not None and (cap is None or _cap_drifted_from_first(first, cap)):
        return "earliest_mark_cap_changed_after_start"
    return "cfg_cap_usd"


def persist_initial_equity(ideas: Path, name: str, start: Mapping[str, Any], marks: List[dict], cfg_cap_usd: float) -> dict:
    """Adds `initial_equity` to <name>_start.json once (the first run, or the first run after this fix) and never moves it again, so a
    later cap_usd change cannot rewrite the base of the record. Returns the start record as stored."""
    if _finite_positive(start.get("initial_equity")) is not None:
        return dict(start)
    base = resolve_initial_equity(marks, start, cfg_cap_usd)
    rec = {**dict(start), "initial_equity": round(base, 2), "initial_equity_source": initial_equity_source(marks, start, cfg_cap_usd)}
    pi.write_durable(Path(ideas) / f"{name}_start.json", rec)
    return rec


class _DailyLock:
    """The same OS lock hl_shadow.save_daily holds on <folder>/daily.lock, so a repair never interleaves with a tick's append."""

    def __init__(self, folder: Path):
        self.path = Path(folder) / "daily.lock"
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = self.path.open("a+b")
        if self.fh.tell() == 0:
            self.fh.write(b"0")
            self.fh.flush()
        self.fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(self.fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            self.fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        finally:
            self.fh.close()
        return False


def _total(net: pd.Series) -> Optional[float]:
    r = pd.to_numeric(net, errors="coerce").dropna()
    return round(float((1 + r).prod() - 1), 6) if len(r) else None


def recompute_daily_from_marks(ideas_dir: Path, name: str, cfg_cap_usd: float, *, now: Optional[pd.Timestamp] = None,
                               write: bool = False) -> dict:
    """Owner repair: re-derive <name>_daily.parquet from <name>_marks.jsonl against the book's own initial equity (resolve_initial_equity).
    Dry run unless write=True; then the old parquet is kept once as <file>.pre_recompute, the start record gains `initial_equity` if it
    lacks it, and the rebuilt record replaces the old one under the daily lock. Imports and ticks never call this."""
    ideas = Path(ideas_dir)
    start_p = ideas / f"{name}_start.json"
    if not start_p.exists():
        return {"book": name, "status": "no_start_record"}
    start = json.loads(start_p.read_text(encoding="utf-8"))
    marks = _lines(ideas / f"{name}_marks.jsonl")
    if not marks:
        return {"book": name, "status": "no_marks"}
    now = pi._naive(now) if now is not None else pi._now()
    first = pd.Timestamp(start["first_day"])
    base = resolve_initial_equity(marks, start, cfg_cap_usd)
    source = initial_equity_source(marks, start, cfg_cap_usd)
    days = daily_closes(marks, first, base, now)
    path = ideas / f"{name}_daily.parquet"
    old = pd.read_parquet(path) if path.exists() else pd.DataFrame(columns=["net", "equity", "span"])
    out = {"book": name, "status": "dry_run", "initial_equity": round(base, 2), "initial_equity_source": source, "cfg_cap_usd": cfg_cap_usd,
           "old_days": int(len(old)), "new_days": int(len(days)),
           "old_total_return": _total(old["net"]) if len(old) else None, "new_total_return": _total(days["net"]) if len(days) else None,
           "old_first_net": round(float(old["net"].iloc[0]), 6) if len(old) else None,
           "new_first_net": round(float(days["net"].iloc[0]), 6) if len(days) else None,
           "last_equity": round(float(days["equity"].iloc[-1]), 2) if len(days) else None}
    out["changed"] = (out["old_days"] != out["new_days"]) or (out["old_total_return"] != out["new_total_return"])
    if not write:
        return out
    if _finite_positive(start.get("initial_equity")) is None:
        persist_initial_equity(ideas, name, start, marks, cfg_cap_usd)
    with _DailyLock(ideas):
        backup = path.with_name(path.name + RECOMPUTE_BACKUP_SUFFIX)
        if path.exists() and not backup.exists():
            shutil.copy2(path, backup)
        tmp = path.with_name(path.name + ".tmp_recompute")
        try:
            days.to_parquet(tmp)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    out["status"] = "written"
    out["backup"] = (path.name + RECOMPUTE_BACKUP_SUFFIX) if path.exists() else None
    return out


def release_trip(venue: TwinVenue, state: Path, ideas: Path, now: pd.Timestamp) -> Optional[dict]:
    """A trip held TRIP_HOLD_H: cleared, with a fresh peak and day start at the book's value now. The trip's record says when."""
    trips = _lines(Path(ideas) / f"{NAME}_trips.jsonl")
    open_ = [t for t in trips if "at" in t and not any(r.get("cleared_trip") == t["at"] for r in trips)]
    if not open_ or now - pd.Timestamp(open_[-1]["at"]) < pd.Timedelta(hours=TRIP_HOLD_H):
        return None
    st = hx._load(Path(state) / "risk.json")
    if not st.get("tripped"):
        return None
    eq = venue.account()[0]
    hx._save(Path(state) / "risk.json", {"peak": eq, "day": str(now.date()), "day_start": eq, "real": {}})
    rec = {"cleared_trip": open_[-1]["at"], "cleared_at": now.isoformat(), "equity": round(eq, 2), "why": st["tripped"]}
    _append(Path(ideas) / f"{NAME}_trips.jsonl", rec)
    return rec


def pilot_target_legs(targets_body: Optional[dict], carry_mult: float = float(mn.MAINNET_CORE_CARRY_MULT),
                      max_coin: float = float(mn.MAX_COIN), max_gross: float = float(mn.MAX_GROSS)) -> Dict[str, float]:
    """Pure, deterministic pilot-cap target legs: carry scaled by carry_mult, clipped to +/-max_coin per coin,
    scaled down proportionally if gross exceeds max_gross, and strictly zero HYPE spot hedge (mainnet envelope)."""
    if not isinstance(targets_body, dict):
        return {}
    raw = targets_body.get("binance_sleeve_perps") or {}
    legs: Dict[str, float] = {}
    for coin, w in raw.items():
        try:
            wf = float(w) * float(carry_mult)
        except (TypeError, ValueError):
            continue
        if wf == 0.0:
            continue
        if max_coin > 0:
            wf = max(-max_coin, min(max_coin, wf))
        legs[str(coin)] = wf
    gross = sum(abs(v) for v in legs.values())
    if max_gross > 0 and gross > max_gross:
        scale = max_gross / gross
        legs = {c: v * scale for c, v in legs.items()}
    return {c: round(v, 8) for c, v in sorted(legs.items()) if abs(v) > 1e-10}


def write_pilot_targets(out_path: Path = PILOT_LEDGER_TARGETS, source_targets: Path = Path("state/fund/hl_shadow/hl_core_targets.json"),
                        now: Optional[pd.Timestamp] = None) -> dict:
    """Write the pilot book's ledger-ready targets JSON (`kind: "band"` schema: `{"as_of", "weight", "legs"}`) atomically."""
    now = now or pi._now()
    src = Path(source_targets)
    body = json.loads(src.read_text(encoding="utf-8")) if src.exists() else {}
    legs = pilot_target_legs(body)
    payload = {
        "as_of": str(body.get("as_of") or now.date()),
        "updated": now.isoformat(timespec="seconds"),
        "weight": 1.0,
        "spec": {"carry_mult": float(mn.MAINNET_CORE_CARRY_MULT), "max_coin": float(mn.MAX_COIN), "max_gross": float(mn.MAX_GROSS), "hedge": False},
        "legs": legs,
    }
    pi.write_durable(Path(out_path), payload)
    return payload


def tick(now: Optional[pd.Timestamp] = None, ideas: Path = pi.STATE, state: Path = STATE, cfg: Optional[dict] = None,
         make: Optional[Callable[[Path, pd.Timestamp, dict], TwinVenue]] = None, other: Path = TESTNET_BOOK) -> dict:
    """One hourly pass, if switched on (state/fund/paper_ideas/ENABLED_pilot_twin). Nothing before the first scored day: the book enters
    at that day's first pass, from flat, at the config's cap."""
    now = now or pi._now()
    if not pi.enabled(NAME, ideas):
        return {"status": "off"}
    try:
        write_pilot_targets(now=now)
    except Exception:
        pass
    start = pi.start_record(NAME, ideas, read_weeks=READ_WEEKS, decide_weeks=None)     # a record: read at 8 weeks, decides nothing
    first = pd.Timestamp(start["first_day"])
    if now < first:
        return {"status": "waiting", "first_day": start["first_day"]}
    cfg = cfg or mn.config()
    start = persist_initial_equity(ideas, NAME, start, _lines(Path(ideas) / f"{NAME}_marks.jsonl"), cfg["cap_usd"])   # once; never moved
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    with se.state_lock(wait_s=LOCK_WAIT_S, path=state / ".lock"):      # its own lock: never the testnet runners' or the pilot's
        venue = (make or build)(state, now, cfg)
        released = release_trip(venue, state, ideas, now)
        rec = se.run(state=state, now=now, built=(venue, mn.NoSpot(state)), **twin_kwargs(cfg, state))
        eq, qty, mids = venue.real_equity(), dict(venue.s["qty"]), venue.mids()
    shape = book_shape(qty, mids, min(eq, venue.cap), venue.cap)
    fills = [f for f in rec.get("fills") or [] if isinstance(f, dict)]
    traded = sum(abs(float(f.get("filled_qty") or 0.0)) * float(f.get("avg_px") or 0.0) for f in fills if f.get("ok"))
    skipped = rec.get("skipped") or {}
    st = hx._load(state / "risk.json")
    mark = {"at": now.isoformat(), "equity": round(eq, 2), "status": rec.get("status"), "runner": cfg.get("runner"), **shape,
            "turnover": round(traded / max(min(eq, venue.cap), 1e-9), 4),
            "under_min": sum(1 for v in skipped.values() if "minimum" in str(v)), "not_openable": sum(1 for v in skipped.values() if str(v).startswith((NOT_OPENABLE, "not listed"))),
            "carry_note": next((n for n in rec.get("notes") or [] if str(n).startswith("carry at")), None), "tripped": st.get("tripped"),
            "stack_core_paper": mark_other(other, mids)}
    _append(Path(ideas) / f"{NAME}_marks.jsonl", mark)
    trips = _lines(Path(ideas) / f"{NAME}_trips.jsonl")
    if st.get("tripped") and not any("at" in t and not any(r.get("cleared_trip") == t["at"] for r in trips) for t in trips):
        _append(Path(ideas) / f"{NAME}_trips.jsonl", {"at": now.isoformat(), "why": st["tripped"], "equity": round(eq, 2)})
        trips = _lines(Path(ideas) / f"{NAME}_trips.jsonl")
    marks = _lines(Path(ideas) / f"{NAME}_marks.jsonl")
    days = daily_closes(marks, first, resolve_initial_equity(marks, start, cfg["cap_usd"]), now)   # the book's own base, never today's cap
    stored = pi._store(ideas, NAME, days)
    return {**start, **summarise(stored, marks, trips, first, now), "status": rec.get("status"), "released": released,
            "gross": shape["gross"], "net": shape["net"], "legs_at_cap": shape["legs_at_cap"], "legs": shape["legs"]}


def summarise(daily: pd.Series, marks: List[dict], trips: List[dict], first: pd.Timestamp, now: pd.Timestamp) -> dict:
    """A record, not a test: return, drawdown, trips, coverage, and the paired daily difference against the testnet stack_core paper book
    marked at the same prices and scaled to the twin's gross (the draft). RECORDING, then READ DUE at 8 weeks, or SHORT RECORD under 90 %."""
    r = daily.dropna()
    eq = (1 + r).cumprod()
    cal = max(int((now.floor("D") - first).days), 0)
    cover = len(r) / cal if cal else 0.0
    out = {"days": int(len(r)), "calendar_days": cal, "coverage": round(cover, 3), "total": round(float(eq.iloc[-1] - 1), 5) if len(r) else 0.0,
           "max_dd": round(float((1 - eq / eq.cummax().clip(lower=1.0)).max()), 5) if len(r) else 0.0,
           "trips": sum(1 for t in trips if "at" in t), "sharpe": round(pi.sharpe(r), 3)}
    other = daily_closes([{"at": m["at"], "equity": (m.get("stack_core_paper") or {}).get("equity")} for m in marks if (m.get("stack_core_paper") or {}).get("equity")],
                         first, None, now)
    gross = daily_closes([{"at": m["at"], "equity": m.get("gross")} for m in marks if m.get("gross")], first, None, now)
    ogross = daily_closes([{"at": m["at"], "equity": (m.get("stack_core_paper") or {}).get("gross")} for m in marks if (m.get("stack_core_paper") or {}).get("gross")],
                          first, None, now)
    if len(other) > 2 and len(r):
        k = (gross["equity"] / ogross["equity"]).shift(1)    # yesterday's gross ratio scales today's return
        o = other["net"].where(other["span"] == 1) * k
        diff = (r - o).dropna()
        out["paired_vs_stack_core_bp_day"] = round(float(diff.mean() * 1e4), 3) if len(diff) else None
        out["paired_days"] = int(len(diff))
    weeks = cal / 7
    out["verdict"] = "RECORDING" if weeks < READ_WEEKS else ("READ DUE" if cover >= MIN_COVER else "SHORT RECORD")
    return out


REPAIRABLE_BOOKS = (NAME, "netted_pilot_twin")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m apex.fund.pilot_twin", description=__doc__.splitlines()[0])
    ap.add_argument("--recompute-daily", action="store_true",
                    help="Owner repair: rebuild <book>_daily.parquet from <book>_marks.jsonl against the book's own initial equity.")
    ap.add_argument("--write", action="store_true", help="With --recompute-daily: write the rebuilt record (default: dry run).")
    ap.add_argument("--book", choices=REPAIRABLE_BOOKS + ("both",), default="both")
    ap.add_argument("--ideas", default=str(pi.STATE), help="paper_ideas folder (default: state/fund/paper_ideas)")
    args = ap.parse_args(argv)
    if not args.recompute_daily:
        print(json.dumps(tick(), indent=1, default=str))
        return 0
    cap = float(mn.config()["cap_usd"])
    names = REPAIRABLE_BOOKS if args.book == "both" else (args.book,)
    out = [recompute_daily_from_marks(Path(args.ideas), n, cap, write=args.write) for n in names]
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
