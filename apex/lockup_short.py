"""lockup_short: the unlock effect moved to equities on xyz. Rules: docs/pending/lockup_short.md.

python -m apex.lockup_short run                  development: the lockup expiries whose windows closed before registration
python -m apex.lockup_short run --open-holdout   the forward reading: once, only after development passed and 10 forward events have closed
python -m apex.lockup_short count                events by period and status from the table's dates and the bars' dates; reads no price

Why. Supply about to reach insiders and early investors is what predicted in crypto (unlock_short 149, unlock_30 152, the curve 167 to 175).
A stock has the same event with a date known months ahead: the IPO lockup expiry, usually 180 days after the prospectus, when pre-IPO holders
may first sell. So: short each xyz single stock from five sessions before its expiry to five after, hedged with xyz:SP500 at its 60-day beta.

The unlock modules (hl_size.unlock_signal, hl_supply) read DefiLlama's token schedules as a continuous unlocked-supply series; a share lockup is
one dated step with no schedule behind it, so none of their functions applies and none is imitated here. What is reused is the stock-event
machinery that has been run on these markets: hl_events.stock_beta (60-day beta to the index, known the day before, clipped 0 to 3) and
hl_events.session_of, hl_xyz.load (finished daily bars and hourly funding of every xyz market) and hl_xyz._held_funding.

The event table is docs/lockup_short_events.csv, written from each IPO's prospectus before any price of that stock is read here. Each row says
when it was added. A forward event counts only if its row was added before its window's first session. The development rows are frozen at the
first development reading (their hash is written to reports/lockup_short_dev_frozen.txt), and a later run refuses them if they have changed.

Nothing here sends an order, reads a key or writes anything a book reads. It writes reports/lockup_short_<time>.json and the freeze file only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import hl_xyz as x
from .broad import RISK_UNIT
from .hl_events import session_of, stock_beta

NAME = "lockup_short"
EVENTS = Path("docs/lockup_short_events.csv")
FROZEN = Path("reports/lockup_short_dev_frozen.txt")
OPENED = Path("reports/lockup_short_holdouts_opened.txt")
REPORTS = Path("reports")
REG_DATE = pd.Timestamp("2026-11-20")             # registration: development windows closed on or before it, forward windows open after it
HEDGE = "xyz:SP500"
PRE, POST = 5, 5                                  # sessions held before and after the expiry session
SIDE_BP = 10.0                                    # a side, on the stock and on the hedge
VOL_DAYS = 30                                     # each event at RISK_UNIT (1 %) daily risk on the stock leg, from 30 days of returns through entry
LOCKUP_DAYS = 180                                 # when a row gives the IPO date and no stated expiry
CONTROL_DRAWS, SEED = 200, 8180
DEV_MIN_EVENTS = 3
FWD_MIN_EVENTS, T_MIN = 10, 2.0
QUIET_SESSIONS = 20                               # a control stock has no event of its own within this many sessions of the window
COLUMNS = ["market", "ipo_date", "expiry", "lockup_days", "source", "added"]
# Not single stocks: indices, commodities, currencies, funds and levered funds named anywhere in this repo. The control draws from the rest.
NOT_STOCKS = frozenset(x.INDICES + tuple(f"xyz:{n}" for n in (
    "GOLD", "SILVER", "CL", "BRENTOIL", "NATGAS", "COPPER", "PLATINUM", "PALLADIUM", "EUR", "GBP", "JPY", "JP225", "KR200", "NIFTY", "EWJ", "EWY",
    "SMH", "SOXL", "KORU", "SNXX", "TLT", "BTC", "DRAM")))


# ------------------------------------------------------------------------------------------------ the table
def read_events(path: Optional[Path] = None) -> pd.DataFrame:
    """The table with each row's expiry: the stated date, else the IPO date plus its lockup days (180 when blank)."""
    p = Path(path) if path is not None else EVENTS
    if not p.exists():
        return pd.DataFrame(columns=COLUMNS + ["expiry_at"])
    t = pd.read_csv(p, dtype=str, comment="#").fillna("")
    for c in COLUMNS:
        if c not in t:
            t[c] = ""
    days = pd.to_numeric(t["lockup_days"], errors="coerce").fillna(LOCKUP_DAYS)
    stated = pd.to_datetime(t["expiry"], errors="coerce")
    t["expiry_at"] = stated.where(stated.notna(), pd.to_datetime(t["ipo_date"], errors="coerce") + pd.to_timedelta(days, unit="D"))
    t["added_at"] = pd.to_datetime(t["added"], errors="coerce")
    return t[t["market"].str.len() > 0].reset_index(drop=True)


def sessions(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """US cash sessions among the xyz daily bars: weekdays less the NYSE Monday holidays hl_xyz lists."""
    d = pd.DatetimeIndex(index).normalize()
    return d[(d.dayofweek < 5) & ~d.isin(pd.DatetimeIndex(x.US_HOLIDAY_MONDAYS))]


@dataclass
class Window:
    market: str
    expiry: pd.Timestamp
    first: pd.Timestamp            # the first session held over (expiry session - PRE)
    entry: pd.Timestamp            # the close the short is entered at: the session before `first`
    exit: pd.Timestamp             # the close it is left at: expiry session + POST
    added: Optional[pd.Timestamp]


def window(market: str, expiry: pd.Timestamp, S: pd.DatetimeIndex, added: Optional[pd.Timestamp] = None) -> Optional[Window]:
    e = session_of(S, pd.Timestamp(expiry).normalize())
    if e < 0 or e - PRE - 1 < 0 or e + POST >= len(S):
        return None
    return Window(market, pd.Timestamp(expiry), S[e - PRE], S[e - PRE - 1], S[e + POST], added)


def windows(ev: pd.DataFrame, S: pd.DatetimeIndex) -> List[Window]:
    out = []
    for _, r in ev.iterrows():
        if pd.isna(r["expiry_at"]):
            continue
        w = window(r["market"], r["expiry_at"], S, None if pd.isna(r["added_at"]) else r["added_at"])
        if w is not None:
            out.append(w)
    return out


def period_of(w: Window, reg: pd.Timestamp = REG_DATE) -> str:
    if w.exit <= reg:
        return "development"
    if w.first > reg:
        return "forward"
    return "straddles registration"


def counts_valid(w: Window, period: str) -> Tuple[bool, str]:
    """A forward row must have been added before its window's first session; a development row is guarded by the freeze instead."""
    if period == "forward" and (w.added is None or not w.added < w.first):
        return False, "row added on or after the window opened"
    return True, ""


# ------------------------------------------------------------------------------------------------ one event
def event_return(d: Dict[str, object], market: str, w: Window, beta: pd.DataFrame, cost_mult: float = 1.0) -> Optional[dict]:
    """Short the stock at 1 % daily risk from the entry close to the exit close, long the index at the stock's beta known at entry. Costs a
    side on both legs in and out; hourly funding paid on what each leg held (a short with positive funding receives). None without prices."""
    P: pd.DataFrame = d["P"]
    if market not in P or HEDGE not in P or w.entry not in P.index or w.exit not in P.index:
        return None
    s, h = P[market], P[HEDGE]
    hist = s[:w.entry].pct_change(fill_method=None).dropna().iloc[-VOL_DAYS:]
    if len(hist) < VOL_DAYS or not hist.std() > 0 or pd.isna(s.get(w.exit)) or pd.isna(s.get(w.entry)) or pd.isna(h.get(w.entry)) or pd.isna(h.get(w.exit)):
        return None
    size = RISK_UNIT / float(hist.std())
    b = float(beta[market].get(w.entry, 1.0)) if market in beta else 1.0
    stock = -size * (float(s[w.exit]) / float(s[w.entry]) - 1.0)
    hedge = size * b * (float(h[w.exit]) / float(h[w.entry]) - 1.0)
    H: pd.DataFrame = d["H"]
    a, z = w.entry + pd.Timedelta(days=1), w.exit + pd.Timedelta(days=1)     # a daily bar's close is the end of its UTC day
    f_s = float(x._held_funding(H[[market]], a, z).iloc[0]) if market in H else 0.0
    f_h = float(x._held_funding(H[[HEDGE]], a, z).iloc[0]) if HEDGE in H else 0.0
    funding = -size * f_s + size * b * f_h                                 # paid by the book: the short pays minus the stock's funding
    cost = 2 * (size + size * b) * SIDE_BP * 1e-4 * cost_mult
    return {"market": market, "expiry": str(w.expiry.date()), "entry": str(w.entry.date()), "exit": str(w.exit.date()), "size": size, "beta": b,
            "stock": stock, "hedge": hedge, "funding": funding, "cost": cost, "net": stock + hedge - funding - cost}


def _t(v: np.ndarray) -> float:
    return float(v.mean() / (v.std(ddof=1) / math.sqrt(len(v)))) if len(v) > 2 and v.std(ddof=1) > 0 else 0.0


# ------------------------------------------------------------------------------------------------ the control
def control_pool(d: Dict[str, object], ev: pd.DataFrame) -> List[str]:
    return sorted(c for c in d["P"].columns if str(c).startswith("xyz:") and c not in NOT_STOCKS and c not in set(ev["market"]))


def quiet(market: str, w: Window, all_w: List[Window], S: pd.DatetimeIndex) -> bool:
    """No event of this market's own within QUIET_SESSIONS sessions of the window."""
    lo, hi = S.searchsorted(w.first) - QUIET_SESSIONS, S.searchsorted(w.exit) + QUIET_SESSIONS
    for o in all_w:
        if o.market == market and S.searchsorted(o.exit) >= lo and S.searchsorted(o.first) <= hi:
            return False
    return True


def controls(d: Dict[str, object], events: List[Window], all_w: List[Window], pool: List[str], beta: pd.DataFrame, S: pd.DatetimeIndex,
             draws: int = CONTROL_DRAWS, seed: int = SEED) -> np.ndarray:
    """Each draw: every event's window on a random xyz stock with no event near it, through the same sizing, hedge, funding and costs; the
    draw's mean event return. A stock without the prices for that window is redrawn, up to 20 times, then that event is left out of the draw."""
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(draws):
        got = []
        for w in events:
            for _ in range(20):
                if not pool:
                    break
                c = pool[int(rng.integers(0, len(pool)))]
                if not quiet(c, w, all_w, S):
                    continue
                r = event_return(d, c, Window(c, w.expiry, w.first, w.entry, w.exit, w.added), beta)
                if r is not None:
                    got.append(r["net"])
                    break
        out.append(float(np.mean(got)) if got else np.nan)
    return np.array(out, float)


# ------------------------------------------------------------------------------------------------ the bar
def evaluate(d: Dict[str, object], ev: pd.DataFrame, period: str, draws: int = CONTROL_DRAWS, reg: pd.Timestamp = REG_DATE) -> dict:
    S = sessions(d["P"].index)
    all_w = windows(ev, S)
    mine, skipped = [], []
    for w in all_w:
        if period_of(w, reg) != period:
            continue
        ok, why = counts_valid(w, period)
        (mine if ok else skipped).append(w if ok else (w.market, str(w.expiry.date()), why))
    P: pd.DataFrame = d["P"]
    beta = stock_beta(P.drop(columns=[HEDGE]), P[HEDGE]) if HEDGE in P else pd.DataFrame(index=P.index)
    rows = [r for r in (event_return(d, w.market, w, beta) for w in mine) if r is not None]
    used = [w for w in mine if event_return(d, w.market, w, beta) is not None]
    net = np.array([r["net"] for r in rows], float)
    ctrl = controls(d, used, all_w, control_pool(d, ev), beta, S, draws) if len(rows) else np.array([])
    ctrl = ctrl[~np.isnan(ctrl)]
    double = np.array([event_return(d, w.market, w, beta, cost_mult=2.0)["net"] for w in used], float)
    return {"events": len(rows), "mean_net": float(net.mean()) if len(net) else 0.0, "t": _t(net),
            "mean_net_double_cost": float(double.mean()) if len(double) else 0.0,
            "control_mean": float(ctrl.mean()) if len(ctrl) else 0.0, "control_sd": float(ctrl.std()) if len(ctrl) else 0.0,
            "control_draws": int(len(ctrl)), "rows": rows, "not_counted": skipped,
            "no_prices": [(w.market, str(w.expiry.date())) for w in mine if w not in used]}


def passes_dev(m: dict) -> bool:
    """Development, on the expiries before registration: at least 3 events, mean net above zero and above the control's mean."""
    return m["events"] >= DEV_MIN_EVENTS and m["mean_net"] > 0 and m["mean_net"] > m["control_mean"]


def passes_forward(m: dict) -> bool:
    """The draft's bar on the forward events: at least 10, mean net above zero with t of 2 or more, above the control's mean plus 2 sd."""
    return m["events"] >= FWD_MIN_EVENTS and m["mean_net"] > 0 and m["t"] >= T_MIN and m["mean_net"] > m["control_mean"] + 2 * m["control_sd"]


# ------------------------------------------------------------------------------------------------ freeze, count, run
def dev_hash(ev: pd.DataFrame, S: pd.DatetimeIndex, reg: pd.Timestamp = REG_DATE) -> Optional[str]:
    """The development events' identity, or None when there are none (then nothing is read and nothing is frozen)."""
    keys = sorted(f"{w.market}|{w.expiry.date()}" for w in windows(ev, S) if period_of(w, reg) == "development")
    return hashlib.sha256("\n".join(keys).encode()).hexdigest() if keys else None


def check_frozen(h: Optional[str], path: Optional[Path] = None) -> Tuple[bool, str]:
    """The first development reading with any event writes the hash of its events; any later reading must find the same events."""
    p = Path(path) if path is not None else FROZEN
    if h is None:
        return (not p.exists()), ("no development events yet; nothing frozen" if not p.exists() else "the development events changed after the first reading")
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(h + "\n", encoding="utf-8")
        return True, "development events frozen now"
    old = p.read_text(encoding="utf-8").split()[0]
    return (old == h), ("same development events as the first reading" if old == h else "the development events changed after the first reading")


def count(ev: pd.DataFrame, S: pd.DatetimeIndex, now: Optional[pd.Timestamp] = None, reg: pd.Timestamp = REG_DATE) -> dict:
    """From dates alone: events by period, and forward events closed by now."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    out = {"development": 0, "forward": 0, "forward_closed": 0, "straddles registration": 0, "forward_not_counted": 0}
    for w in windows(ev, S):
        p = period_of(w, reg)
        if p == "forward" and not counts_valid(w, p)[0]:
            out["forward_not_counted"] += 1
            continue
        out[p] += 1
        if p == "forward" and w.exit + pd.Timedelta(days=1) <= now:
            out["forward_closed"] += 1
    return out


def _note_opened(name: str = NAME, path: Optional[Path] = None) -> None:
    path = Path(path) if path is not None else OPENED
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and name in path.read_text(encoding="utf-8").split():
        print(f"note: {name}'s forward reading was opened before, so this repeats the same numbers and is not new evidence", flush=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: bool = False, data: Optional[Callable] = None, events: Optional[Path] = None, draws: int = CONTROL_DRAWS,
        now: Optional[pd.Timestamp] = None, frozen: Optional[Path] = None, opened: Optional[Path] = None) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    d = (data or x.load)()
    ev = read_events(events)
    S = sessions(d["P"].index)
    out: dict = {"study": NAME, "registered": "docs/pending/lockup_short.md (2026-11-20, before any run)", "table": str(events or EVENTS),
                 "rows": int(len(ev)), "counts": count(ev, S, now), "holdout": None}
    same, note = check_frozen(dev_hash(ev, S), frozen)
    if not same:
        out["development"] = {"refused": note, "passes": False}
        print(f"{NAME}: {note}; nothing is read", flush=True)
    else:
        dev = evaluate(d, ev, "development", draws)
        out["development"] = {**dev, "passes": passes_dev(dev), "freeze": note}
        print(f"{NAME} development: {dev['events']} events, mean net {dev['mean_net']:+.4f} (t {dev['t']:.2f}), control mean {dev['control_mean']:+.4f} "
              f"sd {dev['control_sd']:.4f}. {'PASSES development' if out['development']['passes'] else 'fails development: the forward reading stays locked'}", flush=True)
    ok = bool(out["development"]["passes"])
    if open_holdout and not ok:
        out["holdout"] = {"refused": "development did not pass, so the forward reading stays locked"}
        print("the forward reading is opened only after a development pass", flush=True)
    elif open_holdout and out["counts"]["forward_closed"] < FWD_MIN_EVENTS:
        out["holdout"] = {"refused": f"{out['counts']['forward_closed']} of {FWD_MIN_EVENTS} forward events have closed; nothing read"}
        print(out["holdout"]["refused"], flush=True)
    elif open_holdout:
        _note_opened(path=opened)
        h = evaluate(d, ev, "forward", draws)
        out["holdout"] = {**h, "passes": passes_forward(h)}
        print(f"{NAME} FORWARD: {h['events']} events, mean net {h['mean_net']:+.4f} (t {h['t']:.2f}), control mean {h['control_mean']:+.4f} sd {h['control_sd']:.4f}. "
              f"{'PASSES: a forward paper book may be registered' if out['holdout']['passes'] else 'fails'}", flush=True)
    out["verdict"] = "PASS" if ok and out["holdout"] and out["holdout"].get("passes") else ("PASSES DEVELOPMENT" if ok else "FAIL")
    return out


def write_report(out: dict, root: Optional[Path] = None, now: Optional[pd.Timestamp] = None) -> Path:
    root = Path(root) if root is not None else REPORTS
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    root.mkdir(parents=True, exist_ok=True)
    p = root / f"{out['study']}_{now.strftime('%Y%m%dT%H%M%SZ')}.json"
    p.write_text(json.dumps(out, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run", "count"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, default=None, choices=[NAME],
                    help="the research queue passes its reading name after it: 'lockup_short holdout lockup_short'")
    a = ap.parse_args(argv)
    if a.cmd == "count":
        d = x.load()
        print(json.dumps(count(read_events(), sessions(d["P"].index)), indent=1), flush=True)
        return 0
    out = run(open_holdout=bool(a.open_holdout))
    print(f"report: {write_report(out)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
