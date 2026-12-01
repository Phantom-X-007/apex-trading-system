"""Cluster `absorb_gate`: a failed timing signal used as a momentum-crash gate on trend. Registration: docs/pending/absorb_gate.md, written
2026-11-20 before any run.

python -m apex.absorb_gate run                  development, 2022-03-01 to 2024-12-31
python -m apex.absorb_gate run --open-holdout   then 2025-01-01 to 2026-09-30, once, only if development passed
Each run writes reports/absorb_gate_<UTC time>.json.

Why. `absorb_low` (cluster 209) failed as a long-only timer of BTC and ETH. But absorption, the share of the market's movement that is one
movement, is the condition under which trend books crash on a rebound: after a fall, when every coin moves as one trade, the shorts are
all the same short and a bounce hits all of them at once. So the test gates one side of a working book, not the market: `ts_trend`
(apex.broad.sleeves, the Binance perp universe, survivorship-free) with its short legs set to zero while absorption is above its own
trailing 365-day 80th percentile and the 50 largest coins fell over the last 30 days, both known at that day's close. Unlike 249 (the
variance band) and 229 (on and off by rule form), this gates one side on correlation.

Nothing is re-implemented: absorption is hl_absorb.absorption on hl_absorb's own list (broad.eligible's 50 largest, 30 days of returns,
at least 20 coins), the book is broad.sleeves' ts_trend, the costs are hl_multi._net's (209's), and the 365-day history rule follows
hl_absorb.absorb_on (the 365 days before today, at least 180).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import eligible, load_universe, sleeves
from .hl_absorb import PAST, PAST_MIN, TOP, absorption
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net
from .hl_supply import timing_weights
from .validation.holdout import open_once

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

NAME = "absorb_gate"
FRESH_NAME = "absorb_gate_fresh"
FRESH_REGISTRATION = "docs/pending/absorb_gate_inv209_fresh.md"
FRESH_START = "2026-11-29"      # forward-only boundary: --fresh refuses pre-2026-11-29 historical bars
FRESH_SEED = 20261129           # new control seed per docs/pending/absorb_gate_inv209_fresh.md (never reuses 20261122)
FRESH_MIN_SPELLS = 8            # spell-count floor: fewer is reported as TOO FEW SPELLS and is not a pass
REPORTS = Path("reports")
OPENED = Path("reports/absorb_gate_holdout_opened.txt")
FRESH_OPENED = Path("reports/absorb_gate_fresh_opened.txt")
DEV, HOLD = (DEV_START, DEV_END), (HOLD_START, HOLD_END)
QUANTILE = 0.8          # absorption above its own trailing 365-day 80th percentile
FALL_DAYS = 30          # the 50 largest fell over the last 30 days
DRAWS, SEED, CONTROL_Q = 100, 20261122, 0.95


# ------------------------------------------------------------------------------------------------ the gate
def high_absorption(share: pd.Series) -> pd.Series:
    """Today's share above the 80th percentile of the 365 days before today, with at least 180 of them. Off when either is missing."""
    past = share.shift(1).rolling(PAST, min_periods=PAST_MIN).quantile(QUANTILE)
    return (share > past).where(past.notna() & share.notna(), False).astype(bool)


def market_fell(P: pd.DataFrame, elig: pd.DataFrame, days: int = FALL_DAYS) -> pd.Series:
    """The mean log return over the last `days` closes of today's 50 largest (broad.eligible's list) is below zero. Through today's close."""
    r = np.log(P) - np.log(P.shift(days))
    m = r.where(elig.reindex_like(r).fillna(False)).mean(axis=1)
    return (m < 0).where(m.notna(), False).astype(bool)


def gate_on(P: pd.DataFrame, Q: pd.DataFrame) -> Tuple[pd.Series, pd.Series]:
    """(gate, share): the gate is on at a close when both hold at that close."""
    elig = eligible(P, Q, TOP)[0]
    share = absorption(np.log(P).diff(), elig)
    return high_absorption(share) & market_fell(P, elig), share


def gated(W: pd.DataFrame, gate: pd.Series) -> pd.DataFrame:
    """ts_trend's weights with every short set to zero on a gated close. The longs are untouched and nothing is given to them."""
    g = gate.reindex(W.index).fillna(False).astype(bool)
    return W.where(~(g.to_numpy()[:, None] & (W.to_numpy() < 0)), 0.0)


def spells_like(gate: pd.Series, a: str, b: str, rng: np.random.Generator) -> pd.Series:
    """The control: the gate's spells inside [a, b], each the same length, placed at random inside [a, b] without overlapping, so the
    number of gated days is exactly the gate's. Outside [a, b] the gate is kept as it is."""
    g = gate.astype(bool)
    inside = (g.index >= pd.Timestamp(a)) & (g.index <= pd.Timestamp(b))
    on = g.to_numpy() & inside
    starts = np.flatnonzero(on & ~np.r_[False, on[:-1]])
    ends = np.flatnonzero(on & ~np.r_[on[1:], False])
    lengths = list(ends - starts + 1)
    pos = np.flatnonzero(inside)
    out = g.to_numpy() & ~inside
    if lengths and len(pos):
        free = len(pos) - int(sum(lengths))
        cuts = np.sort(rng.integers(0, free + 1, len(lengths)))
        gaps = np.diff(np.r_[0, cuts])
        at = pos[0]
        for length, gap in zip(rng.permutation(lengths), gaps):
            at += int(gap)
            out[at:at + int(length)] = True
            at += int(length)
    return pd.Series(out, index=g.index)


# ------------------------------------------------------------------------------------------------ the bar
def max_dd(r: pd.Series) -> float:
    eq = (1 + r.fillna(0.0)).cumprod()
    return float((1 - eq / eq.cummax()).max()) if len(eq) else 0.0


def passes(sr: float, base_sr: float, dd: float, base_dd: float, dd_matched: float, late: float, double: float, ctrl_q: float) -> bool:
    """Sharpe above ts_trend's with a smaller maximum drawdown (as traded, and with the gated book scaled to ts_trend's volatility on the same
    dates, so less exposure alone cannot pass it), late and double cost positive, above the control's 95th percentile."""
    return sr > base_sr and dd < base_dd and dd_matched < base_dd and late > 0 and double > 0 and sr > ctrl_q


def books(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame) -> Dict[str, object]:
    W = sleeves(P, Q, F)["ts_trend"].reindex_like(P).fillna(0.0)
    gate, share = gate_on(P, Q)
    Wg = gated(W, gate)
    return {"W": W, "gate": gate, "share": share, "base": _net(W, P, Q, F)[0], "rule": _net(Wg, P, Q, F)[0],
            "late": _net(gated(W, gate).shift(1).fillna(0.0), P, Q, F)[0], "double": _net(Wg, P, Q, F, 2.0)[0],
            "free": _net(Wg, P, Q, F, 0.0)[0], "trades": _net(Wg, P, Q, F)[1]}


def evaluate(Bk: Dict[str, object], P, Q, F, period: Tuple[str, str], seed: int = SEED, draws: int = DRAWS) -> dict:
    a, b = period
    cut = lambda r: r[a:b]
    rng = np.random.default_rng(seed)
    ctrl = [sharpe(cut(_net(gated(Bk["W"], spells_like(Bk["gate"], a, b, rng)), P, Q, F)[0]), 365) for _ in range(draws)]
    r, base = cut(Bk["rule"]), cut(Bk["base"])
    sr, base_sr = sharpe(r, 365), sharpe(base, 365)
    scale = float(base.std() / r.std()) if r.std() > 0 else 1.0
    dd, base_dd, dd_m = max_dd(r), max_dd(base), max_dd(r * scale)
    late, double = sharpe(cut(Bk["late"]), 365), sharpe(cut(Bk["double"]), 365)
    cq = float(np.quantile(ctrl, CONTROL_Q))
    g = Bk["gate"][a:b]
    return {"period": [a, b], "sharpe": round(sr, 3), "ts_trend_sharpe": round(base_sr, 3), "max_dd": round(dd, 4),
            "ts_trend_max_dd": round(base_dd, 4), "max_dd_at_ts_trend_vol": round(dd_m, 4), "late_sharpe": round(late, 3),
            "double_cost_sharpe": round(double, 3), "cost_free_sharpe": round(sharpe(cut(Bk["free"]), 365), 3),
            "control_mean": round(float(np.mean(ctrl)), 3), "control_p95": round(cq, 3), "control_best": round(float(np.max(ctrl)), 3),
            "gated_days": int(g.sum()), "days": int(len(g)), "spells": int((g & ~g.shift(1, fill_value=False)).sum()),
            "share_median": round(float(Bk["share"][a:b].median()), 3) if Bk["share"][a:b].notna().any() else None,
            "pass": bool(passes(sr, base_sr, dd, base_dd, dd_m, late, double, cq))}


# ------------------------------------------------------------------------------------------------ fresh forward-only mode
def _write_json_atomic(path: Path, payload: dict) -> Path:
    """Atomically write JSON via temp file + fsync + os.replace."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    text = json.dumps(payload, indent=1, sort_keys=True, default=str)
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
    return p


def passes_fresh(
    sr: float,
    base_sr: float,
    dd: float,
    base_dd: float,
    dd_matched: float,
    late: float,
    double: float,
    ctrl_q: float,
    spells: int,
    min_spells: int = FRESH_MIN_SPELLS,
) -> Tuple[bool, str]:
    """Fresh-mode bar from `docs/pending/absorb_gate_inv209_fresh.md`: original bar PLUS >= 8 distinct gate spells."""
    if int(spells) < int(min_spells):
        return False, "TOO FEW SPELLS"
    ok = passes(sr, base_sr, dd, base_dd, dd_matched, late, double, ctrl_q)
    return (True, "PASS") if ok else (False, "FAIL")


def gate_prefix_sha256(P: pd.DataFrame, Q: pd.DataFrame, cutoff: pd.Timestamp) -> str:
    """Deterministic SHA-256 of the causal gate and absorption share series through `cutoff`."""
    gate, share = gate_on(P, Q)
    g_p = gate.loc[:cutoff].astype(bool)
    s_p = share.loc[:cutoff]
    rows = [
        {
            "d": str(ts.date()),
            "g": bool(g_p.loc[ts]),
            "s": None if pd.isna(s_p.loc[ts]) else round(float(s_p.loc[ts]), 12),
        }
        for ts in g_p.index
    ]
    raw = json.dumps({"cutoff": str(pd.Timestamp(cutoff).date()), "rows": rows}, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def verify_gate_causality(
    P: pd.DataFrame,
    Q: pd.DataFrame,
    cutoff: pd.Timestamp,
    seed: int = FRESH_SEED,
) -> dict:
    """Prove `gate_on(P, Q)` through `cutoff` is bit-for-bit invariant to shuffling OR truncating bars after `cutoff`."""
    cut = pd.Timestamp(cutoff)
    h_orig = gate_prefix_sha256(P, Q, cut)

    fut_pos = np.flatnonzero(P.index > cut)
    P_shuf, Q_shuf = P.copy(), Q.copy()
    if len(fut_pos) > 1:
        perm = np.random.default_rng(seed).permutation(fut_pos)
        P_shuf.iloc[fut_pos] = P.iloc[perm].to_numpy()
        Q_shuf.iloc[fut_pos] = Q.iloc[perm].to_numpy()
    elif len(fut_pos) == 1:
        P_shuf.iloc[fut_pos] = P.iloc[fut_pos] * 1.5
        Q_shuf.iloc[fut_pos] = Q.iloc[fut_pos] * 2.0
    h_shuf = gate_prefix_sha256(P_shuf, Q_shuf, cut)

    h_trunc = gate_prefix_sha256(P.loc[:cut], Q.loc[:cut], cut)
    return {
        "cutoff": str(cut.date()),
        "future_days_shuffled": int(len(fut_pos)),
        "prefix_sha256": h_orig,
        "after_future_shuffle": h_shuf,
        "after_future_truncate": h_trunc,
        "prefix_equal": bool(h_orig == h_shuf and h_orig == h_trunc),
    }


def run_fresh(
    open_holdout: bool = False,
    *,
    load: Callable = load_universe,
    reports: Path = REPORTS,
    forward_log: Optional[Path] = None,
    opened: Path = FRESH_OPENED,
    fresh_start: str = FRESH_START,
    now: Optional[pd.Timestamp] = None,
    draws: int = DRAWS,
    seed: int = FRESH_SEED,
    min_spells: int = FRESH_MIN_SPELLS,
) -> dict:
    """Forward-only (`>= 2026-11-29`) runner matching `docs/pending/absorb_gate_inv209_fresh.md`.

    - Refuses any `fresh_start < 2026-11-29` fail-closed.
    - Strictly discards pre-`2026-11-29` bars BEFORE running any gate/sleeve computation and refuses
      fail-closed if zero forward bars `>= fresh_start` exist (never scores historical pre-2026-11-29 bars).
    - Zero development scoring.
    - Enforces `prefix_sha256` lookahead proof and the `>= 8` spell-count floor (`TOO FEW SPELLS`).
    - Writes atomic forward log JSON (`os.fsync` + `os.replace`).
    """
    start_ts = pd.Timestamp(fresh_start)
    floor_ts = pd.Timestamp(FRESH_START)
    if start_ts < floor_ts:
        raise ValueError(
            f"REFUSED: --fresh mode requires fresh_start >= {FRESH_START}, got {fresh_start!r}; "
            "pre-2026-11-29 historical bars are forbidden."
        )

    P, Q, F = load()
    dropped_pre_fresh = int((P.index < start_ts).sum())
    P_f = P.loc[P.index >= start_ts]
    Q_f = Q.loc[Q.index >= start_ts]
    F_f = F.loc[F.index >= start_ts]
    if len(P_f) == 0:
        raise ValueError(
            f"REFUSED: zero forward bars >= {fresh_start} (found {dropped_pre_fresh} pre-{FRESH_START} bars); "
            "--fresh mode refuses to touch pre-2026-11-29 historical bars."
        )

    first_day = str(P_f.index.min().date())
    last_day = str(P_f.index.max().date())
    if open_holdout:
        opened_before = open_once(FRESH_NAME, opened, __file__, "fresh_verdict", now=now)
    else:
        opened_before = None

    Bk = books(P_f, Q_f, F_f)
    cut = P_f.index[len(P_f) // 2] if len(P_f) >= 2 else P_f.index[0]
    causality = verify_gate_causality(P_f, Q_f, cut, seed=seed)
    ev = evaluate(Bk, P_f, Q_f, F_f, (first_day, last_day), seed=seed, draws=draws)
    ok_bar, status = passes_fresh(
        ev["sharpe"], ev["ts_trend_sharpe"], ev["max_dd"], ev["ts_trend_max_dd"],
        ev["max_dd_at_ts_trend_vol"], ev["late_sharpe"], ev["double_cost_sharpe"],
        ev["control_p95"], ev["spells"], min_spells=min_spells,
    )
    ev["min_spells"] = int(min_spells)
    ev["status"] = status if causality["prefix_equal"] else "CAUSALITY_FAIL"
    ev["pass"] = bool(ok_bar and causality["prefix_equal"])

    ts_utc = (now if now is not None else pd.Timestamp.now(tz="UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
    rep: dict = {
        "name": FRESH_NAME,
        "mode": "FRESH_FORWARD_ONLY",
        "registration": FRESH_REGISTRATION,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "run_utc": ts_utc,
        "fresh_start": fresh_start,
        "first_bar_used": first_day,
        "last_bar_used": last_day,
        "forward_days": int(len(P_f)),
        "dropped_pre_fresh_bars": dropped_pre_fresh,
        "seed": int(seed),
        "causality_proof": causality,
        "forward": ev,
    }
    if open_holdout:
        rep["holdout_opened_before"] = opened_before

    fwd_path = Path(forward_log) if forward_log is not None else (Path(reports) / f"{FRESH_NAME}_forward.json")
    rep["forward_log"] = str(_write_json_atomic(fwd_path, rep))
    t_stamp = (now if now is not None else pd.Timestamp.now(tz="UTC")).strftime("%Y%m%dT%H%M%SZ")
    rep["report"] = str(_write_json_atomic(Path(reports) / f"{FRESH_NAME}_{t_stamp}.json", rep))
    print(f"{FRESH_NAME} forward ({first_day}..{last_day}): {json.dumps(rep['forward'])}", flush=True)
    return rep


# ------------------------------------------------------------------------------------------------ Wave 45-C: fresh opposite entrypoint
# Additive. The owner's directive of 2026-11-28 lifted cluster 209's "opposite is not tried" line (14C row C `absorb_low` / `absorb_gate`: "lift the lock by
# owner directive; register the gate as a new trial with fresh data only"). `evaluate_absorb_gate_fresh_opposite` reads the lifted rule on FRESH data only:
# it scores nothing before 2026-11-28, refuses a scoring window that starts earlier, refuses a window with no fresh bar, and reads earlier bars only as the
# trailing history the 365-day percentile needs (or refuses them outright under history_policy="REFUSE"). Two arms: the registered gate (ts_trend with its
# shorts zeroed while absorption is high and the market fell: unchanged) and the plain opposite of `absorb_low`: long BTC and ETH on a day whose absorption
# share is NOT below the median of the 365 days before it (docs/pending/absorb_gate_inv209_fresh.md says that arm needs its own page, so it is reported
# as an unregistered research read and never as a pass). Research only: no order, no network, promotion_claim NONE. Nothing above this line changes.
OPPOSITE_NAME = "absorb_gate_fresh_opposite"
OPPOSITE_SCHEMA = "apex.absorb_gate_fresh_opposite.v1"
LIFT_START = "2026-11-28"          # the directive's date: no scored timestamp may be earlier
OPPOSITE_SEED = 20261128
OPPOSITE_MIN_DAYS = 30             # fewer scored days than this is TOO_FEW_DAYS and never a pass
HISTORY_POLICIES = ("TRAILING_ONLY", "REFUSE")


def opposite_on(share: pd.Series) -> pd.Series:
    """The plain opposite of absorb_on: in the market when today's share is NOT below the median of the 365 days before today (at least 180 of them).
    Off when either is missing (fail closed): `~absorb_on` would switch ON exactly when history is missing, which this does not."""
    past = share.shift(1).rolling(PAST, min_periods=PAST_MIN).median()
    return ((share >= past) & past.notna() & share.notna()).astype(bool)


def opposite_prefix_sha256(P: pd.DataFrame, Q: pd.DataFrame, cutoff: pd.Timestamp) -> str:
    """Deterministic SHA-256 of the causal share and the opposite timer through `cutoff`."""
    elig = eligible(P, Q, TOP)[0]
    share = absorption(np.log(P).diff(), elig)
    on = opposite_on(share).loc[:cutoff]
    s = share.loc[:cutoff]
    rows = [{"d": str(ts.date()), "o": bool(on.loc[ts]), "s": None if pd.isna(s.loc[ts]) else round(float(s.loc[ts]), 12)} for ts in on.index]
    return hashlib.sha256(json.dumps({"cutoff": str(pd.Timestamp(cutoff).date()), "rows": rows}, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def verify_opposite_causality(P: pd.DataFrame, Q: pd.DataFrame, cutoff: pd.Timestamp, seed: int = OPPOSITE_SEED) -> dict:
    """The opposite timer through `cutoff` is bit-for-bit invariant to shuffling OR truncating bars after it."""
    cut = pd.Timestamp(cutoff)
    h0 = opposite_prefix_sha256(P, Q, cut)
    fut = np.flatnonzero(P.index > cut)
    P2, Q2 = P.copy(), Q.copy()
    if len(fut) > 1:
        perm = np.random.default_rng(seed).permutation(fut)
        P2.iloc[fut] = P.iloc[perm].to_numpy()
        Q2.iloc[fut] = Q.iloc[perm].to_numpy()
    elif len(fut) == 1:
        P2.iloc[fut] = P.iloc[fut] * 1.5
        Q2.iloc[fut] = Q.iloc[fut] * 2.0
    h1 = opposite_prefix_sha256(P2, Q2, cut)
    h2 = opposite_prefix_sha256(P.loc[:cut], Q.loc[:cut], cut)
    return {"cutoff": str(cut.date()), "future_days": int(len(fut)), "prefix_sha256": h0, "after_future_shuffle": h1, "after_future_truncate": h2,
            "prefix_equal": bool(h0 == h1 == h2), "vacuous": bool(len(fut) == 0)}


def _sr(r: pd.Series) -> Optional[float]:
    r = r.dropna()
    if len(r) < 3 or not float(r.std()) > 0:
        return None
    return float(sharpe(r, 365))


def evaluate_absorb_gate_fresh_opposite(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, *, score_from: str = LIFT_START, history_policy: str = "TRAILING_ONLY",
                                        draws: int = DRAWS, seed: int = OPPOSITE_SEED, min_spells: int = FRESH_MIN_SPELLS, min_days: int = OPPOSITE_MIN_DAYS) -> dict:
    """Score the lifted rule on fresh bars (>= 2026-11-28) only. Raises ValueError (fail closed) when `score_from` is before the lift, when the window
    holds no fresh bar, or, under history_policy="REFUSE", when any bar is earlier than the lift. Nothing is promoted: `promotion_claim` is always NONE."""
    start, floor = pd.Timestamp(score_from), pd.Timestamp(LIFT_START)
    if start < floor:
        raise ValueError(f"REFUSED: scoring may not start before the owner's lift {LIFT_START}, got {score_from!r}; in-sample timestamps are forbidden")
    if history_policy not in HISTORY_POLICIES:
        raise ValueError(f"REFUSED: history_policy must be one of {HISTORY_POLICIES}")
    pre = int((P.index < start).sum())
    if history_policy == "REFUSE" and (P.index < floor).any():
        raise ValueError("REFUSED: pre-lift bars are present and history_policy is REFUSE")
    fresh = P.index[P.index >= start]
    if len(fresh) == 0:
        raise ValueError(f"REFUSED: zero fresh bars >= {score_from}; nothing before the lift is ever scored")
    a, b = str(fresh.min().date()), str(fresh.max().date())

    Bk = books(P, Q, F)                                           # computed on history + fresh, causal; only [a, b] is scored below
    ev = evaluate(Bk, P, Q, F, (a, b), seed=seed, draws=draws)
    ok_bar, gate_status = passes_fresh(ev["sharpe"], ev["ts_trend_sharpe"], ev["max_dd"], ev["ts_trend_max_dd"], ev["max_dd_at_ts_trend_vol"],
                                       ev["late_sharpe"], ev["double_cost_sharpe"], ev["control_p95"], ev["spells"], min_spells=min_spells)
    n_days = int(len(fresh))
    if n_days < min_days:
        ok_bar, gate_status = False, "TOO_FEW_DAYS"

    share = Bk["share"]
    opp = opposite_on(share)
    always = pd.Series(True, index=P.index)
    cut_r = lambda r: r.loc[a:b]
    opp_r = cut_r(_net(timing_weights(opp, P), P, Q, F)[0])
    base_r = cut_r(_net(timing_weights(always, P), P, Q, F)[0])
    late_r = cut_r(_net(timing_weights(opp, P, delay=1), P, Q, F)[0])
    dbl_r = cut_r(_net(timing_weights(opp, P), P, Q, F, 2.0)[0])
    rng = np.random.default_rng(seed + 1)
    ctrl = [s for s in (_sr(cut_r(_net(timing_weights(spells_like(opp, a, b, rng), P), P, Q, F)[0])) for _ in range(draws)) if s is not None]
    q95 = float(np.quantile(ctrl, CONTROL_Q)) if ctrl else None
    sr_o, sr_b, sr_l, sr_d = _sr(opp_r), _sr(base_r), _sr(late_r), _sr(dbl_r)
    on_fresh = opp.loc[a:b]
    spells_o = int((on_fresh & ~on_fresh.shift(1, fill_value=False)).sum())
    opp_status = ("TOO_FEW_DAYS" if n_days < min_days else "TOO_FEW_SPELLS" if spells_o < min_spells else
                  "RESEARCH_READ_ONLY_NEEDS_OWN_REGISTRATION_PAGE")
    cut = P.index[len(P) - 1 - max(1, n_days // 2)]
    causality = {"gate": verify_gate_causality(P, Q, cut, seed=seed), "opposite": verify_opposite_causality(P, Q, cut, seed=seed)}
    causality["proof_passed"] = bool(causality["gate"]["prefix_equal"] and causality["opposite"]["prefix_equal"]
                                     and causality["gate"]["future_days_shuffled"] > 0 and not causality["opposite"]["vacuous"])
    return {
        "schema": OPPOSITE_SCHEMA, "name": OPPOSITE_NAME, "registration": FRESH_REGISTRATION, "lift_start": LIFT_START,
        "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "execution_mode": EXECUTION_MODE, "promotion_claim": "NONE",
        "history_policy": history_policy, "scored_from": a, "scored_to": b, "scored_days": n_days, "history_only_bars": pre,
        "gate": {**ev, "status": gate_status if causality["proof_passed"] else "CAUSALITY_FAIL", "pass": bool(ok_bar and causality["proof_passed"])},
        "opposite_timer": {"sharpe": None if sr_o is None else round(sr_o, 3), "always_on_sharpe": None if sr_b is None else round(sr_b, 3),
                           "late_sharpe": None if sr_l is None else round(sr_l, 3), "double_cost_sharpe": None if sr_d is None else round(sr_d, 3),
                           "control_p95": None if q95 is None else round(q95, 3), "control_draws": len(ctrl), "spells": spells_o, "days_on": int(on_fresh.sum()),
                           "status": opp_status, "pass": False},
        "causality": causality,
    }


# ------------------------------------------------------------------------------------------------ the run
def write_report(rep: dict, root: Path = REPORTS, now: Optional[pd.Timestamp] = None) -> Path:
    t = (now if now is not None else pd.Timestamp.now(tz="UTC")).strftime("%Y%m%dT%H%M%SZ")
    p = Path(root) / f"{NAME}_{t}.json"
    return _write_json_atomic(p, rep)


def _note_opened(opened: Path) -> bool:
    return open_once(NAME, opened, __file__)


def run(open_holdout: bool = False, load: Callable = load_universe, reports: Path = REPORTS, opened: Path = OPENED,
        now: Optional[pd.Timestamp] = None) -> dict:
    P, Q, F = load()
    Bk = books(P, Q, F)
    rep = {"name": NAME, "registration": "docs/pending/absorb_gate.md", "development": evaluate(Bk, P, Q, F, DEV)}
    print(f"{NAME} development: {json.dumps(rep['development'])}", flush=True)
    if open_holdout:
        if not rep["development"]["pass"]:
            rep["holdout"] = "refused: development did not pass, so the holdout stays locked"
            print(f"{NAME}: {rep['holdout']}", flush=True)
            rep["report"] = str(write_report(rep, reports, now))
            raise SystemExit(f"{NAME} did not pass development, so its holdout stays locked")
        rep["holdout_opened_before"] = _note_opened(opened)
        rep["holdout"] = evaluate(Bk, P, Q, F, HOLD)
        print(f"{NAME} HOLDOUT: {json.dumps(rep['holdout'])}", flush=True)
    rep["report"] = str(write_report(rep, reports, now))
    return rep


def main(argv: Optional[list] = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, choices=[NAME, FRESH_NAME],
                    help="open the locked period once; the research queue's 'NAME holdout NAME' passes the name after it")
    ap.add_argument("--fresh", action="store_true",
                    help=f"forward-only (>= {FRESH_START}) runner matching {FRESH_REGISTRATION}; refuses pre-{FRESH_START} bars")
    ap.add_argument("--fresh-start", default=FRESH_START,
                    help=f"forward-only start date (must be >= {FRESH_START})")
    ap.add_argument("--forward-log", default=None,
                    help="optional atomic JSON forward log output path for --fresh mode")
    args = ap.parse_args(argv)
    if args.fresh:
        return run_fresh(
            open_holdout=bool(args.open_holdout),
            fresh_start=args.fresh_start,
            forward_log=Path(args.forward_log) if args.forward_log else None,
        )
    return run(bool(args.open_holdout))


if __name__ == "__main__":
    main()
