"""Institutional Bloomberg PORT-grade pure portfolio analytics (read-only, offline).

Why
---
Control Center 2.0 and LP/family-office tear sheets need institutional risk-adjusted
performance metrics, monthly return heatmaps, underwater drawdown curves, and
cross-sleeve correlation matrices computed purely in memory without touching disk,
exchange APIs, or live execution state.

Math specification (per docs/GROUND_TRUTH.md section 6.6)
---------------------------------------------------------
Inputs:
  - ``returns``: simple per-period (default daily) return series r_1, ..., r_n
    expressed as decimal fractions (0.01 = +1.0%). Non-finite values (NaN, +/-Inf)
    are removed prior to computation; ``days`` reports the remaining finite count n.
  - ``rf_annual``: annualized risk-free rate as a decimal fraction (default 0.0).
    Per-period risk-free threshold: rf = rf_annual / P, where P = periods_per_year
    (default 365 for 24/7 crypto markets; must be > 0).
  - Excess return: e_t = r_t - rf.

Sign conventions (all return/drawdown/VaR metrics in signed decimal fraction space):
  - Cumulative wealth (unit initial equity E_0 = 1.0):
      E_t = prod_{i=1..t} (1 + r_i), floored at 0.0 if any 1 + r_i <= 0.
  - Running peak (anchored at initial wealth 1.0 so a day-1 loss is captured):
      Peak_t = max(1.0, max_{1 <= i <= t} E_i).
  - Underwater drawdown fraction at period t:
      u_t = E_t / Peak_t - 1.0  in [-1.0, 0.0]  (0.0 at peaks, -0.10 = 10% below peak).
  - ``max_dd`` = min_t(u_t) <= 0.0; ``current_dd`` = u_n <= 0.0.
  - ``cagr`` (n >= 2):
      -1.0 if any 1 + r_t <= 0 (total wipeout);
      else exp((P / n) * sum_{t=1..n} ln(1 + r_t)) - 1.
  - ``ann_vol`` (n >= 2):
      s * sqrt(P), where s = sample std(r, ddof=1).
  - ``sharpe`` (n >= 2, s > EPS):
      ((mean(r) - rf) / s) * sqrt(P).
  - ``sortino`` (n >= 2, sigma_D > EPS):
      (mean(e) / sigma_D) * sqrt(P),
      where sigma_D = sqrt((1 / n) * sum_{t=1..n} min(e_t, 0)^2)
      (Sortino & Price target semi-deviation across all n periods; matches
      apex/backtest/metrics.py when rf = 0).
  - ``calmar`` (n >= 2, |max_dd| > EPS):
      cagr / |max_dd|.
  - ``omega`` (n >= 2, sum max(rf - r_t, 0) > EPS):
      sum(max(r_t - rf, 0)) / sum(max(rf - r_t, 0)).
  - Historical VaR / CVaR (n >= 2, linear quantile interpolation, signed return space):
      var_95  = Q_{0.05}(r),  cvar_95 = mean(r_t : r_t <= var_95)
      var_99  = Q_{0.01}(r),  cvar_99 = mean(r_t : r_t <= var_99)
    Note: cvar_95 <= var_95 and cvar_99 <= var_99 <= var_95.
  - ``win_rate`` (n >= 1):
      count(r_t > 0) / n  in [0.0, 1.0].
  - ``profit_factor`` (n >= 2, gross_loss > EPS):
      sum(r_t : r_t > 0) / |sum(r_t : r_t < 0)|.
  - ``tail_ratio`` (n >= 2, |Q_{0.05}(r)| > EPS):
      |Q_{0.95}(r)| / |Q_{0.05}(r)|.
  - ``skew`` (n >= 3, s > EPS):
      adjusted Fisher-Pearson sample skewness (identical to pandas.Series.skew):
      (n / ((n - 1) * (n - 2))) * sum(((r_t - mean(r)) / s)^3).
  - ``kurtosis`` (n >= 4, s > EPS):
      unbiased Fisher sample excess kurtosis (normal = 0.0; identical to pandas.Series.kurt):
      (n * (n + 1) / ((n - 1) * (n - 2) * (n - 3))) * sum(((r_t - mean(r)) / s)^4)
      - 3 * (n - 1)^2 / ((n - 2) * (n - 3)).
  - ``best_day`` = max(r), ``worst_day`` = min(r) (n >= 1).
  - Benchmark attribution (aligned on overlapping finite dates/indices, count m >= 2):
      ``benchmark_beta``    = Cov(r, b; ddof=1) / Var(b; ddof=1)   (Var(b) > EPS^2)
      ``benchmark_corr``    = Cov(r, b; ddof=1) / (s_r * s_b)      (clamped to [-1, 1])
      ``information_ratio`` = (mean(r - b) / std(r - b; ddof=1)) * sqrt(P)

JSON-safety contract:
  - Every numeric output is either a finite Python ``float`` (never ``NaN`` or ``±Inf``;
    ``-0.0`` normalized to ``0.0``), an ``int`` (``days``, ``year``, overlap counts),
    or ``None`` when mathematically undefined.
"""
from __future__ import annotations

import functools
import math
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

_EPS = 1e-15


def _quiet_numpy(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run ``fn`` with NumPy floating-point warnings off (Wave 41-D).

    Extreme magnitudes (1e308 returns, huge risk-free rates) overflow intermediate sums. Every public result already
    passes through ``_finite_or_none`` so an overflow becomes ``None``, never ``Inf``/``NaN``; this only stops the
    ``RuntimeWarning`` noise (and ``-W error`` crashes) that an overflow would otherwise raise on the way there.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with np.errstate(all="ignore"):
            return fn(*args, **kwargs)

    return wrapper

METRIC_KEYS: Tuple[str, ...] = (
    "cagr",
    "ann_vol",
    "sharpe",
    "sortino",
    "calmar",
    "omega",
    "max_dd",
    "current_dd",
    "var_95",
    "cvar_95",
    "var_99",
    "cvar_99",
    "win_rate",
    "profit_factor",
    "tail_ratio",
    "skew",
    "kurtosis",
    "best_day",
    "worst_day",
    "benchmark_beta",
    "benchmark_corr",
    "information_ratio",
    "days",
)


def _finite_or_none(val: Any) -> Optional[float]:
    """Convert numeric scalar to a finite Python float, or None if NaN/Inf/invalid."""
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f):
        return None
    return 0.0 if f == 0.0 else f


def _try_parse_datetime_index(idx: pd.Index) -> Optional[pd.DatetimeIndex]:
    """Return a timezone-naive UTC DatetimeIndex if idx represents dates/timestamps, else None."""
    if len(idx) == 0:
        return None
    if isinstance(idx, pd.DatetimeIndex):
        return idx.tz_convert("UTC").tz_localize(None) if idx.tz is not None else idx
    if isinstance(idx, pd.PeriodIndex):
        return idx.to_timestamp()
    # Do not coerce plain numeric/RangeIndex labels into epoch nanoseconds.
    if pd.api.types.is_numeric_dtype(idx) or isinstance(idx, pd.RangeIndex):
        return None
    try:
        dt = pd.to_datetime(idx, errors="raise", utc=True)
    except (ValueError, TypeError, OverflowError):
        return None
    if dt.isna().any():
        return None
    return dt.tz_convert("UTC").tz_localize(None)


def _to_return_series(returns: Any) -> pd.Series:
    """Normalize a return series input into a clean float64 Series with finite values only."""
    if returns is None:
        return pd.Series(dtype="float64")

    if isinstance(returns, pd.DataFrame):
        if returns.empty:
            return pd.Series(dtype="float64")
        if returns.shape[1] == 1:
            s = returns.iloc[:, 0]
        else:
            picked = None
            for col in ("net", "return", "returns", "ret"):
                if col in returns.columns:
                    picked = returns[col]
                    break
            if picked is None:
                num_cols = returns.select_dtypes(include="number").columns
                if len(num_cols) == 0:
                    return pd.Series(dtype="float64")
                picked = returns[num_cols[0]]
            s = picked
    elif isinstance(returns, pd.Series):
        s = returns.copy()
    elif isinstance(returns, Mapping):
        if not returns:
            return pd.Series(dtype="float64")
        s = pd.Series(list(returns.values()), index=list(returns.keys()))
    elif isinstance(returns, np.ndarray):
        # 0-d is a scalar, not a series; a 2-D array is only a series if it is a single row or column (else ambiguous).
        if returns.ndim == 0 or returns.size == 0:
            return pd.Series(dtype="float64")
        if returns.ndim > 1:
            if sum(1 for d in returns.shape if d > 1) > 1:
                return pd.Series(dtype="float64")
            returns = returns.reshape(-1)
        s = pd.Series(returns)
    elif isinstance(returns, (Sequence, Iterable)) and not isinstance(returns, (str, bytes)):
        vals = list(returns)
        if not vals:
            return pd.Series(dtype="float64")
        s = pd.Series(vals)
    else:
        return pd.Series(dtype="float64")

    vals_num = pd.to_numeric(s, errors="coerce").astype("float64")
    vals_num = vals_num.replace([np.inf, -np.inf], np.nan)
    vals_num = vals_num.dropna()
    if vals_num.empty:
        return pd.Series(dtype="float64")

    dt_idx = _try_parse_datetime_index(vals_num.index)
    if dt_idx is not None:
        keep = ~dt_idx.isna()  # a NaT label cannot be placed on a calendar: drop the observation, never crash on it
        if not keep.all():
            vals_num = vals_num[np.asarray(keep)]
            dt_idx = dt_idx[keep]
        if vals_num.empty:
            return pd.Series(dtype="float64")
        vals_num.index = dt_idx
        vals_num = vals_num.sort_index(kind="mergesort")
    return vals_num


@_quiet_numpy
def equity_to_returns(equity: Any) -> pd.Series:
    """Pure helper: convert an equity curve into simple period returns without hiding wipeouts.

    Non-finite equity observations are dropped first. Positive-to-positive transitions emit
    standard simple returns ``cur / prev - 1``. Hitting ``<= 0`` from positive equity emits
    a genuine ``-1.0`` (``-100%``) wipeout return rather than dropping the zero/negative
    observation. Subsequent ``<= 0 -> > 0`` recapitalizations break return continuity
    (never bridging positive equity across a wipeout as a continuous gain) and record
    wipeout/recapitalization indices in ``Series.attrs``.
    """
    s = _to_return_series(equity)
    if len(s) < 2:
        return pd.Series(dtype="float64")

    vals = s.to_numpy(dtype="float64")
    idx = s.index
    ret_vals: List[float] = []
    ret_idx: List[Any] = []
    wipeout_indices: List[Any] = []
    recap_indices: List[Any] = []
    wiped_seen = False

    prev = float(vals[0])
    for i in range(1, len(vals)):
        cur = float(vals[i])
        label = idx[i]
        if prev > 0.0:
            if cur > 0.0:
                r = (cur / prev) - 1.0
                if math.isfinite(r):
                    ret_vals.append(0.0 if r == 0.0 else r)
                    ret_idx.append(label)
            else:
                # Positive equity hit <= 0: record genuine -100% wipeout.
                ret_vals.append(-1.0)
                ret_idx.append(label)
                wipeout_indices.append(label)
                wiped_seen = True
        else:
            # Previously <= 0: do NOT bridge across zero/negative equity.
            # If equity becomes positive again, re-anchor as a fresh recapitalization.
            if cur > 0.0 and wiped_seen:
                recap_indices.append(label)
        prev = cur

    if not ret_vals:
        out = pd.Series(dtype="float64")
    else:
        out = pd.Series(ret_vals, index=pd.Index(ret_idx), dtype="float64")
    if wipeout_indices:
        out.attrs["wipeout_indices"] = wipeout_indices
    if recap_indices:
        out.attrs["recapitalization_indices"] = recap_indices
    return out


def _wealth_and_drawdown(arr: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Compute cumulative wealth (starting from 1.0) and underwater drawdown in [-1.0, 0.0].

    Uses log-wealth accumulation for strictly positive wealth steps (``1 + r > 0``) with
    a distinct absorbing wipeout flag when ``1 + r <= 0``, preventing float64 underflow
    to false ``-1.0`` or overflow corruption on extreme positive-wealth sequences.
    """
    n = len(arr)
    if n == 0:
        return np.empty(0, dtype="float64"), np.empty(0, dtype="float64")
    eq = np.empty(n, dtype="float64")
    dd = np.empty(n, dtype="float64")
    log_eq = 0.0
    log_peak = 0.0
    wiped = False
    max_exp_arg = 709.78
    for i in range(n):
        r = float(arr[i])
        if wiped or r <= -1.0 or (1.0 + r) <= 0.0:
            wiped = True
            eq[i] = 0.0
            dd[i] = -1.0
            continue
        step = math.log1p(r)
        if math.isfinite(step):
            log_eq += step
        if log_eq > log_peak:
            log_peak = log_eq
        log_dd = log_eq - log_peak
        if log_dd >= 0.0:
            dd_val = 0.0
        else:
            dd_val = math.expm1(log_dd)
            if dd_val < -1.0:
                dd_val = -1.0
            elif dd_val > 0.0:
                dd_val = 0.0
        dd[i] = dd_val
        if log_eq >= max_exp_arg:
            eq[i] = math.exp(max_exp_arg)
        elif log_eq <= -max_exp_arg:
            eq[i] = 0.0
        else:
            eq[i] = math.exp(log_eq)
    return eq, dd


def _compound_return(arr: np.ndarray) -> Optional[float]:
    """Compute exact compounded return prod(1 + r_i) - 1 safely without NaN/Inf."""
    if len(arr) == 0:
        return None
    if np.any(arr <= -1.0):
        return -1.0
    log_sum = float(np.sum(np.log1p(arr)))
    if not math.isfinite(log_sum):
        return None
    try:
        return _finite_or_none(math.expm1(log_sum))
    except OverflowError:
        return None


def _align_pair(a: pd.Series, b: pd.Series) -> Tuple[np.ndarray, np.ndarray]:
    """Align two cleaned return series on exact timestamps (with daily fallback) or positions."""
    if a.empty or b.empty:
        return np.empty(0, dtype="float64"), np.empty(0, dtype="float64")

    if isinstance(a.index, pd.DatetimeIndex) and isinstance(b.index, pd.DatetimeIndex):
        # Prefer exact timestamp alignment so intraday observations are never silently dropped.
        a_exact = a[~a.index.duplicated(keep="last")]
        b_exact = b[~b.index.duplicated(keep="last")]
        joined = pd.concat([a_exact.rename("a"), b_exact.rename("b")], axis=1, join="inner").dropna()
        a_dates = a_exact.index.normalize()
        b_dates = b_exact.index.normalize()
        # Fall back to calendar-date normalization ONLY when both series are distinct daily timestamps.
        if (
            not a_dates.has_duplicates
            and not b_dates.has_duplicates
            and (joined.empty or len(joined) < len(a_dates.intersection(b_dates)))
        ):
            a_norm = a_exact.copy()
            b_norm = b_exact.copy()
            a_norm.index = a_dates
            b_norm.index = b_dates
            joined = pd.concat([a_norm.rename("a"), b_norm.rename("b")], axis=1, join="inner").dropna()
    elif not isinstance(a.index, pd.DatetimeIndex) and not isinstance(b.index, pd.DatetimeIndex):
        # Positional / shared-key alignment
        if isinstance(a.index, pd.RangeIndex) and isinstance(b.index, pd.RangeIndex):
            m = min(len(a), len(b))
            return a.to_numpy(dtype="float64")[:m], b.to_numpy(dtype="float64")[:m]
        a_u = a[~a.index.duplicated(keep="last")]
        b_u = b[~b.index.duplicated(keep="last")]
        joined = pd.concat([a_u.rename("a"), b_u.rename("b")], axis=1, join="inner").dropna()
    else:
        # One has dates and the other is positional: align by position only if lengths match.
        if len(a) != len(b):
            return np.empty(0, dtype="float64"), np.empty(0, dtype="float64")
        return a.to_numpy(dtype="float64"), b.to_numpy(dtype="float64")

    if joined.empty:
        return np.empty(0, dtype="float64"), np.empty(0, dtype="float64")
    return joined["a"].to_numpy(dtype="float64"), joined["b"].to_numpy(dtype="float64")


@_quiet_numpy
def portfolio_metrics(
    returns: Any,
    benchmark_returns: Any = None,
    rf_annual: float = 0.0,
    periods_per_year: int = 365,
) -> Dict[str, Any]:
    """Compute institutional Bloomberg PORT-grade portfolio metrics from simple period returns.

    Parameters
    ----------
    returns : pd.Series | Sequence[float] | Mapping[str, float] | np.ndarray
        Simple per-period return observations (decimal fractions).
    benchmark_returns : optional, same types as ``returns``
        Benchmark return series for beta, correlation, and information ratio.
    rf_annual : float, default 0.0
        Annualized risk-free rate (decimal fraction, e.g., 0.04 for 4%).
    periods_per_year : int, default 365
        Annualization periods per year (365 for 24/7 crypto, 252 for equities).

    Returns
    -------
    dict
        JSON-safe dictionary containing all 23 canonical portfolio analytics metrics.
        Undefined values are emitted as ``None`` (never ``NaN`` or ``Inf``).
    """
    out: Dict[str, Any] = {k: None for k in METRIC_KEYS}
    out["days"] = 0

    try:
        ppy = float(periods_per_year)
    except (TypeError, ValueError):
        ppy = 365.0
    if not math.isfinite(ppy) or ppy <= 0.0:
        ppy = 365.0

    rf_ann = _finite_or_none(rf_annual)
    rf_period = (rf_ann / ppy) if rf_ann is not None else 0.0

    s = _to_return_series(returns)
    n = int(len(s))
    out["days"] = n
    if n == 0:
        return out

    arr = s.to_numpy(dtype="float64")
    _, dd = _wealth_and_drawdown(arr)

    out["best_day"] = _finite_or_none(np.max(arr))
    out["worst_day"] = _finite_or_none(np.min(arr))
    out["win_rate"] = _finite_or_none(np.mean(arr > 0.0))
    out["max_dd"] = _finite_or_none(np.min(dd))
    out["current_dd"] = _finite_or_none(dd[-1])

    if n < 2:
        return out

    sqrt_p = math.sqrt(ppy)

    # CAGR
    if np.any(arr <= -1.0):
        cagr = -1.0
    else:
        log_sum = float(np.sum(np.log1p(arr)))
        try:
            cagr = _finite_or_none(math.expm1((ppy / n) * log_sum))
        except OverflowError:
            cagr = None
    out["cagr"] = cagr

    # Annualized volatility & Sharpe
    mean_r = float(np.mean(arr))
    std_r = float(np.std(arr, ddof=1))
    out["ann_vol"] = _finite_or_none(std_r * sqrt_p)

    excess = arr - rf_period
    mean_excess = float(np.mean(excess))
    if std_r > _EPS:
        out["sharpe"] = _finite_or_none((mean_excess / std_r) * sqrt_p)

    # Sortino (target semi-deviation across all n observations)
    downside = np.minimum(excess, 0.0)
    downside_dev = math.sqrt(float(np.mean(downside * downside)))
    if downside_dev > _EPS:
        out["sortino"] = _finite_or_none((mean_excess / downside_dev) * sqrt_p)

    # Calmar
    max_dd_val = out["max_dd"]
    if cagr is not None and max_dd_val is not None and abs(max_dd_val) > _EPS:
        out["calmar"] = _finite_or_none(cagr / abs(max_dd_val))

    # Omega ratio at threshold rf_period
    omega_gains = float(np.sum(np.maximum(excess, 0.0)))
    omega_losses = float(np.sum(np.maximum(-excess, 0.0)))
    if omega_losses > _EPS:
        out["omega"] = _finite_or_none(omega_gains / omega_losses)

    # Profit factor (at 0 threshold)
    gross_profit = float(np.sum(arr[arr > 0.0]))
    gross_loss = float(np.abs(np.sum(arr[arr < 0.0])))
    if gross_loss > _EPS:
        out["profit_factor"] = _finite_or_none(gross_profit / gross_loss)

    # Historical VaR & CVaR (95% and 99%, signed return space)
    var_95 = float(np.quantile(arr, 0.05))
    tail_95 = arr[arr <= var_95]
    cvar_95 = float(np.mean(tail_95)) if len(tail_95) > 0 else var_95

    var_99 = float(np.quantile(arr, 0.01))
    tail_99 = arr[arr <= var_99]
    cvar_99 = float(np.mean(tail_99)) if len(tail_99) > 0 else var_99

    out["var_95"] = _finite_or_none(var_95)
    out["cvar_95"] = _finite_or_none(cvar_95)
    out["var_99"] = _finite_or_none(var_99)
    out["cvar_99"] = _finite_or_none(cvar_99)

    # Tail ratio: |Q_95| / |Q_05|
    q95 = float(np.quantile(arr, 0.95))
    if abs(var_95) > _EPS:
        out["tail_ratio"] = _finite_or_none(abs(q95) / abs(var_95))

    # Adjusted Fisher-Pearson sample skewness (n >= 3) & Fisher excess kurtosis (n >= 4)
    if std_r > _EPS:
        z = (arr - mean_r) / std_r
        if n >= 3:
            skew_val = (n / ((n - 1.0) * (n - 2.0))) * float(np.sum(z ** 3))
            out["skew"] = _finite_or_none(skew_val)
        if n >= 4:
            kurt_val = (
                (n * (n + 1.0)) / ((n - 1.0) * (n - 2.0) * (n - 3.0))
            ) * float(np.sum(z ** 4)) - (3.0 * ((n - 1.0) ** 2)) / ((n - 2.0) * (n - 3.0))
            out["kurtosis"] = _finite_or_none(kurt_val)

    # Benchmark attribution
    if benchmark_returns is not None:
        b = _to_return_series(benchmark_returns)
        xa, ba = _align_pair(s, b)
        m = len(xa)
        if m >= 2:
            std_x = float(np.std(xa, ddof=1))
            std_b = float(np.std(ba, ddof=1))
            cov_xb = float(np.cov(xa, ba, ddof=1)[0, 1])
            var_b = std_b * std_b
            if var_b > _EPS * _EPS:
                out["benchmark_beta"] = _finite_or_none(cov_xb / var_b)
            if std_x > _EPS and std_b > _EPS:
                corr = cov_xb / (std_x * std_b)
                if math.isfinite(corr):
                    out["benchmark_corr"] = _finite_or_none(max(-1.0, min(1.0, corr)))
            active = xa - ba
            te = float(np.std(active, ddof=1))
            if te > _EPS:
                out["information_ratio"] = _finite_or_none((float(np.mean(active)) / te) * sqrt_p)

    return out


@_quiet_numpy
def monthly_return_matrix(returns: Any) -> List[Dict[str, Any]]:
    """Aggregate daily returns into a Bloomberg-style monthly return heatmap matrix.

    Returns
    -------
    list of dict
        Sorted ascending by calendar year:
        ``[{"year": 2026, "months": {1: 0.012, ..., 12: None}, "ytd": 0.145}, ...]``
        Each cell compounds all finite daily returns in that calendar month via
        ``prod(1 + r) - 1``; missing months are ``None``.
    """
    s = _to_return_series(returns)
    if s.empty or not isinstance(s.index, pd.DatetimeIndex):
        return []

    rows: List[Dict[str, Any]] = []
    years = sorted({int(y) for y in s.index.year})
    for yr in years:
        yr_slice = s[s.index.year == yr]
        months: Dict[int, Optional[float]] = {}
        for m in range(1, 13):
            m_slice = yr_slice[yr_slice.index.month == m]
            months[m] = _compound_return(m_slice.to_numpy(dtype="float64")) if not m_slice.empty else None
        ytd = _compound_return(yr_slice.to_numpy(dtype="float64"))
        rows.append({"year": yr, "months": months, "ytd": ytd})
    return rows


@_quiet_numpy
def underwater_series(returns: Any) -> List[List[Any]]:
    """Compute the underwater drawdown curve ``[[iso_date, drawdown_frac], ...]``.

    Drawdown fractions are in ``[-1.0, 0.0]`` (0.0 at peak, -0.10 when 10% below peak),
    anchored at initial equity ``1.0`` so day-1 losses are accurately reflected.
    """
    s = _to_return_series(returns)
    if s.empty:
        return []

    arr = s.to_numpy(dtype="float64")
    _, dd = _wealth_and_drawdown(arr)

    is_dt = isinstance(s.index, pd.DatetimeIndex)
    result: List[List[Any]] = []
    for idx_val, dd_val in zip(s.index, dd):
        label = idx_val.strftime("%Y-%m-%d") if is_dt else str(idx_val)
        result.append([label, _finite_or_none(dd_val)])
    return result


@_quiet_numpy
def correlation_matrix(series_map: Mapping[str, Any]) -> Dict[str, Any]:
    """Compute pairwise Pearson correlation matrix across sleeves/books.

    Each pair is aligned on its own overlapping finite observations so a younger
    sleeve never truncates the correlation window of two older sleeves.

    Returns
    -------
    dict
        ``{
            "names": [str, ...],
            "matrix": [[float | None, ...], ...],
            "pairs": {name_a: {name_b: float | None, ...}, ...},
            "overlap_days": [[int, ...], ...],
        }``
    """
    if not series_map or not isinstance(series_map, Mapping):
        return {"names": [], "matrix": [], "pairs": {}, "overlap_days": []}

    names = [str(k) for k in series_map.keys()]
    cleaned = [_to_return_series(v) for v in series_map.values()]
    k = len(names)

    matrix: List[List[Optional[float]]] = [[None] * k for _ in range(k)]
    overlaps: List[List[int]] = [[0] * k for _ in range(k)]

    for i in range(k):
        si = cleaned[i]
        overlaps[i][i] = int(len(si))
        if len(si) >= 2 and float(np.std(si.to_numpy(dtype="float64"), ddof=1)) > _EPS:
            matrix[i][i] = 1.0
        for j in range(i + 1, k):
            xa, xb = _align_pair(si, cleaned[j])
            m = int(len(xa))
            overlaps[i][j] = m
            overlaps[j][i] = m
            corr_val: Optional[float] = None
            if m >= 2:
                sx = float(np.std(xa, ddof=1))
                sy = float(np.std(xb, ddof=1))
                if sx > _EPS and sy > _EPS:
                    cov = float(np.cov(xa, xb, ddof=1)[0, 1])
                    raw_c = cov / (sx * sy)
                    if math.isfinite(raw_c):
                        corr_val = _finite_or_none(max(-1.0, min(1.0, raw_c)))
            matrix[i][j] = corr_val
            matrix[j][i] = corr_val

    pairs: Dict[str, Dict[str, Optional[float]]] = {
        names[i]: {names[j]: matrix[i][j] for j in range(k)}
        for i in range(k)
    }
    return {
        "names": names,
        "matrix": matrix,
        "pairs": pairs,
        "overlap_days": overlaps,
    }
