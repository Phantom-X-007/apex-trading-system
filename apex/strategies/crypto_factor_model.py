"""Edge #12: Systematic Multi-Factor Crypto Cross-Sectional Model with Fama-MacBeth Attribution.

Implements an AQR / Two-Sigma-grade strictly causal 6-factor cross-sectional crypto model,
Fama-MacBeth (1973) factor attribution with Newey-West (1987) HAC inference, constrained
neutrality-preserving portfolio optimization with L1 turnover-band smoothing, and a
deterministic lagged backtester aligned with `docs/pending/STRAT_CRYPTO_FACTOR_MODEL.md`
and `docs/GROUND_TRUTH.md` (§0, §1, §4, §5, §6).

Six Strictly Causal Cross-Sectional Rank/Z-Score Factors (`compute_crypto_factors_causal`):
  1. `carry_yield`:          Lagged trailing annualized funding carry (`-funding`, long receives).
  2. `skip_momentum`:        30-day return skipping most recent 1-day reversal (`R_{t-30d..t-1d}`),
                             scaled by trailing realized horizon volatility.
  3. `low_vol_bab`:          Inverse realized volatility + Frazzini-Pedersen shrunk low-beta (BAB).
  4. `liquidity_efficiency`: Volume-to-OI turnover efficiency & inverse Amihud illiquidity resilience.
  5. `protocol_value`:       Annualized protocol fee/revenue yield relative to FDV (`fees_ann / fdv`);
                             gracefully returns all-NaN & zero-weighted when fundamentals absent.
  6. `net_supply_yield`:     Negative annualized token emission / unlock dilution rate;
                             gracefully returns all-NaN & zero-weighted when emissions absent.

Fama-MacBeth Attribution (`run_fama_macbeth_attribution`):
  - Cross-sectional OLS at every bar `t` of forward returns on active factors.
  - Reports per-factor mean premium, annualized Sharpe, Newey-West HAC t-stat & p-value,
    mean Spearman rank IC, ICIR, annualized ICIR, IC hit rate, and rolling IC summary.

Constrained Portfolio Optimizer (`generate_multifactor_weights_causal`):
  - Exact dollar neutrality (`|sum(w)| < 1e-12`), optional exact causal BTC-beta neutrality
    (`|beta^T w| < 1e-11`), hard per-coin cap (`max_coin = 0.05`), hard gross cap (`max_gross = 2.0`),
    and neutrality-preserving L1 turnover-band smoothing (`min_trade_delta = 0.004`).

Lagged Backtester (`simulate_multifactor_portfolio`):
  - Executes `weights(t)` on bar `t+1` (plus optional `signal_lag` stress) with Hyperliquid
    base-tier fees (`4.5 bp` taker / `1.5 bp` maker), tiered causal volume slippage (`2/6 bp`),
    hourly/daily funding settlement (`-held * funding`), causal delisting penalties (`100 bp`),
    PSR/DSR, purged walk-forward diagnostics, factor attribution table, and strict JSON safety.

Pure Python stdlib + numpy/pandas ONLY. Zero file I/O, zero network, zero keys or signing.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd
from apex.trials import REGISTRY_TRIALS

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True

# ---------------------------------------------------------------------------
# Ground-truth venue, risk & research constants (docs/GROUND_TRUTH.md §1, §4, §5)
# ---------------------------------------------------------------------------

HL_PERP_TAKER_BP: float = 4.5
HL_PERP_MAKER_BP: float = 1.5
HL_SLIP_LARGE_BP: float = 2.0
HL_SLIP_ALT_BP: float = 6.0
HL_DELIST_PENALTY_BP: float = 100.0

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD_ANN: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0

FACTOR_NAMES: Tuple[str, ...] = (
    "carry_yield",
    "skip_momentum",
    "low_vol_bab",
    "liquidity_efficiency",
    "protocol_value",
    "net_supply_yield",
)

_EPS: float = 1e-12
_CAP_GUARD: float = 1.0 - 1e-14


# ---------------------------------------------------------------------------
# Pure-stdlib mathematical & statistical helpers (zero scipy dependency)
# ---------------------------------------------------------------------------


def _norm_cdf(x: float) -> float:
    """Standard normal CDF via math.erf."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf_scalar(p: float) -> float:
    """Inverse standard normal CDF (Acklam minimax rational approximation + Halley polish)."""
    p = min(max(float(p), 1e-15), 1.0 - 1e-15)
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    p_low = 0.02425
    p_high = 1.0 - p_low

    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        x = (
            (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5])
            / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        )
    elif p <= p_high:
        q = p - 0.5
        r = q * q
        x = (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        x = -(
            (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5])
            / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        )

    err = _norm_cdf(x) - p
    u = err * math.sqrt(2.0 * math.pi) * math.exp(0.5 * x * x)
    denom = 1.0 + 0.5 * x * u
    if abs(denom) > 1e-12:
        x -= u / denom
    return float(x)


def _average_ranks(arr: np.ndarray) -> np.ndarray:
    """Compute exact 1-based tie-averaged ranks for a 1D finite numpy array."""
    n = int(arr.size)
    if n == 0:
        return np.empty(0, dtype=float)
    order = np.argsort(arr, kind="mergesort")
    sorted_vals = arr[order]
    ranks_sorted = np.empty(n, dtype=float)
    i = 0
    while i < n:
        j = i + 1
        while j < n and sorted_vals[j] == sorted_vals[i]:
            j += 1
        avg_rank = 0.5 * (i + j + 1)  # 1-based mean of (i+1 .. j)
        ranks_sorted[i:j] = avg_rank
        i = j
    ranks = np.empty(n, dtype=float)
    ranks[order] = ranks_sorted
    return ranks


def _spearman_corr(x: np.ndarray, y: np.ndarray) -> float:
    """Exact Spearman rank correlation on two aligned 1D finite arrays (returns NaN if degenerate)."""
    if x.size < 3 or y.size != x.size:
        return float("nan")
    rx = _average_ranks(x)
    ry = _average_ranks(y)
    dx = rx - float(np.mean(rx))
    dy = ry - float(np.mean(ry))
    denom = math.sqrt(float(np.dot(dx, dx)) * float(np.dot(dy, dy)))
    if not math.isfinite(denom) or denom <= _EPS:
        return float("nan")
    return float(np.clip(float(np.dot(dx, dy)) / denom, -1.0, 1.0))


def _newey_west_mean_stats(
    series: np.ndarray,
    nw_lags: int = 5,
) -> Tuple[float, float, float, float]:
    """Return (mean, nw_se, nw_t_stat, two_sided_p_value) using Bartlett HAC kernel.

    Uses finite-sample factor T / (T - 1) so nw_lags == 0 matches exact Student-t SE
    sd(ddof=1) / sqrt(T) while remaining positive semi-definite for nw_lags >= 1.
    """
    vals = series[np.isfinite(series)]
    n = int(vals.size)
    if n == 0:
        return 0.0, 0.0, 0.0, 1.0
    mu = float(np.mean(vals))
    if n < 2:
        return mu, 0.0, 0.0, 1.0

    d = vals - mu
    lags = max(0, min(int(nw_lags), n - 1))
    gamma0 = float(np.dot(d, d)) / float(n)
    omega = gamma0
    for ell in range(1, lags + 1):
        weight = 1.0 - float(ell) / float(lags + 1)
        gamma_ell = float(np.dot(d[ell:], d[:-ell])) / float(n)
        omega += 2.0 * weight * gamma_ell

    # Bartlett kernel is theoretically PSD; guard numerical noise near zero.
    var_mean = max(omega, 0.0) / float(n - 1)
    se = math.sqrt(var_mean) if var_mean > 0.0 else 0.0
    if se <= 1e-15:
        if abs(mu) <= 1e-15:
            return mu, 0.0, 0.0, 1.0
        # Zero-variance non-zero constant series: cap finite t-stat to stay JSON-safe.
        return mu, 0.0, 0.0, 1.0
    t_stat = mu / se
    p_val = 2.0 * (1.0 - _norm_cdf(abs(t_stat)))
    return mu, se, t_stat, p_val


def _sample_moments(r: np.ndarray) -> Tuple[float, float, float, float]:
    """Return (mean, sample_std_ddof1, skewness, kurtosis_fisher_false)."""
    n = int(r.size)
    if n < 2:
        return (float(r[0]) if n == 1 else 0.0), 0.0, 0.0, 3.0
    mu = float(np.mean(r))
    diff = r - mu
    m2 = float(np.mean(diff * diff))
    sd = float(np.std(r, ddof=1))
    if not math.isfinite(m2) or m2 <= 1e-24 or not math.isfinite(sd) or sd <= 1e-15:
        return mu, 0.0, 0.0, 3.0
    m3 = float(np.mean(diff * diff * diff))
    m4 = float(np.mean(diff * diff * diff * diff))
    return mu, sd, float(m3 / (m2 ** 1.5)), float(m4 / (m2 * m2))


def _probabilistic_sharpe(r: np.ndarray, sr_benchmark: float = 0.0) -> float:
    """Probabilistic Sharpe Ratio P(true per-bar SR > sr_benchmark)."""
    vals = r[np.isfinite(r)]
    n = int(vals.size)
    if n < 10:
        return 0.0
    mu, sd, g3, g4 = _sample_moments(vals)
    if sd <= 1e-15:
        return 0.0
    sr = mu / sd
    denom_sq = max(1.0 - g3 * sr + 0.25 * (g4 - 1.0) * sr * sr, 1e-12)
    z = (sr - sr_benchmark) * math.sqrt(n - 1.0) / math.sqrt(denom_sq)
    return float(_norm_cdf(z))


def _deflated_sharpe(
    r: np.ndarray,
    bars_per_year: float,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd_ann: float = FIRM_SR_SD_ANN,
) -> float:
    """Firm-wide Deflated Sharpe Ratio (Bailey & Lopez de Prado 2014)."""
    if n_trials <= 1 or bars_per_year <= 0.0:
        return _probabilistic_sharpe(r, sr_benchmark=0.0)
    var_sr_per_bar = (firm_sr_sd_ann ** 2) / float(bars_per_year)
    z1 = _norm_ppf_scalar(1.0 - 1.0 / float(n_trials))
    z2 = _norm_ppf_scalar(1.0 - 1.0 / (float(n_trials) * math.e))
    sr_star = math.sqrt(var_sr_per_bar) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    return _probabilistic_sharpe(r, sr_benchmark=sr_star)


def _json_safe(obj: Any) -> Any:
    """Recursively sanitize into strict RFC-8259 JSON-safe Python primitives (no NaN/Inf)."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        v = float(obj)
        return v if math.isfinite(v) else None
    if isinstance(obj, np.ndarray):
        return [_json_safe(x) for x in obj.tolist()]
    if isinstance(obj, Mapping):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(x) for x in obj]
    return str(obj)


def _jfloat(val: Optional[float], ndigits: int = 8) -> Optional[float]:
    if val is None:
        return None
    f = float(val)
    if not math.isfinite(f):
        return None
    return round(f, ndigits)


# ---------------------------------------------------------------------------
# Timestamp & causal alignment helpers
# ---------------------------------------------------------------------------


def _normalize_index_utc(idx: pd.Index) -> pd.DatetimeIndex:
    """Normalize index to naive UTC DatetimeIndex and verify monotonic ordering."""
    if len(idx) == 0:
        return pd.DatetimeIndex([], dtype="datetime64[ns]")
    dt_idx = pd.DatetimeIndex(pd.to_datetime(idx))
    if dt_idx.tz is not None:
        dt_idx = dt_idx.tz_convert("UTC").tz_localize(None)
    if not dt_idx.is_monotonic_increasing:
        raise ValueError("DataFrame index must be monotonically increasing UTC timestamps")
    return dt_idx


def _infer_bars_per_day_causal(idx: pd.DatetimeIndex, explicit: Optional[float] = None) -> float:
    """Causally infer bars per day using ONLY the first two timestamps (zero future peek)."""
    if explicit is not None:
        val = float(explicit)
        if not math.isfinite(val) or val <= 0.0:
            raise ValueError(f"bars_per_day must be finite and > 0, got {explicit!r}")
        return val
    if len(idx) < 2:
        return 1.0
    delta_s = (idx[1] - idx[0]).total_seconds()
    if not math.isfinite(delta_s) or delta_s <= 0.0:
        return 1.0
    return 86_400.0 / delta_s


def _align_wide_causal(
    df: pd.DataFrame,
    target_index: pd.DatetimeIndex,
    target_columns: pd.Index,
    *,
    ffill: bool = False,
) -> pd.DataFrame:
    """Align a wide coin panel to target index/columns strictly causally (never bfill)."""
    if df is None or df.empty:
        return pd.DataFrame(np.nan, index=target_index, columns=target_columns, dtype=float)
    work = df.copy()
    work.index = _normalize_index_utc(work.index)
    # Collapse duplicate timestamps keeping last observed value at that timestamp.
    if work.index.has_duplicates:
        work = work[~work.index.duplicated(keep="last")]
    work = work.reindex(columns=target_columns)
    work = work.apply(pd.to_numeric, errors="coerce")
    if ffill:
        # Strictly causal forward-fill: for any target timestamp t, takes latest source <= t.
        # Combine index union sorted, ffill, then sample at target_index.
        if work.index.equals(target_index):
            return work.ffill().astype(float)
        # Filter out strictly future source timestamps beyond max(target_index) for efficiency;
        # causal invariance for any t0 holds because ffill only propagates forward.
        return work.reindex(target_index, method="ffill").astype(float)
    return work.reindex(target_index).astype(float)


def _tidy_to_wide_causal(
    df: pd.DataFrame,
    value_col: str,
    target_index: pd.DatetimeIndex,
    target_columns: pd.Index,
) -> pd.DataFrame:
    """Convert tidy long-form table with optional causal arrival timestamp to wide panel.

    Enforces `effective_ts = max(event_ts, available_at)` so no record enters before arrival.
    """
    cols_lower = {c.lower(): c for c in df.columns}
    coin_col = cols_lower.get("coin") or cols_lower.get("symbol") or cols_lower.get("asset")
    if coin_col is None:
        raise ValueError("Tidy DataFrame must include a 'coin', 'symbol', or 'asset' column")
    time_col = (
        cols_lower.get("timestamp")
        or cols_lower.get("date")
        or cols_lower.get("as_of")
        or cols_lower.get("time")
    )
    avail_col = cols_lower.get("available_at") or cols_lower.get("published_at")

    if time_col is None and avail_col is None:
        raise ValueError("Tidy DataFrame must include a timestamp/date/as_of or available_at column")

    sub = df.copy()
    if time_col is not None:
        ev_ts = pd.to_datetime(sub[time_col])
        if getattr(ev_ts.dt, "tz", None) is not None:
            ev_ts = ev_ts.dt.tz_convert("UTC").dt.tz_localize(None)
    else:
        ev_ts = None

    if avail_col is not None:
        av_ts = pd.to_datetime(sub[avail_col])
        if getattr(av_ts.dt, "tz", None) is not None:
            av_ts = av_ts.dt.tz_convert("UTC").dt.tz_localize(None)
    else:
        av_ts = None

    if ev_ts is not None and av_ts is not None:
        eff_ts = pd.Series(np.maximum(ev_ts.to_numpy(), av_ts.to_numpy()), index=sub.index)
    elif av_ts is not None:
        eff_ts = av_ts
    else:
        eff_ts = ev_ts

    sub["_eff_ts"] = eff_ts
    sub["_val"] = pd.to_numeric(sub[value_col], errors="coerce")
    sub = sub.dropna(subset=["_eff_ts", coin_col])
    if sub.empty:
        return pd.DataFrame(np.nan, index=target_index, columns=target_columns, dtype=float)

    # Keep only coins in target_columns so future extra coins never perturb anything.
    target_set = set(target_columns)
    sub = sub[sub[coin_col].isin(target_set)]
    if sub.empty:
        return pd.DataFrame(np.nan, index=target_index, columns=target_columns, dtype=float)

    sub = sub.sort_values("_eff_ts", kind="mergesort")
    piv = sub.pivot_table(index="_eff_ts", columns=coin_col, values="_val", aggfunc="last")
    piv = piv.reindex(columns=target_columns).sort_index()
    # Strictly causal as-of alignment per coin: for each coin, forward-fill its own history
    # without allowing missing cells in other coins to block propagation.
    out = pd.DataFrame(np.nan, index=target_index, columns=target_columns, dtype=float)
    tgt_ns = target_index.asi8
    for col in target_columns:
        s = piv[col].dropna()
        if s.empty:
            continue
        src_ns = s.index.asi8
        src_vals = s.to_numpy(dtype=float)
        # For each target timestamp t, find rightmost src_ns <= t.
        pos = np.searchsorted(src_ns, tgt_ns, side="right") - 1
        valid = pos >= 0
        col_out = np.full(len(target_index), np.nan, dtype=float)
        col_out[valid] = src_vals[pos[valid]]
        out[col] = col_out
    return out


def _first_present(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any:
    """Return the first non-None value matching `keys` without invoking DataFrame truthiness."""
    for k in keys:
        if k in mapping and mapping[k] is not None:
            return mapping[k]
    return None


def _extract_fundamentals_yield(
    fundamentals_df: Optional[Union[pd.DataFrame, Mapping[str, pd.DataFrame]]],
    target_index: pd.DatetimeIndex,
    target_columns: pd.Index,
) -> pd.DataFrame:
    """Extract strictly causal annualized fee/revenue yield (`fees_ann / fdv`).

    Supports:
      1. `None` -> all-NaN DataFrame.
      2. Mapping `{"fees_ann": df_fees, "fdv": df_fdv}` (also accepts `fees`/`revenue_ann`/`revenue`).
      3. MultiIndex-column DataFrame with top-level field names `("fees_ann", "fdv")` etc.
      4. Tidy long-form DataFrame with `coin`, `timestamp`/`date`, `fdv`, and `fees_ann`/`fee_yield`.
      5. Wide DataFrame of precomputed annualized fee yield (`fees_ann / fdv`) indexed by timestamp.
    """
    nan_frame = pd.DataFrame(np.nan, index=target_index, columns=target_columns, dtype=float)
    if fundamentals_df is None:
        return nan_frame

    if isinstance(fundamentals_df, Mapping):
        lower_map = {str(k).lower(): v for k, v in fundamentals_df.items()}
        y_src = _first_present(lower_map, ("fee_yield", "protocol_yield"))
        if y_src is not None:
            return _align_wide_causal(y_src, target_index, target_columns, ffill=True)
        fees_src = _first_present(
            lower_map, ("fees_ann", "annualized_fees", "revenue_ann", "fees", "revenue")
        )
        fdv_src = _first_present(lower_map, ("fdv", "market_cap", "mcap"))
        if fees_src is None or fdv_src is None:
            raise ValueError(
                "fundamentals mapping must contain ('fees_ann'/'revenue_ann', 'fdv') or 'fee_yield'"
            )
        fees = _align_wide_causal(fees_src, target_index, target_columns, ffill=True)
        fdv = _align_wide_causal(fdv_src, target_index, target_columns, ffill=True)
        return (fees / fdv).where((fdv > 0.0) & (fees >= 0.0))

    if not isinstance(fundamentals_df, pd.DataFrame):
        raise TypeError(f"fundamentals_df must be DataFrame, Mapping, or None; got {type(fundamentals_df).__name__}")
    if fundamentals_df.empty:
        return nan_frame

    if isinstance(fundamentals_df.columns, pd.MultiIndex):
        top = {str(level).lower(): level for level in fundamentals_df.columns.get_level_values(0).unique()}
        fees_k = (
            top.get("fees_ann")
            or top.get("annualized_fees")
            or top.get("revenue_ann")
            or top.get("fees")
            or top.get("revenue")
        )
        fdv_k = top.get("fdv") or top.get("market_cap") or top.get("mcap")
        if fees_k is None or fdv_k is None:
            raise ValueError("MultiIndex fundamentals_df must contain ('fees_ann', 'fdv') top-level keys")
        fees = _align_wide_causal(fundamentals_df[fees_k], target_index, target_columns, ffill=True)
        fdv = _align_wide_causal(fundamentals_df[fdv_k], target_index, target_columns, ffill=True)
        return (fees / fdv).where((fdv > 0.0) & (fees >= 0.0))

    cols_lower = {str(c).lower(): c for c in fundamentals_df.columns}
    if any(k in cols_lower for k in ("coin", "symbol", "asset")) and any(
        k in cols_lower for k in ("fdv", "fee_yield", "fees_ann", "revenue_ann", "daily_fees")
    ):
        if "fee_yield" in cols_lower:
            return _tidy_to_wide_causal(fundamentals_df, cols_lower["fee_yield"], target_index, target_columns)
        fdv_c = cols_lower.get("fdv") or cols_lower.get("market_cap")
        fees_c = (
            cols_lower.get("fees_ann")
            or cols_lower.get("revenue_ann")
            or cols_lower.get("fees")
            or cols_lower.get("revenue")
        )
        daily_c = cols_lower.get("daily_fees")
        if fdv_c is None or (fees_c is None and daily_c is None):
            raise ValueError("Tidy fundamentals_df requires 'fdv' and 'fees_ann'/'revenue_ann'/'daily_fees'")
        fdv_w = _tidy_to_wide_causal(fundamentals_df, fdv_c, target_index, target_columns)
        if fees_c is not None:
            fees_w = _tidy_to_wide_causal(fundamentals_df, fees_c, target_index, target_columns)
        else:
            fees_w = _tidy_to_wide_causal(fundamentals_df, daily_c, target_index, target_columns) * DAYS_PER_YEAR
        return (fees_w / fdv_w).where((fdv_w > 0.0) & (fees_w >= 0.0))

    # Default: wide DataFrame of precomputed annualized fee yield (fees_ann / fdv).
    return _align_wide_causal(fundamentals_df, target_index, target_columns, ffill=True)


def _extract_emissions_dilution(
    emissions_df: Optional[Union[pd.DataFrame, Mapping[str, pd.DataFrame]]],
    target_index: pd.DatetimeIndex,
    target_columns: pd.Index,
) -> pd.DataFrame:
    """Extract strictly causal annualized supply dilution rate (positive = dilutive emissions/unlocks).

    Supports:
      1. `None` -> all-NaN DataFrame.
      2. Mapping `{"emissions_ann": df_em, "circulating_supply": df_circ}`,
         `{"emission_rate": ..., "unlock_rate": ...}`, or `{"dilution_rate": ...}`.
      3. MultiIndex-column DataFrame with matching top-level keys.
      4. Tidy long-form DataFrame with `coin`, `timestamp`/`date`, optional `available_at`, and
         `dilution_rate` or `emission_rate` (+ optional `unlock_rate`) or (`emissions_ann`, `circulating_supply`).
      5. Wide DataFrame of annualized net dilution rates indexed by timestamp.
    """
    nan_frame = pd.DataFrame(np.nan, index=target_index, columns=target_columns, dtype=float)
    if emissions_df is None:
        return nan_frame

    if isinstance(emissions_df, Mapping):
        lower_map = {str(k).lower(): v for k, v in emissions_df.items()}
        if "dilution_rate" in lower_map:
            return _align_wide_causal(lower_map["dilution_rate"], target_index, target_columns, ffill=True)
        if "emission_rate" in lower_map or "unlock_rate" in lower_map:
            em = (
                _align_wide_causal(lower_map["emission_rate"], target_index, target_columns, ffill=True)
                if "emission_rate" in lower_map
                else None
            )
            un = (
                _align_wide_causal(lower_map["unlock_rate"], target_index, target_columns, ffill=True)
                if "unlock_rate" in lower_map
                else None
            )
            if em is not None and un is not None:
                return em.add(un, fill_value=0.0).where(em.notna() | un.notna())
            return em if em is not None else un
        em_ann = _first_present(lower_map, ("emissions_ann", "annualized_emissions"))
        circ = _first_present(lower_map, ("circulating_supply", "supply"))
        if em_ann is not None and circ is not None:
            em_w = _align_wide_causal(em_ann, target_index, target_columns, ffill=True)
            circ_w = _align_wide_causal(circ, target_index, target_columns, ffill=True)
            return (em_w / circ_w).where(circ_w > 0.0)
        raise ValueError(
            "emissions mapping must contain 'dilution_rate', 'emission_rate'/'unlock_rate', "
            "or ('emissions_ann', 'circulating_supply')"
        )

    if not isinstance(emissions_df, pd.DataFrame):
        raise TypeError(f"emissions_df must be DataFrame, Mapping, or None; got {type(emissions_df).__name__}")
    if emissions_df.empty:
        return nan_frame

    if isinstance(emissions_df.columns, pd.MultiIndex):
        top = {str(level).lower(): level for level in emissions_df.columns.get_level_values(0).unique()}
        if "dilution_rate" in top:
            return _align_wide_causal(emissions_df[top["dilution_rate"]], target_index, target_columns, ffill=True)
        if "emission_rate" in top or "unlock_rate" in top:
            em = (
                _align_wide_causal(emissions_df[top["emission_rate"]], target_index, target_columns, ffill=True)
                if "emission_rate" in top
                else None
            )
            un = (
                _align_wide_causal(emissions_df[top["unlock_rate"]], target_index, target_columns, ffill=True)
                if "unlock_rate" in top
                else None
            )
            if em is not None and un is not None:
                return em.add(un, fill_value=0.0).where(em.notna() | un.notna())
            return em if em is not None else un
        em_k = top.get("emissions_ann") or top.get("annualized_emissions")
        circ_k = top.get("circulating_supply") or top.get("supply")
        if em_k is not None and circ_k is not None:
            em_w = _align_wide_causal(emissions_df[em_k], target_index, target_columns, ffill=True)
            circ_w = _align_wide_causal(emissions_df[circ_k], target_index, target_columns, ffill=True)
            return (em_w / circ_w).where(circ_w > 0.0)
        raise ValueError("MultiIndex emissions_df missing expected dilution/emission keys")

    cols_lower = {str(c).lower(): c for c in emissions_df.columns}
    if any(k in cols_lower for k in ("coin", "symbol", "asset")) and any(
        k in cols_lower for k in ("dilution_rate", "emission_rate", "unlock_rate", "emissions_ann")
    ):
        if "dilution_rate" in cols_lower:
            return _tidy_to_wide_causal(emissions_df, cols_lower["dilution_rate"], target_index, target_columns)
        if "emission_rate" in cols_lower or "unlock_rate" in cols_lower:
            em = (
                _tidy_to_wide_causal(emissions_df, cols_lower["emission_rate"], target_index, target_columns)
                if "emission_rate" in cols_lower
                else None
            )
            un = (
                _tidy_to_wide_causal(emissions_df, cols_lower["unlock_rate"], target_index, target_columns)
                if "unlock_rate" in cols_lower
                else None
            )
            if em is not None and un is not None:
                return em.add(un, fill_value=0.0).where(em.notna() | un.notna())
            return em if em is not None else un
        circ_c = cols_lower.get("circulating_supply") or cols_lower.get("supply")
        if circ_c is None:
            raise ValueError("Tidy emissions_df with 'emissions_ann' requires 'circulating_supply'")
        em_w = _tidy_to_wide_causal(emissions_df, cols_lower["emissions_ann"], target_index, target_columns)
        circ_w = _tidy_to_wide_causal(emissions_df, circ_c, target_index, target_columns)
        return (em_w / circ_w).where(circ_w > 0.0)

    # Default: wide DataFrame of annualized dilution rates (positive = inflation/unlocks).
    return _align_wide_causal(emissions_df, target_index, target_columns, ffill=True)


# ---------------------------------------------------------------------------
# Strictly causal cross-sectional standardization & rolling BTC beta
# ---------------------------------------------------------------------------


def _standardize_row_causal(
    row: np.ndarray,
    winsor_q: float = 0.05,
    z_clip: float = 3.0,
    min_assets: int = 3,
) -> np.ndarray:
    """Cross-sectionally winsorize and rank/z-score standardize a single bar's cross-section."""
    out = np.full(row.shape, np.nan, dtype=float)
    finite_mask = np.isfinite(row)
    m = int(np.sum(finite_mask))
    if m < min_assets:
        return out

    vals = row[finite_mask].astype(float, copy=True)
    if float(np.ptp(vals)) <= _EPS:
        out[finite_mask] = 0.0
        return out

    # Stage 1: Quantile winsorization + MAD outlier clamp.
    q = min(max(float(winsor_q), 0.0), 0.40)
    w_vals = vals.copy()
    if q > 0.0 and m >= 5:
        lo = float(np.quantile(vals, q))
        hi = float(np.quantile(vals, 1.0 - q))
        if hi > lo + _EPS:
            w_vals = np.clip(w_vals, lo, hi)
    med = float(np.median(w_vals))
    mad = float(np.median(np.abs(w_vals - med)))
    if mad > _EPS:
        band = 5.0 * 1.4826 * mad
        w_vals = np.clip(w_vals, med - band, med + band)

    # Stage 2: Winsorized z-score.
    sd_w = float(np.std(w_vals, ddof=1)) if m > 1 else 0.0
    if math.isfinite(sd_w) and sd_w > _EPS:
        z_win = (w_vals - float(np.mean(w_vals))) / sd_w
    else:
        z_win = np.zeros(m, dtype=float)

    # Stage 3: Tie-safe Blom rank-normal score.
    ranks = _average_ranks(vals)
    u = (ranks - 0.375) / (float(m) + 0.25)
    z_rank_raw = np.array([_norm_ppf_scalar(float(p)) for p in u], dtype=float)
    sd_r = float(np.std(z_rank_raw, ddof=1)) if m > 1 else 0.0
    if math.isfinite(sd_r) and sd_r > _EPS:
        z_rank = (z_rank_raw - float(np.mean(z_rank_raw))) / sd_r
    else:
        z_rank = np.zeros(m, dtype=float)

    # Stage 4: 50/50 hybrid rank/z-score blend (fallback to rank if winsorized variance collapsed).
    if sd_w > _EPS and sd_r > _EPS:
        z_mix = 0.5 * z_win + 0.5 * z_rank
    elif sd_r > _EPS:
        z_mix = z_rank
    else:
        z_mix = z_win

    # Stage 5: Bounded final cross-sectional standardization (exact zero mean, |z| <= z_clip).
    z_clipped = np.clip(z_mix, -z_clip, z_clip)
    z_centered = z_clipped - float(np.mean(z_clipped))
    sd_f = float(np.std(z_centered, ddof=1)) if m > 1 else 0.0
    if math.isfinite(sd_f) and sd_f > _EPS:
        z_final = z_centered / sd_f
        max_abs = float(np.max(np.abs(z_final)))
        if max_abs > z_clip:
            z_final = np.clip(z_final, -z_clip, z_clip)
            z_final = z_final - float(np.mean(z_final))
    else:
        z_final = np.zeros(m, dtype=float)

    out[finite_mask] = z_final
    return out


def _standardize_panel_causal(
    raw_df: pd.DataFrame,
    winsor_q: float = 0.05,
    z_clip: float = 3.0,
    min_assets: int = 3,
) -> pd.DataFrame:
    """Apply bar-by-bar strictly causal cross-sectional winsorized rank/z-score standardization."""
    arr = raw_df.to_numpy(dtype=float)
    n_rows, n_cols = arr.shape
    out = np.full((n_rows, n_cols), np.nan, dtype=float)
    for t in range(n_rows):
        out[t] = _standardize_row_causal(arr[t], winsor_q=winsor_q, z_clip=z_clip, min_assets=min_assets)
    return pd.DataFrame(out, index=raw_df.index, columns=raw_df.columns, dtype=float)


def compute_causal_btc_betas(
    prices_df: pd.DataFrame,
    *,
    btc_col: str = "BTC",
    window_bars: int = 60,
    min_periods: int = 10,
    beta_clip: float = 3.0,
    default_beta: Optional[float] = 1.0,
) -> pd.DataFrame:
    """Compute strictly causal trailing rolling OLS betas vs `btc_col` using ONLY <= t returns.

    At bar `t`, uses simple returns on `[t - window_bars + 1 .. t]` (all strictly <= t).
    `btc_col` itself always has exact beta `1.0` when alive. Coins without `min_periods`
    overlapping returns receive `default_beta` (default `1.0`, or `NaN` when `default_beta=None`).
    """
    if prices_df.empty:
        return pd.DataFrame(index=prices_df.index, columns=prices_df.columns, dtype=float)

    idx = _normalize_index_utc(prices_df.index)
    px = prices_df.copy()
    px.index = idx
    alive = px.notna() & np.isfinite(px) & (px > 0.0)
    ret = px.where(alive).pct_change(fill_method=None)

    n_rows, n_cols = ret.shape
    cols = list(ret.columns)
    ret_arr = ret.to_numpy(dtype=float)
    alive_arr = alive.to_numpy(dtype=bool)

    if btc_col in cols:
        btc_idx = cols.index(btc_col)
        mkt = ret_arr[:, btc_idx]
    else:
        btc_idx = -1
        finite_ret = np.isfinite(ret_arr)
        counts = np.sum(finite_ret, axis=1)
        sums = np.sum(np.where(finite_ret, ret_arr, 0.0), axis=1)
        mkt = np.where(counts > 0, sums / np.maximum(counts, 1), np.nan)

    win = max(2, int(window_bars))
    min_p = max(2, min(int(min_periods), win))
    clip_abs = abs(float(beta_clip))
    fill_val = float(default_beta) if default_beta is not None else float("nan")

    betas = np.full((n_rows, n_cols), np.nan, dtype=float)

    for t in range(n_rows):
        lo = max(0, t - win + 1)
        m_win = mkt[lo : t + 1]
        m_ok = np.isfinite(m_win)
        for j in range(n_cols):
            if not alive_arr[t, j]:
                continue
            if j == btc_idx:
                betas[t, j] = 1.0
                continue
            r_win = ret_arr[lo : t + 1, j]
            ok = m_ok & np.isfinite(r_win)
            cnt = int(np.sum(ok))
            if cnt < min_p:
                betas[t, j] = fill_val
                continue
            xm = m_win[ok]
            yj = r_win[ok]
            dx = xm - float(np.mean(xm))
            var_m = float(np.dot(dx, dx))
            if not math.isfinite(var_m) or var_m <= 1e-18:
                betas[t, j] = fill_val
                continue
            dy = yj - float(np.mean(yj))
            beta_hat = float(np.dot(dx, dy)) / var_m
            if not math.isfinite(beta_hat):
                betas[t, j] = fill_val
            else:
                betas[t, j] = float(np.clip(beta_hat, -clip_abs, clip_abs))

    return pd.DataFrame(betas, index=idx, columns=px.columns, dtype=float)


# ---------------------------------------------------------------------------
# Configuration Dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CryptoFactorConfig:
    """Configuration for Edge #12 multi-factor model, optimizer, attribution & backtest."""

    # Factor windows (in calendar days; causally scaled by bars_per_day).
    carry_window_days: int = 7
    carry_lag_bars: int = 0
    mom_window_days: int = 30
    mom_skip_days: int = 1
    vol_window_days: int = 30
    beta_window_days: int = 60
    beta_min_periods: int = 10
    liq_window_days: int = 14
    winsor_q: float = 0.05
    z_clip: float = 3.0
    min_assets: int = 3
    bars_per_day: Optional[float] = None

    # Portfolio construction & risk limits (GROUND_TRUTH.md §4).
    factor_weights: Optional[Dict[str, float]] = None
    max_coin: float = 0.05
    max_gross: float = 2.0
    beta_neutral: bool = True
    btc_col: str = "BTC"
    beta_clip: float = 3.0
    min_trade_delta: float = 0.004

    # Execution realism, funding & attribution (GROUND_TRUTH.md §1.1, §5).
    taker_fee_bp: float = HL_PERP_TAKER_BP
    maker_fee_bp: float = HL_PERP_MAKER_BP
    maker_ratio: float = 0.0
    slippage_large_bp: float = HL_SLIP_LARGE_BP
    slippage_alt_bp: float = HL_SLIP_ALT_BP
    large_cap_top_n: int = 10
    delist_penalty_bp: float = HL_DELIST_PENALTY_BP
    cost_mult: float = 1.0
    signal_lag: int = 0
    nw_lags: int = 5
    rolling_ic_window: int = 20
    n_trials: int = FIRM_REGISTRY_TRIALS
    firm_sr_sd_ann: float = FIRM_SR_SD_ANN
    wf_folds: int = 4
    wf_embargo_bars: int = 5


def _coerce_config(
    raw: Optional[Union[CryptoFactorConfig, Mapping[str, Any]]],
) -> CryptoFactorConfig:
    if raw is None:
        return CryptoFactorConfig()
    if isinstance(raw, CryptoFactorConfig):
        return raw
    if isinstance(raw, Mapping):
        valid = {f.name for f in fields(CryptoFactorConfig)}
        unknown = set(raw.keys()) - valid
        if unknown:
            raise ValueError(f"Unknown CryptoFactorConfig parameter(s): {sorted(unknown)}")
        kwargs = dict(raw)
        if kwargs.get("factor_weights") is not None:
            kwargs["factor_weights"] = {str(k): float(v) for k, v in kwargs["factor_weights"].items()}
        return CryptoFactorConfig(**kwargs)
    raise TypeError(f"Expected CryptoFactorConfig, Mapping, or None; got {type(raw).__name__}")


# ---------------------------------------------------------------------------
# 1. Six Strictly Causal Cross-Sectional Crypto Factors
# ---------------------------------------------------------------------------


def compute_crypto_factors_causal(
    prices_df: pd.DataFrame,
    volumes_df: pd.DataFrame,
    funding_df: Optional[pd.DataFrame] = None,
    oi_df: Optional[pd.DataFrame] = None,
    fundamentals_df: Optional[Union[pd.DataFrame, Mapping[str, pd.DataFrame]]] = None,
    emissions_df: Optional[Union[pd.DataFrame, Mapping[str, pd.DataFrame]]] = None,
    *,
    btc_col: str = "BTC",
    carry_window_days: int = 7,
    carry_lag_bars: int = 0,
    mom_window_days: int = 30,
    mom_skip_days: int = 1,
    vol_window_days: int = 30,
    beta_window_days: int = 60,
    beta_min_periods: int = 10,
    liq_window_days: int = 14,
    winsor_q: float = 0.05,
    z_clip: float = 3.0,
    min_assets: int = 3,
    bars_per_day: Optional[float] = None,
) -> Dict[str, pd.DataFrame]:
    """Compute all 6 strictly causal cross-sectionally standardized crypto factor panels.

    Every entry at timestamp `t` depends ONLY on observations with timestamps <= `t`.
    Optional tables (`funding_df`, `oi_df`, `fundamentals_df`, `emissions_df`) degrade
    gracefully when `None`: `protocol_value`, `net_supply_yield`, and `carry_yield` emit
    all-NaN DataFrames aligned to `prices_df` (automatically zero-weighted downstream), while
    `liquidity_efficiency` falls back cleanly to inverse Amihud illiquidity when `oi_df` is absent.
    """
    if prices_df is None or prices_df.empty:
        empty_idx = _normalize_index_utc(prices_df.index) if prices_df is not None else pd.DatetimeIndex([])
        empty_cols = prices_df.columns if prices_df is not None else pd.Index([])
        return {
            name: pd.DataFrame(np.nan, index=empty_idx, columns=empty_cols, dtype=float)
            for name in FACTOR_NAMES
        }

    idx = _normalize_index_utc(prices_df.index)
    cols = pd.Index(prices_df.columns)
    px = prices_df.copy()
    px.index = idx
    px = px.apply(pd.to_numeric, errors="coerce").astype(float)

    bpd = _infer_bars_per_day_causal(idx, explicit=bars_per_day)
    bars_per_year = bpd * DAYS_PER_YEAR

    alive = px.notna() & np.isfinite(px) & (px > 0.0)
    px_alive = px.where(alive)
    ret = px_alive.pct_change(fill_method=None)

    nan_panel = pd.DataFrame(np.nan, index=idx, columns=cols, dtype=float)

    # ------------------------------------------------------------------
    # Factor 1: carry_yield (lagged trailing annualized funding carry)
    # Positive funding -> longs pay, shorts receive -> raw_carry = -funding_ann.
    # ------------------------------------------------------------------
    if funding_df is None:
        f_carry = nan_panel.copy()
    else:
        fund = _align_wide_causal(funding_df, idx, cols, ffill=False)
        if int(carry_lag_bars) > 0:
            fund = fund.shift(int(carry_lag_bars))
        carry_bars = max(1, int(round(carry_window_days * bpd)))
        min_c = max(1, min(carry_bars, max(1, carry_bars // 2)))
        trail_fund = fund.rolling(carry_bars, min_periods=min_c).mean()
        raw_carry = (-trail_fund * bars_per_year).where(alive)
        f_carry = _standardize_panel_causal(raw_carry, winsor_q=winsor_q, z_clip=z_clip, min_assets=min_assets)

    # ------------------------------------------------------------------
    # Factor 2: skip_momentum (30d return skipping most recent 1d, vol-scaled)
    # ------------------------------------------------------------------
    mom_bars = max(2, int(round(mom_window_days * bpd)))
    skip_bars = max(0, min(mom_bars - 1, int(round(mom_skip_days * bpd))))
    p_near = px_alive.shift(skip_bars)
    p_far = px_alive.shift(mom_bars)
    skip_ret = (p_near / p_far - 1.0).where(alive & p_near.notna() & p_far.notna() & (p_far > 0.0))
    min_mv = max(2, min(mom_bars, max(5, mom_bars // 3)))
    mom_vol_bar = ret.rolling(mom_bars, min_periods=min_mv).std(ddof=1)
    horizon_vol = (mom_vol_bar * math.sqrt(float(max(1, mom_bars - skip_bars)))).clip(lower=1e-4)
    raw_mom = (skip_ret / horizon_vol).where(alive & skip_ret.notna() & mom_vol_bar.notna())
    f_mom = _standardize_panel_causal(raw_mom, winsor_q=winsor_q, z_clip=z_clip, min_assets=min_assets)

    # ------------------------------------------------------------------
    # Factor 3: low_vol_bab (inverse realized volatility + shrunk low-beta BAB)
    # ------------------------------------------------------------------
    vol_bars = max(3, int(round(vol_window_days * bpd)))
    min_vv = max(3, min(vol_bars, max(5, vol_bars // 3)))
    rvol_ann = ret.rolling(vol_bars, min_periods=min_vv).std(ddof=1) * math.sqrt(bars_per_year)
    raw_lv = (-np.log(rvol_ann.clip(lower=1e-4))).where(alive & rvol_ann.notna())
    z_lv = _standardize_panel_causal(raw_lv, winsor_q=winsor_q, z_clip=z_clip, min_assets=min_assets)

    beta_bars = max(5, int(round(beta_window_days * bpd)))
    beta_min_p = max(3, min(beta_bars, int(beta_min_periods)))
    raw_betas = compute_causal_btc_betas(
        px_alive,
        btc_col=btc_col,
        window_bars=beta_bars,
        min_periods=beta_min_p,
        beta_clip=4.0,
        default_beta=None,
    )
    # Frazzini-Pedersen Vasicek shrinkage toward 1.0; negate so low beta scores high.
    shrunk_beta = 0.6 * raw_betas.clip(lower=-1.0, upper=4.0) + 0.4 * 1.0
    raw_bab = (-shrunk_beta).where(alive & raw_betas.notna())
    z_bab = _standardize_panel_causal(raw_bab, winsor_q=winsor_q, z_clip=z_clip, min_assets=min_assets)

    both_lv = z_lv.notna() & z_bab.notna()
    combined_lv = pd.DataFrame(np.nan, index=idx, columns=cols, dtype=float)
    combined_lv = combined_lv.where(~both_lv, 0.5 * z_lv + 0.5 * z_bab)
    only_lv = z_lv.notna() & z_bab.isna()
    combined_lv = combined_lv.where(~only_lv, z_lv)
    only_bab = z_lv.isna() & z_bab.notna()
    combined_lv = combined_lv.where(~only_bab, z_bab)
    f_low_vol_bab = _standardize_panel_causal(
        combined_lv.where(alive), winsor_q=winsor_q, z_clip=z_clip, min_assets=min_assets
    )

    # ------------------------------------------------------------------
    # Factor 4: liquidity_efficiency (Volume/OI efficiency & Amihud resilience)
    # ------------------------------------------------------------------
    liq_bars = max(2, int(round(liq_window_days * bpd)))
    min_l = max(1, min(liq_bars, max(3, liq_bars // 3)))
    vol_df = _align_wide_causal(volumes_df, idx, cols, ffill=False)
    vol_pos = vol_df.where(alive & vol_df.notna() & np.isfinite(vol_df) & (vol_df > 0.0))

    amihud_bar = (ret.abs() / (vol_pos + 1e-12)).where(alive & ret.notna() & vol_pos.notna())
    amihud_trail = amihud_bar.rolling(liq_bars, min_periods=min_l).mean()
    raw_amihud = (-np.log(amihud_trail.clip(lower=1e-15))).where(alive & amihud_trail.notna())
    z_amihud = _standardize_panel_causal(raw_amihud, winsor_q=winsor_q, z_clip=z_clip, min_assets=min_assets)

    if oi_df is None:
        f_liq = z_amihud
    else:
        oi_aligned = _align_wide_causal(oi_df, idx, cols, ffill=False)
        oi_pos = oi_aligned.where(alive & oi_aligned.notna() & np.isfinite(oi_aligned) & (oi_aligned > 0.0))
        v_mean = vol_pos.rolling(liq_bars, min_periods=min_l).mean()
        oi_mean = oi_pos.rolling(liq_bars, min_periods=min_l).mean()
        vtoi = (v_mean / oi_mean).where(alive & v_mean.notna() & oi_mean.notna() & (oi_mean > 0.0))
        raw_vtoi = np.log(vtoi.clip(lower=1e-9)).where(vtoi.notna())
        z_vtoi = _standardize_panel_causal(raw_vtoi, winsor_q=winsor_q, z_clip=z_clip, min_assets=min_assets)

        both_liq = z_amihud.notna() & z_vtoi.notna()
        combined_liq = pd.DataFrame(np.nan, index=idx, columns=cols, dtype=float)
        combined_liq = combined_liq.where(~both_liq, 0.5 * z_vtoi + 0.5 * z_amihud)
        only_am = z_amihud.notna() & z_vtoi.isna()
        combined_liq = combined_liq.where(~only_am, z_amihud)
        only_vt = z_amihud.isna() & z_vtoi.notna()
        combined_liq = combined_liq.where(~only_vt, z_vtoi)
        f_liq = _standardize_panel_causal(
            combined_liq.where(alive), winsor_q=winsor_q, z_clip=z_clip, min_assets=min_assets
        )

    # ------------------------------------------------------------------
    # Factor 5: protocol_value (annualized protocol fees/revenue / FDV)
    # Gracefully returns all-NaN when fundamentals_df is None.
    # ------------------------------------------------------------------
    if fundamentals_df is None:
        f_value = nan_panel.copy()
    else:
        fee_yield = _extract_fundamentals_yield(fundamentals_df, idx, cols)
        raw_val = np.log1p(fee_yield.clip(lower=0.0)).where(alive & fee_yield.notna() & np.isfinite(fee_yield))
        f_value = _standardize_panel_causal(raw_val, winsor_q=winsor_q, z_clip=z_clip, min_assets=min_assets)

    # ------------------------------------------------------------------
    # Factor 6: net_supply_yield (negative token emission / unlock dilution rate)
    # Gracefully returns all-NaN when emissions_df is None.
    # ------------------------------------------------------------------
    if emissions_df is None:
        f_supply = nan_panel.copy()
    else:
        dilution = _extract_emissions_dilution(emissions_df, idx, cols)
        raw_sup = (-np.sign(dilution) * np.log1p(dilution.abs())).where(
            alive & dilution.notna() & np.isfinite(dilution)
        )
        f_supply = _standardize_panel_causal(raw_sup, winsor_q=winsor_q, z_clip=z_clip, min_assets=min_assets)

    return {
        "carry_yield": f_carry,
        "skip_momentum": f_mom,
        "low_vol_bab": f_low_vol_bab,
        "liquidity_efficiency": f_liq,
        "protocol_value": f_value,
        "net_supply_yield": f_supply,
    }


# ---------------------------------------------------------------------------
# 2. Fama-MacBeth Cross-Sectional Factor Attribution & Newey-West HAC
# ---------------------------------------------------------------------------


def run_fama_macbeth_attribution(
    factor_dict: Mapping[str, pd.DataFrame],
    forward_returns_df: pd.DataFrame,
    nw_lags: int = 5,
    *,
    rolling_ic_window: int = 20,
    bars_per_day: Optional[float] = None,
) -> Dict[str, Any]:
    """Run Fama-MacBeth (1973) cross-sectional regressions with Newey-West HAC inference.

    At each bar `t`:
      1. Regresses realized forward returns `forward_returns_df.loc[t]` on an intercept plus
         all active factors in `factor_dict` having finite cross-sectional variance at bar `t`.
      2. Computes univariate cross-sectional Spearman rank IC per factor.
    Aggregates over time to produce per-factor mean premium, annualized Sharpe, Newey-West
    HAC t-statistic & p-value, mean Spearman IC, ICIR, annualized ICIR, IC hit rate, and
    rolling IC summary. Output is strictly RFC-8259 JSON-safe.
    """
    if nw_lags < 0:
        raise ValueError(f"nw_lags must be >= 0, got {nw_lags}")

    factor_names = list(factor_dict.keys())
    if forward_returns_df is None or forward_returns_df.empty or not factor_names:
        empty_factors = {
            name: {
                "available": False,
                "n_periods": 0,
                "mean_premium": 0.0,
                "annualized_premium": 0.0,
                "premium_std": 0.0,
                "sharpe": 0.0,
                "nw_se": 0.0,
                "nw_t_stat": 0.0,
                "nw_p_value": 1.0,
                "mean_ic": 0.0,
                "ic_std": 0.0,
                "icir": 0.0,
                "annualized_icir": 0.0,
                "ic_hit_rate": 0.0,
                "n_ic_periods": 0,
                "rolling_ic_last": None,
                "rolling_ic_mean": None,
            }
            for name in factor_names
        }
        return _json_safe(
            {
                "factors": empty_factors,
                "intercept": {"mean_alpha": 0.0, "nw_se": 0.0, "nw_t_stat": 0.0, "nw_p_value": 1.0, "n_periods": 0},
                "mean_r2": 0.0,
                "n_periods": 0,
                "nw_lags": int(nw_lags),
                "periods_per_year": DAYS_PER_YEAR,
                "rolling_ic_window": int(rolling_ic_window),
            }
        )

    idx = _normalize_index_utc(forward_returns_df.index)
    cols = pd.Index(forward_returns_df.columns)
    fwd = forward_returns_df.copy()
    fwd.index = idx
    fwd_arr = fwd.apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float)

    bpd = _infer_bars_per_day_causal(idx, explicit=bars_per_day)
    periods_per_year = bpd * DAYS_PER_YEAR
    sqrt_ppy = math.sqrt(periods_per_year)

    n_rows, n_cols = fwd_arr.shape
    f_arrays: Dict[str, np.ndarray] = {}
    for name in factor_names:
        f_df = factor_dict[name]
        if f_df is None or f_df.empty:
            f_arrays[name] = np.full((n_rows, n_cols), np.nan, dtype=float)
        else:
            aligned = _align_wide_causal(f_df, idx, cols, ffill=False)
            f_arrays[name] = aligned.to_numpy(dtype=float)

    premia: Dict[str, List[float]] = {name: [] for name in factor_names}
    ic_series: Dict[str, List[float]] = {name: [] for name in factor_names}
    alphas: List[float] = []
    r2_list: List[float] = []

    for t in range(n_rows):
        y_row = fwd_arr[t]
        y_finite = np.isfinite(y_row)
        if int(np.sum(y_finite)) < 3:
            continue

        # Univariate Spearman rank IC per factor independently.
        active_names: List[str] = []
        for name in factor_names:
            x_row = f_arrays[name][t]
            ok_pair = y_finite & np.isfinite(x_row)
            if int(np.sum(ok_pair)) >= 3:
                xv = x_row[ok_pair]
                if float(np.ptp(xv)) > _EPS:
                    active_names.append(name)
                    ic = _spearman_corr(xv, y_row[ok_pair])
                    if math.isfinite(ic):
                        ic_series[name].append(ic)

        if not active_names:
            continue

        # Joint cross-sectional OLS on active factors.
        # Drop any active factor that would cause intersection to drop below k+2 observations,
        # preserving determinism by keeping factors with highest coverage first if partial missingness.
        joint_ok = y_finite.copy()
        for name in active_names:
            joint_ok &= np.isfinite(f_arrays[name][t])

        if int(np.sum(joint_ok)) < len(active_names) + 2:
            # Greedily keep factors with best non-NaN coverage on this bar.
            ranked = sorted(
                active_names,
                key=lambda nm: (-int(np.sum(y_finite & np.isfinite(f_arrays[nm][t]))), nm),
            )
            chosen: List[str] = []
            cur_ok = y_finite.copy()
            for nm in ranked:
                cand_ok = cur_ok & np.isfinite(f_arrays[nm][t])
                if int(np.sum(cand_ok)) >= len(chosen) + 3:
                    chosen.append(nm)
                    cur_ok = cand_ok
            active_names = chosen
            joint_ok = cur_ok

        if not active_names:
            continue

        # Re-verify each selected factor still has non-zero variance on joint_ok.
        valid_names = [nm for nm in active_names if float(np.ptp(f_arrays[nm][t][joint_ok])) > _EPS]
        n_obs = int(np.sum(joint_ok))
        if not valid_names or n_obs < len(valid_names) + 2:
            continue

        y_sub = y_row[joint_ok]
        X_cols = [np.ones(n_obs, dtype=float)] + [f_arrays[nm][t][joint_ok] for nm in valid_names]
        X_mat = np.column_stack(X_cols)

        # Check conditioning via rank so collinear factors never blow up slopes.
        beta_hat, _, rank, _ = np.linalg.lstsq(X_mat, y_sub, rcond=1e-10)
        if rank < X_mat.shape[1] or not np.all(np.isfinite(beta_hat)):
            continue

        alphas.append(float(beta_hat[0]))
        for idx_k, nm in enumerate(valid_names):
            premia[nm].append(float(beta_hat[idx_k + 1]))

        resid = y_sub - X_mat @ beta_hat
        ss_res = float(np.dot(resid, resid))
        y_centered = y_sub - float(np.mean(y_sub))
        ss_tot = float(np.dot(y_centered, y_centered))
        if ss_tot > 1e-18:
            r2_list.append(max(-1.0, min(1.0, 1.0 - ss_res / ss_tot)))

    factor_stats: Dict[str, Dict[str, Any]] = {}
    roll_w = max(2, int(rolling_ic_window))

    for name in factor_names:
        lam = np.asarray(premia[name], dtype=float)
        n_p = int(lam.size)
        ic_arr = np.asarray(ic_series[name], dtype=float)
        n_ic = int(ic_arr.size)

        if n_p >= 2:
            mu_l, nw_se, nw_t, nw_p = _newey_west_mean_stats(lam, nw_lags=nw_lags)
            sd_l = float(np.std(lam, ddof=1))
            sharpe_l = (mu_l / sd_l) * sqrt_ppy if sd_l > 1e-15 else 0.0
            available = True
        elif n_p == 1:
            mu_l, nw_se, nw_t, nw_p = float(lam[0]), 0.0, 0.0, 1.0
            sd_l, sharpe_l = 0.0, 0.0
            available = True
        else:
            mu_l, nw_se, nw_t, nw_p, sd_l, sharpe_l = 0.0, 0.0, 0.0, 1.0, 0.0, 0.0
            available = False

        if n_ic >= 2:
            mean_ic = float(np.mean(ic_arr))
            ic_std = float(np.std(ic_arr, ddof=1))
            icir = (mean_ic / ic_std) if ic_std > 1e-15 else 0.0
            ann_icir = icir * sqrt_ppy
            ic_hit = float(np.mean(ic_arr > 0.0))
            if n_ic >= roll_w:
                ic_s = pd.Series(ic_arr)
                r_ic = ic_s.rolling(roll_w, min_periods=roll_w).mean().dropna()
                roll_last = float(r_ic.iloc[-1]) if not r_ic.empty else None
                roll_mean = float(r_ic.mean()) if not r_ic.empty else None
            else:
                roll_last = mean_ic
                roll_mean = mean_ic
        elif n_ic == 1:
            mean_ic, ic_std, icir, ann_icir = float(ic_arr[0]), 0.0, 0.0, 0.0
            ic_hit = 1.0 if ic_arr[0] > 0.0 else 0.0
            roll_last, roll_mean = mean_ic, mean_ic
        else:
            mean_ic, ic_std, icir, ann_icir, ic_hit = 0.0, 0.0, 0.0, 0.0, 0.0
            roll_last, roll_mean = None, None

        factor_stats[name] = {
            "available": available,
            "n_periods": n_p,
            "mean_premium": _jfloat(mu_l, 8),
            "annualized_premium": _jfloat(mu_l * periods_per_year, 6),
            "premium_std": _jfloat(sd_l, 8),
            "sharpe": _jfloat(sharpe_l, 4),
            "nw_se": _jfloat(nw_se, 8),
            "nw_t_stat": _jfloat(nw_t, 4),
            "nw_p_value": _jfloat(nw_p, 6),
            "mean_ic": _jfloat(mean_ic, 6),
            "ic_std": _jfloat(ic_std, 6),
            "icir": _jfloat(icir, 4),
            "annualized_icir": _jfloat(ann_icir, 4),
            "ic_hit_rate": _jfloat(ic_hit, 6),
            "n_ic_periods": n_ic,
            "rolling_ic_last": _jfloat(roll_last, 6),
            "rolling_ic_mean": _jfloat(roll_mean, 6),
        }

    alpha_arr = np.asarray(alphas, dtype=float)
    a_mu, a_se, a_t, a_p = _newey_west_mean_stats(alpha_arr, nw_lags=nw_lags)
    mean_r2 = float(np.mean(r2_list)) if r2_list else 0.0

    return _json_safe(
        {
            "factors": factor_stats,
            "intercept": {
                "mean_alpha": _jfloat(a_mu, 8),
                "nw_se": _jfloat(a_se, 8),
                "nw_t_stat": _jfloat(a_t, 4),
                "nw_p_value": _jfloat(a_p, 6),
                "n_periods": int(alpha_arr.size),
            },
            "mean_r2": _jfloat(mean_r2, 6),
            "n_periods": int(alpha_arr.size),
            "nw_lags": int(nw_lags),
            "periods_per_year": _jfloat(periods_per_year, 2),
            "rolling_ic_window": int(roll_w),
        }
    )


# ---------------------------------------------------------------------------
# 3. Exact Constrained Projection & Turnover-Smoothed Portfolio Optimizer
# ---------------------------------------------------------------------------


def _build_neutrality_basis(
    n_assets: int,
    betas: Optional[np.ndarray],
) -> np.ndarray:
    """Build orthonormal basis Q (M x r, r in {1, 2}) spanning [1_M] and optional [betas]."""
    q0 = np.full(n_assets, 1.0 / math.sqrt(float(n_assets)), dtype=float)
    if betas is None:
        return q0[:, None]
    b = np.asarray(betas, dtype=float)
    b_perp = b - float(np.dot(q0, b)) * q0
    norm_perp = float(np.linalg.norm(b_perp))
    scale = float(np.linalg.norm(b)) + 1.0
    if norm_perp <= 1e-10 * scale:
        # Beta vector is collinear with ones (e.g., all betas == 1.0): rank 1 constraint.
        return q0[:, None]
    q1 = b_perp / norm_perp
    # Re-orthogonalize once (modified Gram-Schmidt) for machine-epsilon precision.
    q1 = q1 - float(np.dot(q0, q1)) * q0
    n1 = float(np.linalg.norm(q1))
    if n1 <= 1e-10:
        return q0[:, None]
    q1 /= n1
    return np.column_stack([q0, q1])


def _project_feasible_weights(
    w_init: np.ndarray,
    Q: np.ndarray,
    max_coin: float,
    max_gross: float,
    *,
    max_iter: int = 200,
) -> np.ndarray:
    """Exact Dykstra projection onto {Q^T w = 0, |w_i| <= max_coin, ||w||_1 <= max_gross}.

    Guarantees exact linear neutrality (|Q^T w| < 1e-13), box cap, and gross cap on every call.
    """
    m = int(w_init.size)
    if m < 2 or max_coin <= 0.0 or max_gross <= 0.0:
        return np.zeros(m, dtype=float)
    if Q.shape[1] >= m:
        return np.zeros(m, dtype=float)

    w = np.asarray(w_init, dtype=float).copy()
    p_box = np.zeros(m, dtype=float)
    p_sub = np.zeros(m, dtype=float)

    for _ in range(max_iter):
        # Projection onto box [-max_coin, +max_coin].
        y = w + p_box
        w_box = np.clip(y, -max_coin, max_coin)
        p_box = y - w_box

        # Projection onto linear nullspace {Q^T w = 0}.
        z = w_box + p_sub
        w_next = z - Q @ (Q.T @ z)
        p_sub = z - w_next

        # Check simultaneous feasibility convergence.
        box_viol = float(np.max(np.abs(w_next))) - max_coin
        sub_viol = float(np.max(np.abs(Q.T @ w_next)))
        step_diff = float(np.max(np.abs(w_next - w)))
        w = w_next
        if box_viol <= 1e-13 and sub_viol <= 1e-13 and step_diff <= 1e-13:
            break

    # Final exact subspace polish (two passes for full float64 orthogonality).
    w = w - Q @ (Q.T @ w)
    w = w - Q @ (Q.T @ w)

    # Radial scalar clamp preserves Q^T (lambda * w) == 0 identically while enforcing hard caps!
    max_abs = float(np.max(np.abs(w)))
    gross = float(np.sum(np.abs(w)))
    if max_abs <= _EPS or gross <= _EPS:
        return np.zeros(m, dtype=float)

    scale = 1.0
    if max_abs > max_coin:
        scale = min(scale, (max_coin * _CAP_GUARD) / max_abs)
    if gross * scale > max_gross:
        scale = min(scale, (max_gross * _CAP_GUARD) / gross)
    if scale < 1.0:
        w = w * scale

    return w


def generate_multifactor_weights_causal(
    factor_dict: Mapping[str, pd.DataFrame],
    factor_weights: Optional[Mapping[str, float]] = None,
    prices_df: Optional[pd.DataFrame] = None,
    max_coin: float = 0.05,
    max_gross: float = 2.0,
    beta_neutral: bool = True,
    btc_col: str = "BTC",
    min_trade_delta: float = 0.004,
    *,
    beta_window_days: int = 60,
    beta_min_periods: int = 10,
    beta_clip: float = 3.0,
    bars_per_day: Optional[float] = None,
) -> pd.DataFrame:
    """Produce strictly causal, dollar-neutral, beta-neutral, cap-projected, turnover-smoothed weights.

    Every bar `t` enforces:
      - Exact dollar neutrality:  |sum_i w[t, i]| < 1e-12
      - Optional BTC beta neutrality (when `beta_neutral=True` and `prices_df` contains `btc_col`):
                                  |sum_i beta[t, i] * w[t, i]| < 1e-11
      - Per-coin cap:             max_i |w[t, i]| <= max_coin
      - Gross leverage cap:       sum_i |w[t, i]| <= max_gross
      - L1 turnover-band smoothing (`min_trade_delta`) preserving all constraints exactly.
    """
    if max_coin <= 0.0:
        raise ValueError(f"max_coin must be > 0, got {max_coin}")
    if max_gross <= 0.0:
        raise ValueError(f"max_gross must be > 0, got {max_gross}")
    if min_trade_delta < 0.0:
        raise ValueError(f"min_trade_delta must be >= 0, got {min_trade_delta}")

    if not factor_dict:
        if prices_df is not None:
            return pd.DataFrame(0.0, index=_normalize_index_utc(prices_df.index), columns=prices_df.columns, dtype=float)
        return pd.DataFrame(dtype=float)

    # Determine canonical index and columns from prices_df (if provided) or first non-empty factor.
    if prices_df is not None:
        idx = _normalize_index_utc(prices_df.index)
        cols = pd.Index(prices_df.columns)
    else:
        first_df = next((df for df in factor_dict.values() if df is not None and not df.empty), None)
        if first_df is None:
            return pd.DataFrame(dtype=float)
        idx = _normalize_index_utc(first_df.index)
        cols = pd.Index(first_df.columns)

    n_rows, n_cols = len(idx), len(cols)
    if n_rows == 0 or n_cols == 0:
        return pd.DataFrame(0.0, index=idx, columns=cols, dtype=float)

    # Resolve factor weights.
    factor_names = list(factor_dict.keys())
    if factor_weights is None:
        fw = {name: 1.0 / float(len(factor_names)) for name in factor_names}
    else:
        unknown = set(factor_weights.keys()) - set(factor_names)
        if unknown:
            raise ValueError(f"Unknown factor name(s) in factor_weights: {sorted(unknown)}")
        fw = {}
        for name in factor_names:
            val = float(factor_weights.get(name, 0.0))
            if not math.isfinite(val):
                raise ValueError(f"Non-finite factor weight for {name!r}: {val!r}")
            fw[name] = val

    # Align factor panels strictly without bfill.
    aligned_factors: List[Tuple[float, np.ndarray]] = []
    for name in factor_names:
        w_k = fw.get(name, 0.0)
        if abs(w_k) <= _EPS:
            continue
        f_df = factor_dict[name]
        if f_df is None or f_df.empty:
            continue
        arr = _align_wide_causal(f_df, idx, cols, ffill=False).to_numpy(dtype=float)
        aligned_factors.append((w_k, arr))

    if not aligned_factors:
        return pd.DataFrame(0.0, index=idx, columns=cols, dtype=float)

    # Alive mask and causal BTC betas from prices_df (when supplied).
    use_beta = False
    betas_arr: Optional[np.ndarray] = None
    if prices_df is not None:
        px = prices_df.copy()
        px.index = idx
        px = px.reindex(columns=cols).apply(pd.to_numeric, errors="coerce")
        alive_arr = (px.notna() & np.isfinite(px) & (px > 0.0)).to_numpy(dtype=bool)
        if beta_neutral and btc_col in cols:
            bpd = _infer_bars_per_day_causal(idx, explicit=bars_per_day)
            beta_bars = max(5, int(round(beta_window_days * bpd)))
            beta_min_p = max(2, min(beta_bars, int(beta_min_periods)))
            betas_df = compute_causal_btc_betas(
                px,
                btc_col=btc_col,
                window_bars=beta_bars,
                min_periods=beta_min_p,
                beta_clip=beta_clip,
                default_beta=1.0,
            )
            betas_arr = betas_df.to_numpy(dtype=float)
            use_beta = True
    else:
        alive_arr = np.ones((n_rows, n_cols), dtype=bool)

    weights_out = np.zeros((n_rows, n_cols), dtype=float)
    w_prev = np.zeros(n_cols, dtype=float)

    for t in range(n_rows):
        # Compute weighted composite score across AVAILABLE finite factors per coin.
        num = np.zeros(n_cols, dtype=float)
        den = np.zeros(n_cols, dtype=float)
        for w_k, f_arr in aligned_factors:
            row_f = f_arr[t]
            ok = np.isfinite(row_f) & alive_arr[t]
            num[ok] += w_k * row_f[ok]
            den[ok] += abs(w_k)

        elig = (den > _EPS) & alive_arr[t]
        if use_beta and betas_arr is not None:
            elig &= np.isfinite(betas_arr[t])

        elig_idx = np.flatnonzero(elig)
        m = int(elig_idx.size)
        if m < 2:
            w_cur = np.zeros(n_cols, dtype=float)
            weights_out[t] = w_cur
            w_prev = w_cur
            continue

        scores = num[elig_idx] / den[elig_idx]
        scores = scores - float(np.mean(scores))
        sd_s = float(np.std(scores, ddof=1)) if m > 1 else 0.0
        if not math.isfinite(sd_s) or sd_s <= _EPS:
            w_cur = np.zeros(n_cols, dtype=float)
            weights_out[t] = w_cur
            w_prev = w_cur
            continue
        scores = scores / sd_s

        b_sub = betas_arr[t, elig_idx] if (use_beta and betas_arr is not None) else None
        Q = _build_neutrality_basis(m, b_sub)
        if Q.shape[1] >= m:
            w_cur = np.zeros(n_cols, dtype=float)
            weights_out[t] = w_cur
            w_prev = w_cur
            continue

        # Project raw score into nullspace and scale toward target gross before Dykstra cap solve.
        v_null = scores - Q @ (Q.T @ scores)
        v_gross = float(np.sum(np.abs(v_null)))
        if v_gross <= _EPS:
            w_cur = np.zeros(n_cols, dtype=float)
            weights_out[t] = w_cur
            w_prev = w_cur
            continue

        w_scaled = v_null * (max_gross / v_gross)
        w_star_sub = _project_feasible_weights(w_scaled, Q, max_coin=max_coin, max_gross=max_gross)

        if float(np.sum(np.abs(w_star_sub))) <= _EPS:
            w_cur = np.zeros(n_cols, dtype=float)
            weights_out[t] = w_cur
            w_prev = w_cur
            continue

        # Neutrality-preserving L1 turnover-band smoothing.
        if min_trade_delta > 0.0 and float(np.sum(np.abs(w_prev))) > _EPS:
            w_prev_sub = w_prev[elig_idx]
            inelig_held = float(np.sum(np.abs(w_prev))) - float(np.sum(np.abs(w_prev_sub)))

            # Fast exact freeze if previous portfolio is already feasible in current P_t
            # and every coin's desired move is strictly inside the no-trade deadband.
            prev_feasible = (
                inelig_held <= _EPS
                and float(np.max(np.abs(w_prev_sub))) <= max_coin + 1e-12
                and float(np.sum(np.abs(w_prev_sub))) <= max_gross + 1e-12
                and float(np.max(np.abs(Q.T @ w_prev_sub))) <= 1e-11
            )
            diff = w_star_sub - w_prev_sub
            if prev_feasible and float(np.max(np.abs(diff))) < min_trade_delta:
                w_final_sub = w_prev_sub.copy()
            else:
                # L1-proximal deadband step toward w_star_sub, then minimum-norm repair into P_t.
                step = np.sign(diff) * np.maximum(0.0, np.abs(diff) - min_trade_delta)
                w_cand = w_prev_sub + step
                w_smooth_sub = _project_feasible_weights(w_cand, Q, max_coin=max_coin, max_gross=max_gross)

                to_smooth = float(np.sum(np.abs(w_smooth_sub - w_prev_sub)))
                to_direct = float(np.sum(np.abs(w_star_sub - w_prev_sub)))
                w_final_sub = w_smooth_sub if to_smooth <= to_direct + 1e-12 else w_star_sub
        else:
            w_final_sub = w_star_sub

        w_cur = np.zeros(n_cols, dtype=float)
        w_cur[elig_idx] = w_final_sub
        weights_out[t] = w_cur
        w_prev = w_cur

    return pd.DataFrame(weights_out, index=idx, columns=cols, dtype=float)


# ---------------------------------------------------------------------------
# 4. Deterministic Lagged Multi-Factor Portfolio Simulator
# ---------------------------------------------------------------------------


def _purged_walk_forward_summary(
    net_returns: np.ndarray,
    bars_per_year: float,
    n_folds: int = 4,
    embargo_bars: int = 5,
) -> Dict[str, Any]:
    """Chronological purged walk-forward stability diagnostics (GROUND_TRUTH.md §6.3)."""
    n = int(net_returns.size)
    k = max(2, int(n_folds))
    embargo = max(0, int(embargo_bars))
    if n < k * 5:
        return {
            "n_folds": 0,
            "embargo_bars": embargo,
            "positive_fold_fraction": 0.0,
            "folds": [],
        }

    fold_len = n // k
    sqrt_bpy = math.sqrt(bars_per_year)
    folds_out: List[Dict[str, Any]] = []
    pos_count = 0

    for f_i in range(k):
        start = f_i * fold_len + (embargo if f_i > 0 else 0)
        end = (f_i + 1) * fold_len if f_i < k - 1 else n
        if end - start < 3:
            continue
        r = net_returns[start:end]
        mu = float(np.mean(r))
        sd = float(np.std(r, ddof=1))
        sr = (mu / sd) * sqrt_bpy if sd > 1e-15 else 0.0
        eq = np.cumprod(1.0 + np.clip(r, -0.999999, None))
        peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
        dd = float(np.max(1.0 - eq / np.maximum(peak, 1e-12))) if eq.size else 0.0
        tot = float(eq[-1] - 1.0) if eq.size else 0.0
        if sr > 0.0:
            pos_count += 1
        folds_out.append(
            {
                "fold": f_i + 1,
                "start_bar": int(start),
                "end_bar": int(end),
                "n_bars": int(end - start),
                "sharpe": _jfloat(sr, 4),
                "total_return": _jfloat(tot, 6),
                "max_drawdown": _jfloat(dd, 6),
            }
        )

    pos_frac = float(pos_count) / float(len(folds_out)) if folds_out else 0.0
    return {
        "n_folds": len(folds_out),
        "embargo_bars": embargo,
        "positive_fold_fraction": _jfloat(pos_frac, 4),
        "folds": folds_out,
    }


def simulate_multifactor_portfolio(
    prices_df: pd.DataFrame,
    volumes_df: pd.DataFrame,
    funding_df: Optional[pd.DataFrame] = None,
    oi_df: Optional[pd.DataFrame] = None,
    fundamentals_df: Optional[Union[pd.DataFrame, Mapping[str, pd.DataFrame]]] = None,
    emissions_df: Optional[Union[pd.DataFrame, Mapping[str, pd.DataFrame]]] = None,
    config: Optional[Union[CryptoFactorConfig, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Deterministic lagged multi-factor backtester (`weights(t)` executed on bar `t+1`).

    Charges Hyperliquid perp fees (`4.5 bp` taker / `1.5 bp` maker), causal trailing-volume
    tiered slippage (`2.0 bp` top-10 / `6.0 bp` alts), hourly/daily funding (`-held * funding`),
    and delisting forced-close penalties (`100 bp`). Returns net/gross Sharpe, Sortino, max DD,
    Calmar, PSR, firm-wide DSR, turnover & exposure checks, Fama-MacBeth attribution table,
    purged walk-forward summary, and per-bar records — strictly RFC-8259 JSON-safe.
    """
    cfg = _coerce_config(config)
    if cfg.signal_lag < 0:
        raise ValueError(f"signal_lag must be >= 0, got {cfg.signal_lag}")
    if cfg.cost_mult < 0.0:
        raise ValueError(f"cost_mult must be >= 0, got {cfg.cost_mult}")
    if not (0.0 <= cfg.maker_ratio <= 1.0):
        raise ValueError(f"maker_ratio must be in [0, 1], got {cfg.maker_ratio}")

    if prices_df is None or prices_df.empty:
        return _json_safe(
            {
                "config": asdict(cfg),
                "metrics": {
                    "n_bars": 0,
                    "active_bars": 0,
                    "bars_per_year": DAYS_PER_YEAR,
                    "net_sharpe": 0.0,
                    "gross_sharpe": 0.0,
                    "sortino": 0.0,
                    "max_drawdown": 0.0,
                    "calmar": 0.0,
                    "cagr": 0.0,
                    "total_return": 0.0,
                    "gross_total_return": 0.0,
                    "ann_return": 0.0,
                    "ann_vol": 0.0,
                    "profit_factor": 0.0,
                    "hit_rate": 0.0,
                    "psr": 0.0,
                    "dsr": 0.0,
                    "total_price_pnl": 0.0,
                    "total_funding_pnl": 0.0,
                    "total_cost": 0.0,
                    "total_delist_cost": 0.0,
                },
                "turnover": {
                    "total_turnover": 0.0,
                    "avg_bar_turnover": 0.0,
                    "ann_turnover": 0.0,
                    "avg_gross_exposure": 0.0,
                    "max_gross_exposure": 0.0,
                    "max_abs_net_dollar": 0.0,
                    "max_abs_coin_weight": 0.0,
                    "max_abs_ex_ante_beta": 0.0,
                    "realized_btc_beta": 0.0,
                },
                "factor_attribution": run_fama_macbeth_attribution({}, pd.DataFrame(), nw_lags=cfg.nw_lags),
                "walk_forward": _purged_walk_forward_summary(np.empty(0), DAYS_PER_YEAR),
                "final_weights": {},
                "bar_records": [],
            }
        )

    idx = _normalize_index_utc(prices_df.index)
    cols = pd.Index(prices_df.columns)
    px = prices_df.copy()
    px.index = idx
    px = px.apply(pd.to_numeric, errors="coerce").astype(float)

    vol = _align_wide_causal(volumes_df, idx, cols, ffill=False)
    fund = (
        _align_wide_causal(funding_df, idx, cols, ffill=False)
        if funding_df is not None
        else pd.DataFrame(0.0, index=idx, columns=cols, dtype=float)
    )

    bpd = _infer_bars_per_day_causal(idx, explicit=cfg.bars_per_day)
    bars_per_year = bpd * DAYS_PER_YEAR
    sqrt_bpy = math.sqrt(bars_per_year)

    # 1. Strictly causal 6-factor computation.
    factor_dict = compute_crypto_factors_causal(
        px,
        vol,
        funding_df=funding_df,
        oi_df=oi_df,
        fundamentals_df=fundamentals_df,
        emissions_df=emissions_df,
        btc_col=cfg.btc_col,
        carry_window_days=cfg.carry_window_days,
        carry_lag_bars=cfg.carry_lag_bars,
        mom_window_days=cfg.mom_window_days,
        mom_skip_days=cfg.mom_skip_days,
        vol_window_days=cfg.vol_window_days,
        beta_window_days=cfg.beta_window_days,
        beta_min_periods=cfg.beta_min_periods,
        liq_window_days=cfg.liq_window_days,
        winsor_q=cfg.winsor_q,
        z_clip=cfg.z_clip,
        min_assets=cfg.min_assets,
        bars_per_day=bpd,
    )

    # 2. Strictly causal portfolio target weights.
    target_w = generate_multifactor_weights_causal(
        factor_dict,
        factor_weights=cfg.factor_weights,
        prices_df=px,
        max_coin=cfg.max_coin,
        max_gross=cfg.max_gross,
        beta_neutral=cfg.beta_neutral,
        btc_col=cfg.btc_col,
        min_trade_delta=cfg.min_trade_delta,
        beta_window_days=cfg.beta_window_days,
        beta_min_periods=cfg.beta_min_periods,
        beta_clip=cfg.beta_clip,
        bars_per_day=bpd,
    )

    # 3. Causal BTC betas for ex-ante portfolio beta audit.
    beta_bars = max(5, int(round(cfg.beta_window_days * bpd)))
    beta_min_p = max(2, min(beta_bars, int(cfg.beta_min_periods)))
    betas_df = (
        compute_causal_btc_betas(
            px,
            btc_col=cfg.btc_col,
            window_bars=beta_bars,
            min_periods=beta_min_p,
            beta_clip=cfg.beta_clip,
            default_beta=1.0,
        )
        if cfg.btc_col in cols
        else pd.DataFrame(1.0, index=idx, columns=cols, dtype=float)
    )

    # 4. Causal trailing volume rank for tiered slippage (2 bp top-10, 6 bp alts).
    liq_bars = max(1, int(round(cfg.liq_window_days * bpd)))
    trail_vol_prev = vol.rolling(liq_bars, min_periods=1).mean().shift(1)

    alive_arr = (px.notna() & np.isfinite(px) & (px > 0.0)).to_numpy(dtype=bool)
    ret_df = px.where(alive_arr).pct_change(fill_method=None)
    ret_arr = ret_df.to_numpy(dtype=float)
    fund_arr = np.where(np.isfinite(fund.to_numpy(dtype=float)), fund.to_numpy(dtype=float), 0.0)
    target_arr = target_w.to_numpy(dtype=float)
    betas_arr = betas_df.to_numpy(dtype=float)
    tvol_arr = trail_vol_prev.to_numpy(dtype=float)

    n_rows, n_cols = px.shape
    lag = 1 + int(cfg.signal_lag)
    blended_fee_bp = (1.0 - cfg.maker_ratio) * cfg.taker_fee_bp + cfg.maker_ratio * cfg.maker_fee_bp

    price_pnl = np.zeros(n_rows, dtype=float)
    funding_pnl = np.zeros(n_rows, dtype=float)
    trade_cost = np.zeros(n_rows, dtype=float)
    delist_cost = np.zeros(n_rows, dtype=float)
    gross_ret = np.zeros(n_rows, dtype=float)
    net_ret = np.zeros(n_rows, dtype=float)
    turnover = np.zeros(n_rows, dtype=float)
    gross_exp = np.zeros(n_rows, dtype=float)
    net_exp = np.zeros(n_rows, dtype=float)
    ex_ante_beta = np.zeros(n_rows, dtype=float)
    equity = np.ones(n_rows, dtype=float)
    gross_equity = np.ones(n_rows, dtype=float)

    prev_held = np.zeros(n_cols, dtype=float)
    eq_cur = 1.0
    geq_cur = 1.0

    for t in range(n_rows):
        # Lagged execution: held(t) = target_w(t - 1 - signal_lag).
        # Cannot enter a coin already known delisted at bar t-1 close (relevant when signal_lag >= 1).
        if t >= lag:
            desired_held = target_arr[t - lag].copy()
            b_held = betas_arr[t - lag]
            if t >= 1 and cfg.signal_lag > 0:
                already_dead = (~alive_arr[t - 1]) & (np.abs(prev_held) <= _EPS)
                if np.any(already_dead):
                    desired_held = np.where(already_dead, 0.0, desired_held)
        else:
            desired_held = np.zeros(n_cols, dtype=float)
            b_held = np.ones(n_cols, dtype=float)

        # Tiered one-way slippage based strictly on lagged trailing volume <= t-1.
        slip_bp = np.full(n_cols, cfg.slippage_alt_bp, dtype=float)
        if cfg.large_cap_top_n > 0:
            v_row = tvol_arr[t]
            v_ok = np.isfinite(v_row) & (v_row > 0.0)
            if np.any(v_ok):
                ok_idx = np.flatnonzero(v_ok)
                # Deterministic tie-break by column order via mergesort on negative volume.
                order = ok_idx[np.argsort(-v_row[ok_idx], kind="mergesort")]
                top_k = order[: min(int(cfg.large_cap_top_n), order.size)]
                slip_bp[top_k] = cfg.slippage_large_bp

        cost_rate = ((blended_fee_bp + slip_bp) * cfg.cost_mult) * 1e-4

        # Check delisting / missing price on bar t for held positions.
        delist_mask = (np.abs(desired_held) > _EPS) & (~alive_arr[t])
        d_cost = 0.0
        if np.any(delist_mask):
            d_cost = float(np.sum(np.abs(desired_held[delist_mask]))) * (cfg.delist_penalty_bp * cfg.cost_mult) * 1e-4

        # Trade executed at bar t open/transition: change from prev_held to desired_held.
        delta_w = desired_held - prev_held
        bar_to = float(np.sum(np.abs(delta_w)))
        t_cost = float(np.sum(np.abs(delta_w) * cost_rate))

        # Alive positions earn bar t return and pay/receive bar t funding.
        live_held = np.where(alive_arr[t], desired_held, 0.0)
        r_safe = np.where(np.isfinite(ret_arr[t]) & alive_arr[t], ret_arr[t], 0.0)
        p_pnl = float(np.dot(live_held, r_safe))
        f_pnl = -float(np.dot(live_held, fund_arr[t]))  # Long pays positive funding rate.

        g_r = p_pnl + f_pnl
        n_r = g_r - t_cost - d_cost

        eq_cur *= 1.0 + max(n_r, -0.999999)
        geq_cur *= 1.0 + max(g_r, -0.999999)

        price_pnl[t] = p_pnl
        funding_pnl[t] = f_pnl
        trade_cost[t] = t_cost
        delist_cost[t] = d_cost
        gross_ret[t] = g_r
        net_ret[t] = n_r
        turnover[t] = bar_to
        gross_exp[t] = float(np.sum(np.abs(desired_held)))
        net_exp[t] = float(np.sum(desired_held))
        b_safe = np.where(np.isfinite(b_held), b_held, 1.0)
        ex_ante_beta[t] = float(np.dot(desired_held, b_safe))
        equity[t] = eq_cur
        gross_equity[t] = geq_cur

        # After bar t, delisted positions were force-closed to 0.
        prev_held = live_held

    # 5. Summary performance metrics.
    active_mask = gross_exp > _EPS
    active_bars = int(np.sum(active_mask))

    mean_net = float(np.mean(net_ret))
    sd_net = float(np.std(net_ret, ddof=1)) if n_rows > 1 else 0.0
    net_sharpe = (mean_net / sd_net) * sqrt_bpy if sd_net > 1e-15 else 0.0

    mean_gross = float(np.mean(gross_ret))
    sd_gross = float(np.std(gross_ret, ddof=1)) if n_rows > 1 else 0.0
    gross_sharpe = (mean_gross / sd_gross) * sqrt_bpy if sd_gross > 1e-15 else 0.0

    ann_return = mean_net * bars_per_year
    ann_vol = sd_net * sqrt_bpy

    neg_rets = net_ret[net_ret < 0.0]
    downside_dev = math.sqrt(float(np.mean(neg_rets * neg_rets))) * sqrt_bpy if neg_rets.size > 0 else 0.0
    sortino = (ann_return / downside_dev) if downside_dev > 1e-15 else 0.0

    peaks = np.maximum.accumulate(np.concatenate([[1.0], equity]))[1:]
    drawdowns = 1.0 - equity / np.maximum(peaks, 1e-12)
    max_dd = float(np.max(drawdowns)) if drawdowns.size > 0 else 0.0

    total_return = float(equity[-1] - 1.0)
    gross_total_return = float(gross_equity[-1] - 1.0)
    years = float(n_rows) / bars_per_year if bars_per_year > 0.0 else 0.0
    if years > 0.0 and equity[-1] > 0.0:
        log_cagr = math.log(float(equity[-1])) / years
        cagr: Optional[float] = math.expm1(log_cagr) if abs(log_cagr) < 500.0 else None
    else:
        cagr = -1.0 if equity[-1] <= 0.0 else 0.0
    calmar = (cagr / max_dd) if (cagr is not None and max_dd > 1e-12) else 0.0

    pos_sum = float(np.sum(net_ret[net_ret > 0.0]))
    neg_sum = float(np.abs(np.sum(net_ret[net_ret < 0.0])))
    if neg_sum > 1e-15:
        profit_factor: Optional[float] = pos_sum / neg_sum
    elif pos_sum > 1e-15:
        profit_factor = None
    else:
        profit_factor = 0.0

    hit_rate = float(np.mean(net_ret[active_mask] > 0.0)) if active_bars > 0 else 0.0
    psr = _probabilistic_sharpe(net_ret, sr_benchmark=0.0)
    dsr = _deflated_sharpe(
        net_ret,
        bars_per_year=bars_per_year,
        n_trials=cfg.n_trials,
        firm_sr_sd_ann=cfg.firm_sr_sd_ann,
    )

    realized_btc_beta = 0.0
    if cfg.btc_col in ret_df.columns and active_bars >= 2:
        r_b = ret_df[cfg.btc_col].to_numpy(dtype=float)[active_mask]
        r_p = net_ret[active_mask]
        ok_b = np.isfinite(r_b) & np.isfinite(r_p)
        if int(np.sum(ok_b)) >= 2:
            xb = r_b[ok_b] - float(np.mean(r_b[ok_b]))
            var_b = float(np.dot(xb, xb))
            if var_b > 1e-18:
                yp = r_p[ok_b] - float(np.mean(r_p[ok_b]))
                realized_btc_beta = float(np.dot(xb, yp)) / var_b

    # 6. Fama-MacBeth factor attribution (diagnostic on 1-bar forward returns).
    fwd_returns_df = ret_df.shift(-1)
    factor_attribution = run_fama_macbeth_attribution(
        factor_dict,
        fwd_returns_df,
        nw_lags=cfg.nw_lags,
        rolling_ic_window=cfg.rolling_ic_window,
        bars_per_day=bpd,
    )

    # 7. Purged chronological walk-forward diagnostics.
    walk_forward = _purged_walk_forward_summary(
        net_ret,
        bars_per_year=bars_per_year,
        n_folds=cfg.wf_folds,
        embargo_bars=cfg.wf_embargo_bars,
    )

    # 8. Final target weights & per-bar audit records.
    last_w = target_w.iloc[-1]
    final_weights = {
        str(c): _jfloat(float(v), 8)
        for c, v in last_w.items()
        if abs(float(v)) > _EPS
    }

    bar_records: List[Dict[str, Any]] = []
    for t in range(n_rows):
        bar_records.append(
            {
                "timestamp": idx[t].isoformat(),
                "price_pnl": _jfloat(float(price_pnl[t]), 8),
                "funding_pnl": _jfloat(float(funding_pnl[t]), 8),
                "cost": _jfloat(float(trade_cost[t] + delist_cost[t]), 8),
                "gross_ret": _jfloat(float(gross_ret[t]), 8),
                "net_ret": _jfloat(float(net_ret[t]), 8),
                "equity": _jfloat(float(equity[t]), 8),
                "gross": _jfloat(float(gross_exp[t]), 6),
                "net_dollar": _jfloat(float(net_exp[t]), 10),
                "turnover": _jfloat(float(turnover[t]), 6),
                "ex_ante_beta": _jfloat(float(ex_ante_beta[t]), 10),
            }
        )

    return _json_safe(
        {
            "config": asdict(cfg),
            "metrics": {
                "n_bars": int(n_rows),
                "active_bars": active_bars,
                "bars_per_year": _jfloat(bars_per_year, 2),
                "net_sharpe": _jfloat(net_sharpe, 4),
                "gross_sharpe": _jfloat(gross_sharpe, 4),
                "sortino": _jfloat(sortino, 4),
                "max_drawdown": _jfloat(max_dd, 6),
                "calmar": _jfloat(calmar, 4),
                "cagr": _jfloat(cagr, 6),
                "total_return": _jfloat(total_return, 8),
                "gross_total_return": _jfloat(gross_total_return, 8),
                "ann_return": _jfloat(ann_return, 6),
                "ann_vol": _jfloat(ann_vol, 6),
                "profit_factor": _jfloat(profit_factor, 4),
                "hit_rate": _jfloat(hit_rate, 6),
                "psr": _jfloat(psr, 6),
                "dsr": _jfloat(dsr, 6),
                "total_price_pnl": _jfloat(float(np.sum(price_pnl)), 8),
                "total_funding_pnl": _jfloat(float(np.sum(funding_pnl)), 8),
                "total_cost": _jfloat(float(np.sum(trade_cost + delist_cost)), 8),
                "total_delist_cost": _jfloat(float(np.sum(delist_cost)), 8),
            },
            "turnover": {
                "total_turnover": _jfloat(float(np.sum(turnover)), 6),
                "avg_bar_turnover": _jfloat(float(np.mean(turnover)), 6),
                "ann_turnover": _jfloat(float(np.mean(turnover) * bars_per_year), 4),
                "avg_gross_exposure": _jfloat(float(np.mean(gross_exp)), 6),
                "max_gross_exposure": _jfloat(float(np.max(gross_exp)), 6),
                "max_abs_net_dollar": _jfloat(float(np.max(np.abs(net_exp))), 12),
                "max_abs_coin_weight": _jfloat(float(np.max(np.abs(target_arr))), 8),
                "max_abs_ex_ante_beta": _jfloat(float(np.max(np.abs(ex_ante_beta))), 12),
                "realized_btc_beta": _jfloat(realized_btc_beta, 6),
            },
            "factor_attribution": factor_attribution,
            "walk_forward": walk_forward,
            "final_weights": final_weights,
            "bar_records": bar_records,
        }
    )


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   BOCPD Regime + Adaptive Conformal Sizing + Center Book Effective-Rank
#   Crowding Check + O4 Manipulation Veto
# ---------------------------------------------------------------------------

_W33_RISK_REDUCTION_INTENTS = frozenset({
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
    "EMERGENCY_CLOSE",
    "STOP_EXIT",
    "CLOSE",
    "DELEVER",
    "RISK_REDUCTION",
})


def _w33_rat_norm(num: int, den: int) -> Tuple[int, int]:
    if den == 0:
        raise ValueError("Zero denominator in exact rational arithmetic")
    if den < 0:
        num, den = -num, -den
    if num == 0:
        return 0, 1
    g = math.gcd(abs(num), den)
    return num // g, den // g


def _w33_parse_dec_str(raw: str, name: str) -> Tuple[int, int]:
    s = raw.strip()
    if not s:
        raise ValueError(f"{name} cannot be empty")
    if s.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        raise ValueError(f"{name} must be finite, got {raw!r}")
    sign = -1 if s[0] == "-" else 1
    if s[0] in "+-":
        s = s[1:]
    if not s:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    exp = 0
    if "e" in s or "E" in s:
        idx = s.lower().find("e")
        mant, exp_s = s[:idx], s[idx + 1 :]
        try:
            exp = int(exp_s)
        except ValueError as exc:
            raise ValueError(f"{name} has invalid exponent: {raw!r}") from exc
    else:
        mant = s
    if mant.count(".") > 1:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    int_p, frac_p = mant.split(".", 1) if "." in mant else (mant, "")
    digits = int_p + frac_p
    if not digits or not digits.isdigit():
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    scale_exp = exp - len(frac_p)
    num = sign * int(digits)
    if scale_exp >= 0:
        return _w33_rat_norm(num * (10**scale_exp), 1)
    return _w33_rat_norm(num, 10 ** (-scale_exp))


def _w33_parse_rat(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
) -> Tuple[int, int]:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, (int, np.integer)):
        num, den = int(value), 1
    elif hasattr(value, "is_finite") and hasattr(value, "as_integer_ratio"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = value.as_integer_ratio()
    elif isinstance(value, str):
        num, den = _w33_parse_dec_str(value, name)
    elif isinstance(value, (float, np.floating)):
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = _w33_parse_dec_str(repr(fv), name)
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")
    num, den = _w33_rat_norm(num, den)
    if not allow_negative and num < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if not allow_zero and num == 0:
        raise ValueError(f"{name} must be non-zero, got {value!r}")
    return num, den


def _w33_rat_mul(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[0], a[1] * b[1])


def _w33_rat_div(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[1], a[1] * b[0])


def _w33_rat_cmp(a: Tuple[int, int], b: Tuple[int, int]) -> int:
    lhs = a[0] * b[1]
    rhs = b[0] * a[1]
    return -1 if lhs < rhs else (1 if lhs > rhs else 0)


def _w33_rat_min(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return a if _w33_rat_cmp(a, b) <= 0 else b


def _w33_rat_max(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return a if _w33_rat_cmp(a, b) >= 0 else b


def _w33_rat_str(r: Tuple[int, int], places: int = 4) -> str:
    num, den = r
    neg = num < 0
    abs_n = abs(num)
    scale = 10**places
    q, rem = divmod(abs_n * scale, den)
    if 2 * rem > den or (2 * rem == den and (q % 2 == 1)):
        q += 1
    if q == 0:
        return "0"
    whole, frac = divmod(q, scale)
    prefix = "-" if neg else ""
    if places == 0 or frac == 0:
        return f"{prefix}{whole}"
    return f"{prefix}{whole}.{str(frac).rjust(places, '0').rstrip('0')}"


def _w33_check_clock(
    telemetry_ts_ms: Optional[int],
    now_ms: Optional[int],
    max_age_ms: int,
) -> Tuple[bool, Optional[int], str]:
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be non-negative int, got {max_age_ms!r}")
    if telemetry_ts_ms is None and now_ms is None:
        return True, None, "CLOCK_NOT_SUPPLIED"
    if telemetry_ts_ms is None or now_ms is None:
        return False, None, "INCOMPLETE_TELEMETRY_CLOCK"
    if isinstance(telemetry_ts_ms, bool) or not isinstance(telemetry_ts_ms, int) or telemetry_ts_ms < 0:
        raise ValueError(f"telemetry_ts_ms must be non-negative int, got {telemetry_ts_ms!r}")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError(f"now_ms must be non-negative int, got {now_ms!r}")
    age_ms = now_ms - telemetry_ts_ms
    if age_ms < 0:
        return False, age_ms, "FUTURE_TELEMETRY_FAIL_CLOSED"
    if age_ms > max_age_ms:
        return False, age_ms, "STALE_TELEMETRY_FAIL_CLOSED"
    return True, age_ms, "FRESH"


def apply_wave33_infra_overlay(
    *,
    base_gross_scale: Any = "1.0",
    base_notional_usd: Any = "10000",
    bocpd_changepoint_prob: Any = "0.05",
    bocpd_expected_run_length: Any = "60.0",
    conformal_uncertainty_ratio: Any = "1.0",
    conformal_miscoverage_alpha: Any = "0.10",
    conformal_target_alpha: Any = "0.10",
    eigenvalues: Optional[Sequence[Any]] = None,
    center_book_effective_rank: Optional[Any] = None,
    o4_manipulation_veto: bool = False,
    o4_manipulation_score: Any = "0",
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `crypto_factor_model`.

    Enforces:
      - Online BOCPD changepoint regime throttle (`STABLE` / `TRANSITION_WATCH` / `CHANGEPOINT_TRIGGER`)
      - Gibbs & Candes Adaptive Conformal uncertainty sizing in [0.15, 1.00]
      - Center Book Shannon-entropy Effective Rank & top-1 factor crowding shield
      - O4 manipulation radar veto & unconditional risk-reduction immunity
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: crypto_factor_model refuses live=True")
    if not isinstance(reduce_only, bool) or not isinstance(o4_manipulation_veto, bool):
        raise ValueError("reduce_only and o4_manipulation_veto must be bool")

    gross_r = _w33_parse_rat(base_gross_scale, "base_gross_scale", allow_negative=False)
    notional_r = _w33_parse_rat(base_notional_usd, "base_notional_usd", allow_negative=False)
    cp_r = _w33_parse_rat(bocpd_changepoint_prob, "bocpd_changepoint_prob", allow_negative=False)
    if _w33_rat_cmp(cp_r, (1, 1)) > 0:
        raise ValueError("bocpd_changepoint_prob must be in [0, 1]")
    rl_r = _w33_parse_rat(bocpd_expected_run_length, "bocpd_expected_run_length", allow_negative=False)
    unc_r = _w33_parse_rat(conformal_uncertainty_ratio, "conformal_uncertainty_ratio", allow_negative=False, allow_zero=False)
    alpha_r = _w33_parse_rat(conformal_miscoverage_alpha, "conformal_miscoverage_alpha", allow_negative=False, allow_zero=False)
    tgt_alpha_r = _w33_parse_rat(conformal_target_alpha, "conformal_target_alpha", allow_negative=False, allow_zero=False)
    if _w33_rat_cmp(alpha_r, (1, 1)) >= 0 or _w33_rat_cmp(tgt_alpha_r, (1, 1)) >= 0:
        raise ValueError("conformal alpha values must lie in (0, 1)")
    o4_r = _w33_parse_rat(o4_manipulation_score, "o4_manipulation_score", allow_negative=False)
    if _w33_rat_cmp(o4_r, (1, 1)) > 0:
        raise ValueError("o4_manipulation_score must lie in [0, 1]")

    erank_r: Optional[Tuple[int, int]] = None
    top1_share_r: Optional[Tuple[int, int]] = None
    if eigenvalues is not None:
        eig_vals = [_w33_parse_rat(ev, f"eigenvalues[{i}]", allow_negative=False) for i, ev in enumerate(eigenvalues)]
        if not eig_vals:
            raise ValueError("eigenvalues cannot be empty when provided")
        eigs_f = [n / d for n, d in eig_vals]
        tot_e = math.fsum(eigs_f)
        if tot_e <= 0.0:
            raise ValueError("eigenvalues must have strictly positive sum")
        probs = [e / tot_e for e in eigs_f if e > 0.0]
        ent = -math.fsum(p * math.log(p) for p in probs)
        erank_r = _w33_parse_rat(round(math.exp(ent), 6), "effective_rank", allow_negative=False, allow_zero=False)
        top1_share_r = _w33_parse_rat(round(max(probs), 6), "top1_variance_share", allow_negative=False)
    elif center_book_effective_rank is not None:
        erank_r = _w33_parse_rat(center_book_effective_rank, "center_book_effective_rank", allow_negative=False, allow_zero=False)

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    if _w33_rat_cmp(cp_r, (1, 2)) >= 0:
        bocpd_state = "CHANGEPOINT_TRIGGER"
        bocpd_mult_r = (1, 4)
    elif _w33_rat_cmp(cp_r, (1, 4)) >= 0:
        bocpd_state = "TRANSITION_WATCH"
        bocpd_mult_r = (3, 5)
    else:
        bocpd_state = "STABLE"
        bocpd_mult_r = (1, 1)

    alpha_scale_r = _w33_rat_min((1, 1), _w33_rat_div(alpha_r, tgt_alpha_r))
    raw_conf_r = _w33_rat_mul(_w33_rat_div((1, 1), _w33_rat_max((1, 1), unc_r)), alpha_scale_r)
    conformal_mult_r = _w33_rat_max((15, 100), _w33_rat_min((1, 1), raw_conf_r))

    if erank_r is None:
        crowding_alert = "GREEN"
        crowding_mult_r = (1, 1)
    elif _w33_rat_cmp(erank_r, (3, 2)) <= 0 or (top1_share_r is not None and _w33_rat_cmp(top1_share_r, (3, 4)) >= 0):
        crowding_alert = "NETTING_FRAGILITY_ALERT"
        crowding_mult_r = (35, 100)
    elif _w33_rat_cmp(erank_r, (5, 2)) <= 0 or (top1_share_r is not None and _w33_rat_cmp(top1_share_r, (55, 100)) >= 0):
        crowding_alert = "ELEVATED_CROWDING"
        crowding_mult_r = (70, 100)
    else:
        crowding_alert = "GREEN"
        crowding_mult_r = (1, 1)

    o4_triggered = bool(o4_manipulation_veto or _w33_rat_cmp(o4_r, (70, 100)) >= 0)
    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)
    if o4_triggered:
        raw_vetoes.append("O4_MANIPULATION_SELF_DEFENCE")

    combined_r = _w33_rat_max(
        (15, 100),
        _w33_rat_min((1, 1), _w33_rat_mul(_w33_rat_min(bocpd_mult_r, conformal_mult_r), crowding_mult_r)),
    )

    if risk_red:
        allowed = True
        eff_mult_r = (1, 1)
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult_r = combined_r if allowed else (0, 1)
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "ALLOW_FACTOR_ALLOCATION" if allowed else "BLOCKED_ENTRY"

    eff_gross_r = _w33_rat_mul(gross_r, eff_mult_r)
    eff_notional_r = _w33_rat_mul(notional_r, eff_mult_r)

    return _json_safe(
        {
            "strategy": "crypto_factor_model",
            "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "order_intent": intent,
            "reduce_only": risk_red,
            "risk_reduction_bypass": risk_red,
            "allowed": allowed,
            "action": action,
            "bocpd_state": bocpd_state,
            "bocpd_changepoint_prob": _w33_rat_str(cp_r, 4),
            "bocpd_expected_run_length": _w33_rat_str(rl_r, 4),
            "conformal_uncertainty_ratio": _w33_rat_str(unc_r, 4),
            "conformal_size_mult": _w33_rat_str(conformal_mult_r, 4),
            "center_book_effective_rank": None if erank_r is None else _w33_rat_str(erank_r, 4),
            "top1_variance_share": None if top1_share_r is None else _w33_rat_str(top1_share_r, 4),
            "center_book_pod_contract": {
                "pod_id": "crypto_factor_model",
                "internal_crossing_eligible": True,
                "priority_rank": 0 if risk_red else 2,
                "netting_alert_level": crowding_alert,
                "crowding_mult": _w33_rat_str(crowding_mult_r, 4),
            },
            "o4_veto_active": o4_triggered,
            "effective_size_mult": _w33_rat_str(eff_mult_r, 4),
            "effective_gross_scale": _w33_rat_str(eff_gross_r, 4),
            "base_notional_usd": _w33_rat_str(notional_r, 4),
            "effective_notional_usd": _w33_rat_str(eff_notional_r, 4),
            "telemetry_fresh": is_fresh,
            "telemetry_age_ms": age_ms,
            "clock_status": clock_status,
            "veto_reasons": veto_reasons,
            "bypassed_vetoes": bypassed_vetoes,
        }
    )
