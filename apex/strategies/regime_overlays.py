"""Pure, strictly causal regime & risk overlays rescued from retired standalone strategies.

Each overlay addresses a retired cluster in docs/pending/autopsy_inventory.md & autopsy_new.md
that failed ONLY because trading it standalone paid round-trip costs, whereas as a zero-extra-cost
overlay on existing sleeves it reduces tail drawdowns or turnover:

  1. `absorption_ratio_gate`   — Kritzman Absorption Ratio (from C209 `absorb_low` -> `absorb_gate`):
                                 gates short momentum/trend legs during systemic selloffs where
                                 correlation spikes and violent short-squeeze rebounds occur.
  2. `matched_vol_scaler`      — Matched-risk vol-managed scaler (fixing C249 `vol_band`'s 0.7% DD miss
                                 by dividing by its strictly causal trailing 365d mean).
  3. `apply_no_trade_band`     — Causal no-trade rebalance band (from PASSED C190 `net_band`):
                                 eliminates dead-weight churn when |w_target - w_prev| <= band.
  4. `event_long_blacklist`    — Suspends long carry legs on distressed/notice coins for 14 days
                                 (from C197/C204/C207 -> `event_blacklist`).
"""
from __future__ import annotations

import math
from typing import Optional

import numpy as np
import pandas as pd


def absorption_ratio(
    log_ret: pd.DataFrame,
    window: int = 60,
    top_frac: float = 0.20,
    min_coins: int = 6,
) -> pd.Series:
    """Strictly causal Kritzman Absorption Ratio at each bar t using ONLY returns in [t-window+1, t].

    AR_t = sum(top k eigenvalues of Cov_t) / trace(Cov_t), where k = max(1, floor(top_frac * N_valid)).
    Higher AR means markets are tightly coupled ("one trade") -> high systemic squeeze/crash fragility.
    """
    out = np.full(len(log_ret), np.nan, dtype=float)
    vals = log_ret.to_numpy(dtype=float)
    for i in range(window - 1, len(log_ret)):
        sub = vals[i - window + 1 : i + 1]
        # Keep only coins with >= 80% finite observations inside this causal window
        good = np.isfinite(sub).mean(axis=0) >= 0.80
        if int(good.sum()) < min_coins:
            continue
        mat = sub[:, good]
        # Replace isolated NaNs with 0 inside window (strictly causal)
        mat = np.where(np.isfinite(mat), mat, 0.0)
        cov = np.cov(mat, rowvar=False)
        trace = float(np.trace(cov))
        if not math.isfinite(trace) or trace <= 1e-18:
            continue
        eigvals = np.linalg.eigvalsh(cov)
        eigvals = np.sort(np.maximum(eigvals, 0.0))[::-1]
        k = max(1, int(math.floor(top_frac * len(eigvals))))
        out[i] = float(eigvals[:k].sum()) / trace
    return pd.Series(out, index=log_ret.index, name="absorption_ratio")


def absorption_ratio_gate(
    weights: pd.DataFrame,
    prices: pd.DataFrame,
    *,
    ar_window: int = 60,
    pct_window: int = 365,
    pct_min_periods: int = 60,
    ar_quantile: float = 0.80,
    mkt_window: int = 30,
) -> pd.DataFrame:
    """Gate short legs to 0 when systemic absorption > trailing 80th pct AND 30d market return < 0.

    Strictly causal: all eigenvalues, quantiles, and market returns at row t use data <= t only.
    Long legs are untouched; short legs are zeroed only under systemic rebound fragility.
    """
    log_ret = np.log(prices.where(prices > 0)).diff()
    ar = absorption_ratio(log_ret, window=ar_window)
    ar_thresh = ar.rolling(pct_window, min_periods=pct_min_periods).quantile(ar_quantile)
    mkt_30d = log_ret.mean(axis=1).rolling(mkt_window, min_periods=10).sum()
    gate_shorts = ((ar > ar_thresh) & (mkt_30d < 0.0)).fillna(False)

    out = weights.copy()
    mask_2d = np.broadcast_to(gate_shorts.to_numpy()[:, None], out.shape)
    out = out.where(~(mask_2d & (out.to_numpy() < 0.0)), 0.0)
    return out


def matched_vol_scaler(
    daily_returns: pd.Series,
    *,
    rv_window: int = 20,
    norm_window: int = 365,
    norm_min_periods: int = 30,
    target_vol: float = 0.10,
    min_scale: float = 0.25,
    max_scale: float = 2.0,
) -> pd.Series:
    """Strictly causal vol-managed risk scaler normalized by its own trailing 365d mean (C249 fix).

    Raw vol-targeting (`target_vol / rv_20d`) has mean > 1 in calm regimes, silently raising average
    risk and causing C249's 0.7% drawdown miss. Dividing by the causal trailing mean keeps average
    exposure matched at ~1.0x while cutting size during volatility spikes.
    """
    rv = daily_returns.rolling(rv_window, min_periods=10).std() * math.sqrt(365.0)
    raw = (target_vol / rv.replace(0.0, np.nan)).clip(min_scale, max_scale)
    mean_raw = raw.rolling(norm_window, min_periods=norm_min_periods).mean().replace(0.0, np.nan)
    matched = (raw / mean_raw).clip(min_scale, max_scale).fillna(1.0)
    return matched.rename("matched_vol_scale")


def apply_no_trade_band(
    target_weights: pd.DataFrame,
    *,
    band: float = 0.0025,
    max_coin: Optional[float] = None,
) -> pd.DataFrame:
    """Causal path-dependent no-trade rebalance band (C190 `net_band` — PASSED).

    For each bar t and coin c:
      - If target == 0.0: always exit to 0.0 (never trap a due exit inside the band!).
      - If max_coin is set and |prev| > max_coin: always rebalance (never stay over risk cap!).
      - If |target - prev| <= band: keep prev weight (zero turnover!).
      - Else: move cleanly to target.
    """
    if band < 0 or not math.isfinite(band):
        raise ValueError(f"band must be finite non-negative, got {band!r}")
    arr = target_weights.fillna(0.0).to_numpy(dtype=float)
    out = np.zeros_like(arr)
    prev = np.zeros(arr.shape[1], dtype=float)
    for i in range(arr.shape[0]):
        tgt = arr[i]
        diff = np.abs(tgt - prev)
        must_trade = (tgt == 0.0) | (diff > band)
        if max_coin is not None:
            must_trade = must_trade | (np.abs(prev) > max_coin + 1e-12)
        cur = np.where(must_trade, tgt, prev)
        out[i] = cur
        prev = cur
    return pd.DataFrame(out, index=target_weights.index, columns=target_weights.columns)


def event_long_blacklist(
    weights: pd.DataFrame,
    event_flags: pd.DataFrame,
    *,
    suspend_days: int = 14,
) -> pd.DataFrame:
    """Suspend long legs on flagged coins for `suspend_days` following distress/notice events (C204/C207/C197).

    Strictly causal: `event_flags` is a boolean DataFrame aligned to `weights` where True on bar t means
    a distress/monitoring/leverage-cut/listing-spike event was publicly announced at or before bar t close.
    Only positive (long) weights are zeroed; short legs and other coins' weights are untouched.
    """
    flags = event_flags.reindex_like(weights).fillna(False).astype(bool)
    active = flags.astype(float).rolling(suspend_days, min_periods=1).max().fillna(0.0) > 0.0
    return weights.where(~(active & (weights > 0.0)), 0.0)
