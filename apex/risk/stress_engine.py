"""Institutional Portfolio Risk, Stress-Testing, VaR/CVaR & Multi-Sleeve Capital Allocator Engine.

Pure-math, strictly offline risk engine (stdlib + numpy/scipy only; zero network,
zero disk I/O, deterministic outputs, strict JSON-safe finiteness).

Formal mathematical specification: docs/pending/PORTFOLIO_STRESS_VAR_SPEC.md.
Ground-truth risk & venue conventions: docs/GROUND_TRUTH.md (§0, §1, §2, §4, §6),
apex/risk/governor.py, apex/adl.py.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np
from scipy.cluster.hierarchy import leaves_list, linkage
from scipy.spatial.distance import squareform
from scipy.stats import norm

ANNUALIZATION_DAYS: int = 365
DEFAULT_EWMA_LAMBDA: float = 0.94
DEFAULT_BASE_SLIPPAGE_BP: float = 10.0  # HL 4.5 bp taker + ~5.5 bp stress-base slippage
DEFAULT_MARGIN_FIT_THRESHOLD: float = 0.80  # APEX MARGIN_MAX = 0.80 (GROUND_TRUTH.md §4)
DEFAULT_MAJOR_MMR: float = 0.05  # 20x max leverage maintenance margin rate (BTC/ETH)
DEFAULT_ALT_MMR: float = 0.10  # 10x max leverage maintenance margin rate (alts)
DEFAULT_IMR_TO_MMR: float = 2.0  # initial margin = 2x maintenance margin
DEFAULT_ADL_WATCH: float = 1.5  # verified HL absolute ADL watch band (apex/adl.py)
DEFAULT_ADL_HIGH: float = 3.0  # verified HL absolute ADL high band (apex/adl.py)
_MAX_UTIL_CAP: float = 100.0  # finite cap for JSON-safe margin utilization when equity <= 0

_STABLECOINS = frozenset({"USDC", "USDT", "DAI", "USD", "FDUSD", "TUSD", "USDE", "USDP", "BUSD"})
_BTC_ALIASES = frozenset({"BTC", "WBTC", "UBTC", "XBT"})
_ETH_ALIASES = frozenset({"ETH", "WETH", "UETH", "STETH", "WSTETH"})


# ---------------------------------------------------------------------------
# 1. Parameterized Historical Crypto Crisis Scenarios
# ---------------------------------------------------------------------------

CRISIS_SCENARIOS: Dict[str, Dict[str, Any]] = {
    "black_thursday_2020": {
        "id": "black_thursday_2020",
        "name": "Black Thursday COVID Liquidity Crash (Mar 2020)",
        "date": "2020-03-12",
        "description": (
            "Severe global deleveraging and BitMEX/exchange liquidity vacuum; "
            "BTC -45%, ETH -50%, near-unit cross-asset correlation, extreme negative funding."
        ),
        "btc_shock": -0.45,
        "eth_shock": -0.50,
        "alt_beta_to_btc": 1.35,
        "stablecoin_shock": 0.0,
        "corr_to_one_jump": 0.96,
        "funding_spike_hourly": -0.0025,
        "horizon_hours": 24.0,
        "slippage_multiplier": 10.0,
        "basis_dislocation_bp": 120.0,
        "counterparty_haircut_pct": 0.0,
        "affected_venues": [],
        "collateral_depeg_pct": 0.0,
        "adl_haircut_pct": 0.0,
    },
    "may_2021_liquidation_crash": {
        "id": "may_2021_liquidation_crash",
        "name": "May 2021 Leverage Liquidation Crash",
        "date": "2021-05-19",
        "description": (
            "China mining crackdown and cascading cross-venue perp liquidations; "
            "BTC -30%, ETH -42%, high altcoin beta flush and wide liquidation slippage."
        ),
        "btc_shock": -0.30,
        "eth_shock": -0.42,
        "alt_beta_to_btc": 1.45,
        "stablecoin_shock": 0.0,
        "corr_to_one_jump": 0.92,
        "funding_spike_hourly": -0.0015,
        "horizon_hours": 24.0,
        "slippage_multiplier": 7.0,
        "basis_dislocation_bp": 80.0,
        "counterparty_haircut_pct": 0.0,
        "affected_venues": [],
        "collateral_depeg_pct": 0.0,
        "adl_haircut_pct": 0.0,
    },
    "luna_ust_contagion_2022": {
        "id": "luna_ust_contagion_2022",
        "name": "Terra/LUNA-UST Collapse & 3AC Contagion (May 2022)",
        "date": "2022-05-09",
        "description": (
            "Algorithmic stablecoin death spiral triggering severe altcoin drawdowns, "
            "credit contagion across lenders/venues, and multi-day basis dislocation."
        ),
        "btc_shock": -0.35,
        "eth_shock": -0.45,
        "alt_beta_to_btc": 1.65,
        "stablecoin_shock": 0.0,
        "corr_to_one_jump": 0.94,
        "funding_spike_hourly": -0.0020,
        "horizon_hours": 48.0,
        "slippage_multiplier": 8.5,
        "basis_dislocation_bp": 110.0,
        "counterparty_haircut_pct": 0.05,
        "affected_venues": [],
        "collateral_depeg_pct": 0.0,
        "adl_haircut_pct": 0.0,
    },
    "ftx_venue_insolvency_2022": {
        "id": "ftx_venue_insolvency_2022",
        "name": "FTX / Alameda Venue Insolvency (Nov 2022)",
        "date": "2022-11-08",
        "description": (
            "Tier-1 centralized exchange withdrawal freeze and insolvency; 80% counterparty "
            "haircut on FTX allocation (or largest venue for modern books) plus broad drawdown."
        ),
        "btc_shock": -0.25,
        "eth_shock": -0.32,
        "alt_beta_to_btc": 1.50,
        "stablecoin_shock": 0.0,
        "corr_to_one_jump": 0.90,
        "funding_spike_hourly": -0.0018,
        "horizon_hours": 48.0,
        "slippage_multiplier": 8.0,
        "basis_dislocation_bp": 100.0,
        "counterparty_haircut_pct": 0.80,
        "affected_venues": ["ftx"],
        "collateral_depeg_pct": 0.0,
        "adl_haircut_pct": 0.0,
    },
    "usdc_depeg_2023": {
        "id": "usdc_depeg_2023",
        "name": "SVB Failure & USDC Collateral Depeg (Mar 2023)",
        "date": "2023-03-11",
        "description": (
            "Silicon Valley Bank reserve freeze driving USDC down ~13%; hits USDC-margined "
            "collateral directly alongside sharp weekend spread expansion."
        ),
        "btc_shock": -0.12,
        "eth_shock": -0.15,
        "alt_beta_to_btc": 1.30,
        "stablecoin_shock": -0.13,
        "corr_to_one_jump": 0.85,
        "funding_spike_hourly": -0.0008,
        "horizon_hours": 24.0,
        "slippage_multiplier": 5.0,
        "basis_dislocation_bp": 90.0,
        "counterparty_haircut_pct": 0.0,
        "affected_venues": [],
        "collateral_depeg_pct": 0.13,
        "adl_haircut_pct": 0.0,
    },
    "yen_carry_shock_2024": {
        "id": "yen_carry_shock_2024",
        "name": "BoJ Yen Carry Trade Unwind Flash Crash (Aug 2024)",
        "date": "2024-08-05",
        "description": (
            "Cross-asset macro vol spike from BoJ hike and Nikkei limit-down; "
            "rapid Asian-session ETH/alt liquidation flush and 6x slippage."
        ),
        "btc_shock": -0.18,
        "eth_shock": -0.25,
        "alt_beta_to_btc": 1.40,
        "stablecoin_shock": 0.0,
        "corr_to_one_jump": 0.91,
        "funding_spike_hourly": -0.0010,
        "horizon_hours": 24.0,
        "slippage_multiplier": 6.0,
        "basis_dislocation_bp": 65.0,
        "counterparty_haircut_pct": 0.0,
        "affected_venues": [],
        "collateral_depeg_pct": 0.0,
        "adl_haircut_pct": 0.0,
    },
    "hl_adl_cascade_2025": {
        "id": "hl_adl_cascade_2025",
        "name": "Hyperliquid Thin-Book / HLP ADL Cascade (2025)",
        "date": "2025-03-26",
        "description": (
            "Thin-book perp dislocation with extreme funding spike, 12x market-impact "
            "slippage, and 25% auto-deleveraging (ADL) haircut on winning hedge legs."
        ),
        "btc_shock": -0.22,
        "eth_shock": -0.28,
        "alt_beta_to_btc": 1.55,
        "stablecoin_shock": 0.0,
        "corr_to_one_jump": 0.93,
        "funding_spike_hourly": -0.0030,
        "horizon_hours": 12.0,
        "slippage_multiplier": 12.0,
        "basis_dislocation_bp": 150.0,
        "counterparty_haircut_pct": 0.0,
        "affected_venues": ["hyperliquid"],
        "collateral_depeg_pct": 0.0,
        "adl_haircut_pct": 0.25,
    },
}


# ---------------------------------------------------------------------------
# 2. Validation & JSON-Safety Helpers
# ---------------------------------------------------------------------------


def _ensure_finite_float(value: Any, name: str) -> float:
    """Convert scalar to finite Python float or raise ValueError."""
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite real number, got {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
    return out


def _as_finite_1d(values: Any, name: str, min_len: int = 1) -> np.ndarray:
    """Convert input sequence to finite 1D float64 array, rejecting NaN/Inf."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.ndim != 1:
        raise ValueError(f"{name} must be 1-dimensional, got shape {arr.shape}")
    if arr.size < min_len:
        raise ValueError(f"{name} must have at least {min_len} element(s), got {arr.size}")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} contains NaN or infinite values")
    return arr


def _as_finite_2d(values: Any, name: str, min_rows: int = 2, min_cols: int = 1) -> np.ndarray:
    """Convert input matrix to finite 2D float64 array, rejecting NaN/Inf."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError(f"{name} must be 2-dimensional, got shape {arr.shape}")
    if arr.shape[0] < min_rows or arr.shape[1] < min_cols:
        raise ValueError(
            f"{name} must have shape >= ({min_rows}, {min_cols}), got {arr.shape}"
        )
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} contains NaN or infinite values")
    return arr


def _sanitize_json(obj: Any) -> Any:
    """Recursively convert numpy types to JSON-safe Python primitives, rejecting NaN/Inf."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        v = float(obj)
        if not math.isfinite(v):
            raise ValueError(f"Non-finite float encountered during JSON sanitization: {v!r}")
        return 0.0 if v == 0.0 else v
    if isinstance(obj, str):
        return obj
    if isinstance(obj, np.ndarray):
        return [_sanitize_json(x) for x in obj.tolist()]
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(x) for x in obj]
    raise TypeError(f"Unsupported type for JSON-safe output: {type(obj).__name__}")


def _alpha_key(alpha: float) -> str:
    """Canonical lossless string key for a confidence level (e.g. 0.95 -> '0.95')."""
    return repr(float(alpha))


def _classify_asset(coin: str, explicit_class: Optional[str] = None) -> str:
    """Map coin symbol to asset class ('btc', 'eth', 'stable', 'alt')."""
    if explicit_class:
        c = explicit_class.strip().lower()
        if c in ("btc", "eth", "stable", "alt"):
            return c
    raw = str(coin).upper().strip()
    # Strip common dex/quote suffixes (e.g. 'xyz:NVDA', 'BTC-PERP', 'BTC/USDC', 'BTCUSDT')
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    for sep in ("/", "-", "_"):
        if sep in raw:
            raw = raw.split(sep, 1)[0]
    for quote in ("USDT", "USDC", "USD", "PERP"):
        if raw.endswith(quote) and len(raw) > len(quote):
            base = raw[: -len(quote)]
            if base in _BTC_ALIASES or base in _ETH_ALIASES or base in _STABLECOINS:
                raw = base
                break
    if raw in _BTC_ALIASES:
        return "btc"
    if raw in _ETH_ALIASES:
        return "eth"
    if raw in _STABLECOINS:
        return "stable"
    return "alt"


# ---------------------------------------------------------------------------
# 3. Causal EWMA Volatility & VaR / CVaR Engine
# ---------------------------------------------------------------------------


def _causal_ewma_state(r: np.ndarray, lam: float) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Strictly causal unbiased Welford-EWMA variance recursion.

    At every index t, (means[t], vols[t]) depends ONLY on r[0..t].
    Also returns causal pre-bar standardized innovations z_t for t >= 2 where vol[t-1] > 0.
    """
    n = r.shape[0]
    means = np.empty(n, dtype=np.float64)
    vols = np.empty(n, dtype=np.float64)
    z_list: List[float] = []

    mean_prev = float(r[0])
    means[0] = mean_prev
    vols[0] = 0.0
    var_prev = 0.0
    w_prev = 0.0

    for t in range(1, n):
        x = float(r[t])
        delta = x - mean_prev
        if t >= 2 and var_prev > 1e-24:
            # Pred variance of (r_t - mean_{t-1}) is ((t + 1) / t) * sigma^2
            pred_sd = math.sqrt(((t + 1.0) / float(t)) * var_prev)
            if pred_sd > 1e-12:
                z_list.append(delta / pred_sd)
        mean_cur = mean_prev + delta / float(t + 1)
        delta2 = x - mean_cur
        q_t = max(0.0, delta * delta2)
        w_cur = lam * w_prev + 1.0
        var_cur = (lam * w_prev * var_prev + q_t) / w_cur
        means[t] = mean_cur
        vols[t] = math.sqrt(max(0.0, var_cur))
        mean_prev = mean_cur
        var_prev = var_cur
        w_prev = w_cur

    return means, vols, np.asarray(z_list, dtype=np.float64)


def ewma_volatility(returns: Sequence[float], lam: float = DEFAULT_EWMA_LAMBDA) -> Dict[str, Any]:
    """Compute strictly causal EWMA volatility path and 1-step-ahead forecast.

    Changing any future return r[s] (s > t) leaves vol_series[0..t] bit-for-bit identical.
    """
    lam_f = _ensure_finite_float(lam, "lam")
    if not (0.0 < lam_f < 1.0):
        raise ValueError(f"lam must lie in (0, 1), got {lam_f}")
    r = _as_finite_1d(returns, "returns", min_len=1)
    _, vols, _ = _causal_ewma_state(r, lam_f)
    forecast_vol = float(vols[-1])
    return _sanitize_json(
        {
            "lam": lam_f,
            "n_obs": int(r.shape[0]),
            "vol_series": vols.tolist(),
            "forecast_vol": forecast_vol,
            "annualized_forecast_vol": forecast_vol * math.sqrt(ANNUALIZATION_DAYS),
        }
    )


def _empirical_var_cvar(losses: np.ndarray, alpha: float) -> Tuple[float, float]:
    """Linear empirical VaR and exact Acerbi-Tasche (2002) discrete CVaR on loss array.

    Provably satisfies var <= cvar for every sample size T >= 1 and every alpha in (0, 1).
    """
    n = losses.shape[0]
    sorted_l = np.sort(losses)
    var = float(np.quantile(sorted_l, alpha, method="linear"))
    tail_mass = (1.0 - alpha) * n
    m = int(math.floor(tail_mass))
    frac = tail_mass - m
    if m <= 0:
        cvar = float(sorted_l[-1])
    else:
        total = float(np.sum(sorted_l[n - m :]))
        if frac > 0.0 and (n - m - 1) >= 0:
            total += frac * float(sorted_l[n - m - 1])
        cvar = total / tail_mass
    if cvar < var:
        # Guard against rare ~1e-16 floating-point rounding drift when tail is constant
        cvar = var
    return var, cvar


def _sample_skew_excess_kurtosis(r: np.ndarray) -> Tuple[float, float]:
    """Bias-adjusted Fisher sample skewness (T >= 3) and excess kurtosis (T >= 4)."""
    n = r.shape[0]
    if n < 3:
        return 0.0, 0.0
    mu = float(np.mean(r))
    d = r - mu
    m2 = float(np.mean(d * d))
    if m2 <= 0.0:
        return 0.0, 0.0
    m3 = float(np.mean(d ** 3))
    g1 = m3 / (m2 ** 1.5)
    skew = math.sqrt(n * (n - 1.0)) / (n - 2.0) * g1
    if n < 4:
        return skew, 0.0
    m4 = float(np.mean(d ** 4))
    g2 = m4 / (m2 * m2) - 3.0
    excess_kurt = ((n - 1.0) / ((n - 2.0) * (n - 3.0))) * ((n + 1.0) * g2 + 6.0)
    return skew, excess_kurt


def _cf_g(z: float, s: float, k: float) -> float:
    return (
        z
        + (s / 6.0) * (z * z - 1.0)
        + (k / 24.0) * (z ** 3 - 3.0 * z)
        - (s * s / 36.0) * (2.0 * z ** 3 - 5.0 * z)
    )


def _cf_g_prime(z: float, s: float, k: float) -> float:
    return (
        1.0
        + (s / 3.0) * z
        + (k / 8.0) * (z * z - 1.0)
        - (s * s / 36.0) * (6.0 * z * z - 5.0)
    )


def _cf_h(z: float, alpha: float, s: float, k: float) -> float:
    mills = float(norm.pdf(z)) / (1.0 - alpha)
    return mills * (
        1.0
        + (s / 6.0) * z
        + (k / 24.0) * (z * z - 1.0)
        - (s * s / 36.0) * (2.0 * z * z - 1.0)
    )


def _cf_is_valid_tail(
    sorted_alphas: Sequence[float],
    z_vals: Sequence[float],
    s: float,
    k: float,
) -> bool:
    """Verify g(z) is monotone on [z_min, inf) and h(z_a) >= g(z_a) for all alphas."""
    z_min = z_vals[0]
    a = k / 8.0 - (s * s) / 6.0
    b = s / 3.0
    if a < -1e-12:
        return False
    if a > 1e-12:
        z_crit = max(z_min, -b / (2.0 * a))
        if _cf_g_prime(z_crit, s, k) < -1e-12:
            return False
    else:
        if b < -1e-12 or _cf_g_prime(z_min, s, k) < -1e-12:
            return False

    prev_g = -math.inf
    prev_h = -math.inf
    for alpha, z in zip(sorted_alphas, z_vals):
        gv = _cf_g(z, s, k)
        hv = _cf_h(z, alpha, s, k)
        if hv < gv - 1e-12:
            return False
        if gv < prev_g - 1e-12 or hv < prev_h - 1e-12:
            return False
        prev_g = gv
        prev_h = hv
    return True


def _cornish_fisher_effective_moments(
    sorted_alphas: Sequence[float],
    z_vals: Sequence[float],
    skew_loss: float,
    kurt_loss: float,
) -> Tuple[float, float, bool]:
    """Return tail-monotone (s_eff, k_eff, clamped) for Cornish-Fisher VaR/CVaR."""
    if _cf_is_valid_tail(sorted_alphas, z_vals, skew_loss, kurt_loss):
        return skew_loss, kurt_loss, False

    # Minimal projection onto tail-monotone domain:
    # 1) Keep positive excess kurtosis (never understate tail risk on platykurtic samples)
    k_cand = max(kurt_loss, 0.0)
    max_s = math.sqrt(0.75 * k_cand) if k_cand > 0.0 else 0.0
    s_cand = math.copysign(min(abs(skew_loss), max_s), skew_loss) if max_s > 0.0 else 0.0
    if _cf_is_valid_tail(sorted_alphas, z_vals, s_cand, k_cand):
        return s_cand, k_cand, True

    # 2) Deterministic radial bisection toward Gaussian (0, 0) if extreme moments still dip
    lo, hi = 0.0, 1.0
    for _ in range(48):
        mid = 0.5 * (lo + hi)
        if _cf_is_valid_tail(sorted_alphas, z_vals, mid * s_cand, mid * k_cand):
            lo = mid
        else:
            hi = mid
    return lo * s_cand, lo * k_cand, True


def compute_var_cvar(
    returns: Sequence[float],
    alphas: Sequence[float] = (0.95, 0.99),
    seed: int = 42,
    n_mc: int = 5000,
    lam: float = DEFAULT_EWMA_LAMBDA,
) -> Dict[str, Any]:
    """Compute Historical, Parametric Normal, Cornish-Fisher, and FHS-EWMA VaR & CVaR.

    Uses positive-loss convention: loss L = -r, so positive VaR/CVaR indicates fractional loss.
    Rejects NaN/Inf inputs and enforces VaR <= CVaR and alpha-monotonicity across all methods.
    """
    r = _as_finite_1d(returns, "returns", min_len=1)
    lam_f = _ensure_finite_float(lam, "lam")
    if not (0.0 < lam_f < 1.0):
        raise ValueError(f"lam must lie in (0, 1), got {lam_f}")
    if not isinstance(n_mc, (int, np.integer)) or int(n_mc) < 1:
        raise ValueError(f"n_mc must be a positive integer, got {n_mc!r}")
    n_mc_int = int(n_mc)
    seed_int = int(seed)

    alpha_list = [_ensure_finite_float(a, "alpha") for a in alphas]
    if not alpha_list:
        raise ValueError("alphas must be non-empty")
    for a in alpha_list:
        if not (0.0 < a < 1.0):
            raise ValueError(f"Each alpha must lie strictly in (0, 1), got {a}")
    sorted_alphas = sorted(set(alpha_list))

    n = int(r.shape[0])
    losses = -r
    mu_r = float(np.mean(r))
    mu_loss = -mu_r
    warnings_list: List[str] = []

    if n < 4:
        warnings_list.append("short_series")

    is_zero_var = (n == 1) or (float(np.ptp(r)) == 0.0)
    if is_zero_var:
        warnings_list.append("zero_variance")
        const_loss = -float(r[0])
        method_block = {
            _alpha_key(a): {"alpha": a, "var": const_loss, "cvar": const_loss}
            for a in sorted_alphas
        }
        return _sanitize_json(
            {
                "n_obs": n,
                "mean": mu_r,
                "std": 0.0,
                "annualized_vol": 0.0,
                "skew": 0.0,
                "excess_kurtosis": 0.0,
                "ewma_forecast_vol": 0.0,
                "ewma_lambda": lam_f,
                "seed": seed_int,
                "n_mc": n_mc_int,
                "alphas": sorted_alphas,
                "cf_domain_clamped": False,
                "warnings": warnings_list,
                "methods": {
                    "historical": dict(method_block),
                    "parametric_normal": dict(method_block),
                    "cornish_fisher": dict(method_block),
                    "fhs_ewma": dict(method_block),
                },
            }
        )

    sigma = float(np.std(r, ddof=1))
    skew_r, kurt_r = _sample_skew_excess_kurtosis(r)
    if n < 4:
        warnings_list.append("short_series_moments_fallback")

    # 1. Historical Simulation (exact Acerbi-Tasche CVaR)
    hist_res: Dict[str, Dict[str, float]] = {}
    for a in sorted_alphas:
        v, es = _empirical_var_cvar(losses, a)
        hist_res[_alpha_key(a)] = {"alpha": a, "var": v, "cvar": es}

    # 2. Parametric Normal
    z_vals = [float(norm.ppf(a)) for a in sorted_alphas]
    norm_res: Dict[str, Dict[str, float]] = {}
    for a, z in zip(sorted_alphas, z_vals):
        v = mu_loss + sigma * z
        es = mu_loss + sigma * (float(norm.pdf(z)) / (1.0 - a))
        norm_res[_alpha_key(a)] = {"alpha": a, "var": v, "cvar": max(v, es)}

    # 3. Cornish-Fisher (loss skew = -return skew; excess kurtosis invariant)
    skew_loss = -skew_r
    s_eff, k_eff, cf_clamped = _cornish_fisher_effective_moments(
        sorted_alphas, z_vals, skew_loss, kurt_r
    )
    if cf_clamped:
        warnings_list.append("cornish_fisher_domain_clamped")
    cf_res: Dict[str, Dict[str, float]] = {}
    for a, z in zip(sorted_alphas, z_vals):
        v = mu_loss + sigma * _cf_g(z, s_eff, k_eff)
        es = mu_loss + sigma * _cf_h(z, a, s_eff, k_eff)
        cf_res[_alpha_key(a)] = {"alpha": a, "var": v, "cvar": max(v, es)}

    # 4. Filtered Historical Simulation (strictly causal EWMA vol-scaled bootstrap)
    means_ewma, vols_ewma, z_pool = _causal_ewma_state(r, lam_f)
    sigma_fhs = float(vols_ewma[-1])
    mu_fhs = float(means_ewma[-1])

    if z_pool.shape[0] >= 15:
        warmup = min(5, z_pool.shape[0] - 10)
        z_bootstrap_pool = z_pool[warmup:]
    elif z_pool.shape[0] >= 2:
        z_bootstrap_pool = z_pool
    else:
        # Short-series causal fallback using current available slice only
        warnings_list.append("fhs_short_series_fallback")
        z_bootstrap_pool = (r - mu_r) / sigma
        sigma_fhs = sigma_fhs if sigma_fhs > 1e-12 else sigma

    rng = np.random.default_rng(seed_int)
    draw_idx = rng.integers(0, z_bootstrap_pool.shape[0], size=n_mc_int)
    sim_returns = mu_fhs + sigma_fhs * z_bootstrap_pool[draw_idx]
    sim_losses = -sim_returns

    fhs_res: Dict[str, Dict[str, float]] = {}
    for a in sorted_alphas:
        v, es = _empirical_var_cvar(sim_losses, a)
        fhs_res[_alpha_key(a)] = {"alpha": a, "var": v, "cvar": es}

    return _sanitize_json(
        {
            "n_obs": n,
            "mean": mu_r,
            "std": sigma,
            "annualized_vol": sigma * math.sqrt(ANNUALIZATION_DAYS),
            "skew": skew_r,
            "excess_kurtosis": kurt_r,
            "ewma_forecast_vol": sigma_fhs,
            "ewma_lambda": lam_f,
            "seed": seed_int,
            "n_mc": n_mc_int,
            "alphas": sorted_alphas,
            "cf_domain_clamped": cf_clamped,
            "warnings": warnings_list,
            "methods": {
                "historical": hist_res,
                "parametric_normal": norm_res,
                "cornish_fisher": cf_res,
                "fhs_ewma": fhs_res,
            },
        }
    )


def rolling_var_cvar(
    returns: Sequence[float],
    window: int = 60,
    alphas: Sequence[float] = (0.95, 0.99),
    seed: int = 42,
    n_mc: int = 1000,
    lam: float = DEFAULT_EWMA_LAMBDA,
) -> Dict[str, Any]:
    """Compute strictly causal rolling VaR/CVaR across a return series.

    Record at index t depends exclusively on returns[t - window + 1 : t + 1] (and
    EWMA vol from returns[:t + 1]), guaranteeing zero future return leakage.
    """
    r = _as_finite_1d(returns, "returns", min_len=1)
    if not isinstance(window, (int, np.integer)) or int(window) < 2:
        raise ValueError(f"window must be an integer >= 2, got {window!r}")
    win = int(window)
    n = int(r.shape[0])
    if win > n:
        raise ValueError(f"window ({win}) exceeds series length ({n})")

    lam_f = _ensure_finite_float(lam, "lam")
    _, full_ewma_vols, _ = _causal_ewma_state(r, lam_f)

    indices: List[int] = []
    records: List[Dict[str, Any]] = []
    for t in range(win - 1, n):
        window_slice = r[t - win + 1 : t + 1]
        snap = compute_var_cvar(
            window_slice,
            alphas=alphas,
            seed=int(seed) + t,
            n_mc=n_mc,
            lam=lam_f,
        )
        indices.append(t)
        records.append(
            {
                "index": t,
                "ewma_vol": float(full_ewma_vols[t]),
                "window_ewma_vol": snap["ewma_forecast_vol"],
                "methods": snap["methods"],
            }
        )

    return _sanitize_json(
        {
            "window": win,
            "n_obs": n,
            "alphas": [float(a) for a in sorted(set(alphas))],
            "indices": indices,
            "records": records,
        }
    )


# ---------------------------------------------------------------------------
# 4. Crisis Replay & Cross-Venue Margin / Liquidation / ADL Stress Ladder
# ---------------------------------------------------------------------------


def _normalize_positions(
    positions: Any,
    *,
    default_venue: str = "hyperliquid",
    default_mmr: float = DEFAULT_MAJOR_MMR,
    alt_mmr: float = DEFAULT_ALT_MMR,
    imr_to_mmr: float = DEFAULT_IMR_TO_MMR,
) -> List[Dict[str, Any]]:
    """Normalize dict or list position representations into canonical records."""
    raw_items: List[Dict[str, Any]] = []
    if positions is None:
        return []
    if isinstance(positions, Mapping):
        for coin, val in positions.items():
            if isinstance(val, Mapping):
                rec = dict(val)
                rec.setdefault("coin", str(coin))
                raw_items.append(rec)
            else:
                raw_items.append({"coin": str(coin), "notional_usd": _ensure_finite_float(val, f"positions[{coin!r}]")})
    elif isinstance(positions, Sequence) and not isinstance(positions, (str, bytes)):
        for idx, item in enumerate(positions):
            if not isinstance(item, Mapping):
                raise ValueError(f"positions[{idx}] must be a mapping, got {type(item).__name__}")
            raw_items.append(dict(item))
    else:
        raise ValueError(f"Unsupported positions type: {type(positions).__name__}")

    normalized: List[Dict[str, Any]] = []
    for idx, rec in enumerate(raw_items):
        coin = str(rec.get("coin") or rec.get("symbol") or f"ASSET_{idx}")
        if "notional_usd" in rec:
            notional = _ensure_finite_float(rec["notional_usd"], f"{coin}.notional_usd")
        elif "notional" in rec:
            notional = _ensure_finite_float(rec["notional"], f"{coin}.notional")
        elif "size" in rec and "price" in rec:
            notional = _ensure_finite_float(rec["size"], f"{coin}.size") * _ensure_finite_float(
                rec["price"], f"{coin}.price"
            )
        else:
            raise ValueError(f"Position {coin!r} requires 'notional_usd' (or 'size' and 'price')")

        asset_class = _classify_asset(coin, rec.get("asset_class"))
        venue = str(rec.get("venue") or default_venue).strip().lower()
        beta = _ensure_finite_float(rec.get("beta", 1.0), f"{coin}.beta")
        if beta < 0.0:
            raise ValueError(f"Position {coin!r} beta must be >= 0, got {beta}")

        if "maintenance_margin_rate" in rec:
            mmr = _ensure_finite_float(rec["maintenance_margin_rate"], f"{coin}.maintenance_margin_rate")
        elif "mmr" in rec:
            mmr = _ensure_finite_float(rec["mmr"], f"{coin}.mmr")
        else:
            if asset_class == "stable":
                mmr = 0.0
            elif asset_class in ("btc", "eth"):
                mmr = float(default_mmr)
            else:
                mmr = float(alt_mmr)
        if not (0.0 <= mmr <= 1.0):
            raise ValueError(f"Position {coin!r} mmr must lie in [0, 1], got {mmr}")

        if "initial_margin_rate" in rec:
            imr = _ensure_finite_float(rec["initial_margin_rate"], f"{coin}.initial_margin_rate")
        elif "imr" in rec:
            imr = _ensure_finite_float(rec["imr"], f"{coin}.imr")
        else:
            imr = min(1.0, mmr * float(imr_to_mmr))
        if not (0.0 <= imr <= 1.0):
            raise ValueError(f"Position {coin!r} imr must lie in [0, 1], got {imr}")

        normalized.append(
            {
                "coin": coin,
                "asset_class": asset_class,
                "venue": venue,
                "notional_usd": notional,
                "beta": beta,
                "mmr": mmr,
                "imr": imr,
            }
        )
    return normalized


def _normalize_venue_allocations(
    venue_allocations: Optional[Mapping[str, float]],
    positions: Sequence[Dict[str, Any]],
) -> Dict[str, float]:
    """Return normalized equity share per venue in [0, 1]."""
    if venue_allocations is not None:
        if not isinstance(venue_allocations, Mapping):
            raise ValueError("venue_allocations must be a mapping of venue -> allocation")
        cleaned: Dict[str, float] = {}
        for k, v in venue_allocations.items():
            fv = _ensure_finite_float(v, f"venue_allocations[{k!r}]")
            if fv < 0.0:
                raise ValueError(f"venue_allocations[{k!r}] must be >= 0, got {fv}")
            key = str(k).strip().lower()
            cleaned[key] = cleaned.get(key, 0.0) + fv
        total = sum(cleaned.values())
        if total <= 0.0:
            return cleaned
        if total > 1.0 + 1e-6:
            return {k: v / total for k, v in cleaned.items()}
        return cleaned

    # Infer proportionally from position venues if present, else single primary venue
    gross_by_venue: Dict[str, float] = {}
    for pos in positions:
        v = pos["venue"]
        gross_by_venue[v] = gross_by_venue.get(v, 0.0) + abs(pos["notional_usd"])
    total_g = sum(gross_by_venue.values())
    if total_g > 0.0:
        return {k: v / total_g for k, v in gross_by_venue.items()}
    return {"hyperliquid": 1.0}


def _scenario_asset_shock(pos: Dict[str, Any], scenario: Mapping[str, Any]) -> float:
    """Compute fractional price return for one position under a crisis scenario."""
    ac = pos["asset_class"]
    if ac == "btc":
        raw = float(scenario["btc_shock"]) * pos["beta"]
    elif ac == "eth":
        raw = float(scenario["eth_shock"]) * pos["beta"]
    elif ac == "stable":
        raw = float(scenario.get("stablecoin_shock", 0.0))
    else:
        raw = float(scenario["btc_shock"]) * float(scenario["alt_beta_to_btc"]) * pos["beta"]
    return max(-0.95, raw)


def run_crisis_replay(
    positions: Any,
    equity_usd: float,
    venue_allocations: Optional[Mapping[str, float]] = None,
    scenarios: Optional[Mapping[str, Mapping[str, Any]]] = None,
    *,
    base_slippage_bp: float = DEFAULT_BASE_SLIPPAGE_BP,
    margin_fit_threshold: float = DEFAULT_MARGIN_FIT_THRESHOLD,
    default_mmr: float = DEFAULT_MAJOR_MMR,
    alt_mmr: float = DEFAULT_ALT_MMR,
    imr_to_mmr: float = DEFAULT_IMR_TO_MMR,
) -> Dict[str, Any]:
    """Replay parameterized crypto crisis scenarios across a multi-asset/multi-venue book."""
    eq = _ensure_finite_float(equity_usd, "equity_usd")
    if eq <= 0.0:
        raise ValueError(f"equity_usd must be strictly positive, got {eq}")
    slip_bp = _ensure_finite_float(base_slippage_bp, "base_slippage_bp")
    if slip_bp < 0.0:
        raise ValueError(f"base_slippage_bp must be >= 0, got {slip_bp}")
    mf_thresh = _ensure_finite_float(margin_fit_threshold, "margin_fit_threshold")
    if not (0.0 < mf_thresh <= 1.0):
        raise ValueError(f"margin_fit_threshold must lie in (0, 1], got {mf_thresh}")

    pos_list = _normalize_positions(
        positions,
        default_mmr=default_mmr,
        alt_mmr=alt_mmr,
        imr_to_mmr=imr_to_mmr,
    )
    venue_shares = _normalize_venue_allocations(venue_allocations, pos_list)
    active_scenarios = CRISIS_SCENARIOS if scenarios is None else scenarios

    gross_before = sum(abs(p["notional_usd"]) for p in pos_list)
    net_before = sum(p["notional_usd"] for p in pos_list)
    long_before = sum(p["notional_usd"] for p in pos_list if p["notional_usd"] > 0.0)
    short_before = sum(-p["notional_usd"] for p in pos_list if p["notional_usd"] < 0.0)
    hedged_notional = min(long_before, short_before)

    scenario_results: Dict[str, Dict[str, Any]] = {}
    breached: List[str] = []

    for scen_key, scen in active_scenarios.items():
        scen_id = str(scen.get("id", scen_key))
        f_hourly = _ensure_finite_float(scen.get("funding_spike_hourly", 0.0), f"{scen_id}.funding_spike_hourly")
        horizon_h = _ensure_finite_float(scen.get("horizon_hours", 24.0), f"{scen_id}.horizon_hours")
        slip_mult = _ensure_finite_float(scen.get("slippage_multiplier", 1.0), f"{scen_id}.slippage_multiplier")
        corr_jump = _ensure_finite_float(scen.get("corr_to_one_jump", 0.0), f"{scen_id}.corr_to_one_jump")
        basis_bp = _ensure_finite_float(scen.get("basis_dislocation_bp", 0.0), f"{scen_id}.basis_dislocation_bp")
        cp_haircut = _ensure_finite_float(
            scen.get("counterparty_haircut_pct", 0.0), f"{scen_id}.counterparty_haircut_pct"
        )
        depeg_pct = _ensure_finite_float(
            scen.get("collateral_depeg_pct", 0.0), f"{scen_id}.collateral_depeg_pct"
        )
        adl_haircut_pct = _ensure_finite_float(
            scen.get("adl_haircut_pct", 0.0), f"{scen_id}.adl_haircut_pct"
        )
        affected_venues = [str(v).strip().lower() for v in (scen.get("affected_venues") or [])]

        price_pnl = 0.0
        funding_pnl = 0.0
        adl_loss = 0.0
        gross_after = 0.0
        mm_after = 0.0
        im_after = 0.0
        position_impacts: List[Dict[str, Any]] = []

        for p in pos_list:
            n_usd = p["notional_usd"]
            shock = _scenario_asset_shock(p, scen)
            p_pnl = n_usd * shock
            f_pnl = 0.0 if p["asset_class"] == "stable" else (-n_usd * f_hourly * horizon_h)
            pos_adl_loss = (adl_haircut_pct * p_pnl) if (adl_haircut_pct > 0.0 and p_pnl > 0.0) else 0.0
            n_after = abs(n_usd) * max(0.0, 1.0 + shock)

            price_pnl += p_pnl
            funding_pnl += f_pnl
            adl_loss += pos_adl_loss
            gross_after += n_after
            mm_after += n_after * p["mmr"]
            im_after += n_after * p["imr"]

            position_impacts.append(
                {
                    "coin": p["coin"],
                    "venue": p["venue"],
                    "asset_class": p["asset_class"],
                    "notional_before_usd": n_usd,
                    "shock_pct": shock,
                    "price_pnl_usd": p_pnl,
                    "funding_pnl_usd": f_pnl,
                    "adl_haircut_loss_usd": pos_adl_loss,
                    "notional_after_usd": n_after,
                }
            )

        basis_loss = hedged_notional * corr_jump * (basis_bp * 1e-4)

        # Counterparty insolvency haircut
        haircut_targets: List[str] = []
        cp_loss = 0.0
        if cp_haircut > 0.0 and venue_shares:
            matched = [v for v in affected_venues if v in venue_shares and venue_shares[v] > 0.0]
            if matched:
                haircut_targets = sorted(matched)
                cp_loss = sum(venue_shares[v] * eq * cp_haircut for v in haircut_targets)
            else:
                # Apply worst-case single-venue counterparty shock to largest venue (deterministic tie-break)
                largest_venue = sorted(venue_shares.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
                if venue_shares[largest_venue] > 0.0:
                    haircut_targets = [largest_venue]
                    cp_loss = venue_shares[largest_venue] * eq * cp_haircut

        depeg_loss = eq * depeg_pct
        venue_haircut_loss = cp_loss + depeg_loss

        eq_pre_liq = eq + price_pnl + funding_pnl - basis_loss - venue_haircut_loss - adl_loss

        # Forced liquidation / margin-fit slippage
        stressed_cost_rate = (slip_bp * 1e-4) * slip_mult
        stressed_exit_cost = gross_after * stressed_cost_rate
        if gross_after <= 0.0:
            forced_liq_frac = 0.0
        elif eq_pre_liq <= mm_after or eq_pre_liq <= 0.0:
            forced_liq_frac = 1.0
        elif im_after > 0.0 and (im_after / eq_pre_liq) > mf_thresh:
            forced_liq_frac = min(1.0, max(0.0, 1.0 - (mf_thresh * eq_pre_liq) / im_after))
        else:
            forced_liq_frac = 0.0
        forced_liq_slip = forced_liq_frac * stressed_exit_cost

        eq_after = eq_pre_liq - forced_liq_slip
        shock_pnl_usd = eq_after - eq
        shock_pnl_pct = shock_pnl_usd / eq
        survived = bool((eq_after > mm_after) and (eq_after > 0.0))
        insolvent = bool(eq_after <= 0.0)

        if im_after <= 0.0:
            margin_util_after = 0.0
        elif eq_after <= 0.0:
            margin_util_after = _MAX_UTIL_CAP
        else:
            margin_util_after = min(_MAX_UTIL_CAP, im_after / eq_after)

        if mm_after <= 0.0:
            mm_util_after = 0.0
        elif eq_after <= 0.0:
            mm_util_after = _MAX_UTIL_CAP
        else:
            mm_util_after = min(_MAX_UTIL_CAP, mm_after / eq_after)

        eq_buffer = eq_after - mm_after
        if gross_after <= 0.0:
            liq_dist = 1.0 if eq_after > 0.0 else 0.0
        else:
            liq_dist = max(0.0, eq_buffer / gross_after)

        if not survived:
            breached.append(scen_id)

        scenario_results[scen_id] = {
            "scenario_id": scen_id,
            "name": str(scen.get("name", scen_id)),
            "date": str(scen.get("date", "")),
            "shock_pnl_usd": shock_pnl_usd,
            "shock_pnl_pct": shock_pnl_pct,
            "price_pnl_usd": price_pnl,
            "funding_pnl_usd": funding_pnl,
            "basis_dislocation_loss_usd": basis_loss,
            "venue_haircut_loss_usd": venue_haircut_loss,
            "counterparty_insolvency_loss_usd": cp_loss,
            "collateral_depeg_loss_usd": depeg_loss,
            "haircut_target_venues": haircut_targets,
            "adl_haircut_loss_usd": adl_loss,
            "forced_liquidation_slippage_usd": forced_liq_slip,
            "stressed_exit_cost_usd": stressed_exit_cost,
            "forced_liquidation_fraction": forced_liq_frac,
            "equity_before_usd": eq,
            "equity_after_usd": eq_after,
            "gross_after_usd": gross_after,
            "maintenance_margin_after_usd": mm_after,
            "initial_margin_after_usd": im_after,
            "margin_utilization_after": margin_util_after,
            "mm_utilization_after": mm_util_after,
            "liquidation_distance_pct": liq_dist,
            "equity_buffer_usd": eq_buffer,
            "survived": survived,
            "insolvent": insolvent,
            "corr_to_one_jump": corr_jump,
            "slippage_multiplier": slip_mult,
            "position_impacts": position_impacts,
        }

    if scenario_results:
        worst_id, worst_rec = min(
            scenario_results.items(), key=lambda kv: (kv[1]["shock_pnl_usd"], kv[0])
        )
        max_haircut = max(r["venue_haircut_loss_usd"] for r in scenario_results.values())
        min_liq_dist = min(r["liquidation_distance_pct"] for r in scenario_results.values())
    else:
        worst_id, worst_rec = "", {"shock_pnl_usd": 0.0, "shock_pnl_pct": 0.0}
        max_haircut = 0.0
        min_liq_dist = 1.0

    return _sanitize_json(
        {
            "equity_usd": eq,
            "gross_notional_usd": gross_before,
            "net_notional_usd": net_before,
            "gross_leverage": gross_before / eq,
            "venue_allocations": venue_shares,
            "scenarios": scenario_results,
            "summary": {
                "n_scenarios": len(scenario_results),
                "n_survived": len(scenario_results) - len(breached),
                "n_breached": len(breached),
                "all_survived": len(breached) == 0,
                "breached_scenarios": breached,
                "worst_scenario": worst_id,
                "worst_shock_pnl_usd": worst_rec["shock_pnl_usd"],
                "worst_shock_pnl_pct": worst_rec["shock_pnl_pct"],
                "max_venue_haircut_loss_usd": max_haircut,
                "min_liquidation_distance_pct": min_liq_dist,
            },
        }
    )


def _adl_band(score: float, watch: float = DEFAULT_ADL_WATCH, high: float = DEFAULT_ADL_HIGH) -> str:
    if score >= high:
        return "HIGH"
    if score >= watch:
        return "WATCH"
    return "LOW"


def _venue_state_at_shock(
    pos_list: Sequence[Dict[str, Any]],
    collateral: float,
    shock: float,
    adl_watch: float,
    adl_high: float,
) -> Dict[str, Any]:
    """Evaluate venue equity, maintenance/initial margin, liquidation, and ADL band at shock s."""
    pnl_total = 0.0
    gross_after = 0.0
    mm_after = 0.0
    im_after = 0.0
    per_pos: List[Tuple[float, float, float, float]] = []

    for p in pos_list:
        n_usd = p["notional_usd"]
        s_i = 0.0 if p["asset_class"] == "stable" else max(-1.0, shock * p["beta"])
        pnl_i = n_usd * s_i
        n_after = abs(n_usd) * max(0.0, 1.0 + s_i)
        pnl_total += pnl_i
        gross_after += n_after
        mm_after += n_after * p["mmr"]
        im_after += n_after * p["imr"]
        per_pos.append((n_usd, s_i, pnl_i, n_after))

    eq_after = collateral + pnl_total
    liquidated = bool(gross_after > 0.0 and (eq_after <= mm_after or eq_after <= 0.0))

    # Hyperliquid verified ADL sorting index (apex/adl.py)
    max_adl = 0.0
    if eq_after > 0.0:
        for n_usd, s_i, pnl_i, n_after in per_pos:
            if pnl_i <= 0.0 or n_after <= 0.0:
                continue
            if n_usd > 0.0:
                gain = max(1.0, 1.0 + s_i)
            else:
                gain = 1.0 / max(1.0 + s_i, 1e-6)
            score = gain * (n_after / eq_after)
            if score > max_adl:
                max_adl = score

    mm_util = (
        0.0
        if mm_after <= 0.0
        else (_MAX_UTIL_CAP if eq_after <= 0.0 else min(_MAX_UTIL_CAP, mm_after / eq_after))
    )
    im_util = (
        0.0
        if im_after <= 0.0
        else (_MAX_UTIL_CAP if eq_after <= 0.0 else min(_MAX_UTIL_CAP, im_after / eq_after))
    )

    return {
        "shock_pct": shock,
        "pnl_usd": pnl_total,
        "equity_after_usd": eq_after,
        "gross_after_usd": gross_after,
        "maintenance_margin_usd": mm_after,
        "initial_margin_usd": im_after,
        "mm_utilization": mm_util,
        "im_utilization": im_util,
        "equity_buffer_usd": eq_after - mm_after,
        "liquidated": liquidated,
        "adl_score": max_adl,
        "adl_band": _adl_band(max_adl, watch=adl_watch, high=adl_high),
    }


def _exact_liquidation_threshold(
    pos_list: Sequence[Dict[str, Any]],
    collateral: float,
    direction: int,
) -> Optional[float]:
    """Find exact shock s in (-1, 0] (direction=-1) or [0, 10] (direction=+1) where E(s) = MM(s)."""
    if not pos_list or sum(abs(p["notional_usd"]) for p in pos_list) <= 0.0:
        return None

    def buffer_at(s: float) -> float:
        eq = collateral
        mm = 0.0
        for p in pos_list:
            s_i = 0.0 if p["asset_class"] == "stable" else max(-1.0, s * p["beta"])
            eq += p["notional_usd"] * s_i
            mm += abs(p["notional_usd"]) * max(0.0, 1.0 + s_i) * p["mmr"]
        return eq - mm

    b0 = buffer_at(0.0)
    if b0 <= 0.0:
        return 0.0

    # Try closed-form linear root first (exact when 1 + s * beta_i > 0 for all legs)
    denom = sum(
        (0.0 if p["asset_class"] == "stable" else p["beta"] * (p["notional_usd"] - abs(p["notional_usd"]) * p["mmr"]))
        for p in pos_list
    )
    if abs(denom) > 1e-15:
        s_lin = -b0 / denom
        if direction < 0 and (-1.0 < s_lin < 0.0):
            if all((p["asset_class"] == "stable") or (1.0 + s_lin * p["beta"] > 0.0) for p in pos_list):
                return float(s_lin)
        elif direction > 0 and (0.0 < s_lin <= 10.0):
            if all((p["asset_class"] == "stable") or (1.0 + s_lin * p["beta"] > 0.0) for p in pos_list):
                return float(s_lin)

    # Piecewise-linear fallback via bracketed bisection
    hi_bound = -1.0 if direction < 0 else 10.0
    if buffer_at(hi_bound) > 0.0:
        return None
    lo, hi = 0.0, hi_bound
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if buffer_at(mid) > 0.0:
            lo = mid
        else:
            hi = mid
    return float(hi)


def venue_margin_liquidation_ladder(
    positions_by_venue: Mapping[str, Any],
    collateral_by_venue: Mapping[str, float],
    shock_grid: Sequence[float] = (-0.50, -0.35, -0.25, -0.15, -0.10, -0.05, 0.05, 0.10, 0.25, 0.50),
    *,
    default_mmr: float = DEFAULT_MAJOR_MMR,
    alt_mmr: float = DEFAULT_ALT_MMR,
    imr_to_mmr: float = DEFAULT_IMR_TO_MMR,
    adl_watch: float = DEFAULT_ADL_WATCH,
    adl_high: float = DEFAULT_ADL_HIGH,
) -> Dict[str, Any]:
    """Compute cross-venue margin & liquidation stress ladder with ADL risk bands."""
    if not isinstance(positions_by_venue, Mapping) or not isinstance(collateral_by_venue, Mapping):
        raise ValueError("positions_by_venue and collateral_by_venue must be mappings")
    grid = [_ensure_finite_float(s, "shock_grid") for s in shock_grid]
    if not grid:
        raise ValueError("shock_grid must be non-empty")
    for s in grid:
        if s <= -1.0:
            raise ValueError(f"shock_grid entries must be > -1.0, got {s}")
    grid_sorted = sorted(grid)

    all_venues = sorted({str(v).strip().lower() for v in positions_by_venue} | {str(v).strip().lower() for v in collateral_by_venue})
    if not all_venues:
        raise ValueError("At least one venue must be provided")

    pos_lookup = {str(k).strip().lower(): v for k, v in positions_by_venue.items()}
    col_lookup = {str(k).strip().lower(): _ensure_finite_float(v, f"collateral_by_venue[{k!r}]") for k, v in collateral_by_venue.items()}

    venue_reports: Dict[str, Dict[str, Any]] = {}
    all_positions: List[Dict[str, Any]] = []
    total_collateral = 0.0

    for venue in all_venues:
        col = col_lookup.get(venue, 0.0)
        if col < 0.0:
            raise ValueError(f"Collateral for venue {venue!r} must be >= 0, got {col}")
        v_positions = _normalize_positions(
            pos_lookup.get(venue, {}),
            default_venue=venue,
            default_mmr=default_mmr,
            alt_mmr=alt_mmr,
            imr_to_mmr=imr_to_mmr,
        )
        all_positions.extend(v_positions)
        total_collateral += col

        gross_v = sum(abs(p["notional_usd"]) for p in v_positions)
        net_v = sum(p["notional_usd"] for p in v_positions)

        ladder_rows = [
            _venue_state_at_shock(v_positions, col, s, adl_watch=adl_watch, adl_high=adl_high)
            for s in grid_sorted
        ]

        neg_breaches = [row["shock_pct"] for row in ladder_rows if row["shock_pct"] < 0.0 and row["liquidated"]]
        pos_breaches = [row["shock_pct"] for row in ladder_rows if row["shock_pct"] > 0.0 and row["liquidated"]]
        first_down = max(neg_breaches) if neg_breaches else None  # closest negative shock to 0
        first_up = min(pos_breaches) if pos_breaches else None  # closest positive shock to 0

        candidates = [x for x in (first_down, first_up) if x is not None]
        first_any = min(candidates, key=lambda x: (abs(x), x)) if candidates else None

        exact_down = _exact_liquidation_threshold(v_positions, col, direction=-1)
        exact_up = _exact_liquidation_threshold(v_positions, col, direction=+1)

        max_adl_score = max((row["adl_score"] for row in ladder_rows), default=0.0)
        max_adl_band = _adl_band(max_adl_score, watch=adl_watch, high=adl_high)

        venue_reports[venue] = {
            "venue": venue,
            "collateral_usd": col,
            "gross_notional_usd": gross_v,
            "net_notional_usd": net_v,
            "gross_leverage": (gross_v / col) if col > 0.0 else (0.0 if gross_v == 0.0 else _MAX_UTIL_CAP),
            "first_downside_liquidation_shock": first_down,
            "first_upside_liquidation_shock": first_up,
            "first_liquidation_shock": first_any,
            "exact_downside_liquidation_shock": exact_down,
            "exact_upside_liquidation_shock": exact_up,
            "max_adl_score": max_adl_score,
            "max_adl_band": max_adl_band,
            "ladder": ladder_rows,
        }

    # Aggregate portfolio ladder (cross-margin view)
    agg_ladder = [
        _venue_state_at_shock(all_positions, total_collateral, s, adl_watch=adl_watch, adl_high=adl_high)
        for s in grid_sorted
    ]
    venue_breach_pairs = [
        (abs(rep["first_liquidation_shock"]), rep["first_liquidation_shock"], v)
        for v, rep in venue_reports.items()
        if rep["first_liquidation_shock"] is not None
    ]
    if venue_breach_pairs:
        venue_breach_pairs.sort(key=lambda t: (t[0], t[2]))
        first_any_venue_shock: Optional[float] = venue_breach_pairs[0][1]
        worst_venue: Optional[str] = venue_breach_pairs[0][2]
    else:
        first_any_venue_shock = None
        worst_venue = max(venue_reports.keys(), key=lambda v: (venue_reports[v]["gross_leverage"], v))

    max_port_adl = max((rep["max_adl_score"] for rep in venue_reports.values()), default=0.0)

    return _sanitize_json(
        {
            "shock_grid": grid_sorted,
            "venues": venue_reports,
            "portfolio": {
                "total_collateral_usd": total_collateral,
                "total_gross_notional_usd": sum(abs(p["notional_usd"]) for p in all_positions),
                "total_net_notional_usd": sum(p["notional_usd"] for p in all_positions),
                "first_any_venue_liquidation_shock": first_any_venue_shock,
                "worst_venue": worst_venue,
                "max_adl_score": max_port_adl,
                "max_adl_band": _adl_band(max_port_adl, watch=adl_watch, high=adl_high),
                "aggregate_ladder": agg_ladder,
            },
        }
    )


# ---------------------------------------------------------------------------
# 5. Ledoit-Wolf Shrinkage Covariance Estimator (Pure NumPy, Guaranteed PSD)
# ---------------------------------------------------------------------------


def ledoit_wolf_cov(
    returns_matrix: Any,
    *,
    return_shrinkage: bool = False,
) -> Union[np.ndarray, Tuple[np.ndarray, float]]:
    """Pure numpy Ledoit-Wolf (2004) analytical shrinkage covariance estimator.

    Shrinks the sample covariance matrix S = (1/T) Y^T Y toward the scaled identity
    target F = (tr(S)/p) I_p with optimal analytical intensity alpha in [0, 1].
    Guaranteed symmetric positive semi-definite (even when T < p).
    """
    x = _as_finite_2d(returns_matrix, "returns_matrix", min_rows=2, min_cols=1)
    t_obs, p_assets = x.shape

    y = x - np.mean(x, axis=0, keepdims=True)
    sample_cov = (y.T @ y) / float(t_obs)
    sample_cov = 0.5 * (sample_cov + sample_cov.T)

    mu_tr = float(np.trace(sample_cov)) / float(p_assets)
    target = mu_tr * np.eye(p_assets, dtype=np.float64)

    diff = sample_cov - target
    delta_sq = float(np.sum(diff * diff))

    if delta_sq <= 1e-18:
        shrinkage = 0.0
        shrunk = sample_cov.copy()
    else:
        row_sq_norms = np.sum(y * y, axis=1)
        beta_bar_sq = float(
            np.sum(row_sq_norms * row_sq_norms) / float(t_obs * t_obs)
            - np.sum(sample_cov * sample_cov) / float(t_obs)
        )
        beta_sq = min(max(0.0, beta_bar_sq), delta_sq)
        shrinkage = float(min(1.0, max(0.0, beta_sq / delta_sq)))
        shrunk = (1.0 - shrinkage) * sample_cov + shrinkage * target

    shrunk = 0.5 * (shrunk + shrunk.T)
    eigvals, eigvecs = np.linalg.eigh(shrunk)
    if float(np.min(eigvals)) < 0.0:
        eigvals = np.maximum(eigvals, 0.0)
        shrunk = (eigvecs * eigvals) @ eigvecs.T
        shrunk = 0.5 * (shrunk + shrunk.T)

    if return_shrinkage:
        return shrunk, shrinkage
    return shrunk


# ---------------------------------------------------------------------------
# 6. Hierarchical Risk Parity (López de Prado 2016) + Cap Projection
# ---------------------------------------------------------------------------


def _ivp_weights(cov_sub: np.ndarray) -> np.ndarray:
    """Inverse-variance portfolio weights on a covariance submatrix."""
    diag = np.maximum(np.diag(cov_sub), 0.0)
    if np.all(diag <= 1e-18):
        return np.full(diag.shape[0], 1.0 / float(diag.shape[0]), dtype=np.float64)
    inv_var = np.where(diag > 1e-18, 1.0 / np.maximum(diag, 1e-18), 0.0)
    total = float(np.sum(inv_var))
    if total <= 0.0:
        return np.full(diag.shape[0], 1.0 / float(diag.shape[0]), dtype=np.float64)
    return inv_var / total


def _cluster_variance(cov: np.ndarray, indices: Sequence[int]) -> float:
    sub = cov[np.ix_(indices, indices)]
    w = _ivp_weights(sub)
    return float(max(0.0, w @ sub @ w))


def _project_nonneg_caps(raw_weights: np.ndarray, target_sum: float, max_weight: float) -> np.ndarray:
    """Iterative water-filling projection enforcing 0 <= w_i <= max_weight and sum(w) = min(target, p*max)."""
    p = raw_weights.shape[0]
    w = np.maximum(raw_weights.astype(np.float64, copy=True), 0.0)
    feasible_sum = min(float(target_sum), float(p) * float(max_weight))
    if feasible_sum <= 0.0:
        return np.zeros(p, dtype=np.float64)

    total = float(np.sum(w))
    if total <= 1e-18:
        w[:] = feasible_sum / float(p)
    else:
        w *= feasible_sum / total

    pinned = np.zeros(p, dtype=bool)
    for _ in range(p + 2):
        over = (~pinned) & (w > max_weight + 1e-13)
        if not np.any(over):
            break
        pinned |= over
        w[pinned] = max_weight
        remaining = feasible_sum - float(np.sum(w[pinned]))
        free = ~pinned
        if not np.any(free) or remaining <= 1e-15:
            w[free] = 0.0
            break
        free_sum = float(np.sum(w[free]))
        if free_sum <= 1e-18:
            w[free] = remaining / float(np.sum(free))
        else:
            w[free] *= remaining / free_sum

    w = np.clip(w, 0.0, max_weight)
    return w


def allocate_hrp(
    returns_matrix: Any,
    asset_names: Sequence[str],
    max_weight: float = 0.35,
    gross_cap: float = 2.0,
    target_gross: Optional[float] = None,
) -> Dict[str, Any]:
    """López de Prado Hierarchical Risk Parity with Ledoit-Wolf covariance and iterative cap projection."""
    x = _as_finite_2d(returns_matrix, "returns_matrix", min_rows=2, min_cols=1)
    p = x.shape[1]
    names = [str(a) for a in asset_names]
    if len(names) != p:
        raise ValueError(f"asset_names length ({len(names)}) must match matrix columns ({p})")
    if len(set(names)) != p:
        raise ValueError("asset_names must be unique")

    w_max = _ensure_finite_float(max_weight, "max_weight")
    g_cap = _ensure_finite_float(gross_cap, "gross_cap")
    if w_max < 0.0:
        raise ValueError(f"max_weight must be >= 0, got {w_max}")
    if g_cap < 0.0:
        raise ValueError(f"gross_cap must be >= 0, got {g_cap}")
    if target_gross is None:
        eff_target = min(1.0, g_cap)
    else:
        t_gross = _ensure_finite_float(target_gross, "target_gross")
        if t_gross < 0.0:
            raise ValueError(f"target_gross must be >= 0, got {t_gross}")
        eff_target = min(t_gross, g_cap)

    cov, shrinkage = ledoit_wolf_cov(x, return_shrinkage=True)
    ivp_raw = _ivp_weights(cov)
    ivp_capped = _project_nonneg_caps(ivp_raw, eff_target, w_max)

    if p == 1:
        sort_ix = [0]
        w_hrp = _project_nonneg_caps(np.array([1.0], dtype=np.float64), eff_target, w_max)
    else:
        # Step 1: Correlation & distance matrix d_ij = sqrt(0.5 * (1 - rho_ij))
        std = np.sqrt(np.maximum(np.diag(cov), 0.0))
        denom = np.outer(std, std)
        corr = np.zeros((p, p), dtype=np.float64)
        valid = denom > 1e-18
        corr[valid] = cov[valid] / denom[valid]
        corr = np.clip(0.5 * (corr + corr.T), -1.0, 1.0)
        np.fill_diagonal(corr, 1.0)

        dist = np.sqrt(np.maximum(0.0, 0.5 * (1.0 - corr)))
        dist = 0.5 * (dist + dist.T)
        np.fill_diagonal(dist, 0.0)

        # Step 2: Single-linkage hierarchical clustering
        condensed = squareform(dist, checks=False)
        link = linkage(condensed, method="single")

        # Step 3: Quasi-diagonalization (dendrogram leaf seriation)
        sort_ix = [int(i) for i in leaves_list(link)]

        # Step 4: Recursive bisection
        w_ordered = np.ones(p, dtype=np.float64)
        clusters: List[List[int]] = [list(range(p))]
        while clusters:
            next_clusters: List[List[int]] = []
            for cl in clusters:
                if len(cl) <= 1:
                    continue
                mid = len(cl) // 2
                left_pos = cl[:mid]
                right_pos = cl[mid:]
                left_orig = [sort_ix[pos] for pos in left_pos]
                right_orig = [sort_ix[pos] for pos in right_pos]
                v_left = _cluster_variance(cov, left_orig)
                v_right = _cluster_variance(cov, right_orig)
                v_sum = v_left + v_right
                alpha = 0.5 if v_sum <= 1e-18 else (1.0 - v_left / v_sum)
                w_ordered[left_pos] *= alpha
                w_ordered[right_pos] *= 1.0 - alpha
                if len(left_pos) > 1:
                    next_clusters.append(left_pos)
                if len(right_pos) > 1:
                    next_clusters.append(right_pos)
            clusters = next_clusters

        w_raw = np.empty(p, dtype=np.float64)
        for pos, orig_idx in enumerate(sort_ix):
            w_raw[orig_idx] = w_ordered[pos]
        w_hrp = _project_nonneg_caps(w_raw, eff_target, w_max)

    gross_w = float(np.sum(np.abs(w_hrp)))
    port_vol = float(math.sqrt(max(0.0, float(w_hrp @ cov @ w_hrp))))
    ivp_vol = float(math.sqrt(max(0.0, float(ivp_capped @ cov @ ivp_capped))))
    if gross_w > 1e-12:
        norm_w = w_hrp / gross_w
        eff_n = float(1.0 / np.sum(norm_w * norm_w))
    else:
        eff_n = 0.0

    return _sanitize_json(
        {
            "weights": {names[i]: float(w_hrp[i]) for i in range(p)},
            "ordered_assets": [names[i] for i in sort_ix],
            "gross_weight": gross_w,
            "target_gross": eff_target,
            "max_weight_applied": w_max,
            "gross_cap_applied": g_cap,
            "portfolio_vol": port_vol,
            "annualized_vol": port_vol * math.sqrt(ANNUALIZATION_DAYS),
            "ivp_weights": {names[i]: float(ivp_capped[i]) for i in range(p)},
            "ivp_vol": ivp_vol,
            "effective_n_assets": eff_n,
            "shrinkage_intensity": shrinkage,
        }
    )


# ---------------------------------------------------------------------------
# 7. Capped Fractional-Kelly Allocator with Turnover Cost (ADMM + Dykstra)
# ---------------------------------------------------------------------------


def _project_l1_ball(v: np.ndarray, radius: float) -> np.ndarray:
    """Exact Euclidean projection onto the L1 ball {x : ||x||_1 <= radius} (Duchi et al. 2008)."""
    if radius <= 0.0:
        return np.zeros_like(v)
    abs_v = np.abs(v)
    if float(np.sum(abs_v)) <= radius:
        return v.copy()
    u = np.sort(abs_v)[::-1]
    cssv = np.cumsum(u) - radius
    ind = np.arange(1, u.shape[0] + 1, dtype=np.float64)
    cond = u - cssv / ind > 0.0
    rho = int(np.nonzero(cond)[0][-1])
    theta = float(cssv[rho]) / float(rho + 1)
    return np.sign(v) * np.maximum(abs_v - theta, 0.0)


def _project_net_slab(v: np.ndarray, net_cap: float) -> np.ndarray:
    """Exact Euclidean projection onto the slab {x : |sum(x)| <= net_cap}."""
    s = float(np.sum(v))
    if abs(s) <= net_cap:
        return v.copy()
    excess = s - math.copysign(net_cap, s)
    return v - (excess / float(v.shape[0]))


def _project_constraints_dykstra(
    x0: np.ndarray,
    max_abs_weight: float,
    gross_cap: float,
    net_cap: float,
    venue_slices: Optional[List[Tuple[np.ndarray, float]]] = None,
    max_proj_iter: int = 250,
    proj_tol: float = 1e-13,
) -> np.ndarray:
    """Exact Euclidean projection onto intersection of box, L1 gross, net slab, and venue L1 caps."""
    if max_abs_weight <= 0.0 or gross_cap <= 0.0:
        return np.zeros_like(x0)

    def _proj_venue(v: np.ndarray) -> np.ndarray:
        if not venue_slices:
            return v.copy()
        out = v.copy()
        for idxs, cap in venue_slices:
            out[idxs] = _project_l1_ball(out[idxs], cap)
        return out

    projectors = [
        lambda v: np.clip(v, -max_abs_weight, max_abs_weight),
        lambda v: _project_l1_ball(v, gross_cap),
        lambda v: _project_net_slab(v, net_cap),
    ]
    if venue_slices:
        projectors.append(_proj_venue)

    x = x0.astype(np.float64, copy=True)
    increments = [np.zeros_like(x) for _ in projectors]

    for _ in range(max_proj_iter):
        x_prev = x.copy()
        inc_delta = 0.0
        for k, proj in enumerate(projectors):
            y = x + increments[k]
            x = proj(y)
            new_inc = y - x
            step_inc = float(np.max(np.abs(new_inc - increments[k])))
            if step_inc > inc_delta:
                inc_delta = step_inc
            increments[k] = new_inc
        # Birgin-Raydan (2005) exact stopping rule: both primal iterate and all dual
        # increments must stabilize (x alone can repeat while box increments drain).
        if float(np.max(np.abs(x - x_prev))) <= proj_tol and inc_delta <= proj_tol:
            break

    # Final star-shaped radial safeguard: every constraint contains 0 and is symmetric,
    # so radial scaling by 1 / max_ratio strictly satisfies every cap simultaneously.
    ratio = 1.0
    max_a = float(np.max(np.abs(x)))
    if max_a > max_abs_weight:
        ratio = max(ratio, max_a / max_abs_weight)
    gross = float(np.sum(np.abs(x)))
    if gross > gross_cap:
        ratio = max(ratio, gross / gross_cap)
    net = abs(float(np.sum(x)))
    if net_cap > 0.0 and net > net_cap:
        ratio = max(ratio, net / net_cap)
    if venue_slices:
        for idxs, cap in venue_slices:
            vg = float(np.sum(np.abs(x[idxs])))
            if cap <= 0.0 and vg > 0.0:
                x[idxs] = 0.0
            elif cap > 0.0 and vg > cap:
                ratio = max(ratio, vg / cap)
    if ratio > 1.0:
        x = x / ratio
    if net_cap == 0.0 and abs(float(np.sum(x))) > 1e-12:
        # Re-center if net_cap == 0 had tiny residual drift and radially trim to box/gross
        x = x - float(np.mean(x))
        r2 = 1.0
        ma = float(np.max(np.abs(x)))
        if ma > max_abs_weight:
            r2 = max(r2, ma / max_abs_weight)
        gr = float(np.sum(np.abs(x)))
        if gr > gross_cap:
            r2 = max(r2, gr / gross_cap)
        if venue_slices:
            for idxs, cap in venue_slices:
                vg = float(np.sum(np.abs(x[idxs])))
                if cap > 0.0 and vg > cap:
                    r2 = max(r2, vg / cap)
        if r2 > 1.0:
            x = x / r2
    return x


def _soft_threshold(v: np.ndarray, tau: float) -> np.ndarray:
    if tau <= 0.0:
        return v.copy()
    return np.sign(v) * np.maximum(np.abs(v) - tau, 0.0)


def allocate_fractional_kelly(
    mu: Union[Sequence[float], Mapping[str, float]],
    cov: Any,
    kelly_fraction: float = 0.25,
    prev_weights: Optional[Union[Sequence[float], Mapping[str, float]]] = None,
    turnover_cost_bp: float = 10.0,
    gross_cap: float = 2.0,
    net_cap: float = 0.5,
    max_abs_weight: float = 0.05,
    *,
    asset_names: Optional[Sequence[str]] = None,
    venue_map: Optional[Mapping[str, str]] = None,
    max_venue_gross: Optional[Union[float, Mapping[str, float]]] = None,
    max_iter: int = 2000,
    tol: float = 1e-9,
) -> Dict[str, Any]:
    """Deterministic capped fractional-Kelly optimizer with L1 turnover drag and hard caps.

    Solves:
        max_w   mu^T w - (1 / (2 * kelly_fraction)) * w^T cov w - c * ||w - prev_weights||_1
        s.t.    |w_i| <= max_abs_weight,  ||w||_1 <= gross_cap,  |sum(w)| <= net_cap,
                and optional per-venue gross cap ||w_{S_v}||_1 <= max_venue_gross[v].

    When prev_weights is None, performs a fresh allocation (c = 0, exact f_K * cov^{-1} * mu
    when constraints do not bind). When prev_weights is supplied, applies one-way turnover
    penalty c = turnover_cost_bp * 1e-4 around prev_weights.
    """
    if isinstance(mu, Mapping):
        names = [str(k) for k in mu.keys()] if asset_names is None else [str(a) for a in asset_names]
        mu_vec = _as_finite_1d([mu[k] for k in names], "mu", min_len=1)
    else:
        mu_vec = _as_finite_1d(mu, "mu", min_len=1)
        names = (
            [f"asset_{i}" for i in range(mu_vec.shape[0])]
            if asset_names is None
            else [str(a) for a in asset_names]
        )

    p = mu_vec.shape[0]
    if len(names) != p:
        raise ValueError(f"asset_names length ({len(names)}) must match mu length ({p})")
    if len(set(names)) != p:
        raise ValueError("asset_names must be unique")

    cov_mat = _as_finite_2d(cov, "cov", min_rows=p, min_cols=p)
    if cov_mat.shape != (p, p):
        raise ValueError(f"cov shape {cov_mat.shape} must be ({p}, {p})")
    cov_sym = 0.5 * (cov_mat + cov_mat.T)
    eigvals = np.linalg.eigvalsh(cov_sym)
    if float(np.min(eigvals)) < -1e-8:
        raise ValueError(f"cov must be positive semi-definite (min eigenvalue {float(np.min(eigvals)):.3e})")
    if float(np.min(eigvals)) < 0.0:
        ev, vecs = np.linalg.eigh(cov_sym)
        cov_sym = (vecs * np.maximum(ev, 0.0)) @ vecs.T
        cov_sym = 0.5 * (cov_sym + cov_sym.T)

    f_k = _ensure_finite_float(kelly_fraction, "kelly_fraction")
    tc_bp = _ensure_finite_float(turnover_cost_bp, "turnover_cost_bp")
    g_cap = _ensure_finite_float(gross_cap, "gross_cap")
    n_cap = _ensure_finite_float(net_cap, "net_cap")
    w_cap = _ensure_finite_float(max_abs_weight, "max_abs_weight")
    if f_k < 0.0:
        raise ValueError(f"kelly_fraction must be >= 0, got {f_k}")
    if tc_bp < 0.0:
        raise ValueError(f"turnover_cost_bp must be >= 0, got {tc_bp}")
    if g_cap < 0.0 or n_cap < 0.0 or w_cap < 0.0:
        raise ValueError("gross_cap, net_cap, and max_abs_weight must be >= 0")

    has_prev = prev_weights is not None
    if prev_weights is None:
        w_prev = np.zeros(p, dtype=np.float64)
        c_turn = 0.0
    elif isinstance(prev_weights, Mapping):
        w_prev = _as_finite_1d([prev_weights.get(name, 0.0) for name in names], "prev_weights", min_len=p)
        c_turn = tc_bp * 1e-4
    else:
        w_prev = _as_finite_1d(prev_weights, "prev_weights", min_len=p)
        if w_prev.shape[0] != p:
            raise ValueError(f"prev_weights length ({w_prev.shape[0]}) must match mu length ({p})")
        c_turn = tc_bp * 1e-4

    # Optional venue concentration caps
    venue_slices: List[Tuple[np.ndarray, float]] = []
    venue_to_indices: Dict[str, List[int]] = {}
    venue_notes: List[str] = []
    venue_cap_default_bucket_used = False
    max_venue_gross_cap_out: Optional[Union[float, Dict[str, float]]] = None

    if venue_map is not None and len(venue_map) > 0:
        unmapped_assets: List[str] = []
        norm_mvg: Optional[Dict[str, float]] = None
        if max_venue_gross is not None and isinstance(max_venue_gross, Mapping):
            if len(max_venue_gross) == 0:
                raise ValueError("max_venue_gross mapping must be non-empty")
            norm_mvg = {}
            for k, v_raw in max_venue_gross.items():
                vk = str(k).strip().lower()
                if not vk:
                    raise ValueError("max_venue_gross venue key must be non-empty")
                vcap = _ensure_finite_float(v_raw, f"max_venue_gross[{k!r}]")
                if vcap < 0.0:
                    raise ValueError(f"max_venue_gross[{k!r}] must be >= 0, got {vcap}")
                norm_mvg[vk] = vcap

        unmapped_bucket = (
            "default"
            if (norm_mvg is not None and "default" in norm_mvg and "__default__" not in norm_mvg)
            else "__default__"
        )
        for i, name in enumerate(names):
            raw_v = venue_map.get(name)
            if raw_v is None or not str(raw_v).strip():
                unmapped_assets.append(name)
                v = unmapped_bucket
            else:
                v = str(raw_v).strip().lower()
            venue_to_indices.setdefault(v, []).append(i)

        if max_venue_gross is not None:
            if norm_mvg is not None:
                max_venue_gross_cap_out = norm_mvg
                explicit_default_cap: Optional[float] = None
                if "default" in norm_mvg:
                    explicit_default_cap = norm_mvg["default"]
                elif "__default__" in norm_mvg:
                    explicit_default_cap = norm_mvg["__default__"]
                conservative_fallback_cap = min(norm_mvg.values())

                if unmapped_assets and explicit_default_cap is None:
                    venue_cap_default_bucket_used = True
                    venue_notes.append(
                        f"venue_map omitted {len(unmapped_assets)} asset(s) ({', '.join(unmapped_assets)}) "
                        f"while max_venue_gross mapping lacked an explicit default cap; applied conservative "
                        f"tightest venue cap ({conservative_fallback_cap:g}) to '{unmapped_bucket}' bucket."
                    )

                for v, idxs in sorted(venue_to_indices.items()):
                    if v in norm_mvg:
                        vcap = norm_mvg[v]
                    elif explicit_default_cap is not None:
                        vcap = explicit_default_cap
                        if v == unmapped_bucket and unmapped_assets:
                            venue_cap_default_bucket_used = True
                            venue_notes.append(
                                f"venue_map omitted {len(unmapped_assets)} asset(s) ({', '.join(unmapped_assets)}); "
                                f"applied explicit default venue cap ({vcap:g}) to '{unmapped_bucket}' bucket."
                            )
                    else:
                        vcap = conservative_fallback_cap
                        venue_cap_default_bucket_used = True
                        if v != unmapped_bucket:
                            venue_notes.append(
                                f"venue '{v}' was absent from max_venue_gross mapping; applied conservative "
                                f"tightest venue cap ({vcap:g})."
                            )
                    venue_slices.append((np.asarray(idxs, dtype=int), vcap))
            else:
                vcap = _ensure_finite_float(max_venue_gross, "max_venue_gross")
                if vcap < 0.0:
                    raise ValueError(f"max_venue_gross must be >= 0, got {vcap}")
                max_venue_gross_cap_out = vcap
                if unmapped_assets:
                    venue_cap_default_bucket_used = True
                    venue_notes.append(
                        f"venue_map omitted {len(unmapped_assets)} asset(s) ({', '.join(unmapped_assets)}); "
                        f"applied scalar max_venue_gross ({vcap:g}) to '{unmapped_bucket}' bucket."
                    )
                for v, idxs in sorted(venue_to_indices.items()):
                    venue_slices.append((np.asarray(idxs, dtype=int), vcap))
    elif max_venue_gross is not None:
        if isinstance(max_venue_gross, Mapping):
            raise ValueError(
                "max_venue_gross mapping requires non-empty venue_map to assign assets to venues"
            )
        vcap = _ensure_finite_float(max_venue_gross, "max_venue_gross")
        if vcap < 0.0:
            raise ValueError(f"max_venue_gross must be >= 0, got {vcap}")
        venue_cap_default_bucket_used = True
        max_venue_gross_cap_out = vcap
        venue_to_indices["__default__"] = list(range(p))
        venue_slices.append((np.arange(p, dtype=int), vcap))
        venue_notes.append(
            "venue_map omitted while max_venue_gross was specified; applied cap to explicit '__default__' bucket covering all assets."
        )

    # Unconstrained fractional Kelly reference (pseudo-inverse regularized for singular cov)
    if f_k == 0.0:
        w_unconstrained = np.zeros(p, dtype=np.float64)
    else:
        scale = max(float(np.trace(cov_sym)) / float(p), 1e-12)
        if float(np.min(eigvals)) > 1e-12 * scale:
            w_unconstrained = f_k * np.linalg.solve(cov_sym, mu_vec)
        else:
            w_unconstrained = f_k * (np.linalg.pinv(cov_sym, rcond=1e-10) @ mu_vec)

    # Trivial zero-budget or zero-kelly short-circuit
    all_venue_caps_zero = bool(venue_slices) and all(cap <= 0.0 for _, cap in venue_slices)
    if f_k == 0.0 or g_cap == 0.0 or w_cap == 0.0 or all_venue_caps_zero:
        w_opt = np.zeros(p, dtype=np.float64)
        converged = True
        iters = 0
    else:
        # ADMM solving min (1/(2 f_k)) w^T Sigma w - mu^T w + c ||z - w_prev||_1 + I_C(u)
        # s.t. w = z, w = u
        q_mat = cov_sym / f_k
        avg_diag = float(np.trace(q_mat)) / float(p)
        eff_gross_scale = min(w_cap, g_cap)
        if venue_slices:
            eff_gross_scale = min(eff_gross_scale, sum(cap for _, cap in venue_slices))
        mu_scale = float(np.max(np.abs(mu_vec))) / max(eff_gross_scale, 1e-3)
        rho = max(avg_diag, 0.25 * mu_scale, 1e-6)
        a_mat = q_mat + (2.0 * rho) * np.eye(p, dtype=np.float64)
        chol_l = np.linalg.cholesky(a_mat)

        # Warm-start at projected prior (or projected unconstrained Kelly)
        init_guess = w_prev if has_prev else w_unconstrained
        u = _project_constraints_dykstra(
            init_guess,
            max_abs_weight=w_cap,
            gross_cap=g_cap,
            net_cap=n_cap,
            venue_slices=venue_slices or None,
            max_proj_iter=500,
        )
        z = u.copy()
        w = u.copy()
        y1 = np.zeros(p, dtype=np.float64)
        y2 = np.zeros(p, dtype=np.float64)

        converged = False
        iters = 0
        for it in range(1, int(max_iter) + 1):
            iters = it
            rhs = mu_vec + rho * (z - y1) + rho * (u - y2)
            # Solve L L^T w = rhs via pre-factored Cholesky
            tmp = np.linalg.solve(chol_l, rhs)
            w = np.linalg.solve(chol_l.T, tmp)

            z_prev = z
            u_prev = u
            z = w_prev + _soft_threshold(w + y1 - w_prev, c_turn / rho)
            u = _project_constraints_dykstra(
                w + y2,
                max_abs_weight=w_cap,
                gross_cap=g_cap,
                net_cap=n_cap,
                venue_slices=venue_slices or None,
                max_proj_iter=500,
            )

            r1 = w - z
            r2 = w - u
            y1 += r1
            y2 += r2

            if it % 10 == 0 or it == int(max_iter):
                primal_res = max(float(np.linalg.norm(r1)), float(np.linalg.norm(r2)))
                dual_res = rho * max(
                    float(np.linalg.norm(z - z_prev)),
                    float(np.linalg.norm(u - u_prev)),
                )
                if primal_res <= tol and dual_res <= tol:
                    converged = True
                    break

        # Final hard feasibility projection onto constraint polytope C
        w_opt = _project_constraints_dykstra(
            u,
            max_abs_weight=w_cap,
            gross_cap=g_cap,
            net_cap=n_cap,
            venue_slices=venue_slices or None,
            max_proj_iter=1000,
            proj_tol=1e-14,
        )

    gross_exp = float(np.sum(np.abs(w_opt)))
    net_exp = float(np.sum(w_opt))
    max_abs_val = float(np.max(np.abs(w_opt)))
    turnover = float(np.sum(np.abs(w_opt - w_prev)))
    turnover_cost = c_turn * turnover
    exp_ret = float(mu_vec @ w_opt)
    port_var = float(max(0.0, float(w_opt @ cov_sym @ w_opt)))
    exp_vol = math.sqrt(port_var)
    net_util = (
        exp_ret - (0.5 / f_k) * port_var - turnover_cost
        if f_k > 0.0
        else -turnover_cost
    )

    venue_gross_out: Dict[str, float] = {
        v: float(np.sum(np.abs(w_opt[idxs])))
        for v, idxs in sorted(venue_to_indices.items())
    }
    caps_ok = (
        max_abs_val <= w_cap + 1e-9
        and gross_exp <= g_cap + 1e-9
        and abs(net_exp) <= n_cap + 1e-9
        and all(
            float(np.sum(np.abs(w_opt[idxs]))) <= cap + 1e-9
            for idxs, cap in venue_slices
        )
    )

    caps_payload: Dict[str, Any] = {
        "gross_cap": g_cap,
        "net_cap": n_cap,
        "max_abs_weight": w_cap,
        "kelly_fraction": f_k,
        "turnover_cost_bp": tc_bp,
    }
    if max_venue_gross_cap_out is not None:
        caps_payload["max_venue_gross"] = max_venue_gross_cap_out

    result: Dict[str, Any] = {
        "weights": {names[i]: float(w_opt[i]) for i in range(p)},
        "weights_list": [float(x) for x in w_opt],
        "unconstrained_weights": {names[i]: float(w_unconstrained[i]) for i in range(p)},
        "gross_exposure": gross_exp,
        "net_exposure": net_exp,
        "max_abs_weight": max_abs_val,
        "turnover": turnover,
        "turnover_cost": turnover_cost,
        "expected_return": exp_ret,
        "expected_vol": exp_vol,
        "net_utility": net_util,
        "caps": caps_payload,
        "caps_respected": bool(caps_ok),
        "converged": bool(converged),
        "iterations": int(iters),
    }
    if venue_gross_out:
        result["venue_gross_exposure"] = venue_gross_out
    if venue_notes:
        result["notes"] = venue_notes
        result["venue_cap_default_bucket_used"] = bool(venue_cap_default_bucket_used)
    return _sanitize_json(result)


# ---------------------------------------------------------------------------
# 8. Unified APEX Terminal Portfolio Risk Dashboard
# ---------------------------------------------------------------------------


def _parse_returns_input(
    returns_df_or_dict: Any,
    fallback_names: Optional[Sequence[str]] = None,
) -> Tuple[np.ndarray, List[str]]:
    """Duck-type DataFrame, dict of series, or 1D/2D array into (T, p) float64 matrix and names."""
    if hasattr(returns_df_or_dict, "columns") and hasattr(returns_df_or_dict, "to_numpy"):
        names = [str(c) for c in returns_df_or_dict.columns]
        mat = _as_finite_2d(returns_df_or_dict.to_numpy(), "returns_df_or_dict", min_rows=1, min_cols=1)
        return mat, names

    if isinstance(returns_df_or_dict, Mapping):
        if not returns_df_or_dict:
            raise ValueError("returns_df_or_dict mapping must be non-empty")
        names = [str(k) for k in returns_df_or_dict.keys()]
        cols = [_as_finite_1d(returns_df_or_dict[k], f"returns[{k!r}]", min_len=1) for k in names]
        lengths = {c.shape[0] for c in cols}
        if len(lengths) != 1:
            raise ValueError(f"All return series must have identical length, got lengths {sorted(lengths)}")
        mat = np.column_stack(cols)
        return mat, names

    arr = np.asarray(returns_df_or_dict, dtype=np.float64)
    if arr.ndim == 1:
        r1 = _as_finite_1d(arr, "returns_df_or_dict", min_len=1)
        return r1.reshape(-1, 1), ["PORTFOLIO"]
    if arr.ndim == 2:
        mat = _as_finite_2d(arr, "returns_df_or_dict", min_rows=1, min_cols=1)
        if fallback_names is not None and len(fallback_names) == mat.shape[1]:
            names = [str(n) for n in fallback_names]
        else:
            names = [f"asset_{i}" for i in range(mat.shape[1])]
        return mat, names
    raise ValueError(f"Unsupported returns_df_or_dict shape: {arr.shape}")


def portfolio_risk_dashboard(
    returns_df_or_dict: Any,
    positions: Any,
    equity_usd: float,
    venue_allocations: Optional[Mapping[str, float]] = None,
    *,
    seed: int = 42,
    n_mc: int = 5000,
    min_return_coverage_ratio: float = 0.95,
) -> Dict[str, Any]:
    """Build a single JSON-safe institutional risk dashboard ready for APEX Terminal."""
    eq = _ensure_finite_float(equity_usd, "equity_usd")
    if eq <= 0.0:
        raise ValueError(f"equity_usd must be strictly positive, got {eq}")
    min_cov = _ensure_finite_float(min_return_coverage_ratio, "min_return_coverage_ratio")
    if not (0.0 < min_cov <= 1.0):
        raise ValueError(f"min_return_coverage_ratio must lie in (0, 1], got {min_cov}")

    pos_list = _normalize_positions(positions)
    pos_names = [p["coin"] for p in pos_list]
    ret_mat, asset_names = _parse_returns_input(returns_df_or_dict, fallback_names=pos_names or None)
    t_obs, p_assets = ret_mat.shape

    venue_shares = _normalize_venue_allocations(venue_allocations, pos_list)
    gross_usd = sum(abs(p["notional_usd"]) for p in pos_list)
    net_usd = sum(p["notional_usd"] for p in pos_list)
    long_usd = sum(p["notional_usd"] for p in pos_list if p["notional_usd"] > 0.0)
    short_usd = sum(-p["notional_usd"] for p in pos_list if p["notional_usd"] < 0.0)
    max_single_w = max((abs(p["notional_usd"]) / eq for p in pos_list), default=0.0)
    max_venue_conc = max(venue_shares.values(), default=0.0)

    notes: List[str] = []
    matched_assets: List[str] = []
    missing_return_assets: List[str] = []
    covered_gross_usd = 0.0
    uncovered_gross_usd = 0.0
    var_proxy_used = False
    delta_neutral_matched = False

    if p_assets == 1 and asset_names[0] == "PORTFOLIO":
        port_returns = ret_mat[:, 0]
        matched_weights = np.array([1.0], dtype=np.float64)
        covered_gross_usd = gross_usd
        uncovered_gross_usd = 0.0
        matched_assets = ["PORTFOLIO"] if gross_usd > 0.0 else []
    else:
        exact_cols = set(asset_names)
        upper_to_col: Dict[str, str] = {}
        for col in asset_names:
            upper_to_col.setdefault(col.upper(), col)

        net_weight_by_col: Dict[str, float] = {}
        matched_cols_seen: set[str] = set()
        missing_coins_seen: set[str] = set()

        for p in pos_list:
            n_usd = p["notional_usd"]
            abs_n = abs(n_usd)
            if abs_n <= 0.0:
                continue
            coin = p["coin"]
            matched_col: Optional[str] = None
            if coin in exact_cols:
                matched_col = coin
            elif coin.upper() in upper_to_col:
                matched_col = upper_to_col[coin.upper()]

            if matched_col is not None:
                matched_cols_seen.add(matched_col)
                covered_gross_usd += abs_n
                net_weight_by_col[matched_col] = net_weight_by_col.get(matched_col, 0.0) + (n_usd / eq)
            else:
                missing_coins_seen.add(coin)
                uncovered_gross_usd += abs_n

        matched_assets = sorted(matched_cols_seen)
        missing_return_assets = sorted(missing_coins_seen)
        matched_weights = np.array(
            [net_weight_by_col.get(a, 0.0) for a in asset_names],
            dtype=np.float64,
        )

        if gross_usd <= 0.0:
            port_returns = np.zeros(t_obs, dtype=np.float64)
            notes.append(
                "Portfolio has zero gross exposure; modeled portfolio return series is identically zero."
            )
        elif matched_assets:
            port_returns = ret_mat @ matched_weights
            if float(np.sum(np.abs(matched_weights))) <= 1e-15:
                delta_neutral_matched = True
                port_returns = np.zeros(t_obs, dtype=np.float64)
                notes.append(
                    "Matched positions net to zero common-factor exposure (delta-neutral book); "
                    "modeled single-series price return is 0.0 (cross-venue basis, funding, and "
                    "execution risk are not captured in single-series price VaR)."
                )
        else:
            var_proxy_used = True
            notes.append(
                "No position symbols matched return columns; using equal-weighted return proxy for VaR "
                "(not decision-grade)."
            )
            ew = np.full(p_assets, 1.0 / float(p_assets), dtype=np.float64)
            port_returns = ret_mat @ ew

    coverage_ratio = (covered_gross_usd / gross_usd) if gross_usd > 0.0 else 1.0
    if missing_return_assets:
        notes.append(
            f"Incomplete return coverage for VaR: {len(missing_return_assets)} held asset(s) missing "
            f"return history ({', '.join(missing_return_assets)}); covered ${covered_gross_usd:,.2f} / "
            f"${gross_usd:,.2f} ({coverage_ratio:.1%}), uncovered ${uncovered_gross_usd:,.2f}."
        )
    coverage_insufficient = bool(
        gross_usd > 0.0 and (var_proxy_used or (bool(missing_return_assets) and coverage_ratio < min_cov))
    )
    decision_grade_var = not coverage_insufficient

    # 1. VaR / CVaR block + USD scaling
    var_cvar = compute_var_cvar(port_returns, alphas=(0.95, 0.99), seed=seed, n_mc=n_mc)
    var_cvar_usd: Dict[str, Dict[str, Dict[str, float]]] = {}
    for method_name, alpha_map in var_cvar["methods"].items():
        var_cvar_usd[method_name] = {
            ak: {
                "alpha": entry["alpha"],
                "var_usd": entry["var"] * eq,
                "cvar_usd": entry["cvar"] * eq,
            }
            for ak, entry in alpha_map.items()
        }

    # 2. Crisis Replay
    crisis = run_crisis_replay(pos_list, eq, venue_allocations=venue_shares)

    # 3. Venue Margin & Liquidation Ladder
    positions_by_venue: Dict[str, List[Dict[str, Any]]] = {}
    for p in pos_list:
        positions_by_venue.setdefault(p["venue"], []).append(p)
    for v in venue_shares:
        positions_by_venue.setdefault(v, [])
    collateral_by_venue = {v: share * eq for v, share in venue_shares.items()}
    for v in positions_by_venue:
        collateral_by_venue.setdefault(v, 0.0)
    ladder = venue_margin_liquidation_ladder(positions_by_venue, collateral_by_venue)

    # 4. Covariance & Multi-Sleeve Allocators (when T >= 2)
    cov_summary: Dict[str, Any] = {}
    allocators: Dict[str, Any] = {}
    if t_obs >= 2:
        lw_cov, shrinkage = ledoit_wolf_cov(ret_mat, return_shrinkage=True)
        eigs = np.linalg.eigvalsh(lw_cov)
        min_eig = float(np.min(eigs))
        max_eig = float(np.max(eigs))
        cond_num = (max_eig / min_eig) if min_eig > 1e-15 else _MAX_UTIL_CAP
        asset_ann_vol = {
            asset_names[i]: float(math.sqrt(max(0.0, lw_cov[i, i]) * ANNUALIZATION_DAYS))
            for i in range(p_assets)
        }
        cov_summary = {
            "estimator": "ledoit_wolf",
            "n_assets": p_assets,
            "n_obs": t_obs,
            "shrinkage_intensity": shrinkage,
            "min_eigenvalue": min_eig,
            "max_eigenvalue": max_eig,
            "condition_number": min(cond_num, 1e12),
            "is_psd": bool(min_eig >= -1e-12),
            "asset_annualized_vol": asset_ann_vol,
        }

        hrp_res = allocate_hrp(ret_mat, asset_names)
        mu_est = np.mean(ret_mat, axis=0)
        prev_w = matched_weights if float(np.sum(np.abs(matched_weights))) > 0.0 else None
        kelly_res = allocate_fractional_kelly(
            mu_est,
            lw_cov,
            asset_names=asset_names,
            prev_weights=prev_w,
        )
        allocators = {
            "hrp": hrp_res,
            "fractional_kelly": kelly_res,
        }
    else:
        notes.append("Fewer than 2 return rows; covariance and allocators skipped.")

    # 5. Terminal Risk Alerts & Status (aligned with APEX mainnet pilot limits, GROUND_TRUTH.md §4)
    alerts: List[str] = []
    if not crisis["summary"]["all_survived"]:
        alerts.append(
            f"Crisis liquidation breach in {crisis['summary']['n_breached']} scenario(s): "
            + ", ".join(crisis["summary"]["breached_scenarios"])
        )
    if gross_usd / eq > 2.0:
        alerts.append(f"Gross leverage {gross_usd / eq:.2f}x exceeds APEX mainnet cap (2.00x)")
    if max_single_w > 0.05:
        alerts.append(f"Max single-asset exposure {max_single_w:.1%} exceeds APEX mainnet cap (5.0%)")
    if ladder["portfolio"]["max_adl_band"] == "HIGH":
        alerts.append(
            f"High ADL risk band detected under stress (score {ladder['portfolio']['max_adl_score']:.2f})"
        )
    if max_venue_conc > 0.65 and len(venue_shares) > 1:
        alerts.append(f"Elevated single-venue concentration ({max_venue_conc:.1%})")
    if coverage_insufficient:
        alerts.append(
            f"Insufficient return coverage for VaR ({coverage_ratio:.1%} < {min_cov:.0%}); "
            f"missing returns for {', '.join(missing_return_assets)} (${uncovered_gross_usd:,.2f} uncovered)"
        )

    if not crisis["summary"]["all_survived"]:
        status = "CRITICAL"
    elif alerts:
        status = "WARN"
    else:
        status = "OK"

    return _sanitize_json(
        {
            "schema_version": "1.0",
            "status": status,
            "alerts": alerts,
            "notes": notes,
            "annualization_days": ANNUALIZATION_DAYS,
            "return_coverage": {
                "covered_gross_usd": covered_gross_usd,
                "uncovered_gross_usd": uncovered_gross_usd,
                "coverage_ratio": coverage_ratio,
                "min_coverage_threshold": min_cov,
                "matched_assets": matched_assets,
                "missing_return_assets": missing_return_assets,
                "var_proxy_used": var_proxy_used,
                "delta_neutral_matched": delta_neutral_matched,
                "coverage_insufficient": coverage_insufficient,
                "decision_grade_var": decision_grade_var,
            },
            "portfolio_summary": {
                "equity_usd": eq,
                "gross_notional_usd": gross_usd,
                "net_notional_usd": net_usd,
                "long_notional_usd": long_usd,
                "short_notional_usd": short_usd,
                "gross_leverage": gross_usd / eq,
                "net_leverage": net_usd / eq,
                "n_positions": len(pos_list),
                "max_single_asset_weight": max_single_w,
                "venue_allocations": venue_shares,
                "max_venue_concentration": max_venue_conc,
                "covered_gross_usd": covered_gross_usd,
                "uncovered_gross_usd": uncovered_gross_usd,
                "coverage_ratio": coverage_ratio,
                "missing_return_assets": missing_return_assets,
                "coverage_insufficient": coverage_insufficient,
                "decision_grade_var": decision_grade_var,
            },
            "var_cvar": var_cvar,
            "var_cvar_usd": var_cvar_usd,
            "crisis_replay": crisis,
            "venue_ladder": ladder,
            "covariance": cov_summary,
            "allocators": allocators,
        }
    )
