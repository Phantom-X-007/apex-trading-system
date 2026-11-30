"""stack_dyn (docs/HL_EDGE.md section 77): one stack over every sleeve, governed by each sleeve's own forward record.

Cluster 240 found that moving weight towards what did well (inverse vol, risk parity) does not beat fixed weights out of sample, so this is a
governor, not a return chaser: fixed starting shares, automatic cuts, admission by evidence and a bounded tilt once a record exists.

  allocate(now)      the day's shares, from the scorers' daily files, saved to state/fund/dynamic/allocation.json (one decision a UTC day;
                     later calls that day return it) and appended to allocation_history.jsonl
  dyn_extras(now)    stack_exec's extras hook: every sleeve's legs at its share, summed per market
  carry_scale(now)   stack_exec's carry hook: the carry leg's multiplier times cluster 54's drawdown throttle
  mainnet_shares()   what a real-money copy may hold: the testnet allocation, never above the owner's approved shares. A cut applies at
                     once; an increase waits as a proposal until the owner approves it in the app (approve()).

Provisional marks (2026-11-17, off unless state/fund/dynamic/MARK_CUTS exists): a trade rule that has held a position since its start
stores no day (estate_shadow books a trade on its entry day and stores a day only once final), so the 10 % cut could not see it:
superatr_breadth, in the stacks at 0.12 with six open trades and no record. With the flag, a sleeve with NO stored day is also cut when
its provisional mark (estate_shadow.provisional: the open trades closed at the last bar) is 10 % down. The mark does nothing else: it
is not a record, it is not read for a sleeve that stores days, and it feeds no admission, tilt or statistic. allocate() also carries the
decision the rule would have made without marks and holds every share at or under it, so marks can lower a share and never raise one.
Removing the flag returns to that decision the next day.

Wave 26-E (opt-in, off by default): decide/allocate(admission_mode="tight") admit a zero-share sleeve on Audit S07's calibrated bar
(tight_admission); throttle/carry_scale/combo_carry(throttle_mode="regime") use regime_throttle_scale in place of the drawdown throttle.
Neither is selected by any runner here: switching one on changes live risk limits and is the owner's decision.

Wave 36-LB1 (opt-in, off by default): evaluate_live_bocpd_and_o2_o4_guard is an entry guard for new risk (BOCPD changepoint, conformal
width, O4 manipulation veto, O2 cascade veto on fade sleeves, telemetry age). It acts only when a caller puts a "guard" mapping in the
regime throttle's regime. It can only lower a scale, never raise one, and a reduction never reaches it. No runner here passes it.
"""
from __future__ import annotations

import json
import math
import os
import secrets
from decimal import ROUND_FLOOR, Context, Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Tuple

import numpy as np
import pandas as pd

from ..fsutil import replace_retry

STATE = Path("state/fund/dynamic")
HL = Path("state/fund/hl_shadow")
ESTATE = Path("state/fund/estate")
RUNNER_STATE = Path("state/hl_core_exec/stack_dyn")

# starting shares (section 77): stack_max's added sleeves at 1.0, the estate rules at 0.12, four lab families admitted only by evidence
START: Dict[str, float] = {
    "trend": 1.0, "ml": 1.0, "macro": 1.0,
    "bayes_band": 0.12, "chassis_robot_breakout": 0.12, "chassis_refined_gold": 0.12,
    "superatr_stop_1h": 0.12, "superatr_breadth": 0.12, "lab_bayesian_trend": 0.12,
    "lab_scalp_slayer": 0.0, "lab_super_volume": 0.0, "lab_scalper_dd": 0.0, "lab_robot_momentum": 0.0,
}
RECORDS: Dict[str, Path] = {
    "trend": HL / "trend_daily.parquet", "ml": HL / "xs_ml_net_daily.parquet", "macro": Path("state/fund/macro_shadow/daily.parquet"),
    **{n: ESTATE / f"{n}_daily.parquet" for n in START if n not in ("trend", "ml", "macro")},
}
VERDICTS = (Path("state/fund/estate_shadow/summary.json"), HL / "summary.json", Path("state/fund/macro_shadow/summary.json"))
# HL_EDGE 95 (FOUNDRY audit 2026-11-18): the scorers name three sleeves differently from the allocator, so their FAILED verdicts were never found
# and the cut "verdict FAILED" could not fire for them. The ML sleeve's verdict is hl_shadow's "xs_ml_net"; the macro sleeve's is the top-level
# verdict of macro_shadow/summary.json (a file with no "rules"); trend has no verdict written by any scorer today ("trend"/"ts_trend" are read
# if one ever is), so only its drawdown cut applies to it.
VERDICT_NAMES: Dict[str, Tuple[str, ...]] = {"ml": ("xs_ml_net",), "macro": ("macro_shadow",), "trend": ("trend", "ts_trend")}
STALE_DAYS = 3                      # HL_EDGE 95: a sleeve whose scorer last ran longer ago than this glides back to its starting share, never up
# Where each sleeve's scorer says when it last ran ("ran"); the record file's modification time if the summary cannot be read. Staleness is the
# scorer's, not the record's: a trade rule holding a position for days stores no day and is not stale for that (review of HL_EDGE 95).
SCORER_SUMMARY: Dict[str, Path] = {"trend": HL / "summary.json", "ml": HL / "summary.json", "macro": Path("state/fund/macro_shadow/summary.json"),
                                   **{n: Path("state/fund/estate_shadow/summary.json") for n in START if n not in ("trend", "ml", "macro")}}
CARRY_RECORD, TURBO_RECORD = HL / "hl_core_daily.parquet", HL / "core_turbo_30_daily.parquet"

ADMIT_SHARE = 0.12
CUT_DD, CUT_DAYS = 0.10, 28
MIN_DAYS = 28
TILT_LO, TILT_HI, TILT_K, TILT_AT = 0.5, 1.5, 0.5, 0.5
DAY_STEP = 0.25                     # of the starting share a day
ADMIT_SHARPE, ADMIT_DD = 1.0, 0.05
# A record of one winning day and 27 idle ones has a Sharpe of sqrt(365/28) = 3.6 whatever the day's size, and passed every other test of
# admission (2026-11-17: lab_scalp_slayer and lab_super_volume, one trade each, would have entered the testnet stack on 2026-12-07). A
# sleeve now also needs ADMIT_ACTIVE days on which its record moved. Stricter only: nothing already in a stack is affected.
ADMIT_ACTIVE = 10
CARRY_START, CARRY_MIN, CARRY_MAX, CARRY_STEP = 2.0, 1.0, 3.0, 0.25
# section 79: confidence. The forward Sharpe is shrunk to a prior by K days of weight; tilting starts at CONF_DAYS
CONF_K, CONF_DAYS = 90.0, 28
# 28, not 7 (owner, 2026-11-18, after the review): an annualised Sharpe from 8-12 days runs to 5-17 whatever the sleeve's quality, and
# even at 8 % weight it pushed bayes_band and both chassis rules to the 1.5x cap. Until a sleeve has 28 scored days its share glides
# back to its start (one DAY_STEP a day), as section 77 first had it.
PRIOR = {"bayes_band": 1.0, "chassis_robot_breakout": 1.0, "chassis_refined_gold": 1.0, "trend": 0.5, "ml": 0.5, "macro": 0.5}   # failed: 0.0
ADMITTED_PRIOR = 0.5
# section 79: the ML allocator, in shadow until its own record earns the switch
ML_RIDGE, ML_K, ML_MIN_ROWS, ML_ON_DAYS, ML_ON_T = 10.0, 0.25, 60, 56, 2.0
TURBO_DD, TURBO_MAX_DD = 0.25, 0.10
MARKS = Path("state/fund/estate_marks")       # estate_shadow.provisional writes <sleeve>.json here every run
MARK_CUTS = STATE / "MARK_CUTS"               # the switch: absent (the default), no mark is read and every decision is as before
MARK_MAX_AGE_H = 6.0                          # the scorer runs hourly; a mark older than this is from a scorer that has stopped, and is not used


# ------------------------------------------------------------------------------------------------ records
def record(path: Path, raw: bool = False) -> pd.Series:
    """raw: the column as stored, nothing cast, dropped or sorted: what the tight bar reads, and refuses when it cannot (Wave 26-E)."""
    try:
        d = pd.read_parquet(path)
    except (OSError, ValueError):
        return pd.Series(dtype=float)
    r = d["net"] if "net" in d else d.iloc[:, 0]
    return r if raw else r.astype(float).dropna().sort_index()


def stats(r: pd.Series) -> dict:
    if not len(r):
        return {"days": 0, "total": 0.0, "sharpe": 0.0, "dd": 0.0, "active": 0}
    eq = (1 + r).cumprod()
    dd = float((1 - eq / eq.cummax().clip(lower=1.0)).max())
    sd = float(r.std())
    return {"days": int(len(r)), "total": float(eq.iloc[-1] - 1), "sharpe": float(r.mean() / sd * math.sqrt(365)) if sd > 0 else 0.0, "dd": dd,
            "active": int((r != 0).sum())}


def mark(path: Path, now: pd.Timestamp) -> pd.Series:
    """A sleeve's provisional mark as a daily series, or an empty one when the file is missing, unreadable, not finite or older than
    MARK_MAX_AGE_H. An empty mark changes nothing, which is how the rule ran before marks existed."""
    try:
        j = json.loads(Path(path).read_text(encoding="utf-8"))
        ran = pd.Timestamp(j["ran"])
        s = pd.Series({pd.Timestamp(k): float(v) for k, v in j["days"].items()}, dtype=float).sort_index()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return pd.Series(dtype=float)
    age = (now - (ran.tz_convert(None) if ran.tzinfo else ran)) / pd.Timedelta(hours=1)
    if not (0 <= age <= MARK_MAX_AGE_H) or not np.isfinite(s.to_numpy()).all():
        return pd.Series(dtype=float)
    return s


def verdicts(paths=VERDICTS) -> Dict[str, str]:
    """Every verdict the scorers wrote, by the scorer's name, and by the allocator's sleeve name (VERDICT_NAMES). A summary that is itself one
    book's verdict (macro_shadow's: a top-level "verdict", no rows) is filed under its folder's name."""
    out: Dict[str, str] = {}
    for p in paths:
        try:
            j = json.loads(Path(p).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(j, dict):
            continue
        if "rules" not in j and isinstance(j.get("verdict"), str):
            out[Path(p).parent.name] = str(j["verdict"])
        rows = j.get("rules", j)
        for k, v in rows.items():
            if isinstance(v, dict) and v.get("verdict"):
                out[k] = str(v["verdict"])
    for sleeve, names in VERDICT_NAMES.items():
        if sleeve not in out:
            got = [out[n] for n in names if n in out]
            if got:
                out[sleeve] = "FAILED" if "FAILED" in got else got[0]
    return out


# ------------------------------------------------------------------------------------------------ Wave 26-E: opt-in tight admission, regime throttle
# Both are off unless a caller selects them (admission_mode="tight", throttle_mode="regime"). The defaults are the rule as it was, so no live
# risk limit changes without the owner. The thresholds were pre-registered offline (apex/stack_admission_calibrator.py TightAdmissionConfig,
# docs/pending/stack_dyn_tight_admission.md; apex/stop_throttle_study.py, docs/pending/stop_throttle_regime_study.md). They are copied here,
# not imported, so no offline module is reachable from the live path. Exact Decimal throughout.
ADMISSION_MODES, THROTTLE_MODES = ("legacy", "tight"), ("legacy", "regime")
TIGHT_MIN_OBS, TIGHT_MIN_ACTIVE, TIGHT_MIN_COVERAGE = 90, 60, Decimal("0.90")
TIGHT_MIN_SHARPE, TIGHT_MIN_T, TIGHT_MAX_DD = Decimal("0.75"), Decimal("1.80"), Decimal("0.20")
# DSR >= 0.5 on the candidate pool is exactly a daily Sharpe at or above the expected maximum of REGISTRY_TRIALS = 320 zero-edge trials with
# an annual Sharpe spread of 0.25 (Bailey and Lopez de Prado 2014): the calibrator's expected_max_sharpe_per_period(), held here as a constant.
TIGHT_SR0_DAILY = Decimal("0.038154165079358496")
TIGHT_MAX_PLACES = 60                # a return with more decimal places, or of 10^7 or more, is refused: the exact sums below stay bounded
NOT_A_RETURN = f"a return that is not a finite number above -100 % and under 10^7, with at most {TIGHT_MAX_PLACES} decimal places"
REGIME_CALM, REGIME_STRESS, REGIME_CRISIS = Decimal("1"), Decimal("0.50"), Decimal("0.25")
BOX_STRESS_BP, BOX_CRISIS_BP = Decimal("100"), Decimal("130")
REGIME_FLOOR = REGIME_CRISIS         # missing, NaN or Inf BTC or box telemetry: the most defensive scale short of the drawdown's zero
_EXACT = Context(prec=120)


def _dec(x) -> Optional[Decimal]:
    """x as a finite Decimal, or None: a bool, None, NaN, Inf or anything that is not a number is no number here."""
    if x is None or isinstance(x, (bool, np.bool_)):
        return None
    try:
        d = x if isinstance(x, Decimal) else Decimal(str(x)) if isinstance(x, (int, float, str, np.integer, np.floating)) else None
    except ArithmeticError:
        return None
    return d if d is not None and d.is_finite() else None


def _units(r: Decimal, places: int) -> int:
    """r as an exact integer count of 10^-places (places at least r's own decimal places)."""
    sign, digits, exp = r.as_tuple()
    m = int("".join(map(str, digits))) * 10 ** (exp + places)
    return -m if sign else m


def _returns(values) -> Optional[List[Decimal]]:
    """Every value as a finite Decimal above -100 % and under 10^7 with at most TIGHT_MAX_PLACES decimal places; None when any is not
    (a str, a bool, NaN, Inf, None, anything else)."""
    rs = [None if isinstance(x, str) else _dec(x) for x in values]
    return None if any(r is None or r <= -1 or r.adjusted() > 6 or r.as_tuple().exponent < -TIGHT_MAX_PLACES for r in rs) else rs


def _exact(rs: List[Decimal]) -> Tuple[List[int], int, int, bool]:
    """The returns as integers of 10^-places and the equity curve on them, without rounding: (the integers, the final equity, its unit,
    whether the drawdown ever went over TIGHT_MAX_DD). The tight bar and the tight cut both read this (exactly 20 % is not over)."""
    places = max([0] + [-r.as_tuple().exponent for r in rs])
    one, m = 10 ** places, [_units(r, places) for r in rs]
    unit = eq = peak = 1                             # in units of 10^-(places x days so far)
    cap, deep = Fraction(TIGHT_MAX_DD), False
    for x in m:
        unit, eq = unit * one, eq * (one + x)
        peak = max(peak * one, eq)
        deep = deep or (peak - eq) * cap.denominator > cap.numerator * peak
    return m, eq, unit, deep


def tight_admission(returns, span_days: Optional[int] = None, stale: bool = False) -> Tuple[bool, str]:
    """Audit S07's calibrated bar for a sleeve admitted only by evidence: under 5 % of zero-edge sleeves pass it, against 39.75 % on the
    legacy bar. Causal: it reads only the returns it is given, the record to today (decide passes _tight_window's). span_days: the calendar
    days the record covers (None: as many as it has days). Fails closed: a stale scorer, a return that is not a finite number (a string, a
    bool, NaN, Inf) above -100 %, too few days or active days, a span shorter than the record or under 90 % covered, a net return not above
    zero, a drawdown over 20 %, no variance, a Sharpe under the bar. Exact: the returns are read as integers of 10^-places, so the equity
    curve, the variance and every test against the bar are computed without rounding (Codex review of PR #306: a constant record of
    49-digit returns had a rounded mean, a made-up variance and a Sharpe over 10^49)."""
    if stale:
        return False, "the scorer is stale"
    rs = _returns(returns)
    if rs is None:
        return False, NOT_A_RETURN
    n = len(rs)
    span = n if span_days is None else span_days
    if isinstance(span, bool) or not isinstance(span, int) or span < n:
        return False, f"a calendar span of {span_days!r} days for {n} scored days"
    if n < TIGHT_MIN_OBS:
        return False, f"{n} of {TIGHT_MIN_OBS} days"
    active = sum(1 for r in rs if r != 0)
    if active < TIGHT_MIN_ACTIVE:
        return False, f"{active} days with a position, {TIGHT_MIN_ACTIVE} needed"
    if Fraction(n, span) < Fraction(TIGHT_MIN_COVERAGE):
        return False, f"{n} scored days over {span}: under {TIGHT_MIN_COVERAGE:.0%} covered"
    m, eq, unit, deep = _exact(rs)
    with localcontext(_EXACT):                       # Decimal here only for the words; every decision is on integers and fractions
        if eq <= unit:
            return False, f"net return {Decimal(eq) / Decimal(unit) - 1:.4%}, not above zero"
        if deep:
            return False, f"drawdown over {TIGHT_MAX_DD:.0%}"
        if min(m) == max(m):
            return False, "no variance"
        s1 = sum(m)
        num = n * sum(x * x for x in m) - s1 * s1    # n (n - 1) x the variance, exact: zero only when every return is the same
        bar2 = max(Fraction(TIGHT_MIN_SHARPE) ** 2 / 365, Fraction(TIGHT_MIN_T) ** 2 / n, Fraction(TIGHT_SR0_DAILY) ** 2)
        sr = Decimal(s1) / n / (Decimal(num) / (n * (n - 1))).sqrt()
        bar = (Decimal(bar2.numerator) / Decimal(bar2.denominator)).sqrt()
        if not (s1 > 0 and s1 * s1 * (n - 1) >= bar2 * n * num):          # daily Sharpe squared against the bar squared
            return False, f"daily Sharpe {sr:.4f} under the bar {bar:.4f} (annual {TIGHT_MIN_SHARPE}, t {TIGHT_MIN_T}, DSR 0.5 over 320 trials)"
    return True, f"passed the tight bar: {n} days, {active} with a position, daily Sharpe {sr:.4f} >= {bar:.4f}"


def tight_admission_passes(returns, span_days: Optional[int] = None, stale: bool = False) -> bool:
    return tight_admission(returns, span_days, stale)[0]


def _tight_window(r, day: pd.Timestamp) -> Tuple[list, pd.DatetimeIndex, str]:
    """The record a tight sleeve is judged on, on `day`: its values on the days closed by then (a daily row is labelled by the day it
    opens and closes 24 h later, GROUND_TRUTH's open-label rule) in date order, nothing cast or dropped, and those dates (UTC, at
    midnight). A reason instead when it cannot be read: booleans, an index that is not dates, a row with no date or two on one date.
    An empty record is no fault: nothing stored yet (Codex and Gemini reviews of PR #306)."""
    none = pd.DatetimeIndex([])
    if not isinstance(r, pd.Series):
        return [], none, "no record"
    if not len(r):
        return [], none, ""
    vals = r.to_numpy(dtype=object)
    if r.dtype == bool or any(isinstance(v, (bool, np.bool_)) for v in vals):
        return [], none, "booleans are not returns"
    if not isinstance(r.index, pd.DatetimeIndex):
        return [], none, "a record not stamped by date"
    idx = r.index.tz_convert("UTC").tz_localize(None) if r.index.tz is not None else r.index
    dates = idx.normalize()
    if idx.hasnans or dates.has_duplicates:
        return [], none, "two rows on one date, or a row with no date"
    keep = np.asarray(dates + pd.Timedelta(days=1) <= day)
    order = np.argsort(dates[keep].to_numpy())
    return list(vals[keep][order]), dates[keep][order], ""


def _span(dates: pd.DatetimeIndex) -> int:
    """The calendar days from the first date to the last, both counted (dates at midnight)."""
    return int((dates.max() - dates.min()).days) + 1 if len(dates) else 0


def _scorer_age(last, rec: pd.Series, day: pd.Timestamp) -> Tuple[bool, bool, Optional[pd.Timestamp]]:
    """(stale, dated after the decision day, the stamp as naive UTC) for a tight sleeve's scorer stamp. A tz-aware stamp is read in UTC;
    one that cannot be read at all, or reads as no time ("", "NaT", NaN, [None]), is both stale and in the future, and no stamp. Only
    scorer_ran's own sentinel, pd.NaT itself, falls back to the record's last day, and None is unknown, as decide has them (Gemini
    review of PR #306)."""
    try:
        if last is pd.NaT:                            # its scoring failed and only the record can say how old it is
            last = rec.index.max() if len(rec) else None
        t = None if last is None else pd.Timestamp(last)
        if t is not None and pd.isna(t):
            return True, True, None
        if t is not None and t.tzinfo is not None:
            t = t.tz_convert("UTC").tz_localize(None)
        return t is not None and day - t > pd.Timedelta(days=STALE_DAYS), t is not None and t >= day + pd.Timedelta(days=1), t
    except (TypeError, ValueError):
        return True, True, None


def regime_throttle_scale(btc_above_ma200, box_stress_bp, drawdown, *, reduce_only: bool = False, action: str = "",
                          guard: Optional[Mapping] = None) -> Decimal:
    """Wave 22-B's regime throttle (stop_throttle_study's REGIME_GATE): a multiplier in [0, 1] on exposure that adds risk. Calm, BTC above
    its MA200 and box-spread stress under 100 bp: 1. One trigger (BTC under its MA200, or stress at 100 bp or more): 0.5. Both, or stress at
    130 bp or more: 0.25. Missing, NaN or Inf BTC or box telemetry: REGIME_FLOOR. A drawdown at TURBO_DD or deeper (where the legacy
    throttle is 0 too), negative, or not a finite number: 0, checked first (Codex review of PR #306). A reduction (reduce_only, HALT,
    FLATTEN) is never scaled or blocked: 1, checked before everything else, the guard included. reduce_only counts only as a bool or the
    int 1 (Wave 26-E's callers): a truthy string such as "no" or "false" is not a reduction (Gemini review of PR #365).
    guard (Wave 36-LB1, opt-in): evaluate_live_bocpd_and_o2_o4_guard's keyword arguments. The scale is multiplied by the guard's
    size_mult, and is 0 when the guard blocks or cannot be read. None (the default) leaves the scale as it was."""
    if ((isinstance(reduce_only, (bool, np.bool_)) and bool(reduce_only)) or (type(reduce_only) is int and reduce_only == 1)
            or str(action or "").strip().upper() in ("HALT", "FLATTEN")):
        return Decimal(1)
    if guard is not None:
        scale, mult = regime_throttle_scale(btc_above_ma200, box_stress_bp, drawdown), _guard_mult(guard)
        with localcontext(_GUARD_FLOOR):             # the caller's Decimal context can neither round this up nor trap it
            return scale * mult
    dd, box = _dec(drawdown), _dec(box_stress_bp)
    if dd is None or dd < 0 or dd >= Decimal(str(TURBO_DD)):
        return Decimal(0)
    if box is None or not isinstance(btc_above_ma200, (bool, np.bool_)):
        return REGIME_FLOOR
    bear, stress = not bool(btc_above_ma200), box >= BOX_STRESS_BP
    if box >= BOX_CRISIS_BP or (bear and stress):
        return REGIME_CRISIS
    return REGIME_STRESS if (bear or stress) else REGIME_CALM


# ------------------------------------------------------------------------------------------------ Wave 36-LB1: BOCPD and O2/O4 entry guard
# Opt-in (see the module's note). The thresholds come from the Wave 27-35 offline studies (the C11 O2-cascade-by-fade coupling, the O4
# manipulation veto, the BOCPD and conformal overlays). They are copied here, not imported, so no offline module is reachable from the live path.
GUARD_MAX_AGE_S = Decimal("300")
BOCPD_STEPS = ((Decimal("0.90"), Decimal("0")), (Decimal("0.75"), Decimal("0.25")), (Decimal("0.50"), Decimal("0.50")))
CONFORMAL_WIDE = Decimal("1.5")                  # a prediction interval wider than this x its usual width scales size by 1 / the width
GUARD_PLACES = Decimal("0.0001")                 # 1 / a conformal width is floored to this, never rounded up
FADE_MARKERS = ("fade", "revers", "revert", "mean_rev", "meanrev")  # in a sleeve's name ("-" read as "_"): it trades against the move
_GUARD_FLOOR = Context(prec=40, rounding=ROUND_FLOOR)
# O4's alerts name a bare ticker ("BTC", "NVDA") where a caller may name the venue's market ("BTC-PERP", "BTC/USDC:USDC", "xyz:NVDA-PERP"),
# or the other way round (Gemini review of PR #365). Both sides are read down to the ticker: the quote and settle after "/", then one
# trailing market suffix. A dex's own veto ("xyz:TSLA") stays that dex's: it does not veto "flx:TSLA". A bare ticker vetoes it on every dex.
_O4_SUFFIXES = ("-USDT-SWAP", "-USDC-SWAP", "-USD-SWAP", "-USDT-PERP", "-USDC-PERP", "-USD-PERP", "-PERPETUAL", "-PERP", "_PERP", "-USDT",
                "-USDC", "-USD")


def _o4_norm(raw: str) -> str:
    """A symbol or O4 token as its ticker, upper case, its dex prefix kept: "btc/usdc:usdc" and "BTC-PERP" are "BTC"."""
    s = raw.strip().upper()
    if "/" in s and s.split("/", 1)[0]:
        s = s.split("/", 1)[0]
    for suf in _O4_SUFFIXES:
        if s.endswith(suf) and len(s) > len(suf):
            return s[:-len(suf)]
    return s


def _guard_num(x, name: str, lo: Optional[Decimal] = None, hi: Optional[Decimal] = None) -> Optional[Decimal]:
    """None stays None (not given). Anything else must be a finite number inside [lo, hi]: a bool, a string, NaN or Inf is a ValueError."""
    if x is None:
        return None
    d = None if isinstance(x, str) else _dec(x)
    if d is None or (lo is not None and d < lo) or (hi is not None and d > hi):
        raise ValueError(f"{name} {x!r} is not a finite number" + (f" in [{lo}, {hi}]" if lo is not None or hi is not None else ""))
    return d


def evaluate_live_bocpd_and_o2_o4_guard(symbol, sleeve_name, *, is_risk_reducing=False, halt_active=False, flatten_active=False,
                                        bocpd_changepoint_prob=None, conformal_width_mult=None, o4_vetoed_tokens=None,
                                        o2_cascade_veto_active=False, telemetry_age_s=None,
                                        max_telemetry_age_s=GUARD_MAX_AGE_S) -> dict:
    """The share of a new entry that may go ahead, as {"allowed", "size_mult" (a Decimal in [0, 1]), "risk_reduction_bypass", "reasons"}.
    A risk reduction, a HALT or a FLATTEN (any of the three flags True) returns allowed at 1 first, before anything else is read, whatever
    the vetoes or the telemetry say. For new risk the guard fails closed: a flag that is not a bool, a symbol or sleeve that is not a
    non-empty string, a number that is a bool, a string, NaN, Inf or out of range, or o4_vetoed_tokens that is not a list, tuple or set of
    non-empty strings is a ValueError. A missing, future (negative) or stale (over max_telemetry_age_s) telemetry age blocks. So does the
    symbol in o4_vetoed_tokens, and an active O2 cascade veto on a fade or mean-reversion sleeve (trend and momentum sleeves are not
    blocked). A BOCPD changepoint probability at 0.50 or more scales size to 0.50, at 0.75 or more to 0.25, and at 0.90 or more to 0. A
    conformal width over 1.5 scales size by 1 / the width, floored to 4 places. The two are multiplied, and size is never above 1."""
    flags = (("is_risk_reducing", is_risk_reducing), ("halt_active", halt_active), ("flatten_active", flatten_active))
    if any(isinstance(f, (bool, np.bool_)) and f for _, f in flags):
        return {"allowed": True, "size_mult": Decimal("1"), "risk_reduction_bypass": True, "reasons": []}
    for name, f in flags + (("o2_cascade_veto_active", o2_cascade_veto_active),):
        if not isinstance(f, (bool, np.bool_)):
            raise ValueError(f"{name} {f!r} is not a bool")
    for name, s in (("symbol", symbol), ("sleeve_name", sleeve_name)):
        if not isinstance(s, str) or not s.strip():
            raise ValueError(f"{name} {s!r} is not a non-empty string")
    p = _guard_num(bocpd_changepoint_prob, "bocpd_changepoint_prob", Decimal(0), Decimal(1))
    w, age = _guard_num(conformal_width_mult, "conformal_width_mult"), _guard_num(telemetry_age_s, "telemetry_age_s")
    cap = _guard_num(max_telemetry_age_s, "max_telemetry_age_s")
    if (w is not None and w <= 0) or cap is None or cap <= 0:
        raise ValueError("conformal_width_mult and max_telemetry_age_s must be above zero")
    toks = o4_vetoed_tokens if o4_vetoed_tokens is not None else ()
    if not isinstance(toks, (list, tuple, set, frozenset)) or not all(isinstance(t, str) and t.strip() for t in toks):
        raise ValueError(f"o4_vetoed_tokens {o4_vetoed_tokens!r} is not a list, tuple or set of non-empty strings")
    reasons = []
    if age is None:
        reasons.append("MISSING_TELEMETRY_AGE")
    elif age < 0 or age > cap:
        reasons.append("STALE_OR_FUTURE_TELEMETRY")
    key = _o4_norm(symbol)
    keys = {key} | ({_o4_norm(key.split(":", 1)[1])} if ":" in key else set())   # "xyz:NVDA" is also "NVDA", for a bare-ticker veto
    if keys & {_o4_norm(t) for t in toks}:
        reasons.append("O4_MANIPULATION_VETO")
    if o2_cascade_veto_active and any(m in sleeve_name.strip().lower().replace("-", "_") for m in FADE_MARKERS):
        reasons.append("O2_CASCADE_VETO_ON_FADE")
    blocked = bool(reasons)
    bocpd = next((m for at, m in BOCPD_STEPS if p is not None and p >= at), Decimal(1))
    if bocpd < 1:
        reasons.append("BOCPD_CHANGEPOINT_HALT" if bocpd == 0 else "BOCPD_THROTTLE")
    try:
        with localcontext(_GUARD_FLOOR):            # floored at every step, so the multiplier is never rounded up
            conf = Decimal(1) if w is None or w <= CONFORMAL_WIDE else (Decimal(1) / w).quantize(GUARD_PLACES)
            size = Decimal(0) if blocked else min(Decimal(1), bocpd * conf)
    except ArithmeticError:
        raise ValueError(f"conformal_width_mult {conformal_width_mult!r} cannot be read") from None
    if conf < 1:
        reasons.append("CONFORMAL_WIDTH_THROTTLE")
    return {"allowed": size > 0, "size_mult": size, "risk_reduction_bypass": False, "reasons": reasons, "bocpd_mult": bocpd,
            "conformal_mult": conf}


def _guard_mult(guard) -> Decimal:
    """regime_throttle_scale's guard: its size_mult, or 0 (no new risk) when it blocks or cannot be read (not a mapping, a key it does
    not take, a missing symbol, a value it refuses)."""
    try:
        g = evaluate_live_bocpd_and_o2_o4_guard(**guard) if isinstance(guard, Mapping) else None
    except (TypeError, ValueError, ArithmeticError):
        g = None
    return g["size_mult"] if g is not None and g["allowed"] else Decimal(0)


def _readmit(prev: dict) -> dict:
    """Yesterday's decision with every sleeve that only evidence admits back at zero, so each is judged again on today's bar: a decision
    made under another admission_mode carries none of its admissions into this one (Codex review of PR #306). A cut stands."""
    def zero(d: dict) -> dict:
        return {**d, "sleeves": {k: ({**v, "share": 0.0} if START.get(k) == 0.0 else v) for k, v in (d.get("sleeves") or {}).items()}}
    out = zero(prev)
    if isinstance(prev.get("unmarked"), dict):
        out["unmarked"] = zero(prev["unmarked"])
    return out


# ------------------------------------------------------------------------------------------------ the rule
def _load(p: Path) -> dict:
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(p: Path, d: dict) -> None:
    """A temporary file of this write's own (the app and the runners both write here), replaced with a retry while Windows refuses it."""
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(d, indent=1, default=float))
        f.flush()
        os.fsync(f.fileno())
    try:
        replace_retry(tmp, p)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


MODE = STATE / "mode.json"                # {"mode": "auto" | "confirm"}: who admits a sleeve that earned its place (section 81)
OVERRIDES = STATE / "overrides.json"      # {"sleeve": "in" | "out"}: the owner's switch, which only a risk cut overrides


def mode(path: Path = MODE) -> str:
    m = str(_load(path).get("mode", "auto"))
    return m if m in ("auto", "confirm") else "auto"


def overrides(path: Path = OVERRIDES) -> Dict[str, str]:
    return {k: v for k, v in _load(path).items() if k in START and v in ("in", "out")}


def set_mode(m: str, path: Path = MODE, by: str = "owner") -> dict:
    if m not in ("auto", "confirm"):
        raise ValueError("mode is auto or confirm")
    d = {"mode": m, "at": pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds"), "by": by}
    _save(path, d)
    _redecide()
    return d


def set_override(sleeve: str, v: Optional[str], path: Path = OVERRIDES) -> dict:
    if sleeve not in START:
        raise KeyError(f"unknown sleeve {sleeve}")
    if v not in (None, "in", "out"):
        raise ValueError("in, out or none")
    d = _load(path)
    if v is None:
        d.pop(sleeve, None)
    else:
        d[sleeve] = v
    _save(path, d)
    _redecide()
    return d


def _redecide(state: Optional[Path] = None) -> None:
    """An owner change takes effect now: today's decision is made again from yesterday's, not at tomorrow's."""
    p = Path(state if state is not None else STATE) / "allocation.json"
    cur = _load(p)
    if cur:
        _save(p, {"day": None, "prev": cur.get("prev") if cur.get("prev") is not None else {k: v for k, v in cur.items() if k != "prev"}})


SUMMARY_KEY = {"ml": ("xs_ml_net", "ml_error"), "trend": ("trend", "multi_error"), "macro": (None, None)}   # (its row, the scorer's error key)


def _scorer_error(name: str, j: dict) -> bool:
    """Whether the summary says this sleeve's own scoring failed on its last run (its row has an error, or the scorer's error key is set)."""
    row, err = SUMMARY_KEY.get(name, (name, None))
    rows = j.get("rules", j) if isinstance(j, dict) else {}
    entry = rows.get(row) if row else None
    return bool((isinstance(entry, dict) and entry.get("error")) or (err and j.get(err)) or name in (j.get("book_errors") or {})
                or (row and row in (j.get("book_errors") or {})))


def scorer_ran(name: str, record_path: Optional[Path] = None, summaries: Optional[Dict[str, Path]] = None) -> Optional[pd.Timestamp]:
    """When the sleeve's scorer last ran and scored it: its summary's "ran" when the sleeve's own entry carries no error. When its scoring
    failed, or there is no readable summary, the record's last stored day (a record file is rewritten every run, so its modification time
    says nothing); NaT when that is not known here (decide then uses the record it is given). None: nothing known, not stale."""
    p = (summaries or SCORER_SUMMARY).get(name)
    t, failed = None, False
    try:
        j = json.loads(Path(p).read_text(encoding="utf-8")) if p is not None else None
        if isinstance(j, dict):
            failed = _scorer_error(name, j)
            t = None if failed else pd.Timestamp(j["ran"])
    except (OSError, ValueError, KeyError, TypeError):
        t = None
    if t is None:
        if record_path is not None:
            try:
                idx = pd.read_parquet(record_path).index
                return pd.Timestamp(idx.max()) if len(idx) else (pd.NaT if failed else None)
            except Exception:
                return pd.NaT if failed else None
        return pd.NaT if failed else None
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return t


def decide(prev: dict, day: pd.Timestamp, recs: Dict[str, pd.Series], verd: Dict[str, str], carry: pd.Series, turbo: pd.Series,
           ml_mult: Optional[Dict[str, float]] = None, over: Optional[Dict[str, str]] = None, confirm: bool = False,
           marks: Optional[Dict[str, pd.Series]] = None, ran: Optional[Dict[str, Optional[pd.Timestamp]]] = None,
           admission_mode: str = "legacy", raw: Optional[Dict[str, pd.Series]] = None) -> dict:
    """One day's decision from yesterday's. Pure: every input is passed in. over: the owner's switches; confirm: admission waits for the owner.
    marks: provisional marks by sleeve (see the module's note). Read in one place, the cut, and only for a sleeve whose record has no day.
    admission_mode: "legacy" (the default, the bar as it was) or "tight" (Wave 26-E). Tight changes only the sleeves that evidence admits
    (START 0): they are read off the closed days of their record as stored (raw, recs where absent), a record that cannot be read cuts
    them, their admission is tight_admission, and their cut is at the tight bar's exact 20 % drawdown, so a sleeve the bar admits is not
    cut the same day by the 10 % rule (Codex and Gemini reviews of PR #306)."""
    if admission_mode not in ADMISSION_MODES:
        raise ValueError(f"admission_mode is one of {ADMISSION_MODES}, not {admission_mode!r}")
    over = over or {}
    sleeves: Dict[str, dict] = {}
    for name, start in START.items():
        p = (prev.get("sleeves") or {}).get(name, {})
        cur = float(p.get("share", start))
        rec = recs.get(name, pd.Series(dtype=float))
        last = (ran or {}).get(name)                       # HL_EDGE 95: when its scorer last ran and scored it; unknown is not stale
        tight_lab, unreadable, rs, dates, future = admission_mode == "tight" and not start, "", [], pd.DatetimeIndex([]), False
        if tight_lab:
            # Wave 26-E: a sleeve only evidence admits is judged, in or out of the stack, on one reading of its record as stored (raw):
            # the closed days, every value a finite number. Its statistics, its cut and its admission all come from that reading, and
            # a record that cannot be read cuts it (Gemini review of PR #306: a corrupt record of an admitted sleeve tilted it up).
            vals, dates, unreadable = _tight_window(raw.get(name, rec) if raw is not None else rec, day)
            rs = _returns(vals) if not unreadable else []
            if rs is None:
                rs, dates, unreadable = [], pd.DatetimeIndex([]), NOT_A_RETURN
            rec = pd.Series([float(r) for r in rs], index=dates, dtype=float)
            stale, future, last = _scorer_age(last, rec, day)
        st = stats(rec)
        if not tight_lab:
            if last is not None and pd.isna(last):        # its scoring failed and only the record can say how old it is
                last = rec.index.max() if len(rec) else None
            stale = last is not None and (day - pd.Timestamp(last)) > pd.Timedelta(days=STALE_DAYS)
        m = (marks or {}).get(name)
        mark_dd = stats(m)["dd"] if m is not None and len(m) and not st["days"] else None      # only where no day is stored; used below and nowhere else
        if tight_lab:                                      # at the tight bar's 20 %, exact as the bar is: exactly 20 % passes and is not cut
            deep = (bool(rs) and _exact(rs)[3]) or (mark_dd is not None and mark_dd > float(TIGHT_MAX_DD))
        else:
            deep = (st["days"] and st["dd"] >= CUT_DD) or (mark_dd is not None and mark_dd >= CUT_DD)
        cut_until = p.get("cut_until")
        why: str
        if cut_until and pd.Timestamp(cut_until) > day:
            share, why = 0.0, f"cut until {cut_until}"
        elif unreadable or verd.get(name) == "FAILED" or deep:
            share, cut_until = 0.0, str((day + pd.Timedelta(days=CUT_DAYS)).date())
            why = (f"cut: its record cannot be read ({unreadable})" if unreadable else "cut: verdict FAILED" if verd.get(name) == "FAILED"
                   else f"cut: {st['dd']:.1%} from its peak" if st["days"] else f"cut: {mark_dd:.1%} down with its open trades marked (provisional: no day stored yet)")
        elif over.get(name) == "out":
            share, why, cut_until = 0.0, "switched out by the owner", None
        elif start == 0.0 and cur == 0.0 and over.get(name) != "in":
            if admission_mode == "tight":
                ok, tight_why = ((False, "its scorer's last run is dated after the decision day, or cannot be read") if future
                                 else tight_admission(rs, _span(dates), stale))
            else:
                ok = (st["days"] >= MIN_DAYS and st.get("active", st["days"]) >= ADMIT_ACTIVE and st["sharpe"] >= ADMIT_SHARPE
                      and st["total"] > 0 and st["dd"] < ADMIT_DD and not stale)                  # a stale record admits nothing (HL_EDGE 95)
            if ok and confirm:
                share, why = 0.0, "READY: earned admission, waiting for the owner (confirm mode)"
            elif admission_mode == "tight":
                share, why = (ADMIT_SHARE if ok else 0.0), ("admitted on its record (tight bar)" if ok else f"waiting (tight bar): {tight_why}")
            else:
                share = ADMIT_SHARE if ok else 0.0
                why = "admitted on its record" if ok else (f"waiting: {st['days']} days ({st.get('active', st['days'])} with a position, {ADMIT_ACTIVE} needed), "
                                                           f"Sharpe {st['sharpe']:.2f}")
            cut_until = None
        elif start == 0.0 and cur == 0.0 and over.get(name) == "in":
            share, why, cut_until = ADMIT_SHARE, "switched in by the owner", None
        else:
            base = start if start else ADMIT_SHARE
            if cur == 0.0 and cut_until:                          # back from a cut: re-enters at its starting share
                cur = base
            prior = PRIOR.get(name, 0.0) if start else ADMITTED_PRIOR
            if stale:                                             # HL_EDGE 95: no fresh evidence, so back towards the start and never up
                step = DAY_STEP * base
                share = cur + float(np.clip(base - cur, -step, 0.0))
                when = f"{pd.Timestamp(last):%Y-%m-%d %H:%M}" if last is not None else "at a time that cannot be read"
                why = f"stale: last scored {when}, over {STALE_DAYS} days ago; back towards its start, never up"
            elif ml_mult is not None and name in ml_mult:          # the ML allocator, once its own record earned it (section 79)
                goal = base * float(ml_mult[name])
                step = DAY_STEP * base
                share = cur + float(np.clip(goal - cur, -step, step))
                why = f"ML allocator: to {goal:.3f}"
            elif st["days"] >= CONF_DAYS:
                est = (CONF_K * prior + st["days"] * st["sharpe"]) / (CONF_K + st["days"])
                goal = base * float(np.clip(1 + TILT_K * (est - TILT_AT), TILT_LO, TILT_HI))
                step = DAY_STEP * base
                share = cur + float(np.clip(goal - cur, -step, step))
                why = f"confidence {st['days'] / (CONF_K + st['days']):.0%}: Sharpe {st['sharpe']:.2f} shrunk to {est:.2f} (prior {prior:.1f}), goal {goal:.3f}"
            else:
                step = DAY_STEP * base
                share = cur + float(np.clip(base - cur, -step, step))
                why = f"starting share: {st['days']} of {CONF_DAYS} days" + (f" (gliding back from {cur:.3f})" if abs(cur - base) > 1e-9 else "")
            cut_until = None
        if over.get(name) == "in" and share == 0.0 and not why.startswith("cut"):
            share, why = (start or ADMIT_SHARE), "switched in by the owner"
        sleeves[name] = {"share": round(max(share, 0.0), 6), "start": start, "why": why, "cut_until": cut_until, "override": over.get(name),
                         **{k: round(v, 5) if isinstance(v, float) else v for k, v in st.items()}, **({"mark_dd": round(mark_dd, 5)} if mark_dd is not None else {})}
    c_prev = prev.get("carry") or {}
    mult = float(c_prev.get("mult", CARRY_START))
    week = c_prev.get("week")
    this_week = str((day - pd.Timedelta(days=day.dayofweek)).date())
    sc, stb = stats(carry), stats(turbo)
    cwhy = c_prev.get("why", "starting level")
    if week != this_week and week is not None:
        if min(sc["days"], stb["days"]) < CONF_DAYS and stb["days"] >= 7 and stb["sharpe"] >= sc["sharpe"] and stb["dd"] < TURBO_MAX_DD:
            cwhy = (f"held: hl_core {sc['days']} and core_turbo_30 {stb['days']} scored days, both need {CONF_DAYS} before the lever steps up"
                    " (HL_EDGE 95); a step down needs no wait")
        elif stb["days"] >= 7 and stb["sharpe"] >= sc["sharpe"] and stb["dd"] < TURBO_MAX_DD:
            mult, cwhy = min(CARRY_MAX, mult + CARRY_STEP), f"core_turbo_30 Sharpe {stb['sharpe']:.2f} >= hl_core {sc['sharpe']:.2f}: up a step"
        else:
            mult, cwhy = max(CARRY_MIN, mult - CARRY_STEP), "core_turbo_30 not ahead of hl_core: down a step"
    return {"day": str(day.date()), "sleeves": sleeves,
            "carry": {"mult": round(mult, 4), "week": this_week, "why": cwhy, "hl_core": sc, "core_turbo_30": stb}}


# ------------------------------------------------------------------------------------------------ the ML allocator (section 79, shadow)
def _features(r: pd.Series, prior: float) -> pd.DataFrame:
    eq = (1 + r).cumprod()
    f = pd.DataFrame({"m5": r.rolling(5, min_periods=3).mean(), "m20": r.rolling(20, min_periods=5).mean(),
                      "v20": r.rolling(20, min_periods=5).std(), "dd": 1 - eq / eq.cummax().clip(lower=1.0), "prior": prior})
    return f


def ml_suggest(recs: Dict[str, pd.Series]) -> Tuple[Optional[Dict[str, float]], dict]:
    """Ridge on every sleeve-day: next-day return from trailing features. None until there are ML_MIN_ROWS rows."""
    X, y, last = [], [], {}
    for name, r in recs.items():
        if name not in START or len(r) < 6:
            continue
        f = _features(r, PRIOR.get(name, 0.0) if START[name] else ADMITTED_PRIOR)
        nxt = r.shift(-1)
        ok = f.notna().all(axis=1) & nxt.notna()
        X.append(f[ok].to_numpy())
        y.append(nxt[ok].to_numpy())
        if f.notna().all(axis=1).iloc[-1]:
            last[name] = (f.iloc[-1].to_numpy(), float(f["v20"].iloc[-1]))
    rows = int(sum(len(a) for a in y))
    if rows < ML_MIN_ROWS or not last:
        return None, {"rows": rows, "status": f"collecting: {rows} of {ML_MIN_ROWS} sleeve-days"}
    Xa, ya = np.vstack(X), np.concatenate(y)
    mu, sd = Xa.mean(axis=0), Xa.std(axis=0)
    sd[sd == 0] = 1.0
    Z = np.column_stack([np.ones(len(Xa)), (Xa - mu) / sd])
    w = np.linalg.solve(Z.T @ Z + ML_RIDGE * np.eye(Z.shape[1]), Z.T @ ya)
    out = {}
    for name, (x, vol) in last.items():
        pred = float(np.r_[1.0, (x - mu) / sd] @ w)
        out[name] = round(float(np.clip(1 + ML_K * pred / vol, TILT_LO, TILT_HI)) if vol > 0 else 1.0, 4)
    return out, {"rows": rows, "status": "fitted"}


def ml_shadow(history: List[dict], recs: Dict[str, pd.Series]) -> pd.Series:
    """Each day's return the ML shares would have added over the applied ones, on the next day's sleeve returns, as a share of equity."""
    rows = {}
    for h in history:
        ml, used = h.get("ml") or {}, h.get("shares") or {}
        if not ml:
            continue
        d = pd.Timestamp(h["day"]) + pd.Timedelta(days=1)
        tot, seen = 0.0, False
        for name, m in ml.items():
            r = recs.get(name)
            if r is None or d not in r.index:
                continue
            start = START.get(name) or ADMIT_SHARE
            tot += (start * float(m) - float(used.get(name, 0.0))) * float(r.loc[d])
            seen = True
        if seen:
            rows[d] = tot
    return pd.Series(rows, dtype=float).sort_index()


def ml_switch(shadow: pd.Series) -> Tuple[bool, str]:
    n = len(shadow)
    if n < ML_ON_DAYS:
        return False, f"shadow record {n} of {ML_ON_DAYS} days"
    t = float(shadow.mean() / shadow.std() * math.sqrt(n)) if shadow.std() > 0 else 0.0
    ok = shadow.sum() > 0 and t >= ML_ON_T
    return ok, f"shadow {shadow.sum():+.2%} over {n} days, t {t:.2f}" + (": on" if ok else ": off")


def _history(state: Path) -> List[dict]:
    p = Path(state) / "allocation_history.jsonl"
    try:
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
    except (OSError, ValueError):
        return []


def _last_days(recs: Dict[str, pd.Series]) -> Dict[str, Optional[str]]:
    """Each input record's last scored day, the carry's and core_turbo_30's with them: what a decision was made on."""
    out: Dict[str, Optional[str]] = {}
    for n, r in list(recs.items()) + [("carry:hl_core", record(CARRY_RECORD)), ("carry:core_turbo_30", record(TURBO_RECORD))]:
        try:
            out[n] = str(pd.Timestamp(r.index[-1]).date()) if len(r) else None
        except (ValueError, TypeError):
            out[n] = str(r.index[-1])
    return out


def _advanced(old: Dict[str, Optional[str]], new: Dict[str, Optional[str]]) -> bool:
    """A record has scored a later day than the decision saw. A record that reads empty or missing now is not a change."""
    return any(d and (old.get(k) is None or d > old[k]) for k, d in new.items())


def _sticky_cuts(out: dict, earlier: dict) -> None:
    """A cut made earlier today (or still running from an earlier day) stands through a re-decision: cuts are kept for CUT_DAYS."""
    day = pd.Timestamp(out["day"])
    for k, v in (earlier.get("sleeves") or {}).items():
        until = v.get("cut_until")
        if until and pd.Timestamp(until) > day and k in out["sleeves"] and out["sleeves"][k].get("cut_until") != until:
            out["sleeves"][k] = {**out["sleeves"][k], "share": 0.0, "cut_until": until, "why": v.get("why", "cut")}


def allocate(now: Optional[pd.Timestamp] = None, state: Path = STATE, records: Optional[Dict[str, Path]] = None,
             admission_mode: str = "legacy") -> dict:
    """admission_mode: decide's. Today's decision is reused only when it was made under the same mode; otherwise made again from yesterday's.
    When yesterday's was made under another mode, its admissions are not carried over (_readmit). In tight mode a sleeve that evidence
    admits is read as stored too (record(raw=True)), and a record of one that cannot be read refuses it instead of failing the day."""
    if admission_mode not in ADMISSION_MODES:
        raise ValueError(f"admission_mode is one of {ADMISSION_MODES}, not {admission_mode!r}")
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    day = now.floor("D")
    p = Path(state) / "allocation.json"
    cur = _load(p)
    paths = records or RECORDS
    recs: Dict[str, pd.Series] = {}
    for n, path in paths.items():
        try:
            recs[n] = record(path)
        except (TypeError, ValueError):
            if admission_mode == "legacy" or START.get(n, 1.0):
                raise
            recs[n] = pd.Series(dtype=float)
    raw = {n: record(path, raw=True) for n, path in paths.items() if START.get(n, 1.0) == 0.0} if admission_mode == "tight" else None
    seen = _last_days(recs)
    earlier: dict = {}
    if cur.get("day") == str(day.date()):
        if cur.get("admission_mode", "legacy") == admission_mode and (cur.get("inputs") is None or not _advanced(cur["inputs"], seen)):
            return cur
        # A record scored a new day after today's decision (the scorers run through the day): decided again from yesterday's, so a
        # share still moves by one step or glide a day at most, and a cut made earlier today stands. It used to stand until midnight
        # on whatever the first call saw.
        prev = cur.get("prev") if cur.get("prev") is not None else {}
        earlier = cur
        old = cur.get("inputs") or {}
        seen = {k: max([d for d in (old.get(k), seen.get(k)) if d], default=None) for k in sorted(set(old) | set(seen))}
    else:
        prev = cur.get("prev") if cur.get("day") is None and cur.get("prev") is not None else cur      # a re-decision starts from yesterday's
    try:
        sugg, ml_info = ml_suggest(recs)
        shadow = ml_shadow(_history(state), recs)
        on, why = ml_switch(shadow)
    except Exception as e:                                   # the ML allocator's fault never stops the day's decision
        sugg, ml_info, shadow, on, why = None, {"status": f"error: {type(e).__name__}"}, pd.Series(dtype=float), False, "error"
    kw = dict(day=day, recs=recs, verd=verdicts(), carry=record(CARRY_RECORD), turbo=record(TURBO_RECORD), ml_mult=sugg if on else None,
              over=overrides(), confirm=mode() == "confirm", ran={n: scorer_ran(n, path) for n, path in (records or RECORDS).items()},
              admission_mode=admission_mode, raw=raw)
    base = prev if prev.get("admission_mode", "legacy") == admission_mode else _readmit(prev)
    # The day as the rule has always decided it. "unmarked" is that chain of days, kept apart while marks are in use, so removing the flag
    # returns to exactly where the rule would have stood had marks never been read. With no flag ever set this is prev itself, as before.
    out = decide(base.get("unmarked") or base, **kw)
    if (Path(state) / MARK_CUTS.name).exists():
        plain, out = out, decide(base, marks={n: mark(MARKS / f"{n}.json", now) for n in START}, **kw)
        for k, v in out["sleeves"].items():         # the lower of the two, every day: a mark can take a share down and can never leave one higher
            lo = float(plain["sleeves"][k]["share"])
            if lo < float(v["share"]):
                v["share"], v["why"] = lo, v["why"] + f"; held at {lo:.3f}, where the rule stands without marks"
        out["unmarked"] = {"sleeves": plain["sleeves"], "carry": plain["carry"]}
    if earlier:
        _sticky_cuts(out, earlier)
        if out.get("unmarked") and earlier.get("unmarked"):
            _sticky_cuts({**out["unmarked"], "day": out["day"]}, earlier["unmarked"])
    out["prev"] = {k: v for k, v in prev.items() if k != "prev"}
    out["mode"] = mode()
    if admission_mode != "legacy":                 # the legacy decision's file is as it was
        out["admission_mode"] = admission_mode
    out["changes"] = [{"sleeve": k, "from": float(((prev.get("sleeves") or {}).get(k) or {}).get("share", v["start"])), "to": v["share"], "why": v["why"]}
                      for k, v in out["sleeves"].items() if abs(float(((prev.get("sleeves") or {}).get(k) or {}).get("share", v["start"])) - v["share"]) > 1e-9]
    out["ml"] = {**ml_info, "suggested": sugg, "applied": bool(on and sugg), "switch": why,
                 "shadow_total": round(float(shadow.sum()), 6) if len(shadow) else 0.0, "shadow_days": int(len(shadow))}
    out["ran"] = now.isoformat(timespec="seconds")
    out["inputs"] = seen
    _save(p, out)
    with open(Path(state) / "allocation_history.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"day": out["day"], "shares": {k: v["share"] for k, v in out["sleeves"].items()}, "carry": out["carry"]["mult"],
                            "ml": sugg or {}}) + "\n")
    return out


# ------------------------------------------------------------------------------------------------ legs
def sleeve_legs(now: pd.Timestamp, names, faults_out: Optional[Dict[str, str]] = None) -> Tuple[Dict[str, Dict[str, float]], List[str]]:
    """Each named sleeve's legs at a share of 1.0, as its own module builds them."""
    from ..fund import estate_shadow as es
    from . import stack_exec as se
    legs: Dict[str, Dict[str, float]] = {}
    notes: List[str] = []
    faults: Dict[str, str] = {}                      # sleeves whose legs could not be built this hour, and why (dyn_extras alerts on them)
    names = set(names)
    if names & {"trend", "ml", "macro"}:
        per: Dict[str, Dict[str, float]] = {}
        _, n = se.max_extras(now, per=per)
        notes += n
        for k in ("trend", "ml", "macro"):
            if k in names:
                legs[k] = per.get(k, {})
    one = {"bayes_band": lambda: es.bayes_band_extras(now, weight=1.0),
           "chassis_robot_breakout": lambda: es.chassis_extras(now, weight=1.0, families=("robot_breakout",)),
           "chassis_refined_gold": lambda: es.chassis_extras(now, weight=1.0, families=("refined_gold",)),
           "superatr_stop_1h": lambda: es.superatr_extras(now, weight=1.0, breadth=False),
           "superatr_breadth": lambda: es.superatr_extras(now, weight=1.0, stop=False)}
    for k, fn in one.items():
        if k in names:
            try:
                legs[k], n = fn()
                notes += n
            except Exception as e:                        # one sleeve's fault costs only that sleeve this hour
                notes.append(f"{k}: {type(e).__name__}, adds nothing")
                faults[k] = type(e).__name__
    labs = [k for k in names if k.startswith("lab_")]
    if labs:
        try:
            pos = es.lab_positions(now, notes=notes)
            per_coin = 1.0 / len(es.LAB_COINS)
            for k in labs:
                legs[k] = {c: per_coin * s for c, s in pos.get(k[4:], {}).items() if s}
        except Exception as e:
            notes.append(f"lab: {type(e).__name__}, adds nothing")
            faults.update({k: type(e).__name__ for k in labs})
    if faults_out is not None:
        faults_out.update(faults)
    return legs, notes


EMPTY_PATH: Optional[Path] = None              # tests point this elsewhere; None: beside the allocator's state
EMPTY = STATE / "empty_sleeves.json"           # sleeves with a share whose legs could not be built at the last pass (hl_status reads it)


def empty_sleeves(now: pd.Timestamp, faults: Dict[str, str], path: Optional[Path] = None) -> None:
    """Lane F review, item 6: a sleeve with a share above 0 that has no legs because building them failed is written for the health page.
    A sleeve that is simply flat is not listed. Written whole; a fault here never stops the pass."""
    try:
        from ..fsutil import replace_retry
        p = Path(path) if path is not None else (Path(EMPTY_PATH) if EMPTY_PATH is not None else Path(STATE) / EMPTY.name)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ran": now.isoformat(timespec="seconds"), "sleeves": faults}), encoding="utf-8")
        replace_retry(tmp, p)
    except Exception:
        pass


def dyn_extras(now: pd.Timestamp) -> Tuple[Dict[str, float], List[str]]:
    alloc = allocate(now)
    shares = {k: float(v["share"]) for k, v in alloc["sleeves"].items() if float(v["share"]) > 0}
    faults: Dict[str, str] = {}
    legs, notes = sleeve_legs(now, shares, faults_out=faults)
    empty_sleeves(now, {k: faults[k] for k in shares if not legs.get(k) and k in faults})
    out: Dict[str, float] = {}
    for k, share in shares.items():
        for c, w in legs.get(k, {}).items():
            out[c] = out.get(c, 0.0) + share * float(w)
    return out, notes


def _last_equity(path: Path, raw: bool = False):
    """The journal's last equity, as float; raw: as the JSON holds it, nothing cast (the regime throttle refuses true, "NaN" and the like)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200_000))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for ln in reversed(lines):
        try:
            e = json.loads(ln).get("equity")
        except ValueError:
            continue
        if e is not None:
            return e if raw else float(e)
    return None


def throttle(state: Path = RUNNER_STATE, equity: Optional[float] = None, throttle_mode: str = "legacy",
             regime: Optional[Mapping] = None) -> float:
    """Cluster 54: x max(0, 1 - drawdown / 25 %), the stack's drawdown from its peak.
    equity: the book's equity now, as the pass that asks has just read it (stack_exec.run). The peak in risk.json is updated by every
    hourly watch, while the journal's last equity is written only when a cycle runs, so the two could be up to a day apart: a book at a
    new high read as 5 % down. Without equity, the journal's last line, as before.
    throttle_mode "regime" (opt-in, Wave 26-E; the default "legacy" is the above): _regime_throttle."""
    if throttle_mode not in THROTTLE_MODES:
        raise ValueError(f"throttle_mode is one of {THROTTLE_MODES}, not {throttle_mode!r}")
    r = _load(Path(state) / "risk.json")
    if throttle_mode == "regime":
        return _regime_throttle(r if isinstance(r, dict) else {}, Path(state), equity, regime)
    try:
        peak = float(r["peak"])
        if equity is not None and math.isfinite(float(equity)) and float(equity) > 0:
            eq = float(equity)
        else:
            eq = _last_equity(Path(state) / "journal.jsonl") or float(r.get("day_start") or peak)
    except (KeyError, TypeError, ValueError):
        return 1.0
    dd = max(0.0, 1 - eq / peak) if peak > 0 else 0.0
    return max(0.0, 1 - dd / TURBO_DD)


def _regime_throttle(r: dict, state: Path, equity, regime) -> float:
    """throttle's regime mode: regime_throttle_scale on regime's "btc_above_ma200" and "box_stress_bp" and the drawdown from risk.json's
    peak, exact in Decimal (75.075 on a peak of 100.1 is 25 % down, not a hair under). The equity is the first of these that is there:
    the one passed in, the journal's last, risk.json's day_start; whichever it is, it is used as it is and never replaced by the next
    (Codex and Gemini reviews of PR #306: a journal equity of 0 or a day_start of 0 or "NaN" fell through to the peak and read as calm).
    Not a finite number above zero (true, "NaN", 0, -1), none of the three, or no readable peak: 0. Above the stored peak: no drawdown."""
    peak = _dec(r.get("peak"))
    if equity is not None:
        eq = _dec(equity)
    else:
        try:
            j = _last_equity(state / "journal.jsonl", raw=True)
        except (TypeError, ValueError, AttributeError):          # a journal line it cannot read
            return 0.0
        eq = _dec(j) if j is not None else _dec(r.get("day_start"))
    if peak is None or peak <= 0 or eq is None or eq <= 0:
        return 0.0
    try:
        with localcontext(_EXACT):
            if peak - eq >= peak * Decimal(str(TURBO_DD)):
                return 0.0
            dd = max(Decimal(0), (peak - eq) / peak)
    except ArithmeticError:
        return 0.0
    g = regime if isinstance(regime, Mapping) else {}
    return float(regime_throttle_scale(g.get("btc_above_ma200"), g.get("box_stress_bp"), dd, guard=g.get("guard")))


def _same_book(a: Path, b: Optional[Path]) -> bool:
    return b is None or os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def carry_scale(now: pd.Timestamp, state: Path = RUNNER_STATE, equity: Optional[float] = None, book: Optional[Path] = None,
                throttle_mode: str = "legacy", regime: Optional[Mapping] = None) -> Tuple[float, str]:
    """equity, book: the asking pass's equity now and its folder (stack_exec.run). The equity is used against state's peak only when it
    was read for that same book; the testnet copy follows its paper runner's throttle as before. throttle_mode, regime: throttle's."""
    alloc = allocate(now)
    m = float(alloc["carry"]["mult"])
    t = throttle(state, equity if _same_book(Path(state), book) else None, throttle_mode, regime)
    by = "the regime throttle" if throttle_mode == "regime" else "the drawdown"
    return m * t, f"carry at {m:.2f}x" + (f", throttled to {m * t:.2f}x by {by}" if t < 1 else "")


# ------------------------------------------------------------------------------------------------ stack_combo (section 80): half fixed, half dynamic
COMBO_STATE = Path("state/hl_core_exec/stack_combo")
COMBO_FIXED = 0.5                       # the share of every sleeve held at its fixed (stack_best) weight; the rest follows the governed share


def combo_shares(alloc: dict) -> Tuple[Dict[str, float], float]:
    """Each sleeve at COMBO_FIXED x its fixed weight (START, which is stack_best's) plus the rest x its governed share; the carry lever likewise
    between 1x and the governed lever. A sleeve the dynamic half cut keeps its fixed half: that half is the fixed stack, as the owner asked."""
    sl = {k: COMBO_FIXED * START[k] + (1 - COMBO_FIXED) * float(v["share"]) for k, v in alloc["sleeves"].items()}
    return sl, COMBO_FIXED * 1.0 + (1 - COMBO_FIXED) * float(alloc["carry"]["mult"])


def _extras_at(now: pd.Timestamp, shares: Dict[str, float]) -> Tuple[Dict[str, float], List[str]]:
    shares = {k: v for k, v in shares.items() if v > 0}
    legs, notes = sleeve_legs(now, shares)
    out: Dict[str, float] = {}
    for k, sh in shares.items():
        for c, w in legs.get(k, {}).items():
            out[c] = out.get(c, 0.0) + sh * float(w)
    return out, notes


def combo_extras(now: pd.Timestamp) -> Tuple[Dict[str, float], List[str]]:
    return _extras_at(now, combo_shares(allocate(now))[0])


def combo_carry(now: pd.Timestamp, state: Path = COMBO_STATE, equity: Optional[float] = None, book: Optional[Path] = None,
                throttle_mode: str = "legacy", regime: Optional[Mapping] = None) -> Tuple[float, str]:
    m = combo_shares(allocate(now))[1]
    t = throttle(state, equity if _same_book(Path(state), book) else None, throttle_mode, regime)
    return m * t, f"carry at {m:.2f}x (half fixed 1x, half governed)" + (f", throttled to {m * t:.2f}x" if t < 1 else "")


# ------------------------------------------------------------------------------------------------ mainnet: cuts at once, increases on approval
APPROVED = STATE / "approved.json"


def mainnet_shares(alloc: Optional[dict] = None, approved: Path = APPROVED, combo: bool = True) -> dict:
    """combo: the mainnet copy runs stack_combo (section 80), so its targets are the combined shares."""
    alloc = alloc or allocate()
    ok = _load(approved)
    sl, props = {}, []
    csl, ccarry = combo_shares(alloc)
    for k, v in alloc["sleeves"].items():
        a = float((ok.get("sleeves") or {}).get(k, 0.0))
        t = float(csl[k]) if combo else float(v["share"])
        sl[k] = min(a, t)
        if t > a + 1e-9:
            props.append({"sleeve": k, "from": a, "to": t, "why": v["why"]})
    ca = float((ok.get("carry") or {}).get("mult", 0.0))           # nothing approved, nothing traded: the carry too waits for the owner
    ct = ccarry if combo else float(alloc["carry"]["mult"])
    if ct > ca + 1e-9:
        props.append({"sleeve": "carry", "from": ca, "to": ct, "why": alloc["carry"]["why"]})
    return {"sleeves": sl, "carry": min(ca, ct), "proposals": props, "approved_at": ok.get("at")}


def approve(sleeve: str, approved: Path = APPROVED, alloc: Optional[dict] = None, by: str = "owner", combo: bool = True) -> dict:
    """The owner raises one mainnet share to what the testnet book holds now (the combined share by default). 'all' approves every proposal."""
    alloc = alloc or allocate()
    ok = _load(approved) or {"sleeves": {}, "carry": {"mult": 0.0}}
    csl, ccarry = combo_shares(alloc)
    names = [p["sleeve"] for p in mainnet_shares(alloc, approved, combo)["proposals"]] if sleeve == "all" else [sleeve]
    for n in names:
        if n == "carry":
            ok["carry"] = {"mult": float(ccarry if combo else alloc["carry"]["mult"])}
        elif n in alloc["sleeves"]:
            ok.setdefault("sleeves", {})[n] = float(csl[n] if combo else alloc["sleeves"][n]["share"])
        else:
            raise KeyError(f"unknown sleeve {n}")
    ok["at"], ok["by"] = pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds"), by
    _save(approved, ok)
    return ok


if __name__ == "__main__":
    print(json.dumps(allocate(), indent=1, default=float))
