"""The registered controls (docs/pending/gold_sar_scalper.md, "Controls the rule must beat"). Same ticks, same fill and fee model as the rule.

  C1 random first entry: the engine with first_entry = market_random (every entry from FLAT is a market order in a seeded random direction), 20 seeds.
  C2 no reversal: the engine with reverse = False (a stop-out goes FLAT and waits for the next both_stops breakout); spread by a day-block bootstrap.
  C3 time-matched random entry: market entries at random times inside the same session mask at the rule's own trade rate, random direction, holding time
     drawn from the rule's own holding times, market exit; 20 seeds. `c3_kernel` below.
"""
from __future__ import annotations

import math
from dataclasses import replace
from typing import Dict, List

import numpy as np
import pandas as pd

from .engine import N_TCOLS, T_FEES, T_KIND0, T_MFE, T_MID0, T_MID1, T_MODS, T_N0, T_N1, T_PX0, T_PX1, T_REASON, T_SIDE, T_SPR0, T_SPR1, T_T0, \
    T_T1, T_TRIG0, T_TRIG1, TRADE_COLS, DAY_MS, run
from .fills import fill_price, njit
from .params import (I_FEE_BP, I_FEE_MULT, I_FEE_UNIT, I_MAXSPR, I_QTY, I_SESS_A, I_SESS_B, I_SESSION, I_SLIP_A, I_SLIP_CAP, I_SLIP_N0, I_TICK,
                     I_XHALF, I_XTICKS, SARParams)

C_SEED = 20261126
N_SEEDS = 20


@njit(cache=True)
def c3_kernel(t, bid, ask, n1s, p, gaps, holds, dirs, out):
    n = t.shape[0]
    tick = p[I_TICK]
    sess_on = p[I_SESSION] > 0.5
    sa, sb = p[I_SESS_A], p[I_SESS_B]
    qty = p[I_QTY]
    fee_bp, fee_unit, fee_mult = p[I_FEE_BP], p[I_FEE_UNIT], p[I_FEE_MULT]
    a_, n0, cap, xt, xh = p[I_SLIP_A], p[I_SLIP_N0], p[I_SLIP_CAP], p[I_XTICKS], p[I_XHALF]
    maxspr = p[I_MAXSPR]
    k = 0
    n_tr = 0
    pos = 0
    e_px = 0.0
    e_t = 0.0
    e_mid = 0.0
    e_spr = 0.0
    e_n = 0.0
    e_fee = 0.0
    best = 0.0
    exit_t = 0.0
    next_t = float(t[0]) + gaps[0] if n > 0 else 0.0
    m = gaps.shape[0]
    for i in range(n):
        ti = float(t[i])
        b = bid[i]
        a = ask[i]
        nn = float(n1s[i])
        wd = (t[i] // DAY_MS + 3) % 7
        mm = (t[i] % DAY_MS) // 60000
        in_sess = (not sess_on) or ((wd < 5) and (mm >= sa) and (mm < sb))
        if pos != 0:
            if pos > 0 and b > best:
                best = b
            if pos < 0 and a < best:
                best = a
            if ti >= exit_t or (not in_sess) or i == n - 1:
                px = fill_price(-pos, b, a, nn, tick, a_, n0, cap, xt, xh, False)
                fee = fee_mult * (fee_unit * qty + fee_bp * 1e-4 * px * qty)
                if n_tr < out.shape[0]:
                    out[n_tr, T_SIDE] = float(pos)
                    out[n_tr, T_T0] = e_t
                    out[n_tr, T_PX0] = e_px
                    out[n_tr, T_TRIG0] = np.nan
                    out[n_tr, T_MID0] = e_mid
                    out[n_tr, T_T1] = ti
                    out[n_tr, T_PX1] = px
                    out[n_tr, T_TRIG1] = np.nan
                    out[n_tr, T_MID1] = 0.5 * (a + b)
                    out[n_tr, T_REASON] = 6.0 if ti >= exit_t else (2.0 if not in_sess else 5.0)
                    out[n_tr, T_FEES] = e_fee + fee
                    out[n_tr, T_SPR0] = e_spr
                    out[n_tr, T_SPR1] = a - b
                    out[n_tr, T_N0] = e_n
                    out[n_tr, T_N1] = nn
                    out[n_tr, T_MFE] = (best - e_px) if pos > 0 else (e_px - best)
                    out[n_tr, T_MODS] = 0.0
                    out[n_tr, T_KIND0] = 1.0
                    n_tr += 1
                pos = 0
                k += 1
                if k >= m:
                    break
                next_t = ti + gaps[k]
            continue
        if in_sess and ti >= next_t and (a - b) <= maxspr + 1e-12 and i < n - 1:
            d = int(dirs[k])
            px = fill_price(d, b, a, nn, tick, a_, n0, cap, xt, xh, False)
            pos = d
            e_px = px
            e_t = ti
            e_mid = 0.5 * (a + b)
            e_spr = a - b
            e_n = nn
            e_fee = fee_mult * (fee_unit * qty + fee_bp * 1e-4 * px * qty)
            best = b if d > 0 else a
            exit_t = ti + holds[k]
    return n_tr


def c3_trades(ticks, pvec: np.ndarray, rule_trades: pd.DataFrame, seed: int) -> pd.DataFrame:
    """Time-matched random entries: the rule's own trade rate and holding times, random direction."""
    n_rule = len(rule_trades)
    if n_rule == 0 or len(ticks) < 2:
        return pd.DataFrame(columns=TRADE_COLS)
    holds = rule_trades["hold_ms"].to_numpy(float)
    in_market = holds.sum()
    span = float(ticks.t[-1] - ticks.t[0])
    mean_gap = max(1.0, (span - in_market) / n_rule)       # first guess: flat time per trade over the span
    m = n_rule * 3 + 10
    args = (np.ascontiguousarray(ticks.t, np.int64), np.ascontiguousarray(ticks.bid, float), np.ascontiguousarray(ticks.ask, float),
            np.ascontiguousarray(ticks.n1s, float), np.ascontiguousarray(pvec, float))
    out = np.zeros((m, N_TCOLS))
    rng = np.random.default_rng(seed)
    unit = rng.exponential(1.0, m)
    hs = rng.choice(holds, m, replace=True)
    dirs = np.where(rng.random(m) < 0.5, 1.0, -1.0)
    # the trade count falls as the mean gap grows: bisect log(mean gap) until it matches the rule's count (review finding 1: a fixed-point update
    # on wall time diverges when sessions cover under half the clock)
    lo, hi = 0.0, math.log(max(2.0, span))
    best_n, best_gap = -1, mean_gap
    for _ in range(30):
        g = math.exp(0.5 * (lo + hi))
        n = c3_kernel(*args, unit * g, hs, dirs, out)
        if best_n < 0 or abs(n - n_rule) < abs(best_n - n_rule):
            best_n, best_gap = n, g
        if abs(n - n_rule) <= 0.01 * n_rule:
            break
        if n > n_rule:
            lo = math.log(g)
        else:
            hi = math.log(g)
    n = c3_kernel(*args, unit * best_gap, hs, dirs, out)
    tr = pd.DataFrame(out[:n], columns=TRADE_COLS)
    tr["qty"] = float(pvec[I_QTY])
    for c in ("t0", "t1"):
        tr[c] = tr[c].astype(np.int64)
    tr["pnl_gross_px"] = tr["side"] * (tr["px1"] - tr["px0"]) * tr["qty"]
    tr["pnl"] = tr["pnl_gross_px"] - tr["fees"]
    tr["pnl_mid"] = tr["side"] * (tr["mid1"] - tr["mid0"]) * tr["qty"]
    tr["hold_ms"] = tr["t1"] - tr["t0"]
    return tr


def c1_params(p: SARParams, seed: int) -> SARParams:
    return replace(p, first_entry="market_random", seed=seed)


def c2_params(p: SARParams) -> SARParams:
    return replace(p, reverse=False)


def block_bootstrap_sd(daily: pd.Series, n: int = 1000, block: int = 5, seed: int = C_SEED) -> float:
    """SD of the window's total P&L under a day-block bootstrap (for the deterministic control C2)."""
    x = daily.to_numpy(float)
    if len(x) < 2:
        return float("nan")
    rng = np.random.default_rng(seed)
    nb = int(np.ceil(len(x) / block))
    tots = np.empty(n)
    for j in range(n):
        starts = rng.integers(0, max(1, len(x) - block + 1), nb)
        tots[j] = np.concatenate([x[s:s + block] for s in starts])[: len(x)].sum()
    return float(tots.std(ddof=1))
