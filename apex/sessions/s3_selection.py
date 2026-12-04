"""S3 session selection, measured honestly: purged walk-forward pick of the best session, CSCV PBO, maker queue fills. Research only.

Registration: docs/pending/s3_session_selection_wf_pbo.md, committed before any real-data run. Every constant below is that file's; a
constant that differs from it is a bug here, not a choice. Paper and shadow only: no order, no key, no network, no live import.

python -m apex.sessions.s3_selection run [--data-root DIR] [--draws N] [--out PATH]     every book, the causality proof first

Why. S3 says "decompose returns by session and trade only the sessions that carry the drift". That is a pick among 22 candidates (the 11
registered sessions of `session_desk`, long or short). The session desk scores each session on the whole sample with certain fills at the
open, so its best session is the best of 22 on the data it is judged on. Here the pick is made only from data before each traded year
(expanding window, 2-day embargo), the overfit probability of the pick is measured (CSCV PBO), and every order goes through the bar-level
post-only kernel of Wave 40-G, where a resting order fills only on a trade-through and an exit that does not fill is forced out at the close
at the taker fee. No fill at the mid, funding as paid.

The math (1-hour Binance USD-M bars labelled by their open time t):
  position of candidate (session s, sign g) on bar t = g if mask_s(t) else 0 (the mask reads t's own clock only), times 1 where the coin
  has a bar; the book is 1/N over coins present (basket) or one coin.
  bar P&L = maker_kernel(fill="bar_queue", maker 1.5 bp, half-spread 1 bp, forced exits at 4.5 bp taker) incl. funding at the bar's end.
  daily net = sum of the bar P&L by the day of the bar's open over every calendar day; Sharpe = mean/sd x sqrt(365).
  walk-forward: at refit R in 2022..2025-01-01, train on days < R - 2 days, trade the best-Sharpe candidate (flat if it is <= 0) on [R, next R).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from ..backtest.metrics import deflated_sharpe, probabilistic_sharpe
from ..sweep_14c_closure_engine import maker_kernel
from ..trials import REGISTRY_TRIALS
from ..validation.overfit import pbo_cscv
from .session_desk import CRYPTO_SESSION_NAMES, FIRM_VAR_SR_365, build_crypto_session_masks

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"

NAME = "s3_session_selection"
REGISTRATION = "docs/pending/s3_session_selection_wf_pbo.md"
SCHEMA = "apex.s3_session_selection.v1"

# ------------------------------------------------------------------------------------------------ the registration's constants
BOOKS: Tuple[str, ...] = ("basket", "BTC", "ETH")
PERIODS: Tuple[str, ...] = ("test", "build")            # 2020-01..2023-12 and 2024-01..2025-12, joined per coin
FORBIDDEN_PERIODS: Tuple[str, ...] = ("y2026",)         # opened by clusters 241 and 243: never read here
SAMPLE_START = pd.Timestamp("2020-01-01")
SAMPLE_END = pd.Timestamp("2025-12-31")                 # last day of the record
REFITS: Tuple[pd.Timestamp, ...] = tuple(pd.Timestamp(x) for x in ("2022-01-01", "2023-01-01", "2024-01-01", "2025-01-01"))
EMBARGO = pd.Timedelta(days=2)                          # the weekend session holds 48 h
SIGNS: Tuple[int, ...] = (1, -1)
MAKER_BP, TAKER_BP, HALF_SPREAD_BP = 1.5, 4.5, 1.0
SCENARIOS: Dict[str, Dict[str, Any]] = {
    "maker_queue": {"fill": "bar_queue", "fee_bp": MAKER_BP, "half_spread_bp": HALF_SPREAD_BP, "taker_bp": TAKER_BP},
    "double_cost": {"fill": "bar_queue", "fee_bp": 2 * MAKER_BP, "half_spread_bp": HALF_SPREAD_BP, "taker_bp": 2 * TAKER_BP},
    "taker": {"fill": "certain", "fee_bp": TAKER_BP, "half_spread_bp": 0.0, "taker_bp": TAKER_BP},
    "gross": {"fill": "certain", "fee_bp": 0.0, "half_spread_bp": 0.0, "taker_bp": 0.0},
}
PRIMARY = "maker_queue"
PBO_SPLITS = 16
CONTROL_DRAWS = 200
CONTROL_SEED = 61_300
PROOF_CUT = pd.Timestamp("2023-07-01")
PROOF_SEED = 61_301
SR_BAR = 0.75
PBO_BAR = 0.5
MAX_DD_BAR = 0.25
MIN_ACTIVE_DAYS = 100
HOUR = pd.Timedelta(hours=1)
SETTLE_HOURS = (0, 8, 16)


class S3SelectionError(ValueError):
    pass


# ------------------------------------------------------------------------------------------------ candidates (pure)
def candidates() -> List[Tuple[str, str, int]]:
    """The 22 registered candidates, in fixed order: (name, session, sign)."""
    return [(f"{s}{'_long' if g > 0 else '_short'}", s, g) for s in CRYPTO_SESSION_NAMES for g in SIGNS]


def candidate_matrix(idx: pd.DatetimeIndex) -> np.ndarray:
    """(T, 22) target positions of every candidate on 1-hour bars; each row reads only its own bar's timestamp."""
    masks = build_crypto_session_masks(idx, bar_step=HOUR)
    return np.column_stack([g * masks[s].astype(float) for _, s, g in candidates()])


# ------------------------------------------------------------------------------------------------ data (I/O kept apart)
def load_bars(root: Path, periods: Sequence[str] = PERIODS) -> Dict[str, pd.DataFrame]:
    """Hourly bars by coin from <root>/lab/<period>, joined per coin. Refuses a forbidden period by name."""
    for p in periods:
        if p in FORBIDDEN_PERIODS:
            raise S3SelectionError(f"period {p!r} was opened by clusters 241/243 and is never read by {NAME}")
    parts: Dict[str, List[pd.DataFrame]] = {}
    for p in periods:
        for f in sorted((Path(root) / "lab" / p).glob("*.parquet")):
            parts.setdefault(f.stem, []).append(pd.read_parquet(f, columns=["open", "high", "low", "close"]))
    out = {}
    for c, ps in parts.items():
        d = pd.concat(ps).sort_index()
        if d.index.tz is not None:
            d.index = d.index.tz_convert("UTC").tz_localize(None)
        d = d[~d.index.duplicated(keep="last")]
        out[c] = d[(d.index >= SAMPLE_START) & (d.index < SAMPLE_END + pd.Timedelta(days=1))]
    return {c: d for c, d in out.items() if len(d)}


def load_rates(root: Path, coins: Sequence[str]) -> Dict[str, pd.Series]:
    """Binance funding per settlement (naive UTC) from data/funding_early + data/funding, falling back to data/funding_raw/<SYMBOL>.parquet
    (stamps carry millisecond jitter, floored to the second; `kPEPE` is `1000PEPEUSDT`). A coin with no record is left out, so its settlement
    bars count as unknown funding (`funding_unknown_held_settlements`)."""
    from ..lead_lag_maker_study import load_funding
    out = {}
    for c in coins:
        r = load_funding(Path(root), c)
        if not len(r) or not isinstance(r.index, pd.DatetimeIndex):
            sym = f"1000{c[1:]}USDT" if c.startswith("k") else f"{c}USDT"
            p = Path(root) / "funding_raw" / f"{sym}.parquet"
            if not p.is_file():
                continue
            d = pd.read_parquet(p)
            if not {"t", "rate"} <= set(d.columns):
                continue
            r = pd.Series(d["rate"].to_numpy(dtype=float), index=pd.to_datetime(d["t"]).dt.floor("s")).sort_index()
            r = r[~r.index.duplicated(keep="last")]
        if not len(r) or not isinstance(r.index, pd.DatetimeIndex):
            continue
        if r.index.tz is not None:
            r.index = r.index.tz_convert("UTC").tz_localize(None)
        out[c] = r.astype(float)
    return out


def book_inputs(bars: Mapping[str, pd.DataFrame], book: str, rates: Mapping[str, pd.Series]) -> Dict[str, Any]:
    """Arrays of one book: O/H/L/C, next-open return R (NaN over a gap), funding F charged at each bar's end (hour_season.bar_funding's
    convention; an unknown rate on a settlement bar is charged 0 and counted in `F_unknown`), which coins are present, and the bar index."""
    coins = sorted(bars) if book == "basket" else [book]
    coins = [c for c in coins if c in bars]
    if not coins:
        raise S3SelectionError(f"book {book!r} has no bars")
    idx = pd.DatetimeIndex(sorted(set().union(*[bars[c].index for c in coins])))
    O, H, L, C, R, F, U = (np.full((len(idx), len(coins)), np.nan) for _ in range(7))
    end = idx + HOUR
    for j, c in enumerate(coins):
        d = bars[c].reindex(idx)
        O[:, j], H[:, j], L[:, j], C[:, j] = (d[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
        nxt = pd.Series(O[:, j], index=idx).shift(-1).to_numpy()
        gap = pd.Series(idx, index=idx).shift(-1) - idx.to_series()
        R[:, j] = np.where((gap == HOUR).to_numpy(), nxt / O[:, j] - 1.0, np.nan)
        r = rates.get(c)
        grid = np.isin(end.hour, SETTLE_HOURS)
        if r is not None and len(r):
            r = r[~r.index.duplicated(keep="last")]
            settle = grid | end.isin(r.index)
            vals = r.reindex(end).to_numpy(dtype=float)
        else:
            settle, vals = grid, np.full(len(idx), np.nan)
        F[:, j] = np.where(settle, vals, 0.0)
        U[:, j] = settle & ~np.isfinite(vals)
    present = np.isfinite(R) & np.isfinite(O) & np.isfinite(H) & np.isfinite(L) & np.isfinite(C)
    days = pd.date_range(idx[0].floor("D"), idx[-1].floor("D"), freq="D")
    return {"idx": idx, "coins": coins, "O": O, "H": H, "L": L, "C": C, "R": R, "F": np.nan_to_num(F), "F_unknown": U.astype(bool),
            "present": present, "days": days}


# ------------------------------------------------------------------------------------------------ the kernel, by day (pure)
def _daily_matrix(per_bar: np.ndarray, idx: pd.DatetimeIndex, days: pd.DatetimeIndex) -> np.ndarray:
    return pd.DataFrame(per_bar, index=idx).groupby(idx.floor("D")).sum().reindex(days, fill_value=0.0).to_numpy()


def run_schedules(inp: Mapping[str, Any], S: np.ndarray, scenario: str, delay: int = 0, chunk: int = 22) -> np.ndarray:
    """Daily net P&L (days, B) of B book-level schedules S (T, B) through the kernel; S is broadcast over the coins present and the book is
    1/N over them. `delay` shifts every schedule `delay` bars later (the one-bar-late stress)."""
    if scenario not in SCENARIOS:
        raise S3SelectionError(f"unknown scenario {scenario!r}")
    if delay:
        S = np.vstack([np.zeros((delay, S.shape[1])), S[:-delay]])
    pres = inp["present"].astype(float)
    n = pres.sum(axis=1)
    scale = np.where(n > 0, 1.0 / np.maximum(n, 1), 0.0)
    out = []
    for a in range(0, S.shape[1], chunk):
        W3 = S[:, a:a + chunk, None] * pres[:, None, :]
        res = maker_kernel(inp["O"], inp["H"], inp["L"], inp["C"], inp["R"], inp["F"], W3, **SCENARIOS[scenario])
        out.append(_daily_matrix(res["pnl"] * scale[:, None], inp["idx"], inp["days"]))
    return np.hstack(out)


def sharpe(x: np.ndarray) -> float:
    x = np.asarray(x, dtype=float)
    sd = float(np.std(x, ddof=1)) if len(x) > 2 else 0.0
    return float(np.mean(x) / sd * math.sqrt(365)) if sd > 1e-15 else 0.0


# ------------------------------------------------------------------------------------------------ walk-forward selection (pure)
def year_windows(days: pd.DatetimeIndex) -> List[Tuple[pd.Timestamp, np.ndarray, np.ndarray]]:
    """(refit, training-day mask, traded-day mask) for each refit: training is every day before R - EMBARGO."""
    nxt = list(REFITS[1:]) + [SAMPLE_END + pd.Timedelta(days=1)]
    return [(R, np.asarray(days < R - EMBARGO), np.asarray((days >= R) & (days < e))) for R, e in zip(REFITS, nxt)]


def walk_forward_picks(daily: np.ndarray, days: pd.DatetimeIndex, *, foresight: bool = False) -> List[Dict[str, Any]]:
    """The pick at each refit from the candidates' daily net (days, 22). `foresight=True` is the deliberately leaky negative control: it
    picks by the traded year's own Sharpe, so the causality proof must catch it."""
    names = [c[0] for c in candidates()]
    picks = []
    for R, train, trade in year_windows(days):
        window = trade if foresight else train
        srs = np.array([sharpe(daily[window, k]) for k in range(daily.shape[1])])
        k = int(np.argmax(srs))
        best = float(srs[k])
        picks.append({"refit": str(R.date()), "pick": names[k] if best > 0 else None, "index": k if best > 0 else None,
                      "train_sharpe": round(best, 6), "train_days": int(window.sum()), "train_sharpes": [round(float(s), 12) for s in srs]})
    return picks


def pick_schedule(idx: pd.DatetimeIndex, picks: Sequence[Mapping[str, Any]], cand: Optional[np.ndarray] = None) -> np.ndarray:
    """(T,) book-level target of the walk-forward: each traded year holds its pick's candidate schedule, flat before the first refit."""
    cand = candidate_matrix(idx) if cand is None else cand
    s = np.zeros(len(idx))
    nxt = list(REFITS[1:]) + [SAMPLE_END + pd.Timedelta(days=1)]
    for p, R, e in zip(picks, REFITS, nxt):
        if p["index"] is None:
            continue
        m = np.asarray((idx >= R) & (idx < e))
        s[m] = cand[m, p["index"]]
    return s


def random_pick_schedules(idx: pd.DatetimeIndex, draws: int, seed: int = CONTROL_SEED, cand: Optional[np.ndarray] = None) -> np.ndarray:
    """(T, draws) control schedules: a uniformly random candidate per refit year, same kernel."""
    cand = candidate_matrix(idx) if cand is None else cand
    rng = np.random.default_rng(seed)
    nxt = list(REFITS[1:]) + [SAMPLE_END + pd.Timedelta(days=1)]
    S = np.zeros((len(idx), draws))
    for d in range(draws):
        for R, e in zip(REFITS, nxt):
            m = np.asarray((idx >= R) & (idx < e))
            S[m, d] = cand[m, int(rng.integers(cand.shape[1]))]
    return S


def oos_mask(days: pd.DatetimeIndex) -> np.ndarray:
    return np.asarray((days >= REFITS[0]) & (days <= SAMPLE_END))


def record_metrics(x: np.ndarray, active: Optional[np.ndarray] = None) -> Dict[str, Any]:
    x = np.asarray(x, dtype=float)
    eq = np.cumsum(x)
    dd = float(np.max(np.maximum.accumulate(np.concatenate(([0.0], eq)))[1:] - eq)) if len(x) else 0.0
    s = pd.Series(x)
    sd = float(np.std(x, ddof=1)) if len(x) > 2 else 0.0
    out = {"days": int(len(x)), "sharpe": round(sharpe(x), 4), "ann_return_pct": round(float(np.mean(x)) * 365 * 100, 3) if len(x) else 0.0,
           "max_dd": round(dd, 4), "total": round(float(np.sum(x)), 4),
           "psr": round(float(probabilistic_sharpe(s, 0.0)), 4) if sd > 1e-15 else 0.0,
           "dsr": round(float(deflated_sharpe(s, int(REGISTRY_TRIALS), FIRM_VAR_SR_365)), 4) if sd > 1e-15 else 0.0,
           "dsr_trials": int(REGISTRY_TRIALS)}
    if active is not None:
        out["active_days"] = int(np.asarray(active, dtype=bool).sum())
    return out


def active_days(idx: pd.DatetimeIndex, sched: np.ndarray, present: np.ndarray, days: pd.DatetimeIndex) -> np.ndarray:
    held = (np.abs(sched) > 0) & present.any(axis=1)
    return pd.Series(held, index=idx).groupby(idx.floor("D")).any().reindex(days, fill_value=False).to_numpy()


# ------------------------------------------------------------------------------------------------ causality proof (pure)
def decisions_sha256(picks: Sequence[Mapping[str, Any]], idx: pd.DatetimeIndex, sched: np.ndarray, cut: pd.Timestamp, before: bool = True) -> str:
    """SHA-256 of every decision made before `cut` (refits dated before it, with every candidate's training Sharpe) and the target schedule of
    every bar opening before it; `before=False` hashes the rest (to show a perturbation reached the future)."""
    keep = [p for p in picks if (pd.Timestamp(p["refit"]) < cut) == before]
    m = np.asarray(idx < cut) if before else np.asarray(idx >= cut)
    h = hashlib.sha256(json.dumps(keep, sort_keys=True).encode())
    h.update(np.ascontiguousarray(idx[m].asi8).tobytes())
    h.update(np.ascontiguousarray(np.round(sched[m], 12)).tobytes())
    return h.hexdigest()


def perturb_future(bars: Mapping[str, pd.DataFrame], rates: Mapping[str, pd.Series], cut: pd.Timestamp, seed: int = PROOF_SEED
                   ) -> Tuple[Dict[str, pd.DataFrame], Dict[str, pd.Series]]:
    """Re-scale every coin's bars from `cut` on by a random walk (a valid OHLC bar stays valid) and its funding after `cut` by a random factor."""
    rng = np.random.default_rng(seed)
    nb, nr = {}, {}
    for c in sorted(bars):
        d = bars[c].copy()
        m = d.index >= cut
        if m.any():
            walk = np.exp(np.cumsum(rng.normal(0.0, 0.02, int(m.sum()))))
            for k in ("open", "high", "low", "close"):
                d.loc[m, k] = d.loc[m, k].to_numpy(dtype=float) * walk
        nb[c] = d
    for c in sorted(rates):
        r = rates[c].copy()
        m = r.index >= cut
        if m.any():
            r[m] = r[m].to_numpy(dtype=float) * rng.uniform(-3.0, 3.0, int(m.sum()))
        nr[c] = r
    return nb, nr


def _pipeline(bars: Mapping[str, pd.DataFrame], rates: Mapping[str, pd.Series], book: str, foresight: bool = False
              ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], np.ndarray, np.ndarray]:
    inp = book_inputs(bars, book, rates)
    cand = candidate_matrix(inp["idx"])
    daily = run_schedules(inp, cand, PRIMARY)
    picks = walk_forward_picks(daily, inp["days"], foresight=foresight)
    return inp, picks, pick_schedule(inp["idx"], picks, cand), daily


def causality_proof(bars: Mapping[str, pd.DataFrame], rates: Mapping[str, pd.Series], book: str, cut: pd.Timestamp = PROOF_CUT,
                    seed: int = PROOF_SEED) -> Dict[str, Any]:
    """prefix_sha256 before and after re-scaling the future, for the honest walk-forward and for the perfect-foresight negative control."""
    pb, pr = perturb_future(bars, rates, cut, seed)
    out: Dict[str, Any] = {"book": book, "cut": str(cut.date()), "seed": seed}
    for label, fs in (("walk_forward", False), ("negative_control_foresight", True)):
        i0, p0, s0, _ = _pipeline(bars, rates, book, foresight=fs)
        i1, p1, s1, _ = _pipeline(pb, pr, book, foresight=fs)
        a, b = decisions_sha256(p0, i0["idx"], s0, cut), decisions_sha256(p1, i1["idx"], s1, cut)
        fa, fb = decisions_sha256(p0, i0["idx"], s0, cut, before=False), decisions_sha256(p1, i1["idx"], s1, cut, before=False)
        out[label] = {"prefix_sha256": a, "prefix_sha256_after_shuffle": b, "prefix_equal": hmac.compare_digest(a, b),
                      "future_changed": not hmac.compare_digest(fa, fb)}
    wf, nc = out["walk_forward"], out["negative_control_foresight"]
    out["passes"] = bool(wf["prefix_equal"] and wf["future_changed"] and not nc["prefix_equal"])
    return out


# ------------------------------------------------------------------------------------------------ one book
def evaluate_book(bars: Mapping[str, pd.DataFrame], rates: Mapping[str, pd.Series], book: str, *, draws: int = CONTROL_DRAWS,
                  proof: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    inp = book_inputs(bars, book, rates)
    idx, days = inp["idx"], inp["days"]
    cand = candidate_matrix(idx)
    names = [c[0] for c in candidates()]
    daily = run_schedules(inp, cand, PRIMARY)
    gross = run_schedules(inp, cand, "gross")
    picks = walk_forward_picks(daily, days)
    sched = pick_schedule(idx, picks, cand)
    oos = oos_mask(days)
    act = active_days(idx, sched, inp["present"], days)[oos]
    wf = {sc: run_schedules(inp, sched[:, None], sc)[:, 0][oos] for sc in ("maker_queue", "double_cost", "taker", "gross")}
    late = run_schedules(inp, sched[:, None], PRIMARY, delay=1)[:, 0][oos]
    in_sample = np.asarray(days <= SAMPLE_END)
    pbo = pbo_cscv(daily[in_sample], n_splits=PBO_SPLITS)
    control: Dict[str, Any] = {"draws": int(draws), "seed": CONTROL_SEED}
    wf_sr = sharpe(wf["maker_queue"])
    if draws > 0:
        cs = run_schedules(inp, random_pick_schedules(idx, draws, CONTROL_SEED, cand), PRIMARY, chunk=16)[oos]
        srs = np.array([sharpe(cs[:, k]) for k in range(cs.shape[1])])
        control.update({"mean": round(float(srs.mean()), 4), "sd": round(float(srs.std(ddof=1)), 4), "p95": round(float(np.percentile(srs, 95)), 4),
                        "beats_p95": bool(wf_sr > float(np.percentile(srs, 95)))})
    else:
        control.update({"mean": None, "sd": None, "p95": None, "beats_p95": False})
    # whole-sample view of each candidate (information: this is the in-sample table S3 would have picked from)
    table = []
    for k, nm in enumerate(names):
        g = gross[in_sample, k]
        n_act = int((g != 0).sum())
        t = float(np.mean(g[g != 0]) / (np.std(g[g != 0], ddof=1) / math.sqrt(n_act))) if n_act > 2 and np.std(g[g != 0]) > 0 else 0.0
        table.append({"candidate": nm, "sharpe_maker_queue": round(sharpe(daily[in_sample, k]), 4), "sharpe_gross": round(sharpe(g), 4),
                      "t_gross_daily": round(t, 3)})
    held_settle = (np.abs(sched)[:, None] > 0) & inp["present"]
    unknown = int((held_settle & inp["F_unknown"]).sum())
    m = {sc: record_metrics(v, act if sc == PRIMARY else None) for sc, v in wf.items()}
    m["one_bar_late"] = record_metrics(late)
    clauses = {
        "1_sharpe_ge_0_75": bool(m[PRIMARY]["sharpe"] >= SR_BAR),
        "2_double_cost_positive": bool(m["double_cost"]["sharpe"] > 0),
        "3_one_bar_late_positive": bool(m["one_bar_late"]["sharpe"] > 0),
        "4_beats_random_pick_p95": bool(control["beats_p95"]),
        "5_pbo_lt_0_5": bool(pbo["pbo"] < PBO_BAR),
        "6_max_dd_lt_25pct": bool(m[PRIMARY]["max_dd"] < MAX_DD_BAR),
        "7_active_days_ge_100": bool(m[PRIMARY]["active_days"] >= MIN_ACTIVE_DAYS),
        "8_causality_proof": bool(proof.get("passes")) if proof is not None else False,
    }
    passed = all(clauses.values())
    untradeable = (not passed) and m["gross"]["sharpe"] > 0.5 and m[PRIMARY]["sharpe"] <= 0
    return {
        "book": book, "coins": len(inp["coins"]), "bars": int(len(idx)), "first": str(idx[0]), "last": str(idx[-1]),
        "picks": [{k: v for k, v in p.items() if k != "train_sharpes"} for p in picks],
        "oos": {"start": str(REFITS[0].date()), "end": str(SAMPLE_END.date()), **m},
        "pbo": {k: (round(v, 4) if isinstance(v, float) and math.isfinite(v) else v) for k, v in pbo.items()},
        "random_pick_control": control,
        "funding_unknown_held_settlements": unknown,
        "whole_sample_candidates": table,
        "clauses": clauses,
        "verdict": "PASSES_DEVELOPMENT" if passed else ("REAL_BUT_UNTRADEABLE" if untradeable else "FAIL"),
    }


# ------------------------------------------------------------------------------------------------ the study
def run(data_root: Path, *, books: Sequence[str] = BOOKS, draws: int = CONTROL_DRAWS, proof_book: str = "basket",
        loader: Optional[Callable[[Path], Dict[str, pd.DataFrame]]] = None) -> Dict[str, Any]:
    bars = (loader or load_bars)(Path(data_root))
    rates = load_rates(Path(data_root), sorted(bars)) if loader is None else {}
    proof = causality_proof(bars, rates, proof_book)
    out: Dict[str, Any] = {"study": NAME, "schema": SCHEMA, "registration": REGISTRATION, "paper_shadow_only": PAPER_SHADOW_ONLY,
                           "live_order_capable": LIVE_ORDER_CAPABLE, "registry_trials": int(REGISTRY_TRIALS),
                           "periods_read": list(PERIODS), "periods_refused": list(FORBIDDEN_PERIODS),
                           "rule": {"refits": [str(r.date()) for r in REFITS], "embargo_days": EMBARGO.days, "candidates": len(candidates()),
                                    "scenarios": SCENARIOS, "pbo_splits": PBO_SPLITS, "control_draws": draws, "control_seed": CONTROL_SEED},
                           "causality_proof": proof, "books": {}}
    for b in books:
        out["books"][b] = evaluate_book(bars, rates, b, draws=draws, proof=proof)
    out["passes_development"] = any(v["verdict"] == "PASSES_DEVELOPMENT" for v in out["books"].values())
    return out


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="apex.sessions.s3_selection")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--data-root", type=Path, default=Path("data"))
    r.add_argument("--draws", type=int, default=CONTROL_DRAWS)
    r.add_argument("--out", type=Path, default=None)
    a = ap.parse_args(argv)
    res = run(a.data_root, draws=a.draws)
    text = json.dumps(res, indent=1, sort_keys=True, default=str)
    if a.out is not None:
        _write_atomic(a.out, text + "\n")
    for b, v in res["books"].items():
        o = v["oos"]
        print(f"{b:7s} {v['verdict']:22s} WF maker {o['maker_queue']['sharpe']:+.2f} 2x {o['double_cost']['sharpe']:+.2f} "
              f"late {o['one_bar_late']['sharpe']:+.2f} gross {o['gross']['sharpe']:+.2f} PBO {v['pbo']['pbo']:.2f} "
              f"ctl p95 {v['random_pick_control']['p95']} picks {[p['pick'] for p in v['picks']]}")
    print("causality proof passes:", res["causality_proof"]["passes"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
