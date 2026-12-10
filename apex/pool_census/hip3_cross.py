"""R1 `hip3_cross_touch`: one stock listed on two Hyperliquid builder dexes, crossed books taken as taker on both legs
(docs/pending/extraction_pool_census_2026_12.md R1, fixed before running).

Why. The same stock trades on xyz and on io or para, each with its own deployer, oracle and book (HL_EDGE 104). When one listing's
bid is above the other's ask by more than two taker fees, buying the cheap one and selling the rich one locks a gap that both books
must close, since both oracles follow the same share price. This measures how much of that a 300 ms taker really gets, at the sizes
shown at the touch. It is a different rule from HL_EDGE 104's `twin_tight` (resting, baseline-relative), which stays registered there.

Math spec
  Quotes: BBO with exchange time (the recorder's exch_ms). A quote older than `stale_ms` at decision time is not a quote.
  Edge to buy A / sell B: e_AB = (bid_B - ask_A) / mid x 1e4 - (f_A + f_B), in bp, where mid is the mean of the two mids and f is
  each listing's taker fee (growth mode 0.9 bp, else 9 bp: GROUND_TRUTH 1.1). Enter when e > 0 at t and again at the first event
  >= t + latency (the fill), at the touch, size = min(ask size A x ask A, bid size B x bid B, cap). Exit at the first later event where
  the reverse touch is >= 0 (long leg bid >= short leg ask), again re-checked latency later; never closed -> marked at the reverse
  touch on the last event. PnL = units x ((exit long - entry long) + (entry short - exit short)) - 2 x (f_A + f_B) x notional
  + funding (short leg's hourly rate - long leg's, x notional x hours held; a long pays a positive rate).
  Control: the same trades with a random side (sign of the gross P&L flipped at random), which should lose the fees.
"""
from __future__ import annotations

import random
from typing import Dict, List, Optional, Tuple

import numpy as np

GROWTH_TAKER_BP = 0.9
STANDARD_TAKER_BP = 9.0


def align(ta: np.ndarray, qa: np.ndarray, tb: np.ndarray, qb: np.ndarray, stale_ms: int) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Union event clock of two BBO streams (qa/qb columns: bid, bid_sz, ask, ask_sz), the latest quote of each at every event, and
    whether both are fresh. Returns (T, QA, QB, fresh)."""
    T = np.union1d(ta, tb)
    ia = np.searchsorted(ta, T, side="right") - 1
    ib = np.searchsorted(tb, T, side="right") - 1
    ok = (ia >= 0) & (ib >= 0)
    T, ia, ib = T[ok], ia[ok], ib[ok]
    fresh = ((T - ta[ia]) <= stale_ms) & ((T - tb[ib]) <= stale_ms)
    return T, qa[ia], qb[ib], fresh


def replay(T: np.ndarray, QA: np.ndarray, QB: np.ndarray, fresh: np.ndarray, fee_a_bp: float, fee_b_bp: float, *,
           latency_ms: int = 300, cap_usd: float = 25_000.0, funding_a: Optional[Tuple[np.ndarray, np.ndarray]] = None,
           funding_b: Optional[Tuple[np.ndarray, np.ndarray]] = None, fee_mult: float = 1.0, seed: int = 7) -> Dict[str, object]:
    """Sequential one-position replay on aligned books. funding_x = (times_ms, hourly rate) or None."""
    n = len(T)
    two_f = (fee_a_bp + fee_b_bp) * fee_mult
    mid = (QA[:, 0] + QA[:, 2] + QB[:, 0] + QB[:, 2]) / 4.0
    e_ab = (QB[:, 0] - QA[:, 2]) / mid * 1e4 - two_f
    e_ba = (QA[:, 0] - QB[:, 2]) / mid * 1e4 - two_f
    rng = random.Random(seed)
    trades: List[Dict[str, float]] = []
    control: List[float] = []

    def at(t: float) -> Optional[int]:
        j = int(np.searchsorted(T, t, side="left"))
        return j if j < n else None

    def fmean(f: Optional[Tuple[np.ndarray, np.ndarray]], t0: float, t1: float) -> float:
        if f is None:
            return 0.0
        m = (f[0] >= t0) & (f[0] <= t1)
        return float(f[1][m].mean()) if m.any() else 0.0

    k = 0
    while k < n:
        if not fresh[k] or (e_ab[k] <= 0 and e_ba[k] <= 0):
            k += 1
            continue
        ab = bool(e_ab[k] >= e_ba[k])
        j = at(T[k] + latency_ms)
        if j is None:
            break
        if not fresh[j] or (e_ab[j] if ab else e_ba[j]) <= 0:
            k = j + 1
            continue
        L, S = (QA, QB) if ab else (QB, QA)
        pl, ps = L[j, 2], S[j, 0]
        notional = min(L[j, 3] * pl, S[j, 1] * ps, cap_usd)
        rev = L[:, 0] - S[:, 2]
        x, closed = n - 1, False
        for c in np.flatnonzero((rev[j + 1:] >= 0) & fresh[j + 1:])[:200] + j + 1:
            jj = at(T[c] + latency_ms)
            if jj is None:
                break
            if fresh[jj] and rev[jj] >= 0:
                x, closed = jj, True
                break
        xl, xs = L[x, 0], S[x, 2]
        px = (pl + ps) / 2.0
        units = notional / px
        gross = units * ((xl - pl) + (ps - xs))
        fees = notional * 2 * two_f / 1e4
        hold_h = (T[x] - T[j]) / 3.6e6
        fl, fs = (fmean(funding_a, T[j], T[x]), fmean(funding_b, T[j], T[x])) if ab else (fmean(funding_b, T[j], T[x]), fmean(funding_a, T[j], T[x]))
        fund = notional * (fs - fl) * hold_h
        trades.append({"t_in": int(T[j]), "t_out": int(T[x]), "side": "AB" if ab else "BA", "closed": closed, "notional": float(notional),
                       "entry_bp": float((ps - pl) / px * 1e4), "gross": float(gross), "fees": float(fees), "funding": float(fund),
                       "pnl": float(gross - fees + fund), "hold_h": float(hold_h)})
        control.append(float((gross if rng.random() < 0.5 else -gross) - fees - fund))
        k = x + 1
    pnl = float(sum(t["pnl"] for t in trades))
    return {"trades": trades, "n": len(trades), "closed": sum(t["closed"] for t in trades), "pnl": pnl,
            "gross": float(sum(t["gross"] for t in trades)), "fees": float(sum(t["fees"] for t in trades)),
            "funding": float(sum(t["funding"] for t in trades)), "control_pnl": float(sum(control))}
