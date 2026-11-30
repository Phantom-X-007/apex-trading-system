"""Funding-settlement mechanics, Hyperliquid vs Binance: pure study maths (Study 1, docs/pending/inefficiency_funding_mechanics.md).

Why. Binance pays funding in lumps (every 8 h, 4 h, or 1 h after a rate hits its cap or floor) at a rate the premium index announces in
advance; Hyperliquid accrues hourly. This module measures how predictable each settlement is, whether prices drift around Binance's
settlement, whether a delta-neutral HL-vs-Binance position held only across the settlement earns the announced rate net of four legs
of costs, and what happens when Binance's cap binds.

Conventions (GROUND_TRUTH 1.1, 1.2, 2)
  rates        per settlement interval as published; a long pays rate x notional when positive, a short receives it.
  times        epoch ms, exchange clocks. A 1m kline is labelled by its open and its close is known at open + 60 s.
  Binance      F = P + clamp(I - P, -c, +c); P = linearly weighted mean (weights 1..n) of the premium index over the interval.
               Constant sets A: I = 1e-4 h/8, c = 5e-4; B: I = 1e-4 h/8, c = 5e-4 h/8 (registered; no fitting).
  HL           settlement time = fundingHistory time floored to the hour; the payment stamped T covers the hour ending at T.
  position     d = +1 is short Binance / long HL (receives Binance funding when F_B > 0, pays HL's when F_HL > 0); d = -1 the mirror.
  P&L          per unit notional per leg, a fraction (x 1e4 = bp):
               d (sum F_B - sum F_HL over (entry, exit]) - d [dln(B/I_B) - dln(H/O_HL) + dln(I_B/O_HL)] - costs.
No I/O here: inefficiency_data.py fetches; scripts/inefficiency_funding.py runs and writes.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Iterable, Mapping, Optional, Sequence, Tuple
from decimal import Decimal

import numpy as np
import pandas as pd

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

MIN = 60_000
HOUR = 3_600_000
CONSTS = {"A": (1e-4, 5e-4, False), "B": (1e-4, 5e-4, True)}      # interest per 8 h, clamp, clamp scales with h/8
LEADS_MIN = (0, 5, 15, 60)
PINNED_BP = 1.5
DRIFT_WINDOWS = ((-60, -30), (-30, -10), (-10, -1), (-1, 0), (0, 1), (1, 10), (10, 30), (30, 60))
GRID_X = (60, 30, 10)
GRID_Y = (10, 30, 60)
GRID_THETA = (1.0, 1.5, 2.0)


# ------------------------------------------------------------------ costs
@dataclass(frozen=True)
class Tier:
    name: str
    hl_taker: float
    hl_maker: float
    bn_taker: float
    bn_maker: float


BASE = Tier("BASE", 4.5e-4, 1.5e-4, 5.0e-4, 2.0e-4)
PRODUCTION = Tier("PRODUCTION", 2.55e-4, 0.34e-4, 3.0e-4, 1.0e-4)     # HL tier 3 + Silver; Binance UNVERIFIED VIP-4-like
BN_LIQUID = frozenset({"BTC", "ETH", "SOL", "XRP", "BNB"})
HL_TOP10 = frozenset({"BTC", "ETH", "HYPE", "ZEC", "SOL", "VVV", "NEAR", "XRP", "XMR", "PUMP"})   # U20 order = HL volume rank


def slippage(coin: str) -> Tuple[float, float]:
    """(Binance, HL) slippage per side, registered: Binance 1 bp liquid / 3 bp; HL 2 bp top-10 / 6 bp (GROUND_TRUTH 1.1)."""
    return (1e-4 if coin in BN_LIQUID else 3e-4), (2e-4 if coin in HL_TOP10 else 6e-4)


def round_trip_cost(coin: str, tier: Tier = PRODUCTION, mult: float = 1.0) -> float:
    """Four taker legs (entry and exit on both venues) plus slippage, as a fraction of notional per leg."""
    sb, sh = slippage(coin)
    return mult * (2 * (tier.bn_taker + sb) + 2 * (tier.hl_taker + sh))


# ------------------------------------------------------------------ M1: predictability
def binance_formula(p_bar: np.ndarray, interval_h: np.ndarray, consts: str = "A") -> np.ndarray:
    i8, c8, scale = CONSTS[consts]
    i = i8 * interval_h / 8.0
    c = c8 * (interval_h / 8.0 if scale else 1.0)
    return p_bar + np.clip(i - p_bar, -c, c)


def weighted_premium(prem_open_ms: np.ndarray, prem_close: np.ndarray, settle_ms: np.ndarray, interval_h: np.ndarray,
                     lead_min: float) -> Tuple[np.ndarray, np.ndarray]:
    """Linearly weighted mean premium over (S - h, S] known at S - lead - 1 min, unknown minutes filled with the last known value.

    Minute bar k (open t_k) closes at t_k + 1 min and is used only if t_k + 1 min <= S - (lead + 1) min. Returns (P_bar, coverage)
    where coverage is the share of the interval's minutes that were observed. NaN when no minute of the interval is known."""
    n_out = len(settle_ms)
    pb = np.full(n_out, np.nan)
    cov = np.zeros(n_out)
    for j in range(n_out):
        s, h = int(settle_ms[j]), float(interval_h[j])
        if not np.isfinite(h) or h <= 0:
            continue
        n = int(round(h * 60))
        lo = np.searchsorted(prem_open_ms, s - n * MIN, "left")
        hi = np.searchsorted(prem_open_ms, s, "left")             # bars opening before S: their closes are in (S - h, S]
        cut = np.searchsorted(prem_open_ms, s - (lead_min + 2) * MIN, "right")   # open + 1 min <= S - lead - 1 min
        known = prem_close[lo:min(hi, cut)]
        if not len(known):
            continue
        vals = np.empty(n)
        m = min(len(known), n)
        vals[:m] = known[-m:] if len(known) > n else known
        vals[m:] = known[-1]
        w = np.arange(1, n + 1, dtype=float)
        pb[j] = float((w * vals).sum() / w.sum())
        cov[j] = m / n
    return pb, cov


def predict_binance(prem: pd.DataFrame, settles: pd.DataFrame, lead_min: float, consts: str = "A") -> pd.DataFrame:
    """prem: 1m premium-index bars (index open ms, column c). settles: index settle ms, columns rate, interval_h.
    Returns settles with columns pred, cov, err (pred - rate)."""
    pb, cov = weighted_premium(prem.index.to_numpy("int64"), prem["c"].to_numpy(float), settles.index.to_numpy("int64"),
                               settles["interval_h"].to_numpy(float), lead_min)
    out = settles[["rate", "interval_h"]].copy()
    out["pred"] = binance_formula(pb, settles["interval_h"].to_numpy(float), consts)
    out["cov"] = cov
    out["err"] = out["pred"] - out["rate"]
    return out


def predictability(pred: pd.Series, real: pd.Series, baseline: Optional[pd.Series] = None) -> Dict[str, float]:
    """MAE/RMSE in bp, R2, sign hit, share within 0.1 bp, for all and for 'active' (|real| > PINNED_BP) settlements."""
    m = pred.notna() & real.notna()
    p, r = pred[m].to_numpy(float), real[m].to_numpy(float)
    out: Dict[str, float] = {"n": int(m.sum())}
    if not len(p):
        return out
    e = (p - r) * 1e4
    out.update(mae_bp=float(np.abs(e).mean()), rmse_bp=float(np.sqrt((e ** 2).mean())),
               r2=float(1 - ((p - r) ** 2).sum() / max(((r - r.mean()) ** 2).sum(), 1e-30)),
               sign_hit=float((np.sign(p) == np.sign(r)).mean()), within_0p1bp=float((np.abs(e) <= 0.1).mean()))
    act = np.abs(r) * 1e4 > PINNED_BP
    out["n_active"] = int(act.sum())
    if act.any():
        out.update(mae_bp_active=float(np.abs(e[act]).mean()),
                   r2_active=float(1 - ((p[act] - r[act]) ** 2).sum() / max(((r[act] - r[act].mean()) ** 2).sum(), 1e-30)),
                   sign_hit_active=float((np.sign(p[act]) == np.sign(r[act])).mean()))
    if baseline is not None:
        b = baseline[m].to_numpy(float)
        ok = np.isfinite(b)
        out["baseline_mae_bp"] = float(np.abs((b[ok] - r[ok]) * 1e4).mean()) if ok.any() else float("nan")
    return out


def hl_predict_from_ctx(ctx_time: np.ndarray, ctx_funding: np.ndarray, settle_ms: np.ndarray, lead_min: float,
                        max_age_min: float = 3.0) -> np.ndarray:
    """HL's own predicted rate for the hour ending at S: the last ctx row at or before S - lead. Older than max_age_min = unknown."""
    t = np.asarray(ctx_time, dtype="int64")
    q = np.asarray(settle_ms, dtype="int64") - int(lead_min * MIN)
    i = np.searchsorted(t, q, "right") - 1
    out = np.full(len(q), np.nan)
    ok = (i >= 0)
    ok[ok] &= (q[ok] - t[i[ok]]) <= max_age_min * MIN
    out[ok] = np.asarray(ctx_funding, dtype=float)[i[ok]]
    return out


# ------------------------------------------------------------------ M2: drift
def close_at(open_ms: np.ndarray, close: np.ndarray, t_ms: np.ndarray, bar_ms: int = MIN, tol_ms: int = 0) -> np.ndarray:
    """Price at time t = close of the bar that ends exactly at t (opens at t - bar). NaN if that bar is missing (tol_ms allows a bar
    ending up to tol earlier, never later: a later close is the future)."""
    o = np.asarray(open_ms, dtype="int64")
    want = np.asarray(t_ms, dtype="int64") - bar_ms
    i = np.searchsorted(o, want, "right") - 1
    out = np.full(len(want), np.nan)
    ok = i >= 0
    ok[ok] &= (want[ok] - o[i[ok]]) <= tol_ms
    out[ok] = np.asarray(close, dtype=float)[i[ok]]
    return out


def window_returns(open_ms: np.ndarray, close: np.ndarray, settle_ms: np.ndarray, windows=DRIFT_WINDOWS,
                   bar_ms: int = MIN, log_price: bool = True) -> pd.DataFrame:
    """ln C(S+b) - ln C(S+a) for each (a, b) in minutes (or a plain difference when log_price is False, for basis series)."""
    s = np.asarray(settle_ms, dtype="int64")
    cols = {}
    for a, b in windows:
        pa = close_at(open_ms, close, s + a * MIN, bar_ms)
        pb = close_at(open_ms, close, s + b * MIN, bar_ms)
        cols[f"{a}:{b}"] = (np.log(pb) - np.log(pa)) if log_price else (pb - pa)
    return pd.DataFrame(cols, index=s)


def cluster_t(values: pd.DataFrame) -> pd.DataFrame:
    """values: rows = (settle, coin) MultiIndex, columns = windows (signed returns). Mean per settlement across coins, then mean,
    t and n across settlements (cross-coin correlation is inside a settlement)."""
    g = values.groupby(level=0).mean()
    n = g.notna().sum()
    mu = g.mean()
    sd = g.std(ddof=1)
    return pd.DataFrame({"mean_bp": mu * 1e4, "t": mu / (sd / np.sqrt(n.clip(lower=1))), "n_settle": n})


# ------------------------------------------------------------------ M3: capture
def hl_hour_index(hl_funding: pd.DataFrame) -> pd.Series:
    """HL settlements as a Series indexed by the whole hour (ms) they settle at."""
    idx = (hl_funding.index.to_numpy("int64") // HOUR) * HOUR
    s = pd.Series(hl_funding["rate"].to_numpy(float), index=idx)
    return s[~s.index.duplicated()].sort_index()


def sum_between(times: np.ndarray, vals: np.ndarray, t0: np.ndarray, t1: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Sum and count of vals with t0 < time <= t1 (a position pays settlements after entry and up to exit)."""
    c = np.concatenate([[0.0], np.cumsum(vals)])
    lo = np.searchsorted(times, t0, "right")
    hi = np.searchsorted(times, t1, "right")
    return c[hi] - c[lo], hi - lo


def last_at_or_before(times: np.ndarray, vals: np.ndarray, t: np.ndarray) -> np.ndarray:
    i = np.searchsorted(times, t, "right") - 1
    out = np.full(len(t), np.nan)
    ok = i >= 0
    out[ok] = vals[i[ok]]
    return out


def capture_trades(coin: str, settles: pd.DataFrame, pred_by_lead: Mapping[int, np.ndarray], hl: pd.Series,
                   basis_open_ms: np.ndarray, basis: np.ndarray, x: int, y: int, theta: float, tier: Tier = PRODUCTION,
                   cost_mult: float = 1.0, placebo: bool = False, prem_hl: Optional[Tuple[np.ndarray, np.ndarray]] = None,
                   io_gap: Optional[Tuple[np.ndarray, np.ndarray]] = None) -> pd.DataFrame:
    """One coin's captures for one (x, y, theta). settles: index settle ms, columns rate, interval_h (Binance, realised).
    pred_by_lead[x] = Binance predicted rate for each settle known at S - x (from predict_binance with lead x).
    hl: HL settlements indexed by hour. basis: ln(perp/index) 1m closes (open ms index).
    placebo: the same rule centred on S - h/2 (no Binance settlement inside), predicted with lead h/2 + x.
    prem_hl / io_gap: optional (open_ms, value) 1m series of ln(H/O) and ln(I_B/O_HL) for the exact decomposition (tape window).
    Returns one row per entered capture: entry, exit, d, funding, basis, hl_prem, io, cost, pnl (fractions)."""
    s = settles.index.to_numpy("int64")
    h = settles["interval_h"].to_numpy(float)
    centre = s - (h * HOUR / 2).astype("int64") if placebo else s
    entry = centre - x * MIN
    exit_ = centre + y * MIN
    bn_t, bn_r = s, settles["rate"].to_numpy(float)
    f_b, n_b = sum_between(bn_t, bn_r, entry, exit_)
    hl_t, hl_r = hl.index.to_numpy("int64"), hl.to_numpy(float)
    f_h, n_h = sum_between(hl_t, hl_r, entry, exit_)
    fh_hat = last_at_or_before(hl_t, hl_r, entry)
    fb_hat = np.asarray(pred_by_lead[x], dtype=float)
    # Predicted spread over the hold, from what is known at entry: S's predicted rate for each Binance settlement the CURRENT schedule
    # puts in (entry, exit] (1 + floor(y / h); the realised count could differ if Binance changes the interval meanwhile), less the
    # last settled HL hourly rate for each HL hour in the hold. The placebo sees the same signal but collects no Binance payment.
    n_sched = 1 + np.floor(y * MIN / (h * HOUR))
    n_h_sched = np.floor(exit_ / HOUR) - np.floor(entry / HOUR)
    s_hat = fb_hat * n_sched - fh_hat * n_h_sched
    cost = round_trip_cost(coin, tier, cost_mult)
    take = np.isfinite(s_hat) & (np.abs(s_hat) >= theta * cost)
    d = np.sign(s_hat)
    b0 = close_at(basis_open_ms, basis, entry)
    b1 = close_at(basis_open_ms, basis, exit_)
    dbasis = b1 - b0
    if prem_hl is not None:
        dprem = close_at(prem_hl[0], prem_hl[1], exit_, tol_ms=60_000) - close_at(prem_hl[0], prem_hl[1], entry, tol_ms=60_000)
    else:
        dprem = np.zeros(len(s))
    if io_gap is not None:
        dio = close_at(io_gap[0], io_gap[1], exit_, tol_ms=60_000) - close_at(io_gap[0], io_gap[1], entry, tol_ms=60_000)
    else:
        dio = np.zeros(len(s))
    ok = take & np.isfinite(dbasis) & np.isfinite(dprem) & np.isfinite(dio)
    fund = d * (f_b - f_h)
    price = -d * (dbasis - dprem + dio)
    pnl = fund + price - cost
    return pd.DataFrame({"coin": coin, "settle": s[ok], "entry": entry[ok], "exit": exit_[ok], "d": d[ok], "s_hat": s_hat[ok],
                         "funding": fund[ok], "basis": (-d * dbasis)[ok], "hl_prem": (d * dprem)[ok], "io": (-d * dio)[ok],
                         "cost": cost, "pnl": pnl[ok], "n_b": n_b[ok], "n_h": n_h[ok]})


def daily_book(trades: pd.DataFrame, days: pd.DatetimeIndex, slots: int = 20, col: str = "pnl") -> pd.Series:
    """Daily return of a book with `slots` equal slots: the sum of that day's captures (by exit day) / slots, zeros on empty days."""
    if not len(trades):
        return pd.Series(0.0, index=days)
    day = pd.to_datetime(trades["exit"], unit="ms").dt.floor("D")
    return (trades[col].groupby(day.to_numpy()).sum() / slots).reindex(days, fill_value=0.0)


def ann_sharpe(r: pd.Series, periods: int = 365) -> float:
    sd = r.std(ddof=1)
    return float(r.mean() / sd * math.sqrt(periods)) if sd and np.isfinite(sd) and sd > 0 else float("nan")


# ------------------------------------------------------------------ M4: caps and clamps
def interval_events(fr: pd.DataFrame) -> pd.DataFrame:
    """Binance settlements where a symbol's funding interval shortens to 1 h (its response to a capped rate). Known at that
    settlement's calc_time. Returns rows: t (ms), rate, prev_interval."""
    if not len(fr) or "interval_h" not in fr:
        return pd.DataFrame(columns=["rate", "prev_interval"])
    iv = fr["interval_h"].to_numpy(float)
    prev = np.concatenate([[np.nan], iv[:-1]])
    m = (iv == 1) & (prev > 1)
    return pd.DataFrame({"rate": fr["rate"].to_numpy(float)[m], "prev_interval": prev[m]}, index=fr.index[m])


def pinned_share(rates: np.ndarray, interval_h: np.ndarray, tol: float = 0.05e-4) -> float:
    i = 1e-4 * np.asarray(interval_h, dtype=float) / 8.0
    r = np.asarray(rates, dtype=float)
    ok = np.isfinite(r) & np.isfinite(i)
    return float((np.abs(r[ok] - i[ok]) < tol).mean()) if ok.any() else float("nan")


def per_hour(rate: np.ndarray, interval_h: np.ndarray) -> np.ndarray:
    return np.asarray(rate, dtype=float) / np.asarray(interval_h, dtype=float)


WAVE33_INFRA_UPGRADED = True


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Price the next published H5/H6/H7 funding events for a maker hedge.

    Use the next settlement clocks and per-print rates for each venue.
    The overlay scores the first print on each leg. H7 additionally
    requires cap and previous HL rate evidence. Return a Binance-aligned
    ranking score in bps for matching trade directions.

    Supply a point-in-time snapshot with an observed_at_ms UTC timestamp.
    Numeric prices, rates and ratios are finite Decimal values.
    """
    if reduce_only is True or (type(action) is str and action in ("HALT", "FLATTEN")):
        return {"allowed": True, "reason": "RISK_REDUCTION"}
    if reduce_only is not False or type(action) is not str or action not in ("OPEN", "ADD", "REBALANCE"):
        return {"allowed": False, "reason": "INVALID_INTENT"}
    snapshot = telemetry
    observed = snapshot.get("observed_at_ms") if isinstance(snapshot, Mapping) else None
    if (
        type(observed) is not int or type(now_ms) is not int or type(max_age_ms) is not int
        or observed < 0 or not 0 <= now_ms - observed <= max_age_ms
    ):
        return {"allowed": False, "reason": "STALE_TELEMETRY"}

    def number(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not Decimal or not value.is_finite():
            raise ValueError("finite Decimal required")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def integer(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not int:
            raise ValueError(key)
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def flag(key):
        value = snapshot[key]
        if type(value) is not bool:
            raise ValueError(key)
        return value

    try:
        mechanism = snapshot["mechanism"]
        if type(mechanism) is not str or mechanism not in ("H5", "H6", "H7"):
            raise ValueError("mechanism")
        post_only = flag("post_only")
        o4_veto = flag("o4_veto")
        hl_next = integer("hl_next_settlement_ms", 0)
        bn_next = integer("binance_next_settlement_ms", 0)
        end = now_ms + integer("hold_ms", 1)
        hl_rate = number("hl_rate_bp")
        bn_rate = number("binance_rate_bp")
        cost = number("maker_round_trip_bp", 0)
        side = integer("hl_side", -1, 1)
        if side == 0:
            raise ValueError("hl_side")
        if o4_veto:
            return {"allowed": False, "reason": "O4_VETO"}
        if not post_only:
            return {"allowed": False, "reason": "MAKER_ONLY"}
        hl_settles = now_ms < hl_next <= end
        bn_settles = now_ms < bn_next <= end
        if min(hl_next, bn_next) <= now_ms or not (hl_settles or bn_settles):
            return {"allowed": False, "reason": "SETTLEMENT_CLOCK"}
        if mechanism == "H6" and hl_settles == bn_settles:
            return {"allowed": False, "reason": "SETTLEMENT_CLOCK"}
        if mechanism == "H7":
            cap = number("hl_cap_bp", 0)
            previous_rate = number("previous_hl_rate_bp")
            if not hl_settles or not abs(hl_rate) < cap <= abs(previous_rate):
                return {"allowed": False, "reason": "H7_CAP_RELEASE"}
        rank = -side * bn_rate
        funding = side * ((bn_rate if bn_settles else 0) - (hl_rate if hl_settles else 0))
        net = funding - cost
        return {
            "allowed": net > 0,
            "reason": "PASS" if net > 0 else "NONPOSITIVE_CARRY",
            "binance_rank_score_bp": rank,
            "funding_edge_bp": net,
            "hl_settles": hl_settles,
            "binance_settles": bn_settles,
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
