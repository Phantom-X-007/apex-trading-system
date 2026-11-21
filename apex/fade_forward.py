"""The shared engine of three weekend-fade studies judged on forward weekends only: `fade_cross_only`, `fade_residual` and `fade_index_hedged`
(docs/pending/<name>.md, written 2026-11-21 before any run).

Why forward only. HL_EDGE section 11, after `night_fade` (cluster 68) failed its holdout: "No further variants of a closed-session fade will be
run on these dates, as more of them would only produce a lucky one." The dates are the `xyz` record weekend_fade itself read, its development
and its holdout (2025-10-13 to 2026-11-06), and the weekends since then have been read by weekend_fade's own forward record. The fade grid's
PBO is already 0.6 (reports/stress_committee_20261121T011026Z.md). So these three variants count only weekends whose Saturday reference bar
opens after their registration: the first is the weekend of Sunday FORWARD_FROM. What runs on the seen dates is a build check that compares
returns with weekend_fade's own, never a Sharpe, so no performance is read into anything (as `xyz_mom` did); `fade_cross_only` adds a
restatement labelled NOT EVIDENCE that its registration allows to argue for less risk only.

The weekend arithmetic is weekend_fade's: hl_xyz.fade_event, called here weekend by weekend exactly as weekend_fade calls it (the stamps,
the Friday figures, delist_exit as the forward records use it). tests/test_fade_forward.py holds this loop equal to weekend_fade itself.
A weekend counts once all four of its 4-hour stamps are finished bars (weekend_fade's own condition); one that must wait for a stop to be
confirmed is not yet counted. Research only: nothing here places an order or writes a file any book reads.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import hl_xyz as x
from . import trials
from .backtest.metrics import deflated_sharpe, probabilistic_sharpe, sharpe
from .hl_angles import weekend_t
from .hl_edge import FIRM_VAR_SR

HOUR = x.HOUR
FORWARD_FROM = pd.Timestamp("2026-11-29")       # the first counted Sunday: its reference bar (Saturday 00:00) opens after the registration week
SEEN = ("2025-10-13", "2026-11-06")              # weekend_fade's development and holdout, read 2026-11-06: build checks only
MIN_WEEKENDS = 26                                 # weekend_fade's own forward verdict is at 26 weeks
MIN_TRADED = 15                                   # holiday_fade's floor of traded events
WAIT_WEEKENDS = 52                                # with fewer traded weekends than MIN_TRADED by then, the verdict opens and fails as under-powered
HOLD_SHARPE = x.HOLD_SHARPE                       # 0.5, the repo's holdout survival bar
DRAWS = 200                                       # weekend_fade's random-side control, as audit drafts 5 and 8 asked
CONTROL_PCT = 95
FADE_DD_LIMIT = x.GUARD_FADE_DD                   # 0.15: cluster 74 cuts a fade sleeve to nothing at this drawdown from its own peak
REPORTS = Path("reports")


# ------------------------------------------------------------------------------------------------ one weekend
def stamps(s: pd.Timestamp, stale_info: bool = False) -> Dict[str, pd.Timestamp]:
    """weekend_fade's stamps for the weekend of Sunday s (each a 4-hour bar's open, so its close is 4 hours later): the reference at Saturday
    00:00, the signal at Sunday 20:00 (16:00 when stale), in at Sunday 20:00, out at Monday 04:00, and Friday's daily figures."""
    return {"ref": s - 28 * HOUR, "info": s + (12 if stale_info else 16) * HOUR, "entry": s + 16 * HOUR, "exit": s + 24 * HOUR,
            "fri": s - pd.Timedelta(days=2)}


def prepare(d: Dict[str, object]) -> Dict[str, object]:
    """weekend_fade's Friday figures: trailing median volume, 30-day volatility and the slippage tier, all from daily bars that only look back."""
    med = x.median_usd(d["Q"])
    return {"med": med, "vol": np.log(d["P"]).diff().rolling(30, min_periods=10).std(), "slip": x.slip_bp(med)}


def builder(d: Dict[str, object], columns: Optional[List[str]] = None) -> pd.DataFrame:
    """The `xyz` 4-hour closes weekend_fade trades, optionally restricted to `columns` (the restriction never changes Friday's figures)."""
    C = d["H4"][[c for c in d["H4"].columns if str(c).startswith("xyz:")]]
    return C if columns is None else C[[c for c in C.columns if c in set(columns)]]


def complete(d: Dict[str, object], s: pd.Timestamp, prep: Dict[str, object], stale_info: bool = False) -> bool:
    """weekend_fade's condition (all four stamps are finished bars, Friday's figures exist) and, for a forward count, the newest bar at least
    hl_xyz.STOP_CONFIRM_H past the exit, so a market whose data stopped has a confirmed stop and fade_event never has to wait (HL_EDGE 95)."""
    st = stamps(s, stale_info)
    idx = d["H4"].index
    return (all(st[k] in idx for k in ("ref", "info", "entry", "exit")) and st["fri"] in prep["med"].index
            and idx.max() >= st["exit"] + x.STOP_CONFIRM_H * HOUR)


def weekend(d: Dict[str, object], s: pd.Timestamp, prep: Dict[str, object], columns: Optional[List[str]] = None, stale_info: bool = False,
            cost_mult: float = 1.0, standard_fee: bool = False, rng: Optional[np.random.Generator] = None, delist_exit: bool = True,
            move: Optional[pd.Series] = None) -> Optional[Tuple[float, int, pd.DataFrame]]:
    """One weekend through hl_xyz.fade_event as weekend_fade calls it: (return at one times capital, trades, legs) or None when it is not
    complete, nothing traded, or a stop must be confirmed first."""
    if not complete(d, s, prep, stale_info):
        return None
    C = builder(d, columns)
    if not C.shape[1]:
        return None
    st = stamps(s, stale_info)
    out: dict = {}
    got = x.fade_event(C, d["H"], prep["med"], prep["vol"], prep["slip"], x.fee_bp(d["growth"], C.columns, standard_fee), st["ref"], st["info"],
                       st["entry"], st["exit"], st["fri"], rng=rng, cost_mult=cost_mult, delist_exit=delist_exit, live=d.get("live"),
                       move=move, legs_out=out)
    return None if got is None else (got[0], got[1], out["legs"])


def sundays(d: Dict[str, object], start: Optional[pd.Timestamp] = None, end: Optional[pd.Timestamp] = None) -> List[pd.Timestamp]:
    C = d["H4"]
    if not len(C):
        return []
    out = pd.date_range(C.index[0].floor("D"), C.index[-1].floor("D"), freq="W-SUN")
    if start is not None:
        out = out[out >= pd.Timestamp(start)]
    if end is not None:
        out = out[out <= pd.Timestamp(end)]
    return list(out)


def plain_fade(d: Dict[str, object], start=None, end=None, delist_exit: bool = False, **kw) -> pd.Series:
    """weekend_fade's per-weekend returns (indexed by the exit Monday) through this loop; used by the build checks and the tests."""
    prep, rows = prepare(d), {}
    for s in sundays(d, start, end):
        got = weekend(d, s, prep, delist_exit=delist_exit, **kw)
        if got is not None:
            rows[s + pd.Timedelta(days=1)] = got[0]
    return pd.Series(rows, dtype=float).sort_index()


# ------------------------------------------------------------------------------------------------ a book over many weekends
WeekendFn = Callable[..., Optional[Tuple[float, int]]]        # (d, s, prep, stale_info=, cost_mult=, standard_fee=, rng=) -> (ret, trades)


def run_book(d: Dict[str, object], fn: WeekendFn, start: pd.Timestamp, end: Optional[pd.Timestamp] = None, **kw) -> Dict[str, object]:
    """fn on every complete weekend from start: the weekly returns (0 for a complete weekend with no trade), which traded, and trades."""
    prep = prepare(d)
    rows, traded, trades = {}, {}, 0
    for s in sundays(d, start, end):
        if not complete(d, s, prep, kw.get("stale_info", False)):
            continue
        got = fn(d, s, prep, **kw)
        mon = s + pd.Timedelta(days=1)
        if got is None:
            rows[mon], traded[mon] = 0.0, False
            continue
        rows[mon], traded[mon] = float(got[0]), True
        trades += int(got[1])
    r = pd.Series(rows, dtype=float).sort_index()
    return {"weekly": r, "traded": pd.Series(traded, dtype=bool).reindex(r.index), "trades": trades}


def daily(weekly: pd.Series) -> pd.Series:
    """weekend_fade's scoring: each weekend's return on its exit Monday, every other day of the span at zero."""
    if not len(weekly):
        return pd.Series(dtype=float)
    return weekly.reindex(pd.date_range(weekly.index[0], weekly.index[-1], freq="D"), fill_value=0.0)


def score(weekly: pd.Series, traded: Optional[pd.Series] = None, n_trials: Optional[int] = None) -> dict:
    n = trials.REGISTRY_TRIALS if n_trials is None else n_trials
    r = daily(weekly)
    eq = (1 + weekly).cumprod()
    return {"weekends": int(len(weekly)), "traded": int(traded.sum()) if traded is not None else int((weekly != 0).sum()),
            "from": str(weekly.index[0].date()) if len(weekly) else None, "to": str(weekly.index[-1].date()) if len(weekly) else None,
            "sharpe": round(sharpe(r, 365), 3) if len(r) > 1 else 0.0, "mean_weekend": round(float(weekly.mean()), 6) if len(weekly) else 0.0,
            "t": round(weekend_t(weekly), 3), "total": round(float(eq.iloc[-1] - 1), 5) if len(eq) else 0.0,
            "max_dd": round(float((1 - eq / eq.cummax()).max()), 5) if len(eq) else 0.0,
            "worst_weekend": round(float(weekly.min()), 6) if len(weekly) else 0.0,
            "psr": round(probabilistic_sharpe(r), 3) if len(r) > 1 else 0.0,
            "dsr": round(deflated_sharpe(r, n, FIRM_VAR_SR), 3) if len(r) > 1 else 0.0, "trials": int(n)}


def control(d: Dict[str, object], fn: WeekendFn, start: pd.Timestamp, end: Optional[pd.Timestamp] = None, seed: int = 0,
            draws: int = DRAWS) -> dict:
    """A random side per leg (fade_event's rng), through the same book on the same weekends; Sharpe per draw."""
    rng = np.random.default_rng(seed)
    out = [score(run_book(d, fn, start, end, rng=rng)["weekly"])["sharpe"] for _ in range(draws)]
    a = np.array(out, float)
    return {"draws": draws, "seed": seed, "mean": round(float(a.mean()), 3) if draws else None, "sd": round(float(a.std()), 3) if draws else None,
            f"p{CONTROL_PCT}": round(float(np.percentile(a, CONTROL_PCT)), 3) if draws else None, "best": round(float(a.max()), 3) if draws else None}


# ------------------------------------------------------------------------------------------------ the forward verdict's guard
def counts(book: Dict[str, object]) -> dict:
    w = book["weekly"]
    return {"weekends": int(len(w)), "traded": int(book["traded"].sum()) if len(w) else 0,
            "first": str(w.index[0].date()) if len(w) else None, "last": str(w.index[-1].date()) if len(w) else None}


def ready(c: dict) -> dict:
    """The verdict may open at MIN_WEEKENDS counted weekends with MIN_TRADED of them traded, or at WAIT_WEEKENDS whatever the count
    (then it fails as under-powered if too few traded). Before that nothing is read but these counts."""
    ok = c["weekends"] >= MIN_WEEKENDS and (c["traded"] >= MIN_TRADED or c["weekends"] >= WAIT_WEEKENDS)
    return {**c, "min_weekends": MIN_WEEKENDS, "min_traded": MIN_TRADED, "wait_weekends": WAIT_WEEKENDS, "ready": bool(ok)}


def opened_before(name: str, opened: Path) -> bool:
    return opened.exists() and name in opened.read_text(encoding="utf-8").split()


def note_opened(name: str, opened: Path, now: pd.Timestamp) -> None:
    """Written before the forward record is read: a crash after this still counts as the one opening."""
    opened.parent.mkdir(parents=True, exist_ok=True)
    with open(opened, "a", encoding="utf-8") as f:
        f.write(f"{name} {now.isoformat(timespec='seconds')}\n")


def open_guard(name: str, readiness: dict, build_ok: bool, opened: Path) -> Optional[str]:
    """None when the verdict may open now, else why not. A refusal records nothing and reads nothing past the counts."""
    if opened_before(name, opened):
        return f"refused: opened before ({opened}); a second opening would not be new evidence"
    if not build_ok:
        return "refused: the build check did not pass, so the forward record stays locked"
    if not readiness["ready"]:
        return (f"refused: {readiness['weekends']} counted weekends ({readiness['traded']} traded) of the {MIN_WEEKENDS} "
                f"(and {MIN_TRADED} traded) needed")
    return None


def write_report(name: str, rep: dict, root: Path = REPORTS, now: Optional[pd.Timestamp] = None) -> Path:
    t = (now if now is not None else pd.Timestamp.now(tz="UTC")).strftime("%Y%m%dT%H%M%SZ")
    p = Path(root) / f"{name}_{t}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
    if "verdict" in rep:                                       # kept apart, so a later readiness run cannot overwrite the one opening
        (Path(root) / f"{name}_verdict.json").write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
    return p


def build_check(d: Dict[str, object], seen: Tuple[str, str] = SEEN) -> dict:
    """This module's weekend loop must give weekend_fade's own returns on the seen dates, every market in, research path (delist_exit off):
    returns are compared, never Sharpes, so no performance is read into the decision to open anything."""
    a, b = pd.Timestamp(seen[0]), pd.Timestamp(seen[1])
    mine = plain_fade(d, a, b)
    wf = x.weekend_fade(d)[0]
    wf = wf[(wf != 0) & (wf.index >= a) & (wf.index <= b)]
    return same_returns(mine, wf)


def same_returns(a: pd.Series, b: pd.Series, tol: float = 1e-12) -> dict:
    """A build check compares returns, never Sharpes: two books equal to `tol` on every weekend either has."""
    j = pd.concat({"a": a, "b": b}, axis=1)
    both = j.notna().all(axis=1)
    diff = (j["a"] - j["b"]).abs()
    return {"weekends": int(len(j)), "in_both": int(both.sum()), "max_abs_diff": float(diff[both].max()) if both.any() else 0.0,
            "pass": bool(len(j) > 0 and both.all() and (diff[both] <= tol).all())}


def fmt(r: dict) -> str:
    return (f"SR {r['sharpe']:6.2f}  mean/wknd {r['mean_weekend']:+.4%}  t {r['t']:5.2f}  maxDD {r['max_dd']:6.2%}  worst {r['worst_weekend']:+.3%}  "
            f"weekends {r['weekends']} (traded {r['traded']})  DSR {r['dsr']:.2f} at {r['trials']}")

