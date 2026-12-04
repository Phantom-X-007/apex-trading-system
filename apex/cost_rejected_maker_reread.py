"""W61 A15 (audit item F7b): maker-only re-read of the idea families rejected for cost. Research only, paper and shadow.

Registration: docs/pending/W61_A15_COST_REJECTED_MAKER_REREAD.md, committed before any real-data run. Every constant below is that file's.

    python -m apex.cost_rejected_maker_reread filter [--csv docs/idea_triage.csv]            the cost-named REJECT families and their bucket
    python -m apex.cost_rejected_maker_reread run --data-root DIR [--out PATH] [--draws N]   the four re-runs, causality proof first

Why. Section 14C E of the master strategy says: re-read only the REJECT families rejected for *cost*; maker-only execution may flip them, the
same logic as `hour_season`. A maker re-run changes the FILL, not the signal, so it is measured with the Wave 40-G post-only kernel
(`sweep_14c_closure_engine.maker_kernel`, fill="bar_queue"): a resting order fills only when the bar trades through it, an unfilled exit is
a forced taker exit at the close, funding is charged as paid, and nothing fills at the mid. A cheaper fee alone (the "certain" fill) is
reported as the upper bound it is, never as the verdict.

Which families: a regex over the `reason` cell of `docs/idea_triage.csv` (`COST_PATTERN`), then a bucket fixed in the registration
(`BUCKETS`). A REJECT row that names cost but has no bucket is reported as `UNCLASSIFIED`, so a new triage row cannot slip past unread.

The rules (math in the registration, section 3), all decided at the close of bar t and held from bar t+1's open:
  V  volume_jam        volume >= 2 x trailing-168h median and range <= trailing-168h 20th percentile; hold the 24h trend's sign
  M  higher_moments    24h skew |S| >= 1.5 and excess kurtosis >= 3; hold -sign(S)
  A  aftershock_decay  a 4-sigma shock whose next three bars decay slower than Omori (p = 1, c = 1); hold the shock's sign
  C  cme_settlement    BTC, the 15:00 Europe/London bar of the last Friday of each month; the sign learned on build, held that bar only

Not here: no order, no key, no network, no `apex.live` import, no write to docs/HL_EDGE.md or apex/trials.py, and `data/lab/y2026` is
refused by name. Floats are used for research statistics only.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import deflated_sharpe, probabilistic_sharpe
from .sessions.session_desk import FIRM_VAR_SR_365
from .sweep_14c_closure_engine import (MK_SCENARIOS, ClosureError, _book_metrics, _evaluate_scenarios, hour_season_inputs, maker_kernel)
from .trials import REGISTRY_TRIALS
from .validation.overfit import pbo_cscv

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
NAME = "cost_rejected_maker_reread"
REGISTRATION = "docs/pending/W61_A15_COST_REJECTED_MAKER_REREAD.md"
SCHEMA = "apex.cost_rejected_maker_reread.v1"

# ------------------------------------------------------------------------------------------------ section 1: the filter
COST_PATTERN = re.compile(r"\bcosts?\b|\b13 bp\b|\btaker\b|\bslippage\b|cost wall", re.IGNORECASE)
ALREADY, RERUN, NOT_RERUNNABLE, NOT_BINDING, UNCLASSIFIED = (
    "ALREADY_MAKER_RERUN", "RERUN_ON_MAKER_KERNEL", "NOT_RERUNNABLE", "COST_NOT_BINDING", "UNCLASSIFIED")
BUCKETS: Mapping[str, Tuple[str, str]] = {
    "round_numbers": (ALREADY, "docs/pending/round_numbers_maker_only.md (Wave 26-A, post-only adverse-selection fills): FAIL, gross test "
                               "Sharpe -4.16, maker -4.74; not re-run, that registration was read"),
    "volume_jam": (RERUN, "rule V"),
    "higher_moments": (RERUN, "rule M"),
    "aftershock_decay": (RERUN, "rule A"),
    "cme_settlement": (RERUN, "rule C"),
    "delist_last_minutes": (NOT_RERUNNABLE, "spot trade 30 minutes before a halt: an hourly perp bar cannot place it and a trade-through fill on a "
                                            "halting book is not a fill; blocker: minute spot tape around delisting halts (none in data/)"),
    "contract_spec_changes": (NOT_RERUNNABLE, "no event list: tick/lot/fee-change notices are not parsed; blocker: a spec-change notice parser "
                                              "over data/notices; cost is also not the binding reason (no counterparty)"),
    "margin_rules_misread": (NOT_BINDING, "the premise contradicts Binance's tier rules; a cheaper fill cannot repair a false premise"),
    "builder_vol_spill": (NOT_BINDING, "no mechanism; the generator's own review called it spurious"),
}


def cost_rejected_families(rows: Sequence[Mapping[str, str]]) -> List[Dict[str, str]]:
    """Every REJECT row whose reason names cost, with its registered bucket (UNCLASSIFIED if the registration has none)."""
    out = []
    for r in rows:
        if str(r.get("class", "")).strip() != "REJECT":
            continue
        reason = str(r.get("reason", ""))
        hits = sorted({m.group(0).lower() for m in COST_PATTERN.finditer(reason)})
        if not hits:
            continue
        fam = str(r.get("family", "")).strip()
        bucket, note = BUCKETS.get(fam, (UNCLASSIFIED, "a cost-named REJECT family the registration does not cover"))
        out.append({"family": fam, "cost_words": ";".join(hits), "bucket": bucket, "note": note, "reason": reason})
    return out


def read_triage(path: Path) -> List[Dict[str, str]]:
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


# ------------------------------------------------------------------------------------------------ section 3: the rules (pure)
VOL_WIN, VOL_MULT, RANGE_Q, TREND_BARS = 168, 2.0, 0.20, 24
MOM_WIN, SKEW_MIN, KURT_MIN = 24, 1.5, 3.0
SHOCK_WIN, SHOCK_SIGMA, DECAY_BARS = 168, 4.0, 3
K_OMORI = float(np.mean([1.0 / (1 + k) for k in range(1, DECAY_BARS + 1)]))     # Omori p = 1, c = 1: mean(1/2, 1/3, 1/4) = 0.3611
HOLD, HOLDS_PBO = 6, (3, 6, 12)
CME_HOUR_LONDON, LONDON = 15, "Europe/London"
BAR_TEST, MIN_EVENTS, PBO_MAX, CONTROL_DRAWS, CONTROL_SEED = 0.75, 100, 0.5, 40, 61_150
PERIODS = ("build", "test")
DOUBLE = {"fill": "bar_queue", "fee_bp": 3.0, "half_spread_bp": 1.0, "taker_bp": 9.0}
SCENARIOS: Dict[str, Dict[str, Any]] = {
    "gross": MK_SCENARIOS["gross"], "taker": MK_SCENARIOS["taker"], "maker_upper_bound": MK_SCENARIOS["maker_upper_bound"],
    "maker_queue": MK_SCENARIOS["maker_queue"], "maker_queue_double": DOUBLE,
    "maker_queue_zero_fee_HYPOTHETICAL": MK_SCENARIOS["maker_queue_zero_fee"],
}
PRIMARY = "maker_queue"


def _cc_returns(df: pd.DataFrame) -> pd.Series:
    c = df["close"].astype(float)
    return c / c.shift(1) - 1.0


def jam_signal(df: pd.DataFrame) -> pd.Series:
    """Rule V. Sign at decision bar t (0 = no event), from bars <= t only."""
    v, o, h, l, c = (df[k].astype(float) for k in ("volume", "open", "high", "low", "close"))
    med = v.rolling(VOL_WIN, min_periods=VOL_WIN).median().shift(1)
    rng = (h - l) / o
    q = rng.rolling(VOL_WIN, min_periods=VOL_WIN).quantile(RANGE_Q).shift(1)
    trend = np.sign(c / c.shift(TREND_BARS) - 1.0)
    ev = (v >= VOL_MULT * med) & (rng <= q)
    return trend.where(ev, 0.0).fillna(0.0)


def moments_signal(df: pd.DataFrame) -> pd.Series:
    """Rule M. -sign(skew) when the last 24 returns are skewed and fat-tailed."""
    r = _cc_returns(df)
    s = r.rolling(MOM_WIN, min_periods=MOM_WIN).skew()
    k = r.rolling(MOM_WIN, min_periods=MOM_WIN).kurt()
    ev = (s.abs() >= SKEW_MIN) & (k >= KURT_MIN)
    return (-np.sign(s)).where(ev, 0.0).fillna(0.0)


def aftershock_signal(df: pd.DataFrame) -> pd.Series:
    """Rule A. At decision bar t = s + 3: a shock at s that decayed slower than Omori over s+1..s+3 gives sign(r_s)."""
    r = _cc_returns(df)
    a = r.abs()
    sd = r.rolling(SHOCK_WIN, min_periods=SHOCK_WIN).std().shift(1)
    shock = a >= SHOCK_SIGMA * sd
    ratio = a.rolling(DECAY_BARS, min_periods=DECAY_BARS).mean() / a.shift(DECAY_BARS)
    ev = shock.shift(DECAY_BARS, fill_value=False).astype(bool) & (ratio > K_OMORI)
    return np.sign(r.shift(DECAY_BARS)).where(ev, 0.0).fillna(0.0)


RULES: Mapping[str, Callable[[pd.DataFrame], pd.Series]] = {"volume_jam": jam_signal, "higher_moments": moments_signal,
                                                           "aftershock_decay": aftershock_signal}


def cme_event_mask(idx: pd.DatetimeIndex) -> np.ndarray:
    """Rule C. The bar that starts at 15:00 Europe/London on the last Friday of its month (naive UTC index in, bool array out)."""
    loc = (idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")).tz_convert(LONDON)
    last_friday = (loc.weekday == 4) & ((loc.day + 7) > loc.days_in_month)
    return np.asarray(last_friday & (loc.hour == CME_HOUR_LONDON) & (loc.minute == 0), dtype=bool)


def hold_positions(events: np.ndarray, hold: int, delay: int = 1) -> np.ndarray:
    """Target positions (T, N) from event signs (T, N) at decision bars: sign held on bars t+delay .. t+delay+hold-1. A later event on the same
    coin overrides (restarts the hold with its own sign). Pure; reads no bar after the decision."""
    T, N = events.shape
    W = np.zeros((T, N))
    for j in range(N):
        for t in np.flatnonzero(events[:, j]):
            a = t + delay
            if a < T:
                W[a:min(T, a + hold), j] = events[t, j]
    return W


def event_matrix(data: Mapping[str, pd.DataFrame], coins: Sequence[str], idx: pd.DatetimeIndex, rule: str,
                 leak: bool = False) -> np.ndarray:
    """Event signs (T, N) on the book's bar grid. `leak=True` feeds the rule the NEXT bar (a deliberate lookahead for the negative control)."""
    fn = RULES[rule]
    cols = []
    for c in coins:
        d = data[c].shift(-1) if leak else data[c]
        cols.append(fn(d).reindex(idx).fillna(0.0).to_numpy(dtype=float))
    return np.column_stack(cols) if cols else np.zeros((len(idx), 0))


def prefix_sha256(E: np.ndarray, W: np.ndarray, cut: int) -> str:
    """Hash of every decision made at bars <= `cut`: the event signs through `cut` and the positions through `cut + 1` (the position held over
    bar cut+1 is set at cut's close). Rounded to 12 decimals so the hash names decisions, not float noise."""
    h = hashlib.sha256(np.ascontiguousarray(np.round(E[: cut + 1], 12)).tobytes())
    h.update(np.ascontiguousarray(np.round(W[: cut + 2], 12)).tobytes())
    return h.hexdigest()


def mirror_after(data: Mapping[str, pd.DataFrame], cut_ts: pd.Timestamp) -> Dict[str, pd.DataFrame]:
    """Every bar after `cut_ts` reflected about the last close at or before it (P' = P_cut^2 / P, so every later return changes sign and
    high and low swap), and volume x 3. Bars at or before the cut are untouched."""
    out = {}
    for c, d in data.items():
        m = d.copy()
        after = m.index > cut_ts
        before = d.loc[d.index <= cut_ts, "close"]
        if not after.any() or not len(before):
            out[c] = m
            continue
        k = float(before.iloc[-1]) ** 2
        o, h, l, cl = (d.loc[after, x].astype(float) for x in ("open", "high", "low", "close"))
        m.loc[after, "open"], m.loc[after, "close"] = k / o, k / cl
        m.loc[after, "high"], m.loc[after, "low"] = k / l, k / h
        m.loc[after, "volume"] = d.loc[after, "volume"].astype(float) * 3.0
        out[c] = m
    return out


def foresight_signal(df: pd.DataFrame) -> pd.Series:
    """The deliberately leaky negative control: the sign of the NEXT bar's return, decided at this bar. The proof must catch it."""
    r = _cc_returns(df)
    return np.sign(r.shift(-1)).fillna(0.0)


def causality_proof(data: Mapping[str, pd.DataFrame], rule: str, cut_frac: float = 0.5) -> Dict[str, Any]:
    """prefix_sha256 of every decision through a cut, before and after every bar after the cut is mirrored; the post-cut decisions must
    change, and the perfect-foresight negative control (and, reported, the rule fed the next bar) must change its prefix hash."""
    coins = sorted(data)
    idx = pd.DatetimeIndex(sorted(set().union(*[set(d.index) for d in data.values()])))
    cut = int(len(idx) * cut_frac)
    cut_ts = idx[cut]
    mut = mirror_after(data, cut_ts)

    def em(dd: Mapping[str, pd.DataFrame], fn: Callable[[pd.DataFrame], pd.Series], leak: bool = False) -> np.ndarray:
        return np.column_stack([fn(dd[c].shift(-1) if leak else dd[c]).reindex(idx).fillna(0.0).to_numpy(dtype=float) for c in coins])

    def ph(E: np.ndarray) -> str:
        return prefix_sha256(E, hold_positions(E, HOLD), cut)
    fn = RULES[rule]
    E0, E1 = em(data, fn), em(mut, fn)
    p0, p1 = ph(E0), ph(E1)
    changed_after = bool(not np.array_equal(hold_positions(E0, HOLD)[cut + 2:], hold_positions(E1, HOLD)[cut + 2:]))
    f0, f1 = ph(em(data, foresight_signal)), ph(em(mut, foresight_signal))
    l0, l1 = ph(em(data, fn, True)), ph(em(mut, fn, True))
    return {"rule": rule, "cut": str(cut_ts), "prefix_sha256": p0, "prefix_sha256_after_mutation": p1, "prefix_equal": p0 == p1,
            "post_cut_decisions_changed": changed_after, "foresight_control_prefix_changed": f0 != f1,
            "rule_fed_next_bar_prefix_changed": l0 != l1, "passes": bool(p0 == p1 and changed_after and f0 != f1)}


def cme_proof(idx: pd.DatetimeIndex, sign: float) -> Dict[str, Any]:
    """Rule C reads no price on the judged period: its positions are a calendar mask times a constant learned on build."""
    E = cme_event_mask(idx).astype(float)[:, None] * sign
    cut = len(idx) // 2
    return {"rule": "cme_settlement", "prefix_sha256": prefix_sha256(E, E, cut), "reads_prices_on_test": False, "passes": True}


# ------------------------------------------------------------------------------------------------ measurement
def _stats(net: pd.Series) -> Dict[str, Any]:
    sd = float(net.std())
    return {"psr": round(float(probabilistic_sharpe(net, 0.0)), 4) if sd > 1e-15 else 0.0,
            "dsr": round(float(deflated_sharpe(net, int(REGISTRY_TRIALS), FIRM_VAR_SR_365)), 4) if sd > 1e-15 else 0.0,
            "trials": int(REGISTRY_TRIALS)}


def _book(inp: Mapping[str, Any], W: np.ndarray, sc: Mapping[str, Any]) -> Tuple[Dict[str, Any], pd.Series]:
    div = inp["present"].sum(axis=1).astype(float)
    res = maker_kernel(inp["O"], inp["H"], inp["L"], inp["C"], inp["R"], inp["F"], (W * inp["present"])[:, None, :], **sc)
    return _book_metrics(res, 0, inp["idx"], inp["days"], div)


def breakeven_maker_fee_bp(net_zero: float, net_base: float, base_bp: float = 1.5) -> Optional[float]:
    """Fills in the queue model do not depend on the fee, so total net is linear in the maker fee: the zero crossing is exact."""
    if net_zero == net_base:
        return None
    return base_bp * net_zero / (net_zero - net_base)


def _random_controls(inp: Mapping[str, Any], E: np.ndarray, hold: int, draws: int, seed: int, chunk: int = 10) -> np.ndarray:
    """Each coin's own events moved to uniformly random bars it is present, its signs shuffled; same hold and fills. Book Sharpe per draw."""
    rng = np.random.default_rng(seed)
    T, N = E.shape
    pres = inp["present"]
    div = pres.sum(axis=1).astype(float)
    out: List[float] = []
    for a in range(0, draws, chunk):
        b = min(chunk, draws - a)
        W3 = np.zeros((T, b, N))
        for k in range(b):
            Ek = np.zeros_like(E)
            for j in range(N):
                sig = E[:, j][E[:, j] != 0]
                where = np.flatnonzero(pres[:, j])
                if not len(sig) or not len(where):
                    continue
                Ek[rng.choice(where, size=min(len(sig), len(where)), replace=False), j] = rng.permutation(sig)[: len(where)]
            W3[:, k, :] = hold_positions(Ek, hold) * pres
        res = maker_kernel(inp["O"], inp["H"], inp["L"], inp["C"], inp["R"], inp["F"], W3, **SCENARIOS[PRIMARY])
        out += [_book_metrics(res, k, inp["idx"], inp["days"], div)[0]["sharpe"] for k in range(b)]
    return np.asarray(out)


def _inputs(data: Mapping[str, pd.DataFrame], rates: Mapping[str, pd.Series], book: str = "basket") -> Dict[str, Any]:
    return hour_season_inputs(data, book, rates)


def evaluate_rule(sets: Mapping[str, Mapping[str, pd.DataFrame]], rates: Mapping[str, pd.Series], rule: str, *,
                  draws: int = CONTROL_DRAWS) -> Dict[str, Any]:
    """Rules V, M, A on build and test: every scenario at the verdict hold, one bar late, the PBO holds, and (if clause 1 holds) controls."""
    rec: Dict[str, Any] = {"rule": rule, "hold": HOLD, "periods": {}}
    pbo_cols: Dict[int, pd.Series] = {}
    for per in PERIODS:
        data = sets[per]
        inp = _inputs(data, rates)
        E = event_matrix(data, inp["coins"], inp["idx"], rule)
        E = E * inp["present"]
        W = hold_positions(E, HOLD)
        sc = _evaluate_scenarios(inp, (W * inp["present"])[:, None, :], inp["present"].sum(axis=1).astype(float), SCENARIOS)
        m, net = _book(inp, W, SCENARIOS[PRIMARY])
        late, _ = _book(inp, hold_positions(E, HOLD, delay=2), SCENARIOS[PRIMARY])
        p: Dict[str, Any] = {"coins": len(inp["coins"]), "bars": int(len(inp["idx"])), "first": str(inp["idx"][0]), "last": str(inp["idx"][-1]),
                             "events": int((E != 0).sum()), "events_long": int((E > 0).sum()), "events_short": int((E < 0).sum()),
                             "entries": int(((W != 0) & (np.vstack([np.zeros((1, W.shape[1])), W[:-1]]) != W)).sum()),
                             "exposure_share": float((W != 0).mean()), "scenarios": sc, "one_bar_late_sharpe": late["sharpe"], **_stats(net),
                             "breakeven_maker_fee_bp": breakeven_maker_fee_bp(sc["maker_queue_zero_fee_HYPOTHETICAL"]["total_net"],
                                                                              sc[PRIMARY]["total_net"])}
        if per == "test":
            for h in HOLDS_PBO:
                pbo_cols[h] = net if h == HOLD else _book(inp, hold_positions(E, h), SCENARIOS[PRIMARY])[1]
            p["pbo"] = pbo_cscv(pd.concat(pbo_cols, axis=1).fillna(0.0).to_numpy(), 16)
            p["pbo_hold_sharpes"] = {str(h): float(s.mean() / s.std() * math.sqrt(365)) if s.std() > 0 else 0.0 for h, s in pbo_cols.items()}
            clears = bool(sc[PRIMARY]["sharpe"] >= BAR_TEST)
            p["control_draws"], p["control_p95"] = 0, None
            if clears and draws > 0:
                ctrl = _random_controls(inp, E, HOLD, draws, CONTROL_SEED)
                p["control_draws"], p["control_p95"] = int(draws), float(np.percentile(ctrl, 95))
        rec["periods"][per] = p
    t, b = rec["periods"]["test"], rec["periods"]["build"]
    cl = {"1_test_sharpe_ge_0.75": t["scenarios"][PRIMARY]["sharpe"] >= BAR_TEST,
          "2_build_sharpe_gt_0": b["scenarios"][PRIMARY]["sharpe"] > 0,
          "3_test_double_cost_gt_0": t["scenarios"]["maker_queue_double"]["sharpe"] > 0,
          "4_test_one_bar_late_gt_0": t["one_bar_late_sharpe"] > 0,
          "5_beats_control_p95": bool(t["control_p95"] is not None and t["scenarios"][PRIMARY]["sharpe"] > t["control_p95"]),
          "6_events_ge_100": t["events"] >= MIN_EVENTS,
          "7_pbo_lt_0.5": t["pbo"]["pbo"] < PBO_MAX}
    rec["clauses"] = {k: bool(v) for k, v in cl.items()}
    rec["verdict"] = "PASSES_DEVELOPMENT" if all(cl.values()) else "FAIL"
    return rec


def evaluate_cme(sets: Mapping[str, Mapping[str, pd.DataFrame]], rates: Mapping[str, pd.Series]) -> Dict[str, Any]:
    """Rule C: the sign of BTC's mean event-bar return on build, held on test's event bars only."""
    rec: Dict[str, Any] = {"rule": "cme_settlement", "book": "BTC", "periods": {}}
    bi = _inputs(sets["build"], rates, "BTC")
    mb = cme_event_mask(bi["idx"]) & bi["present"][:, 0]
    rb = bi["R"][mb, 0]
    learned = float(np.sign(np.nanmean(rb))) if len(rb) else 0.0
    rec["learned_sign"] = learned
    rec["build_event_bars"] = int(mb.sum())
    rec["build_mean_event_return_bp"] = float(np.nanmean(rb) * 1e4) if len(rb) else None
    ti = _inputs(sets["test"], rates, "BTC")
    mt = cme_event_mask(ti["idx"]) & ti["present"][:, 0]
    W = (mt.astype(float) * learned)[:, None]
    sc = _evaluate_scenarios(ti, (W * ti["present"])[:, None, :], ti["present"].sum(axis=1).astype(float), SCENARIOS)
    m, net = _book(ti, W, SCENARIOS[PRIMARY])
    Wl = np.roll(W, 1, axis=0)
    Wl[0] = 0.0
    late, _ = _book(ti, Wl, SCENARIOS[PRIMARY])
    rt = ti["R"][mt, 0]
    rec["periods"]["test"] = {"event_bars": int(mt.sum()), "mean_event_return_bp": float(np.nanmean(rt) * 1e4) if len(rt) else None,
                              "t_event": float(np.nanmean(rt) / np.nanstd(rt, ddof=1) * math.sqrt(len(rt))) if len(rt) > 2 else None,
                              "scenarios": sc, "one_bar_late_sharpe": late["sharpe"], **_stats(net),
                              "breakeven_maker_fee_bp": breakeven_maker_fee_bp(sc["maker_queue_zero_fee_HYPOTHETICAL"]["total_net"],
                                                                               sc[PRIMARY]["total_net"])}
    t = rec["periods"]["test"]
    cl = {"1_test_sharpe_ge_0.75": t["scenarios"][PRIMARY]["sharpe"] >= BAR_TEST,
          "3_test_double_cost_gt_0": t["scenarios"]["maker_queue_double"]["sharpe"] > 0,
          "4_test_one_bar_late_gt_0": t["one_bar_late_sharpe"] > 0,
          "5_beats_control_p95": False,
          "6_events_ge_100": t["event_bars"] >= MIN_EVENTS}
    rec["clauses"] = {k: bool(v) for k, v in cl.items()}
    rec["clause_notes"] = {"2": "not applicable: build is the learn window", "5": "not run: clause 1 or 6 fails first (see registration)",
                           "7": "not defined: one variant"}
    rec["verdict"] = "FAIL"   # clause 6 cannot hold (about 48 test events); registered as information only
    rec["proof"] = cme_proof(ti["idx"], learned)
    return rec


def load_period(root: Path, period: str) -> Dict[str, pd.DataFrame]:
    """Hourly bars of one development period. `y2026` (and anything not build/test) is refused by name and never read."""
    from . import lead_lag_maker_study as lms
    if period not in PERIODS:
        raise ClosureError(f"period {period!r} refused: development only (build, test); y2026 stays sealed")
    return lms._load_dir(Path(root) / "lab" / period)


def load_sets(data_root: Path) -> Tuple[Dict[str, Dict[str, pd.DataFrame]], Dict[str, pd.Series]]:
    from . import lead_lag_maker_study as lms
    root = Path(data_root)
    sets = {per: load_period(root, per) for per in PERIODS}
    for per, d in sets.items():
        if "BTC" not in d:
            raise FileNotFoundError(f"no BTC bars under {root / 'lab' / per}")
    rates = {c: lms.load_funding(root, c) for d in sets.values() for c in d}
    return sets, rates


def run(data_root: Path, *, draws: int = CONTROL_DRAWS, triage_csv: Optional[Path] = None) -> Dict[str, Any]:
    triage = Path(triage_csv) if triage_csv else Path(__file__).resolve().parents[1] / "docs" / "idea_triage.csv"
    fams = cost_rejected_families(read_triage(triage))
    sets, rates = load_sets(data_root)
    out: Dict[str, Any] = {"schema": SCHEMA, "registration": REGISTRATION, "trials": int(REGISTRY_TRIALS), "families": fams,
                           "proofs": {r: causality_proof(sets["test"], r) for r in RULES}, "rules": {}}
    if not all(p["passes"] for p in out["proofs"].values()):
        out["verdict"] = "REFUSED_CAUSALITY_PROOF_FAILED"
        return out
    for r in RULES:
        out["rules"][r] = evaluate_rule(sets, rates, r, draws=draws)
    out["rules"]["cme_settlement"] = evaluate_cme(sets, rates)
    out["passes_development"] = sorted(k for k, v in out["rules"].items() if v["verdict"] == "PASSES_DEVELOPMENT")
    return out


def _json_default(o: Any) -> Any:
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    if isinstance(o, np.bool_):
        return bool(o)
    return str(o)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="apex.cost_rejected_maker_reread")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("filter")
    f.add_argument("--csv", default="docs/idea_triage.csv")
    r = sub.add_parser("run")
    r.add_argument("--data-root", default="data")
    r.add_argument("--out", default=None)
    r.add_argument("--draws", type=int, default=CONTROL_DRAWS)
    a = ap.parse_args(argv)
    if a.cmd == "filter":
        for row in cost_rejected_families(read_triage(Path(a.csv))):
            print(f"{row['family']:24s} {row['bucket']:22s} [{row['cost_words']}] {row['note']}")
        return 0
    res = run(Path(a.data_root), draws=a.draws)
    text = json.dumps(res, indent=1, default=_json_default)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8", newline="\n")
    for k, v in res.get("rules", {}).items():
        t = v["periods"]["test"]["scenarios"]
        print(f"{k:18s} {v['verdict']:20s} test gross {t['gross']['sharpe']:+.2f} taker {t['taker']['sharpe']:+.2f} "
              f"maker_ub {t['maker_upper_bound']['sharpe']:+.2f} maker_queue {t['maker_queue']['sharpe']:+.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
