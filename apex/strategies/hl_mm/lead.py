"""Binance's lead over Hyperliquid: the mid proxy, the lead gap the policy uses, and the registered lead-lag measurement.

Pure array functions (numpy in, numpy out). Clocks: HL arrays are on HL block time; Binance arrays on Binance transaction time `T`.
The caller shifts Binance by `clock_shift_ms` (0 in the base case, +/-50 ms as a check) before anything here compares the two.

Mid proxy. aggTrades carry prices, not quotes. A buyer-initiated trade prints at the ask and a seller-initiated one at the bid, so the
mean of the last of each, when both are no older than `max_age_ms`, is a mid; otherwise the last trade price stands in.

Lead gap at a decision time t (as seen, docs/pending/hl_mm_engine.md):
  g(t) = 1e4 * [ln Pbn(t - pi_bn) - ln Pbn(t - pi_bn - W)]  -  1e4 * [ln Mhl(t - pi_hl) - ln Mhl(t - pi_hl - W)]
where Pbn(x) is the proxy of the last Binance trade at or before x and Mhl(x) the HL mid of the last quote at or before x. A Binance
price older than `stale_ms` at t - pi_bn gives g = 0. Only values at or before each t enter g(t): causal by construction, and
tests/test_hl_mm.py checks that changing the future leaves every earlier g unchanged.
"""
from __future__ import annotations

from typing import Dict, Iterable, Tuple

import numpy as np


def mid_proxy(t: np.ndarray, px: np.ndarray, sell: np.ndarray, max_age_ms: int = 1_000) -> np.ndarray:
    """The mid proxy after each trade (same length as the trades)."""
    t = np.asarray(t, np.int64)
    px = np.asarray(px, float)
    sell = np.asarray(sell, bool)
    n = len(t)
    if n == 0:
        return np.empty(0)
    idx = np.arange(n)
    ib = np.where(~sell, idx, -1)
    ia = np.where(sell, idx, -1)
    ib = np.maximum.accumulate(ib)
    ia = np.maximum.accumulate(ia)
    ok = (ib >= 0) & (ia >= 0)
    tb = np.where(ib >= 0, t[np.maximum(ib, 0)], np.iinfo(np.int64).min)
    ta = np.where(ia >= 0, t[np.maximum(ia, 0)], np.iinfo(np.int64).min)
    fresh = ok & (t - tb <= max_age_ms) & (t - ta <= max_age_ms)
    both = 0.5 * (px[np.maximum(ib, 0)] + px[np.maximum(ia, 0)])
    return np.where(fresh, both, px)


def emit_events(t: np.ndarray, mid: np.ndarray, step_bp: float = 0.2) -> np.ndarray:
    """Indices where the proxy crosses into a new `step_bp` cell of log price: the Binance moments worth a decision."""
    if len(t) == 0:
        return np.empty(0, np.int64)
    cell = np.floor(np.log(mid) * 1e4 / step_bp).astype(np.int64)
    ch = np.r_[True, cell[1:] != cell[:-1]]
    return np.nonzero(ch)[0]


def _asof(times: np.ndarray, values: np.ndarray, at: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Last value at or before each `at` (NaN before the first) and the index used (-1 if none)."""
    i = np.searchsorted(times, at, side="right") - 1
    v = np.where(i >= 0, values[np.maximum(i, 0)], np.nan)
    return v, i


def gap_bp(at: np.ndarray, hl_t: np.ndarray, hl_mid: np.ndarray, bn_t: np.ndarray, bn_mid: np.ndarray, window_ms: int,
           pi_hl_ms: int, pi_bn_ms: int, stale_ms: int = 2_000) -> np.ndarray:
    """g at each decision time `at` (sorted or not). Binance arrays already carry any clock shift."""
    at = np.asarray(at, np.int64)
    if len(bn_t) == 0 or len(hl_t) == 0:
        return np.zeros(len(at))
    b1, i1 = _asof(bn_t, bn_mid, at - pi_bn_ms)
    b0, _ = _asof(bn_t, bn_mid, at - pi_bn_ms - window_ms)
    h1, _ = _asof(hl_t, hl_mid, at - pi_hl_ms)
    h0, _ = _asof(hl_t, hl_mid, at - pi_hl_ms - window_ms)
    with np.errstate(invalid="ignore", divide="ignore"):
        g = 1e4 * (np.log(b1) - np.log(b0)) - 1e4 * (np.log(h1) - np.log(h0))
    age = np.where(i1 >= 0, (at - pi_bn_ms) - bn_t[np.maximum(i1, 0)], np.iinfo(np.int64).max)
    g = np.where(np.isfinite(g) & (age <= stale_ms), g, 0.0)
    return g


# ------------------------------------------------------------------------------------------- the registered lead-lag measurement
def lead_lag(hl_t: np.ndarray, hl_mid: np.ndarray, bn_t: np.ndarray, bn_mid: np.ndarray, segments: Iterable[Tuple[int, int]],
             step_ms: int = 50, max_lag_ms: int = 1_000, move_bp: float = 1.0, within_ms: int = 500) -> Dict[str, object]:
    """Cross-correlation of 50 ms log-mid returns at lags -1000..+1000 ms (positive lag: Binance earlier), the peak lag, and the share
    of HL mid moves of `move_bp` or more that a same-direction Binance move of `move_bp` or more preceded within `within_ms`."""
    lags = np.arange(-max_lag_ms, max_lag_ms + step_ms, step_ms)
    rh_all, rb_all = [], []
    for a, b in segments:
        grid = np.arange(a, b, step_ms, dtype=np.int64)
        if len(grid) < 4 * len(lags):
            continue
        h, _ = _asof(hl_t, hl_mid, grid)
        m, _ = _asof(bn_t, bn_mid, grid)
        ok = np.isfinite(h) & np.isfinite(m)
        if ok.sum() < 4 * len(lags):
            continue
        lh, lb = np.log(np.where(ok, h, np.nan)), np.log(np.where(ok, m, np.nan))
        rh_all.append(np.diff(lh) * 1e4)
        rb_all.append(np.diff(lb) * 1e4)
    out: Dict[str, object] = {"lags_ms": lags.tolist()}
    if not rh_all:
        out.update({"corr": [], "peak_lag_ms": None, "share_preceded": None, "n_moves": 0})
        return out
    corr = []
    for L in lags:
        k = int(L // step_ms)
        xs, ys = [], []
        for rh, rb in zip(rh_all, rb_all):
            if k >= 0:
                x, y = rb[: len(rb) - k] if k else rb, rh[k:]
            else:
                x, y = rb[-k:], rh[: len(rh) + k]
            xs.append(x)
            ys.append(y)
        x, y = np.concatenate(xs), np.concatenate(ys)
        ok = np.isfinite(x) & np.isfinite(y)
        corr.append(float(np.corrcoef(x[ok], y[ok])[0, 1]) if ok.sum() > 10 and x[ok].std() > 0 and y[ok].std() > 0 else float("nan"))
    c = np.array(corr)
    peak = int(lags[int(np.nanargmax(c))]) if np.isfinite(c).any() else None
    # moves: HL mid changes of move_bp or more between consecutive quotes
    lh = np.log(hl_mid)
    dh = np.diff(lh) * 1e4
    big = np.nonzero(np.abs(dh) >= move_bp)[0] + 1
    pre = 0
    for i in big:
        t1 = hl_t[i]
        b1, _ = _asof(bn_t, bn_mid, np.array([t1]))
        b0, _ = _asof(bn_t, bn_mid, np.array([t1 - within_ms]))
        mv = 1e4 * (np.log(b1[0]) - np.log(b0[0])) if np.isfinite(b1[0]) and np.isfinite(b0[0]) else 0.0
        if np.sign(mv) == np.sign(dh[i - 1]) and abs(mv) >= move_bp:
            pre += 1
    out.update({"corr": [None if not np.isfinite(v) else round(v, 5) for v in c], "peak_lag_ms": peak,
                "peak_corr": float(np.nanmax(c)) if np.isfinite(c).any() else None,
                "share_preceded": (pre / len(big)) if len(big) else None, "n_moves": int(len(big))})
    return out
