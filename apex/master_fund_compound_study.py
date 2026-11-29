"""Wave 28-C — Master Fund Compound Strategy Fusion & Legacy-vs-Upgraded A/B Study.

Pure Lane A research / shadow evaluation module (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`, `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`).
Zero `apex.live` imports, zero network I/O, zero keys, zero order paths.

Pre-registration & math specification (committed BEFORE running on real local data):
  `docs/pending/master_fund_compound_fusion.md`

Implements three strictly causal, exact-`decimal.Decimal` comparative studies:
  1. Study 1 — Fused Carry x Regime Throttle x H7 Basis Sleeve vs Legacy APEX Crypto Book:
       Binance-ranked 7d cross-sectional carry + 4x ATR(20) stop + BTC-MA200/Box regime
       throttle + delta-neutral H7 cross-venue extreme-funding convergence overlay vs
       Legacy HL-ranked carry + DD/25% throttle + flat 10% stop, at 1x & 2x costs and
       1-day-late Binance signal stress, with full component ablations and paired t-stat.
  2. Study 2 — Filtered Weekend Fade Overlay (`weekend_fade` x Causal Stress Filter):
       Strictly causal pre-entry vol-outlier, cascade-acceleration, extreme-funding, and
       broad macro-shock filter on Hyperliquid `xyz:` 4h bars vs unfiltered baseline, at
       1x cost, 2x cost, and standard 9.0 bp fee stress.
  3. Study 3 — Master Fund Legacy-vs-Upgraded Meta-Portfolio A/B (`apex.master_fund_ab.v1`):
       Combines Crypto Sleeve (75%) + Weekend Fade Sleeve (25%) with exact paired return
       conservation, downsampled viewer-safe equity curves, firm-trial DSR (`REGISTRY_TRIALS`),
       CSCV PBO across 8 structural portfolio configurations, `prefix_sha256` causality proofs,
       unsoftened `PASS`/`FAIL` verdicts per bar, and deterministic `snapshot_sha256`.

CLI usage:
  python -m apex.master_fund_compound_study --run-local-data [--data-dir PATH] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import itertools
import json
import math
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parent.parent)
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from apex.trials import REGISTRY_TRIALS

# --------------------------------------------------------------------------- safety & schema markers
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.master_fund_ab.v1"
REGISTRATION_DOC: str = "docs/pending/master_fund_compound_fusion.md"

# --------------------------------------------------------------------------- numeric context & constants
_CALC_PREC: int = 50
_CALC_CTX = Context(prec=_CALC_PREC)

D = Decimal
ZERO = D("0")
ONE = D("1")
TWO = D("2")
HALF = D("0.5")
HUNDRED = D("100")
TEN_THOUSAND = D("10000")
_MAX_ABS = D("1e18")

Q2 = D("0.01")
Q4 = D("0.0001")
Q6 = D("0.000001")
Q8 = D("0.00000001")
CAP_TOL = D("0.000000000001")

_SQRT2 = D("1.4142135623730950488016887242096980785697")
_SQRT_PI = D("1.7724538509055160272981674833411451827975")
_TWO_OVER_SQRT_PI = D("1.1283791670955125738961589031215451716881")
_INV_SQRT_2PI = D("0.3989422804014326779399460599343818684759")
_EULER_GAMMA = D("0.5772156649015328606065120900824024310422")
_E = D("2.7182818284590452353602874713526624977572")

ANNUAL_DAYS: int = 365
DAY_COUNT_365 = D("365")
SQRT_365 = _CALC_CTX.sqrt(DAY_COUNT_365)
FIRM_SR_SD = D("0.91")  # docs/GROUND_TRUTH.md §5
FIRM_VAR_SR_DAILY = (FIRM_SR_SD * FIRM_SR_SD) / DAY_COUNT_365

# Fixed pre-registered split dates (docs/pending/master_fund_compound_fusion.md §1)
DEV_START: str = "2024-02-01"
DEV_END: str = "2025-11-10"
OOS_START: str = "2025-11-11"
OOS_END: str = "2026-09-30"
XYZ_DEV_START: str = "2025-10-13"
XYZ_DEV_END: str = "2026-06-30"
XYZ_OOS_START: str = "2026-07-01"
XYZ_FORWARD_FROM: str = "2026-11-29"

# Master fund capital allocation (hl_xyz.py Cluster 67 CORE_SHARE = 0.75)
W_CRYPTO = D("0.75")
W_FADE = D("0.25")

# Venue execution costs (docs/GROUND_TRUTH.md §1.1–§1.2)
HL_TAKER_BP = D("4.5")
BN_TAKER_BP = D("5.0")
HL_SLIP_LARGE_BP = D("2.0")
HL_SLIP_OTHER_BP = D("6.0")
STOP_MARKET_SLIP_BP = D("6.0")

XYZ_GROWTH_TAKER_BP = D("0.9")
XYZ_STANDARD_TAKER_BP = D("9.0")
XYZ_DELIST_PENALTY_BP = D("8.0")
XYZ_MIN_USD = D("1000000")
XYZ_FADE_MIN_MOVE = D("0.01")
XYZ_STOP_CONFIRM_H: int = 6

LARGE_LIQUID_COINS: frozenset[str] = frozenset({
    "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK", "ADA", "SUI",
})
MAJORS_FOR_ALT_NET: frozenset[str] = frozenset({"BTC", "ETH"})

# Study 1 fixed risk/throttle/H7 parameters
LEGACY_TURBO_DD = D("0.25")
LEGACY_FLAT_STOP_PCT = D("0.10")
ATR_WINDOW: int = 20
ATR_MULT_4X = D("4.0")
MIN_ATR_STOP_PCT = D("0.05")
MAX_ATR_STOP_PCT = D("0.60")
FALLBACK_ATR_STOP_PCT = D("0.20")

BTC_MA200_WINDOW: int = 200
BOX_STRESS_THRESHOLD_BP = D("100")
BOX_STRESS_CRISIS_BP = D("130")
NY_FED_BASELINE_BOX_STRESS_BP = D("35")
REGIME_NORMAL_MULT = D("1.00")
REGIME_STRESS_MULT = D("0.50")
REGIME_CRISIS_MULT = D("0.25")

HL_FUNDING_CAP_HOURLY = D("0.005")
H7_CAP_PIN_HOURLY = D("0.0045")           # 90% of HL 0.50%/h native cap
H7_NEAR_CAP_HOURLY = D("0.0005")          # 5 bp/h extreme dislocation
H7_ENTRY_SPREAD_DAILY = D("0.0012")       # 12 bp/day (43.8%/yr)
H7_EXTREME_SPREAD_MIN = D("0.0005")       # 5 bp/day when hourly peak >= 5 bp/h
H7_EXIT_SPREAD_DAILY = D("0.0003")        # 3 bp/day convergence exit
H7_MAX_HOLD_DAYS: int = 7
H7_PER_COIN_WEIGHT = D("0.05")
H7_MAX_GROSS = D("0.25")

# Study 2 fixed causal stress-filter parameters
FADE_VOL_OUTLIER_Z = D("4.0")
FADE_CASCADE_MIN_MOVE = D("0.04")
FADE_CASCADE_LATE_SHARE = D("0.60")
FADE_FUNDING_EXTREME_H = D("0.0005")
FADE_FUNDING_ADVERSE_H = D("0.0002")
FADE_MACRO_SHOCK_MIN_LEGS: int = 5
FADE_MACRO_SHOCK_SAME_SIGN = D("0.85")
FADE_MACRO_SHOCK_MEDIAN_MOVE = D("0.025")
FADE_VOL_REGIME_RATIO = D("1.75")
FADE_VOL_REGIME_SCALE = D("0.50")
FADE_VOL_REGIME_MIN_NAMES: int = 3

# Unsoftened pre-registered bar thresholds (docs/pending/master_fund_compound_fusion.md)
BAR_DEV_SHARPE = D("0.75")
BAR_OOS_SHARPE = D("0.50")
BAR_PAIRED_T = D("2.00")
BAR_MAX_DD_PCT = D("25.00")
BAR_STOP_CUT_PCT = D("75.00")
BAR_CSCV_PBO_MAX = D("0.50")
BAR_DSR_MIN = D("0.90")

_HOUR_MS: int = 3_600_000


# --------------------------------------------------------------------------- validation & quantization
class CompoundStudyValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic error code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


def _require_decimal(
    value: Any,
    name: str,
    *,
    allow_zero: bool = True,
    allow_negative: bool = True,
) -> Decimal:
    """Strictly validate exact Decimal / int / numeric str; reject raw float, bool, NaN, Inf."""
    if isinstance(value, bool):
        raise CompoundStudyValidationError("INVALID_TYPE_BOOL", f"{name} cannot be bool.")
    if isinstance(value, float):
        raise CompoundStudyValidationError(
            "RAW_FLOAT_REJECTED",
            f"{name} received raw Python float ({value!r}); pass exact Decimal or str.",
        )
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise CompoundStudyValidationError("EMPTY_DECIMAL", f"{name} is empty string.")
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise CompoundStudyValidationError("INVALID_DECIMAL", f"{name}={value!r} invalid Decimal.") from exc
    else:
        raise CompoundStudyValidationError("INVALID_TYPE", f"{name} unsupported type {type(value).__name__}.")

    if dec.is_nan() or dec.is_snan() or dec.is_infinite():
        raise CompoundStudyValidationError("NON_FINITE_DECIMAL", f"{name} must be finite, got {dec!r}.")
    if abs(dec) > _MAX_ABS:
        raise CompoundStudyValidationError("OUT_OF_RANGE", f"{name}={dec} exceeds safety bound.")
    if not allow_negative and dec < ZERO:
        raise CompoundStudyValidationError("NEGATIVE_VALUE", f"{name} must be >= 0, got {dec}.")
    if not allow_zero and dec == ZERO:
        raise CompoundStudyValidationError("ZERO_VALUE", f"{name} must be != 0, got 0.")
    return dec


def _decimal_from_parquet_scalar(value: Any, name: str) -> Decimal:
    """Convert numeric scalar strictly at the parquet-loader boundary to clean finite Decimal."""
    if isinstance(value, bool) or value is None:
        raise CompoundStudyValidationError("INVALID_PARQUET_SCALAR", f"{name} cannot be bool/None.")
    if isinstance(value, Decimal):
        return _require_decimal(value, name)
    if isinstance(value, (int, float)):
        f = float(value)
        if not math.isfinite(f):
            raise CompoundStudyValidationError("NON_FINITE_PARQUET_SCALAR", f"{name} is non-finite.")
        s = f"{f:.12f}".rstrip("0").rstrip(".")
        return Decimal(s if s and s != "-0" else "0")
    raise CompoundStudyValidationError("INVALID_PARQUET_TYPE", f"{name} unsupported type {type(value).__name__}.")


def _parse_iso_date(ds: str) -> date:
    if not isinstance(ds, str) or len(ds) != 10:
        raise CompoundStudyValidationError("INVALID_DATE", f"Expected YYYY-MM-DD, got {ds!r}.")
    try:
        return date.fromisoformat(ds)
    except ValueError as exc:
        raise CompoundStudyValidationError("INVALID_DATE", f"Invalid ISO date {ds!r}.") from exc


def _q2(v: Decimal) -> Decimal:
    return v.quantize(Q2, rounding=ROUND_HALF_EVEN)


def _q4(v: Decimal) -> Decimal:
    return v.quantize(Q4, rounding=ROUND_HALF_EVEN)


def _q6(v: Decimal) -> Decimal:
    return v.quantize(Q6, rounding=ROUND_HALF_EVEN)


def _q8(v: Decimal) -> Decimal:
    return v.quantize(Q8, rounding=ROUND_HALF_EVEN)


def _canonical_json(obj: Any) -> str:
    def _enc(x: Any) -> Any:
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise CompoundStudyValidationError("NON_FINITE_JSON", "Non-finite Decimal cannot serialize.")
            return str(x)
        if isinstance(x, float):
            if not math.isfinite(x):
                raise CompoundStudyValidationError("NON_FINITE_JSON", "Non-finite float cannot serialize.")
            return x
        if isinstance(x, Mapping):
            return {str(k): _enc(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
        if isinstance(x, (list, tuple)):
            return [_enc(v) for v in x]
        return x

    return json.dumps(_enc(obj), sort_keys=True, separators=(",", ":"), allow_nan=False)


def compute_snapshot_sha256(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- pure Decimal math (erf / norm / stats / PBO)
def _dec_erf(x: Decimal) -> Decimal:
    if x == ZERO:
        return ZERO
    sign = -ONE if x < ZERO else ONE
    z = abs(x)
    if z >= D("10"):
        return sign
    with localcontext(_CALC_CTX):
        if z <= D("3.5"):
            z2 = TWO * z * z
            term = z
            total = z
            tol = D("1e-28")
            k = 1
            while True:
                term = term * z2 / D(2 * k + 1)
                total += term
                if term < tol:
                    break
                k += 1
            val = _TWO_OVER_SQRT_PI * (-(z * z)).exp() * total
            return sign * min(val, ONE)
        tiny = D("1e-36")
        tol = D("1e-26")
        f = z
        c = f
        d = ZERO
        for n in range(1, 150):
            a_n = D(n) * HALF
            d = z + a_n * d
            if d == ZERO:
                d = tiny
            c = z + a_n / c
            if c == ZERO:
                c = tiny
            d = ONE / d
            delta = c * d
            f = f * delta
            if abs(delta - ONE) < tol:
                break
        erfc_z = (-(z * z)).exp() / (_SQRT_PI * f)
        return sign * max(ZERO, min(ONE, ONE - erfc_z))


def _dec_norm_cdf(x: Decimal) -> Decimal:
    with localcontext(_CALC_CTX):
        return HALF * (ONE + _dec_erf(x / _SQRT2))


def _dec_norm_pdf(x: Decimal) -> Decimal:
    with localcontext(_CALC_CTX):
        return _INV_SQRT_2PI * (-HALF * x * x).exp()


def _dec_norm_ppf(p: Decimal) -> Decimal:
    if p == HALF:
        return ZERO
    with localcontext(_CALC_CTX):
        sign = ONE if p > HALF else -ONE
        q = ONE - p if p > HALF else p
        t = (-TWO * q.ln()).sqrt()
        x0 = t - (
            D("2.515517") + D("0.802853") * t + D("0.010328") * t * t
        ) / (
            ONE + D("1.432788") * t + D("0.189269") * t * t + D("0.001308") * t * t * t
        )
        x = sign * x0
        for _ in range(10):
            err = _dec_norm_cdf(x) - p
            pdf = _dec_norm_pdf(x)
            if pdf == ZERO:
                break
            step = err / pdf
            x -= step
            if abs(step) < D("1e-22"):
                break
        return x


def _dec_median(vals: Sequence[Decimal]) -> Decimal:
    if not vals:
        raise CompoundStudyValidationError("EMPTY_MEDIAN", "Cannot compute median of empty sequence.")
    s = sorted(vals)
    m = len(s)
    mid = m // 2
    if m % 2 == 1:
        return s[mid]
    with localcontext(_CALC_CTX):
        return (s[mid - 1] + s[mid]) * HALF


def compute_return_metrics(
    ordered_dates: Sequence[str],
    daily_returns: Mapping[str, Decimal],
    *,
    n_trials: int = REGISTRY_TRIALS,
    extra_stats: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute exact Decimal performance statistics over `ordered_dates`."""
    rets = [_require_decimal(daily_returns[d], f"ret[{d}]") for d in ordered_dates if d in daily_returns]
    n = len(rets)
    base: Dict[str, Any] = {
        "days": n,
        "start_date": ordered_dates[0] if ordered_dates else None,
        "end_date": ordered_dates[-1] if ordered_dates else None,
        "final_equity": "1.000000",
        "total_return_pct": "0.00",
        "cagr_pct": "0.00",
        "sharpe": "0.0000",
        "calmar": "0.0000",
        "max_dd_pct": "0.00",
        "worst_day_pct": "0.00",
        "t_stat": "0.0000",
        "psr": "0.0000",
        "dsr": "0.0000",
        "registry_trials": int(n_trials),
    }
    if n < 2:
        if extra_stats:
            base.update(extra_stats)
        return base

    with localcontext(_CALC_CTX):
        eq = ONE
        peak = ONE
        max_dd = ZERO
        worst_day = ZERO
        for r in rets:
            if r < worst_day:
                worst_day = r
            eq = max(ZERO, eq * (ONE + r))
            if eq > peak:
                peak = eq
            if peak > ZERO:
                dd = ONE - eq / peak
                if dd > max_dd:
                    max_dd = dd

        n_dec = D(n)
        mean_r = sum(rets, ZERO) / n_dec
        var_r = sum(((r - mean_r) * (r - mean_r) for r in rets), ZERO) / D(n - 1)
        std_r = var_r.sqrt() if var_r > ZERO else ZERO
        sr_daily = (mean_r / std_r) if std_r > ZERO else ZERO
        sr_ann = sr_daily * SQRT_365
        t_stat = (mean_r / (std_r / n_dec.sqrt())) if std_r > ZERO else ZERO

        years = n_dec / DAY_COUNT_365
        cagr = ((eq.ln() / years).exp() - ONE) if (eq > ZERO and years > ZERO) else -ONE
        calmar = (cagr / max_dd) if max_dd > ZERO else ZERO

        psr = ZERO
        dsr = ZERO
        if n >= 10 and std_r > ZERO:
            # Population moments (consistent with scipy.stats.skew / non-excess kurtosis)
            m2 = sum(((r - mean_r) ** 2 for r in rets), ZERO) / n_dec
            if m2 > ZERO:
                sd_pop = m2.sqrt()
                m3 = sum(((r - mean_r) ** 3 for r in rets), ZERO) / n_dec
                m4 = sum(((r - mean_r) ** 4 for r in rets), ZERO) / n_dec
                g3 = m3 / (sd_pop ** 3)
                g4 = m4 / (sd_pop ** 4)
            else:
                g3 = ZERO
                g4 = D("3")
            denom_sq = ONE - g3 * sr_daily + ((g4 - ONE) / D("4")) * sr_daily * sr_daily
            if denom_sq < D("1e-12"):
                denom_sq = D("1e-12")
            denom = denom_sq.sqrt()
            sqrt_n1 = D(n - 1).sqrt()
            psr = _dec_norm_cdf(sr_daily * sqrt_n1 / denom)

            n_tr = D(int(n_trials))
            if n_tr > ONE:
                z1 = _dec_norm_ppf(ONE - ONE / n_tr)
                z2 = _dec_norm_ppf(ONE - ONE / (n_tr * _E))
                sr_star = FIRM_VAR_SR_DAILY.sqrt() * ((ONE - _EULER_GAMMA) * z1 + _EULER_GAMMA * z2)
                dsr = _dec_norm_cdf((sr_daily - sr_star) * sqrt_n1 / denom)

        out: Dict[str, Any] = {
            "days": n,
            "start_date": ordered_dates[0],
            "end_date": ordered_dates[-1],
            "final_equity": str(_q6(eq)),
            "total_return_pct": str(_q2((eq - ONE) * HUNDRED)),
            "cagr_pct": str(_q2(cagr * HUNDRED)),
            "sharpe": str(_q4(sr_ann)),
            "calmar": str(_q4(calmar)),
            "max_dd_pct": str(_q2(max_dd * HUNDRED)),
            "worst_day_pct": str(_q2(worst_day * HUNDRED)),
            "t_stat": str(_q4(t_stat)),
            "psr": str(_q4(psr)),
            "dsr": str(_q4(dsr)),
            "registry_trials": int(n_trials),
        }
        if extra_stats:
            out.update(extra_stats)
        return out


def compute_paired_delta_stats(
    ordered_dates: Sequence[str],
    upgraded_returns: Mapping[str, Decimal],
    legacy_returns: Mapping[str, Decimal],
    *,
    periods_per_year: int = ANNUAL_DAYS,
) -> Dict[str, Any]:
    """Exact paired-return difference statistics (Upgraded minus Legacy) on identical dates."""
    diffs: List[Decimal] = []
    for d in ordered_dates:
        if d in upgraded_returns and d in legacy_returns:
            u = _require_decimal(upgraded_returns[d], f"up[{d}]")
            lg = _require_decimal(legacy_returns[d], f"leg[{d}]")
            diffs.append(u - lg)
    n = len(diffs)
    if n < 2:
        return {
            "paired_periods": n,
            "paired_spread_ann_bps": "0.00",
            "paired_spread_sharpe": "0.0000",
            "paired_t_stat": "0.0000",
            "win_rate_pct": "0.00",
            "mean_period_delta_bps": "0.00",
        }
    with localcontext(_CALC_CTX):
        n_dec = D(n)
        ppy = D(periods_per_year)
        mean_d = sum(diffs, ZERO) / n_dec
        var_d = sum(((x - mean_d) ** 2 for x in diffs), ZERO) / D(n - 1)
        sd_d = var_d.sqrt() if var_d > ZERO else ZERO
        t_stat = (mean_d / (sd_d / n_dec.sqrt())) if sd_d > ZERO else ZERO
        sp_sharpe = (mean_d / sd_d) * ppy.sqrt() if sd_d > ZERO else ZERO
        ann_bps = mean_d * ppy * TEN_THOUSAND
        mean_bps = mean_d * TEN_THOUSAND
        wins = sum(1 for x in diffs if x > ZERO)
        win_pct = (D(wins) / n_dec) * HUNDRED
        return {
            "paired_periods": n,
            "paired_spread_ann_bps": str(_q2(ann_bps)),
            "paired_spread_sharpe": str(_q4(sp_sharpe)),
            "paired_t_stat": str(_q4(t_stat)),
            "win_rate_pct": str(_q2(win_pct)),
            "mean_period_delta_bps": str(_q2(mean_bps)),
        }


def compute_cscv_pbo(
    ordered_dates: Sequence[str],
    config_return_series: Mapping[str, Mapping[str, Decimal]],
    *,
    max_splits: int = 16,
) -> Dict[str, Any]:
    """Exact CSCV Probability of Backtest Overfitting (Bailey, Borwein, Lopez de Prado, Zhu 2015).

    Uses exact Decimal block sums + sum-of-squares across S even contiguous blocks so all
    C(S, S/2) splits evaluate identically to `apex/validation/overfit.py:pbo_cscv` with pure stdlib.
    """
    names = sorted(config_return_series.keys())
    n_cfg = len(names)
    t_len = len(ordered_dates)
    if n_cfg < 2 or t_len < 8:
        return {
            "pbo": "1.0000",
            "lambda_median": "0.0000",
            "p_oos_loss": "1.0000",
            "n_splits": 0,
            "n_combinations": 0,
            "n_configs": n_cfg,
            "config_names": names,
        }

    # Select largest even S <= max_splits with >= 2 observations per block
    s_splits = min(max_splits - (max_splits % 2), t_len // 2)
    s_splits -= s_splits % 2
    if s_splits < 4:
        s_splits = 4

    # Partition [0..t_len-1] into s_splits contiguous blocks (matches numpy.array_split)
    q, rem = divmod(t_len, s_splits)
    block_ranges: List[Tuple[int, int]] = []
    cur = 0
    for b in range(s_splits):
        sz = q + (1 if b < rem else 0)
        block_ranges.append((cur, cur + sz))
        cur += sz

    # Precompute exact Decimal block (count, sum, sumsq) -> clean float for O(C(S,S/2)*N) speed
    block_n: List[int] = [end - start for start, end in block_ranges]
    block_sum: List[List[float]] = []
    block_sq: List[List[float]] = []
    with localcontext(_CALC_CTX):
        for start, end in block_ranges:
            b_dates = ordered_dates[start:end]
            s_row: List[float] = []
            q_row: List[float] = []
            for name in names:
                cmap = config_return_series[name]
                acc = ZERO
                acc2 = ZERO
                for d in b_dates:
                    v = _require_decimal(cmap.get(d, ZERO), f"cscv[{name}][{d}]")
                    acc += v
                    acc2 += v * v
                s_row.append(float(acc))
                q_row.append(float(acc2))
            block_sum.append(s_row)
            block_sq.append(q_row)

    total_n = sum(block_n)
    total_sum = [sum(block_sum[b][j] for b in range(s_splits)) for j in range(n_cfg)]
    total_sq = [sum(block_sq[b][j] for b in range(s_splits)) for j in range(n_cfg)]

    half_s = s_splits // 2
    lambdas: List[float] = []
    oos_losses = 0
    eps = 1e-12
    tie_tol = 1e-12

    for combo in itertools.combinations(range(s_splits), half_s):
        is_n = sum(block_n[b] for b in combo)
        oos_n = total_n - is_n
        if is_n < 2 or oos_n < 2:
            continue
        is_sr: List[float] = []
        oos_sr: List[float] = []
        for j in range(n_cfg):
            s_is = sum(block_sum[b][j] for b in combo)
            q_is = sum(block_sq[b][j] for b in combo)
            s_oos = total_sum[j] - s_is
            q_oos = total_sq[j] - q_is

            m_is = s_is / is_n
            v_is = max(0.0, (q_is - is_n * m_is * m_is) / (is_n - 1))
            is_sr.append(m_is / (math.sqrt(v_is) + eps))

            m_oos = s_oos / oos_n
            v_oos = max(0.0, (q_oos - oos_n * m_oos * m_oos) / (oos_n - 1))
            oos_sr.append(m_oos / (math.sqrt(v_oos) + eps))

        best_idx = 0
        best_val = is_sr[0]
        for j in range(1, n_cfg):
            if is_sr[j] > best_val:
                best_val = is_sr[j]
                best_idx = j

        oos_best = oos_sr[best_idx]
        if oos_best < 0.0:
            oos_losses += 1
        less_cnt = sum(1 for x in oos_sr if x < oos_best - tie_tol)
        eq_cnt = sum(1 for x in oos_sr if abs(x - oos_best) <= tie_tol)
        rank = less_cnt + 0.5 * max(0, eq_cnt - 1)
        w = (rank + 1.0) / (n_cfg + 1.0)
        lambdas.append(math.log(w / (1.0 - w)))

    n_comb = len(lambdas)
    if n_comb == 0:
        return {
            "pbo": "1.0000",
            "lambda_median": "0.0000",
            "p_oos_loss": "1.0000",
            "n_splits": s_splits,
            "n_combinations": 0,
            "n_configs": n_cfg,
            "config_names": names,
        }

    pbo_val = D(sum(1 for x in lambdas if x <= 0.0)) / D(n_comb)
    p_loss_val = D(oos_losses) / D(n_comb)
    s_lam = sorted(lambdas)
    mid = n_comb // 2
    lam_med_f = s_lam[mid] if (n_comb % 2 == 1) else 0.5 * (s_lam[mid - 1] + s_lam[mid])
    return {
        "pbo": str(_q4(pbo_val)),
        "lambda_median": str(_q4(D(f"{lam_med_f:.8f}"))),
        "p_oos_loss": str(_q4(p_loss_val)),
        "n_splits": s_splits,
        "n_combinations": n_comb,
        "n_configs": n_cfg,
        "config_names": names,
    }


# --------------------------------------------------------------------------- data structures
@dataclass(frozen=True)
class DailyOHLC:
    """Validated daily OHLC bar in exact Decimal."""

    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal

    def __post_init__(self) -> None:
        o = _require_decimal(self.open, "open", allow_zero=False, allow_negative=False)
        h = _require_decimal(self.high, "high", allow_zero=False, allow_negative=False)
        lo = _require_decimal(self.low, "low", allow_zero=False, allow_negative=False)
        c = _require_decimal(self.close, "close", allow_zero=False, allow_negative=False)
        if lo > h or lo > o or lo > c or h < o or h < c:
            raise CompoundStudyValidationError(
                "INVALID_OHLC", f"Inconsistent OHLC: o={o}, h={h}, l={lo}, c={c}."
            )
        object.__setattr__(self, "open", o)
        object.__setattr__(self, "high", h)
        object.__setattr__(self, "low", lo)
        object.__setattr__(self, "close", c)


@dataclass(frozen=True)
class CryptoCompoundPanel:
    """Strictly aligned UTC daily panel for Study 1 (HL OHLC + HL/BN funding + BN closes + H7 peaks)."""

    dates: Tuple[str, ...]
    coins: Tuple[str, ...]
    hl_ohlc: Mapping[str, Mapping[str, DailyOHLC]]
    hl_funding: Mapping[str, Mapping[str, Decimal]]
    binance_funding: Mapping[str, Mapping[str, Decimal]]
    binance_closes: Mapping[str, Mapping[str, Decimal]]
    btc_closes: Mapping[str, Decimal]
    hl_hourly_peak_abs: Mapping[str, Mapping[str, Decimal]]
    hl_cap_pin_accelerating: Mapping[str, Mapping[str, bool]]

    def __post_init__(self) -> None:
        if len(self.dates) < 2 or not self.coins:
            raise CompoundStudyValidationError("EMPTY_PANEL", "CryptoCompoundPanel needs >=2 dates and >=1 coin.")
        parsed = [_parse_iso_date(d) for d in self.dates]
        for i in range(1, len(parsed)):
            if parsed[i] <= parsed[i - 1]:
                raise CompoundStudyValidationError("NON_MONOTONIC_DATES", f"Dates not increasing at {self.dates[i]}.")
        if len(set(self.coins)) != len(self.coins):
            raise CompoundStudyValidationError("DUPLICATE_COINS", "Duplicate coins in CryptoCompoundPanel.")
        for d in self.dates:
            if d not in self.btc_closes:
                raise CompoundStudyValidationError("MISSING_BTC", f"Missing btc_closes for {d}.")
            _require_decimal(self.btc_closes[d], f"btc_closes[{d}]", allow_zero=False, allow_negative=False)
        for c in self.coins:
            for d, bar in self.hl_ohlc.get(c, {}).items():
                if not isinstance(bar, DailyOHLC):
                    raise CompoundStudyValidationError("INVALID_BAR", f"Expected DailyOHLC at {c}[{d}].")
            for d, fr in self.hl_funding.get(c, {}).items():
                _require_decimal(fr, f"hl_funding[{c}][{d}]")
            for d, fr in self.binance_funding.get(c, {}).items():
                _require_decimal(fr, f"binance_funding[{c}][{d}]")
            for d, px in self.binance_closes.get(c, {}).items():
                _require_decimal(px, f"binance_closes[{c}][{d}]", allow_zero=False, allow_negative=False)
            for d, pk in self.hl_hourly_peak_abs.get(c, {}).items():
                _require_decimal(pk, f"hl_hourly_peak_abs[{c}][{d}]", allow_negative=False)


@dataclass(frozen=True)
class XyzWeekendPanel:
    """Strictly aligned `xyz:` panel for Study 2 in exact Decimal (zero `apex.live` dependencies)."""

    daily_dates: Tuple[str, ...]
    all_markets: Tuple[str, ...]
    xyz_markets: Tuple[str, ...]
    daily_close: Mapping[str, Mapping[str, Decimal]]
    daily_usd_vol: Mapping[str, Mapping[str, Decimal]]
    h4_close: Mapping[str, Mapping[int, Decimal]]         # coin -> {epoch_ms_open: close}
    hourly_funding: Mapping[str, Mapping[int, Decimal]]   # coin -> {epoch_ms_settle: rate}
    growth_mode: Mapping[str, bool]

    def __post_init__(self) -> None:
        if not self.daily_dates or not self.xyz_markets:
            raise CompoundStudyValidationError("EMPTY_XYZ_PANEL", "XyzWeekendPanel requires daily_dates & xyz_markets.")
        parsed = [_parse_iso_date(d) for d in self.daily_dates]
        for i in range(1, len(parsed)):
            if parsed[i] <= parsed[i - 1]:
                raise CompoundStudyValidationError("NON_MONOTONIC_XYZ_DATES", f"Dates not increasing at {self.daily_dates[i]}.")
        for m in self.all_markets:
            for d, px in self.daily_close.get(m, {}).items():
                _require_decimal(px, f"xyz_d1_close[{m}][{d}]", allow_zero=False, allow_negative=False)
            for d, q in self.daily_usd_vol.get(m, {}).items():
                _require_decimal(q, f"xyz_d1_vol[{m}][{d}]", allow_negative=False)
        for m in self.xyz_markets:
            for ts, px in self.h4_close.get(m, {}).items():
                if type(ts) is not int or ts < 0:
                    raise CompoundStudyValidationError("INVALID_H4_TS", f"Invalid h4 ts {ts!r} for {m}.")
                _require_decimal(px, f"xyz_h4[{m}][{ts}]", allow_zero=False, allow_negative=False)
            for ts, fr in self.hourly_funding.get(m, {}).items():
                if type(ts) is not int or ts < 0:
                    raise CompoundStudyValidationError("INVALID_FUND_TS", f"Invalid funding ts {ts!r} for {m}.")
                _require_decimal(fr, f"xyz_fund[{m}][{ts}]")


@dataclass(frozen=True)
class CarryConfig:
    """Fixed pre-registered Carry constructor configuration."""

    lookback_days: int = 7
    min_signal_days: int = 5
    vol_lookback_days: int = 30
    min_vol_days: int = 15
    min_eligible_coins: int = 6
    quantile: Decimal = D("0.3333333333")
    rebalance_weekday: int = 0  # Monday UTC
    target_gross: Decimal = D("1.00")
    max_gross: Decimal = D("2.00")
    max_coin_weight: Decimal = D("0.20")
    max_dollar_net: Decimal = D("0.05")
    max_alt_net: Decimal = D("0.05")
    require_both_sources: bool = True


# --------------------------------------------------------------------------- Study 1: Causal Carry + Throttle/Stop + H7
def _hl_rebal_bp(coin: str, cost_multiplier: Decimal) -> Decimal:
    slip = HL_SLIP_LARGE_BP if coin in LARGE_LIQUID_COINS else HL_SLIP_OTHER_BP
    return (HL_TAKER_BP + slip) * cost_multiplier


def _h7_oneway_bp(coin: str, cost_multiplier: Decimal) -> Decimal:
    """Full 2-venue delta-neutral one-way cost: HL taker+slip + BN taker+slip."""
    slip = HL_SLIP_LARGE_BP if coin in LARGE_LIQUID_COINS else HL_SLIP_OTHER_BP
    return (HL_TAKER_BP + BN_TAKER_BP + TWO * slip) * cost_multiplier


def compute_causal_atr_pct_series(
    dates: Sequence[str],
    bars: Mapping[str, DailyOHLC],
    *,
    window: int = ATR_WINDOW,
) -> Dict[str, Optional[Decimal]]:
    """Strictly causal ATR(window) / close using ONLY bars <= d."""
    out: Dict[str, Optional[Decimal]] = {}
    tr_hist: List[Decimal] = []
    run_sum = ZERO
    prev_close: Optional[Decimal] = None
    with localcontext(_CALC_CTX):
        for d in dates:
            bar = bars.get(d)
            if bar is None:
                out[d] = None
                prev_close = None
                continue
            if prev_close is None:
                tr = bar.high - bar.low
            else:
                tr = max(bar.high - bar.low, abs(bar.high - prev_close), abs(bar.low - prev_close))
            tr_hist.append(tr)
            run_sum += tr
            if len(tr_hist) > window:
                run_sum -= tr_hist[len(tr_hist) - window - 1]
            out[d] = (run_sum / D(window)) / bar.close if len(tr_hist) >= window else None
            prev_close = bar.close
    return out


def compute_causal_ma_series(
    dates: Sequence[str],
    closes: Mapping[str, Decimal],
    *,
    window: int = BTC_MA200_WINDOW,
) -> Dict[str, Optional[Decimal]]:
    """Strictly causal simple moving average using ONLY closes <= d."""
    out: Dict[str, Optional[Decimal]] = {}
    hist: List[Decimal] = []
    run_sum = ZERO
    with localcontext(_CALC_CTX):
        for d in dates:
            px = _require_decimal(closes[d], f"btc_close[{d}]", allow_zero=False, allow_negative=False)
            hist.append(px)
            run_sum += px
            if len(hist) > window:
                run_sum -= hist[len(hist) - window - 1]
            out[d] = (run_sum / D(window)) if len(hist) >= window else None
    return out


def compute_causal_btc_stress_proxy_bp(
    dates: Sequence[str],
    btc_closes: Mapping[str, Decimal],
) -> Dict[str, Decimal]:
    """Strictly causal box-stress proxy (bp over T-bill) from BTC 7d drawdown & 20d realized vol."""
    out: Dict[str, Decimal] = {}
    closes: List[Decimal] = []
    rets: List[Decimal] = []
    with localcontext(_CALC_CTX):
        for d in dates:
            px = _require_decimal(btc_closes[d], f"btc_close[{d}]", allow_zero=False, allow_negative=False)
            if closes:
                rets.append((px / closes[-1]).ln())
            closes.append(px)
            dd7 = ZERO
            if len(closes) >= 8:
                pk7 = max(closes[-8:])
                if pk7 > ZERO:
                    dd7 = max(ZERO, ONE - px / pk7)
            rv20 = D("45")
            if len(rets) >= 20:
                w = rets[-20:]
                m = sum(w, ZERO) / D("20")
                v = sum(((x - m) * (x - m) for x in w), ZERO) / D("19")
                rv20 = (v.sqrt() if v > ZERO else ZERO) * SQRT_365 * HUNDRED
            stress = NY_FED_BASELINE_BOX_STRESS_BP
            if dd7 > D("0.10"):
                stress += (dd7 - D("0.10")) * D("1300")
            if rv20 > D("80"):
                stress += (rv20 - D("80")) * D("4")
            out[d] = _q2(stress)
    return out


def compute_throttle_multiplier(
    *,
    throttle_mode: str,
    equity_dd: Decimal,
    btc_close: Decimal,
    btc_ma200: Optional[Decimal],
    box_stress_bp: Optional[Decimal],
) -> Tuple[Decimal, bool]:
    """Causal risk-reduction-only throttle multiplier in [0, 1] + is_binding flag."""
    dd = _require_decimal(equity_dd, "equity_dd", allow_negative=False)
    btc = _require_decimal(btc_close, "btc_close", allow_zero=False, allow_negative=False)
    with localcontext(_CALC_CTX):
        if throttle_mode == "NONE":
            return REGIME_NORMAL_MULT, False
        if throttle_mode == "LEGACY_DD":
            mult = max(ZERO, min(ONE, ONE - dd / LEGACY_TURBO_DD))
            return mult, (mult < ONE)
        if throttle_mode != "REGIME_GATE":
            raise CompoundStudyValidationError("INVALID_THROTTLE_MODE", f"Unknown throttle_mode={throttle_mode!r}.")
        btc_bear = (btc_ma200 is not None) and (btc < btc_ma200)
        if box_stress_bp is None:
            box_stress = True
            box_crisis = False
        else:
            sb = _require_decimal(box_stress_bp, "box_stress_bp")
            box_stress = sb >= BOX_STRESS_THRESHOLD_BP
            box_crisis = sb >= BOX_STRESS_CRISIS_BP
        if box_crisis or (btc_bear and box_stress):
            return REGIME_CRISIS_MULT, True
        if btc_bear or box_stress:
            return REGIME_STRESS_MULT, True
        return REGIME_NORMAL_MULT, False


def evaluate_stop_fill(
    weight: Decimal,
    prev_close: Decimal,
    bar: DailyOHLC,
    stop_dist: Decimal,
) -> Optional[Decimal]:
    """Gap-adjusted protective stop trigger fill (exact Decimal, no mid fills)."""
    if weight == ZERO:
        return None
    with localcontext(_CALC_CTX):
        if weight > ZERO:
            if (bar.low / prev_close - ONE) <= -stop_dist:
                return min(-stop_dist, bar.open / prev_close - ONE)
        else:
            if (bar.high / prev_close - ONE) >= stop_dist:
                return max(stop_dist, bar.open / prev_close - ONE)
    return None


def enforce_carry_caps(raw_weights: Mapping[str, Decimal], cfg: CarryConfig) -> Dict[str, Decimal]:
    """Enforce per-coin, alt-net, dollar-net, and gross caps strictly in exact Decimal."""
    w: Dict[str, Decimal] = {}
    for c in sorted(raw_weights):
        val = _require_decimal(raw_weights[c], f"w[{c}]")
        if val != ZERO:
            w[c] = val
    if not w:
        return {}
    with localcontext(_CALC_CTX):
        for _ in range(64):
            for c in list(w):
                if w[c] > cfg.max_coin_weight:
                    w[c] = cfg.max_coin_weight
                elif w[c] < -cfg.max_coin_weight:
                    w[c] = -cfg.max_coin_weight

            alt_pos = sum((v for c, v in w.items() if c not in MAJORS_FOR_ALT_NET and v > ZERO), ZERO)
            alt_neg = sum((-v for c, v in w.items() if c not in MAJORS_FOR_ALT_NET and v < ZERO), ZERO)
            alt_net = alt_pos - alt_neg
            if alt_net > cfg.max_alt_net and alt_pos > ZERO:
                sc = (alt_neg + cfg.max_alt_net) / alt_pos
                for c in w:
                    if c not in MAJORS_FOR_ALT_NET and w[c] > ZERO:
                        w[c] = w[c] * sc
            elif alt_net < -cfg.max_alt_net and alt_neg > ZERO:
                sc = (alt_pos + cfg.max_alt_net) / alt_neg
                for c in w:
                    if c not in MAJORS_FOR_ALT_NET and w[c] < ZERO:
                        w[c] = w[c] * sc

            tot_pos = sum((v for v in w.values() if v > ZERO), ZERO)
            tot_neg = sum((-v for v in w.values() if v < ZERO), ZERO)
            dnet = tot_pos - tot_neg
            if dnet > cfg.max_dollar_net and tot_pos > ZERO:
                sc = (tot_neg + cfg.max_dollar_net) / tot_pos
                for c in w:
                    if w[c] > ZERO:
                        w[c] = w[c] * sc
            elif dnet < -cfg.max_dollar_net and tot_neg > ZERO:
                sc = (tot_pos + cfg.max_dollar_net) / tot_neg
                for c in w:
                    if w[c] < ZERO:
                        w[c] = w[c] * sc

            gross = sum((abs(v) for v in w.values()), ZERO)
            if gross > cfg.max_gross and gross > ZERO:
                sc = cfg.max_gross / gross
                for c in w:
                    w[c] = w[c] * sc

            max_c = max((abs(v) for v in w.values()), default=ZERO)
            cur_g = sum((abs(v) for v in w.values()), ZERO)
            cur_dn = abs(sum(w.values(), ZERO))
            cur_an = abs(sum((v for c, v in w.items() if c not in MAJORS_FOR_ALT_NET), ZERO))
            if (
                max_c <= cfg.max_coin_weight + CAP_TOL
                and cur_g <= cfg.max_gross + CAP_TOL
                and cur_dn <= cfg.max_dollar_net + CAP_TOL
                and cur_an <= cfg.max_alt_net + CAP_TOL
            ):
                break

        out: Dict[str, Decimal] = {}
        for c in sorted(w):
            q = _q8(w[c])
            if abs(q) > cfg.max_coin_weight:
                q = cfg.max_coin_weight if q > ZERO else -cfg.max_coin_weight
            if q != ZERO:
                out[c] = q
        cur_g = sum((abs(v) for v in out.values()), ZERO)
        if cur_g > cfg.max_gross:
            fac = (cfg.max_gross - Q6) / cur_g
            out = {c: _q8(v * fac) for c, v in out.items()}
            out = {c: v for c, v in out.items() if v != ZERO}
        return out


def _compute_trailing_funding_sum(
    dates: Sequence[str],
    fmap: Mapping[str, Decimal],
    end_idx: int,
    *,
    lookback_days: int,
    min_signal_days: int,
) -> Optional[Decimal]:
    if end_idx < 0 or end_idx >= len(dates):
        return None
    start_idx = max(0, end_idx - lookback_days + 1)
    tot = ZERO
    cnt = 0
    for i in range(start_idx, end_idx + 1):
        val = fmap.get(dates[i])
        if val is not None:
            tot += val
            cnt += 1
    return tot if cnt >= min_signal_days else None


def _compute_trailing_vol(
    dates: Sequence[str],
    bars: Mapping[str, DailyOHLC],
    end_idx: int,
    *,
    vol_lookback_days: int,
    min_vol_days: int,
) -> Optional[Decimal]:
    if end_idx < 1 or end_idx >= len(dates):
        return None
    start_idx = max(1, end_idx - vol_lookback_days + 1)
    rets: List[Decimal] = []
    with localcontext(_CALC_CTX):
        for i in range(start_idx, end_idx + 1):
            if (_parse_iso_date(dates[i]) - _parse_iso_date(dates[i - 1])).days != 1:
                continue
            b0 = bars.get(dates[i - 1])
            b1 = bars.get(dates[i])
            if b0 is not None and b1 is not None:
                rets.append((b1.close - b0.close) / b0.close)
        if len(rets) < min_vol_days:
            return None
        n = D(len(rets))
        mean = sum(rets, ZERO) / n
        var = sum(((r - mean) ** 2 for r in rets), ZERO) / (n - ONE)
        if var <= ZERO:
            return None
        return var.sqrt()


def build_causal_carry_raw_weights(
    panel: CryptoCompoundPanel,
    *,
    rank_source: str,
    signal_lag_days: int = 0,
    cfg: CarryConfig = CarryConfig(),
) -> Dict[str, Dict[str, Decimal]]:
    """Build strictly causal weekly-rebalanced raw carry target weights per UTC day close."""
    if rank_source not in ("hl", "binance"):
        raise CompoundStudyValidationError("INVALID_RANK_SOURCE", f"Unknown rank_source={rank_source!r}.")
    if type(signal_lag_days) is not int or signal_lag_days < 0:
        raise CompoundStudyValidationError("INVALID_LAG", f"signal_lag_days must be int >= 0.")

    dates = panel.dates
    coins = panel.coins
    src_map = panel.hl_funding if rank_source == "hl" else panel.binance_funding
    oth_map = panel.binance_funding if rank_source == "hl" else panel.hl_funding

    out: Dict[str, Dict[str, Decimal]] = {}
    prev_w: Dict[str, Decimal] = {}

    with localcontext(_CALC_CTX):
        for idx, d in enumerate(dates):
            d_obj = _parse_iso_date(d)
            sig_end = idx - signal_lag_days
            if d_obj.weekday() == cfg.rebalance_weekday:
                elig_sig: Dict[str, Decimal] = {}
                elig_vol: Dict[str, Decimal] = {}
                for c in coins:
                    if panel.hl_ohlc.get(c, {}).get(d) is None:
                        continue
                    vol = _compute_trailing_vol(
                        dates,
                        panel.hl_ohlc.get(c, {}),
                        idx,
                        vol_lookback_days=cfg.vol_lookback_days,
                        min_vol_days=cfg.min_vol_days,
                    )
                    if vol is None:
                        continue
                    sig = _compute_trailing_funding_sum(
                        dates,
                        src_map.get(c, {}),
                        sig_end,
                        lookback_days=cfg.lookback_days,
                        min_signal_days=cfg.min_signal_days,
                    )
                    if sig is None:
                        continue
                    if cfg.require_both_sources:
                        osig = _compute_trailing_funding_sum(
                            dates,
                            oth_map.get(c, {}),
                            sig_end,
                            lookback_days=cfg.lookback_days,
                            min_signal_days=cfg.min_signal_days,
                        )
                        if osig is None:
                            continue
                    elig_sig[c] = sig
                    elig_vol[c] = vol

                n = len(elig_sig)
                if n < cfg.min_eligible_coins:
                    new_w: Dict[str, Decimal] = {}
                else:
                    ranked = sorted(elig_sig.keys(), key=lambda c: (-elig_sig[c], c))
                    k = max(1, min(n // 2, int(D(n) * cfg.quantile + D("0.000000001"))))
                    shorts = ranked[:k]
                    longs = ranked[-k:]
                    rl = {c: ONE / elig_vol[c] for c in longs}
                    rs = {c: ONE / elig_vol[c] for c in shorts}
                    sl = sum(rl.values(), ZERO)
                    ss = sum(rs.values(), ZERO)
                    if sl <= ZERO or ss <= ZERO:
                        new_w = {}
                    else:
                        half_g = cfg.target_gross * HALF
                        raw = {c: (u / sl) * half_g for c, u in rl.items()}
                        for c, u in rs.items():
                            raw[c] = -((u / ss) * half_g)
                        new_w = enforce_carry_caps(raw, cfg)
            else:
                alive = {c: w for c, w in prev_w.items() if panel.hl_ohlc.get(c, {}).get(d) is not None}
                new_w = enforce_carry_caps(alive, cfg) if alive != prev_w else dict(prev_w)

            out[d] = new_w
            prev_w = new_w
    return out


def simulate_carry_with_risk_policy(
    panel: CryptoCompoundPanel,
    *,
    raw_weights_by_date: Mapping[str, Mapping[str, Decimal]],
    throttle_mode: str,
    stop_mode: str,
    cost_multiplier: Decimal = ONE,
    eval_start: Optional[str] = None,
    eval_end: Optional[str] = None,
    atr_window: int = ATR_WINDOW,
    btc_ma_window: int = BTC_MA200_WINDOW,
    precomputed_atr: Optional[Mapping[str, Mapping[str, Optional[Decimal]]]] = None,
    precomputed_btc_ma: Optional[Mapping[str, Optional[Decimal]]] = None,
    precomputed_box_bp: Optional[Mapping[str, Decimal]] = None,
) -> Dict[str, Any]:
    """Strictly causal daily carry simulation with stop/throttle policy and realistic HL costs."""
    cm = _require_decimal(cost_multiplier, "cost_multiplier", allow_negative=False)
    if stop_mode not in ("FLAT_10PCT", "ATR_4X"):
        raise CompoundStudyValidationError("INVALID_STOP_MODE", f"Unknown stop_mode={stop_mode!r}.")

    dates = panel.dates
    coins = panel.coins
    atr_map = (
        {c: dict(precomputed_atr[c]) for c in coins}
        if precomputed_atr is not None
        else {c: compute_causal_atr_pct_series(dates, panel.hl_ohlc.get(c, {}), window=atr_window) for c in coins}
    )
    btc_ma = (
        dict(precomputed_btc_ma)
        if precomputed_btc_ma is not None
        else compute_causal_ma_series(dates, panel.btc_closes, window=btc_ma_window)
    )
    box_bp = (
        dict(precomputed_box_bp)
        if precomputed_box_bp is not None
        else compute_causal_btc_stress_proxy_bp(dates, panel.btc_closes)
    )

    held: Dict[str, Decimal] = {c: ZERO for c in coins}
    prev_stop_dist: Dict[str, Decimal] = {c: LEGACY_FLAT_STOP_PCT for c in coins}
    eq = ONE
    peak = ONE

    daily_returns: Dict[str, Decimal] = {}
    daily_audit: List[Dict[str, Any]] = []
    daily_throttle_mult: Dict[str, Decimal] = {}
    daily_stop_fires: Dict[str, int] = {}
    daily_fee_drag_frac: Dict[str, Decimal] = {}
    daily_throttle_binding: Dict[str, bool] = {}
    daily_active_flag: Dict[str, bool] = {}

    with localcontext(_CALC_CTX):
        stop_c_frac = ((HL_TAKER_BP + STOP_MARKET_SLIP_BP) * cm) / TEN_THOUSAND
        rebal_frac = {c: _hl_rebal_bp(c, cm) / TEN_THOUSAND for c in coins}

        for i, d in enumerate(dates):
            if eval_end is not None and d > eval_end:
                break
            if eval_start is not None and d < eval_start:
                continue

            prev_d = dates[i - 1] if i > 0 else None
            day_pnl = ZERO
            day_stop_fee = ZERO
            day_stops = 0
            day_whipsaws = 0
            drifted: Dict[str, Decimal] = {c: ZERO for c in coins}

            if prev_d is not None:
                for c in coins:
                    w = held[c]
                    if w == ZERO:
                        continue
                    b_t = panel.hl_ohlc.get(c, {}).get(d)
                    b_prev = panel.hl_ohlc.get(c, {}).get(prev_d)
                    if b_t is None or b_prev is None:
                        # Coin missing/delisted: force exit paying rebalance cost
                        exit_c = abs(w) * rebal_frac[c]
                        day_pnl -= exit_c
                        day_stop_fee += exit_c
                        drifted[c] = ZERO
                        continue

                    close_ret = b_t.close / b_prev.close - ONE
                    f_rate = panel.hl_funding.get(c, {}).get(d, ZERO)
                    stop_mv = evaluate_stop_fill(w, b_prev.close, b_t, prev_stop_dist[c])
                    if stop_mv is not None:
                        exit_c = abs(w) * stop_c_frac
                        leg_pnl = w * stop_mv - w * f_rate - exit_c
                        if (w * close_ret) > (w * stop_mv):
                            day_whipsaws += 1
                        day_stops += 1
                        day_stop_fee += exit_c
                        drifted[c] = ZERO
                    else:
                        leg_pnl = w * close_ret - w * f_rate
                        drifted[c] = w * (ONE + close_ret)
                    day_pnl += leg_pnl

                denom = ONE + day_pnl
                if denom > ZERO:
                    for c in coins:
                        if drifted[c] != ZERO:
                            drifted[c] = drifted[c] / denom
                else:
                    drifted = {c: ZERO for c in coins}

            eq_pre = max(ZERO, eq * (ONE + day_pnl))
            if eq_pre > peak:
                peak = eq_pre
            dd = (ONE - eq_pre / peak) if peak > ZERO else ZERO

            mult, is_binding = compute_throttle_multiplier(
                throttle_mode=throttle_mode,
                equity_dd=dd,
                btc_close=panel.btc_closes[d],
                btc_ma200=btc_ma.get(d),
                box_stress_bp=box_bp.get(d),
            )
            daily_throttle_mult[d] = mult

            raw_map = raw_weights_by_date.get(d, {})
            new_w: Dict[str, Decimal] = {}
            next_stop: Dict[str, Decimal] = {}
            raw_gross = ZERO
            for c in coins:
                rw = _require_decimal(raw_map.get(c, ZERO), f"raw_w[{d}][{c}]")
                raw_gross += abs(rw)
                new_w[c] = rw * mult
                if stop_mode == "FLAT_10PCT":
                    next_stop[c] = LEGACY_FLAT_STOP_PCT
                else:
                    ap = atr_map[c].get(d)
                    if ap is None:
                        next_stop[c] = FALLBACK_ATR_STOP_PCT
                    else:
                        next_stop[c] = max(MIN_ATR_STOP_PCT, min(MAX_ATR_STOP_PCT, ATR_MULT_4X * ap))

            rebal_cost = ZERO
            for c in coins:
                dw = abs(new_w[c] - drifted[c])
                if dw > ZERO:
                    rebal_cost += dw * rebal_frac[c]

            eq = max(ZERO, eq_pre * (ONE - rebal_cost))
            if eq > peak:
                peak = eq
            net_ret = (ONE + day_pnl) * (ONE - rebal_cost) - ONE

            daily_returns[d] = net_ret
            daily_stop_fires[d] = day_stops
            daily_fee_drag_frac[d] = day_stop_fee + rebal_cost
            daily_throttle_binding[d] = bool(raw_gross > ZERO and is_binding)
            daily_active_flag[d] = bool(raw_gross > ZERO)

            daily_audit.append({
                "d": d,
                "m": str(_q4(mult)),
                "st": day_stops,
                "wh": day_whipsaws,
                "w": {c: str(_q6(new_w[c])) for c in coins if new_w[c] != ZERO},
                "r": str(_q8(net_ret)),
            })

            held = new_w
            prev_stop_dist = next_stop

    return {
        "daily_returns": daily_returns,
        "daily_throttle_mult": daily_throttle_mult,
        "daily_stop_fires": daily_stop_fires,
        "daily_fee_drag_frac": daily_fee_drag_frac,
        "daily_throttle_binding": daily_throttle_binding,
        "daily_active_flag": daily_active_flag,
        "daily_audit": daily_audit,
    }


def simulate_h7_basis_overlay(
    panel: CryptoCompoundPanel,
    *,
    throttle_mult_by_date: Mapping[str, Decimal],
    cost_multiplier: Decimal = ONE,
    signal_lag_days: int = 0,
    eval_start: Optional[str] = None,
    eval_end: Optional[str] = None,
) -> Dict[str, Any]:
    """Strictly causal delta-neutral H7 cross-venue extreme-funding convergence sleeve."""
    cm = _require_decimal(cost_multiplier, "cost_multiplier", allow_negative=False)
    if type(signal_lag_days) is not int or signal_lag_days < 0:
        raise CompoundStudyValidationError("INVALID_LAG", "signal_lag_days must be int >= 0.")

    dates = panel.dates
    coins = panel.coins
    held_w: Dict[str, Decimal] = {c: ZERO for c in coins}
    hold_days: Dict[str, int] = {c: 0 for c in coins}

    daily_returns: Dict[str, Decimal] = {}
    daily_fee_drag_frac: Dict[str, Decimal] = {}
    daily_audit: List[Dict[str, Any]] = []
    n_entries = 0
    n_cap_pin_blocks = 0

    with localcontext(_CALC_CTX):
        oneway_frac = {c: _h7_oneway_bp(c, cm) / TEN_THOUSAND for c in coins}

        for i, d in enumerate(dates):
            if eval_end is not None and d > eval_end:
                break
            if eval_start is not None and d < eval_start:
                continue

            prev_d = dates[i - 1] if i > 0 else None
            day_basis_pnl = ZERO
            day_fund_pnl = ZERO
            day_forced_fee = ZERO

            # 1. Realize PnL of positions held from prev_d close across day d
            if prev_d is not None:
                for c in coins:
                    w = held_w[c]
                    if w == ZERO:
                        continue
                    hl_p0 = panel.hl_ohlc.get(c, {}).get(prev_d)
                    hl_p1 = panel.hl_ohlc.get(c, {}).get(d)
                    bn_p0 = panel.binance_closes.get(c, {}).get(prev_d)
                    bn_p1 = panel.binance_closes.get(c, {}).get(d)
                    if hl_p0 is None or hl_p1 is None or bn_p0 is None or bn_p1 is None:
                        # Missing venue price -> force flat paying exit cost
                        fc = abs(w) * oneway_frac[c]
                        day_forced_fee += fc
                        held_w[c] = ZERO
                        hold_days[c] = 0
                        continue
                    r_hl = hl_p1.close / hl_p0.close - ONE
                    r_bn = bn_p1 / bn_p0 - ONE
                    f_hl = panel.hl_funding.get(c, {}).get(d, ZERO)
                    f_bn = panel.binance_funding.get(c, {}).get(d, ZERO)
                    day_basis_pnl += w * (r_hl - r_bn)
                    day_fund_pnl -= w * (f_hl - f_bn)
                    hold_days[c] += 1

            # 2. Decide next delta-neutral H7 positions at day d close (strictly causal <= d)
            sig_idx = i - signal_lag_days
            sig_d = dates[sig_idx] if sig_idx >= 0 else None
            mult = _require_decimal(throttle_mult_by_date.get(d, ONE), f"mult[{d}]", allow_negative=False)

            desired: Dict[str, Decimal] = {c: ZERO for c in coins}
            next_hold_days: Dict[str, int] = {c: 0 for c in coins}
            if sig_d is not None:
                for c in coins:
                    has_both_px = (
                        panel.hl_ohlc.get(c, {}).get(d) is not None
                        and panel.binance_closes.get(c, {}).get(d) is not None
                    )
                    if not has_both_px:
                        continue
                    f_hl_s = panel.hl_funding.get(c, {}).get(sig_d)
                    f_bn_s = panel.binance_funding.get(c, {}).get(sig_d)
                    if f_hl_s is None or f_bn_s is None:
                        continue
                    spread = f_hl_s - f_bn_s
                    peak_h = panel.hl_hourly_peak_abs.get(c, {}).get(sig_d, ZERO)
                    cap_pin_acc = bool(panel.hl_cap_pin_accelerating.get(c, {}).get(sig_d, False))

                    prev_w = held_w[c]
                    if prev_w != ZERO:
                        # Existing H7 position: hold if spread has not converged/flipped and < max hold
                        want_dir = -1 if prev_w < ZERO else 1
                        spread_sign = 1 if spread > ZERO else (-1 if spread < ZERO else 0)
                        if (
                            spread_sign == -want_dir
                            and abs(spread) >= H7_EXIT_SPREAD_DAILY
                            and hold_days[c] < H7_MAX_HOLD_DAYS
                        ):
                            desired[c] = D(want_dir) * H7_PER_COIN_WEIGHT * mult
                            next_hold_days[c] = hold_days[c]
                    else:
                        # Fresh entry check with H7 cap-pin accelerating guard
                        if cap_pin_acc:
                            n_cap_pin_blocks += 1
                            continue
                        f_hl_sign = 1 if f_hl_s > ZERO else (-1 if f_hl_s < ZERO else 0)
                        sp_sign = 1 if spread > ZERO else (-1 if spread < ZERO else 0)
                        extreme_div = abs(spread) >= H7_ENTRY_SPREAD_DAILY
                        extreme_peak = (
                            peak_h >= H7_NEAR_CAP_HOURLY
                            and abs(spread) >= H7_EXTREME_SPREAD_MIN
                            and sp_sign != 0
                            and sp_sign == f_hl_sign
                        )
                        if (extreme_div or extreme_peak) and sp_sign != 0:
                            direction = -sp_sign  # Short HL / Long BN when HL funding > BN funding
                            desired[c] = D(direction) * H7_PER_COIN_WEIGHT * mult
                            next_hold_days[c] = 0
                            n_entries += 1

            # Scale to cap total one-side H7 gross <= H7_MAX_GROSS * mult
            gross_cap = H7_MAX_GROSS * mult
            tot_g = sum((abs(v) for v in desired.values()), ZERO)
            if tot_g > gross_cap and tot_g > ZERO:
                sc = gross_cap / tot_g
                desired = {c: _q8(v * sc) for c, v in desired.items()}

            day_rebal_fee = ZERO
            for c in coins:
                dw = abs(desired[c] - held_w[c])
                if dw > ZERO:
                    day_rebal_fee += dw * oneway_frac[c]

            net_ret = day_basis_pnl + day_fund_pnl - day_forced_fee - day_rebal_fee
            daily_returns[d] = net_ret
            daily_fee_drag_frac[d] = day_forced_fee + day_rebal_fee
            daily_audit.append({
                "d": d,
                "w": {c: str(_q6(desired[c])) for c in coins if desired[c] != ZERO},
                "r": str(_q8(net_ret)),
            })
            held_w = desired
            hold_days = next_hold_days

    return {
        "daily_returns": daily_returns,
        "daily_fee_drag_frac": daily_fee_drag_frac,
        "n_entries": n_entries,
        "n_cap_pin_blocks": n_cap_pin_blocks,
        "daily_audit": daily_audit,
    }


def _slice_crypto_summary(
    dates_slice: Sequence[str],
    daily_returns: Mapping[str, Decimal],
    *,
    stop_fires_by_date: Optional[Mapping[str, int]] = None,
    fee_drag_by_date: Optional[Mapping[str, Decimal]] = None,
    throttle_binding_by_date: Optional[Mapping[str, bool]] = None,
    active_flag_by_date: Optional[Mapping[str, bool]] = None,
) -> Dict[str, Any]:
    n = len(dates_slice)
    years = D(max(n, 1)) / DAY_COUNT_365
    with localcontext(_CALC_CTX):
        tot_stops = sum(stop_fires_by_date.get(d, 0) for d in dates_slice) if stop_fires_by_date else 0
        stops_yr = D(tot_stops) / years if years > ZERO else ZERO
        tot_fee_bps = (
            sum((fee_drag_by_date.get(d, ZERO) for d in dates_slice), ZERO) * TEN_THOUSAND
            if fee_drag_by_date
            else ZERO
        )
        fee_ann_bps = tot_fee_bps / years if years > ZERO else ZERO
        if throttle_binding_by_date and active_flag_by_date:
            act_days = sum(1 for d in dates_slice if active_flag_by_date.get(d, False))
            bind_days = sum(1 for d in dates_slice if throttle_binding_by_date.get(d, False))
            bind_pct = (D(bind_days) / D(act_days) * HUNDRED) if act_days > 0 else ZERO
        else:
            bind_pct = ZERO
        extra = {
            "stop_fires": int(tot_stops),
            "stop_churn_per_year": str(_q2(stops_yr)),
            "fee_drag_bps": str(_q2(tot_fee_bps)),
            "fee_drag_annual_bps": str(_q2(fee_ann_bps)),
            "throttle_binding_pct": str(_q2(bind_pct)),
        }
    return compute_return_metrics(dates_slice, daily_returns, extra_stats=extra)


def _perturb_crypto_panel_after_cut(panel: CryptoCompoundPanel, cut_date: str) -> CryptoCompoundPanel:
    future_dates = [d for d in panel.dates if d > cut_date]
    if not future_dates:
        raise CompoundStudyValidationError("NO_FUTURE_DATES", f"No dates strictly after {cut_date}.")
    rev_map = dict(zip(future_dates, reversed(future_dates)))

    new_ohlc: Dict[str, Dict[str, DailyOHLC]] = {}
    new_hl_f: Dict[str, Dict[str, Decimal]] = {}
    new_bn_f: Dict[str, Dict[str, Decimal]] = {}
    new_bn_c: Dict[str, Dict[str, Decimal]] = {}
    new_pk: Dict[str, Dict[str, Decimal]] = {}
    new_pin: Dict[str, Dict[str, bool]] = {}
    new_btc: Dict[str, Decimal] = {}

    with localcontext(_CALC_CTX):
        for k, d in enumerate(panel.dates):
            if d <= cut_date:
                new_btc[d] = panel.btc_closes[d]
            else:
                src = rev_map[d]
                m = D("0.55") if k % 2 == 0 else D("1.85")
                new_btc[d] = _q6(panel.btc_closes[src] * m)

        for ci, c in enumerate(panel.coins):
            m = D("1.41") if ci % 2 == 0 else D("0.67")
            ff = D("-2.7") if ci % 2 == 0 else D("3.3")
            co: Dict[str, DailyOHLC] = {}
            chf: Dict[str, Decimal] = {}
            cbf: Dict[str, Decimal] = {}
            cbc: Dict[str, Decimal] = {}
            cpk: Dict[str, Decimal] = {}
            cpn: Dict[str, bool] = {}
            for d in panel.dates:
                if d <= cut_date:
                    if d in panel.hl_ohlc.get(c, {}):
                        co[d] = panel.hl_ohlc[c][d]
                    if d in panel.hl_funding.get(c, {}):
                        chf[d] = panel.hl_funding[c][d]
                    if d in panel.binance_funding.get(c, {}):
                        cbf[d] = panel.binance_funding[c][d]
                    if d in panel.binance_closes.get(c, {}):
                        cbc[d] = panel.binance_closes[c][d]
                    if d in panel.hl_hourly_peak_abs.get(c, {}):
                        cpk[d] = panel.hl_hourly_peak_abs[c][d]
                    if d in panel.hl_cap_pin_accelerating.get(c, {}):
                        cpn[d] = panel.hl_cap_pin_accelerating[c][d]
                else:
                    src = rev_map[d]
                    b = panel.hl_ohlc.get(c, {}).get(src)
                    if b is not None:
                        co[d] = DailyOHLC(
                            open=_q6(b.open * m),
                            high=_q6(b.high * m),
                            low=_q6(b.low * m),
                            close=_q6(b.close * m),
                        )
                    hf = panel.hl_funding.get(c, {}).get(src)
                    if hf is not None:
                        chf[d] = _q8(hf * ff + D("0.0011"))
                    bf = panel.binance_funding.get(c, {}).get(src)
                    if bf is not None:
                        cbf[d] = _q8(bf * ff - D("0.0009"))
                    bc = panel.binance_closes.get(c, {}).get(src)
                    if bc is not None:
                        cbc[d] = _q6(bc * m)
                    cpk[d] = D("0.0019")
                    cpn[d] = False
            new_ohlc[c] = co
            new_hl_f[c] = chf
            new_bn_f[c] = cbf
            new_bn_c[c] = cbc
            new_pk[c] = cpk
            new_pin[c] = cpn

    return CryptoCompoundPanel(
        dates=panel.dates,
        coins=panel.coins,
        hl_ohlc=new_ohlc,
        hl_funding=new_hl_f,
        binance_funding=new_bn_f,
        binance_closes=new_bn_c,
        btc_closes=new_btc,
        hl_hourly_peak_abs=new_pk,
        hl_cap_pin_accelerating=new_pin,
    )


def run_study_1_fused_crypto(
    panel: CryptoCompoundPanel,
    *,
    dev_start: str = DEV_START,
    dev_end: str = DEV_END,
    oos_start: str = OOS_START,
    oos_end: str = OOS_END,
    cfg: CarryConfig = CarryConfig(),
    atr_window: int = ATR_WINDOW,
    btc_ma_window: int = BTC_MA200_WINDOW,
) -> Dict[str, Any]:
    """Run Study 1 (Fused Carry x Regime Throttle x H7 vs Legacy) with ablations, stresses, & causality proof."""
    eval_start = max(dev_start, panel.dates[0])
    eval_end = min(oos_end, panel.dates[-1])
    full_dates = [d for d in panel.dates if eval_start <= d <= eval_end]
    dev_dates = [d for d in full_dates if dev_start <= d <= dev_end]
    oos_dates = [d for d in full_dates if oos_start <= d <= oos_end]
    if len(full_dates) < 4:
        full_dates = list(panel.dates)
        mid = len(full_dates) // 2
        dev_dates = full_dates[:mid]
        oos_dates = full_dates[mid:]
        eval_start = full_dates[0]
        eval_end = full_dates[-1]

    # Precompute causal indicators once
    atr_map = {c: compute_causal_atr_pct_series(panel.dates, panel.hl_ohlc.get(c, {}), window=atr_window) for c in panel.coins}
    btc_ma = compute_causal_ma_series(panel.dates, panel.btc_closes, window=btc_ma_window)
    box_bp = compute_causal_btc_stress_proxy_bp(panel.dates, panel.btc_closes)

    raw_hl = build_causal_carry_raw_weights(panel, rank_source="hl", signal_lag_days=0, cfg=cfg)
    raw_bn = build_causal_carry_raw_weights(panel, rank_source="binance", signal_lag_days=0, cfg=cfg)
    raw_bn_late = build_causal_carry_raw_weights(panel, rank_source="binance", signal_lag_days=1, cfg=cfg)

    def _sim_carry(raw_w: Mapping[str, Mapping[str, Decimal]], tmode: str, smode: str, cm: Decimal) -> Dict[str, Any]:
        return simulate_carry_with_risk_policy(
            panel,
            raw_weights_by_date=raw_w,
            throttle_mode=tmode,
            stop_mode=smode,
            cost_multiplier=cm,
            eval_start=eval_start,
            eval_end=eval_end,
            atr_window=atr_window,
            btc_ma_window=btc_ma_window,
            precomputed_atr=atr_map,
            precomputed_btc_ma=btc_ma,
            precomputed_box_bp=box_bp,
        )

    # 1x runs
    leg_1x = _sim_carry(raw_hl, "LEGACY_DD", "FLAT_10PCT", ONE)
    bn_leg_risk_1x = _sim_carry(raw_bn, "LEGACY_DD", "FLAT_10PCT", ONE)
    bn_atr4_reg_1x = _sim_carry(raw_bn, "REGIME_GATE", "ATR_4X", ONE)
    h7_1x = simulate_h7_basis_overlay(
        panel,
        throttle_mult_by_date=bn_atr4_reg_1x["daily_throttle_mult"],
        cost_multiplier=ONE,
        signal_lag_days=0,
        eval_start=eval_start,
        eval_end=eval_end,
    )

    # 2x cost stress runs
    leg_2x = _sim_carry(raw_hl, "LEGACY_DD", "FLAT_10PCT", TWO)
    bn_atr4_reg_2x = _sim_carry(raw_bn, "REGIME_GATE", "ATR_4X", TWO)
    h7_2x = simulate_h7_basis_overlay(
        panel,
        throttle_mult_by_date=bn_atr4_reg_2x["daily_throttle_mult"],
        cost_multiplier=TWO,
        signal_lag_days=0,
        eval_start=eval_start,
        eval_end=eval_end,
    )

    # 1-day-late Binance signal stress run
    bn_atr4_late_1x = _sim_carry(raw_bn_late, "REGIME_GATE", "ATR_4X", ONE)
    h7_late_1x = simulate_h7_basis_overlay(
        panel,
        throttle_mult_by_date=bn_atr4_late_1x["daily_throttle_mult"],
        cost_multiplier=ONE,
        signal_lag_days=1,
        eval_start=eval_start,
        eval_end=eval_end,
    )

    def _combine_carry_h7(carry_res: Dict[str, Any], h7_res: Dict[str, Any]) -> Dict[str, Any]:
        comb_r = {d: carry_res["daily_returns"][d] + h7_res["daily_returns"].get(d, ZERO) for d in full_dates}
        comb_fee = {d: carry_res["daily_fee_drag_frac"][d] + h7_res["daily_fee_drag_frac"].get(d, ZERO) for d in full_dates}
        return {
            "daily_returns": comb_r,
            "daily_stop_fires": carry_res["daily_stop_fires"],
            "daily_fee_drag_frac": comb_fee,
            "daily_throttle_binding": carry_res["daily_throttle_binding"],
            "daily_active_flag": carry_res["daily_active_flag"],
            "daily_audit": [
                {"c": c_row, "h7": h_row}
                for c_row, h_row in zip(carry_res["daily_audit"], h7_res["daily_audit"])
            ],
        }

    up_1x = _combine_carry_h7(bn_atr4_reg_1x, h7_1x)
    up_2x = _combine_carry_h7(bn_atr4_reg_2x, h7_2x)
    up_late_1x = _combine_carry_h7(bn_atr4_late_1x, h7_late_1x)

    def _summarize_arm(arm: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "full": _slice_crypto_summary(
                full_dates,
                arm["daily_returns"],
                stop_fires_by_date=arm.get("daily_stop_fires"),
                fee_drag_by_date=arm.get("daily_fee_drag_frac"),
                throttle_binding_by_date=arm.get("daily_throttle_binding"),
                active_flag_by_date=arm.get("daily_active_flag"),
            ),
            "dev": _slice_crypto_summary(
                dev_dates,
                arm["daily_returns"],
                stop_fires_by_date=arm.get("daily_stop_fires"),
                fee_drag_by_date=arm.get("daily_fee_drag_frac"),
                throttle_binding_by_date=arm.get("daily_throttle_binding"),
                active_flag_by_date=arm.get("daily_active_flag"),
            ),
            "oos": _slice_crypto_summary(
                oos_dates,
                arm["daily_returns"],
                stop_fires_by_date=arm.get("daily_stop_fires"),
                fee_drag_by_date=arm.get("daily_fee_drag_frac"),
                throttle_binding_by_date=arm.get("daily_throttle_binding"),
                active_flag_by_date=arm.get("daily_active_flag"),
            ),
        }

    arms_summary = {
        "LEGACY_HL_CARRY_DD25_STOP10_1X": _summarize_arm(leg_1x),
        "LEGACY_HL_CARRY_DD25_STOP10_2X": _summarize_arm(leg_2x),
        "ABLATION_BN_CARRY_LEGACY_RISK_1X": _summarize_arm(bn_leg_risk_1x),
        "ABLATION_BN_CARRY_ATR4X_REGIME_1X": _summarize_arm(bn_atr4_reg_1x),
        "ABLATION_BN_CARRY_ATR4X_REGIME_2X": _summarize_arm(bn_atr4_reg_2x),
        "ABLATION_H7_BASIS_SOLO_1X": {
            **_summarize_arm(h7_1x),
            "n_entries": h7_1x["n_entries"],
            "n_cap_pin_blocks": h7_1x["n_cap_pin_blocks"],
        },
        "ABLATION_H7_BASIS_SOLO_2X": {
            **_summarize_arm(h7_2x),
            "n_entries": h7_2x["n_entries"],
            "n_cap_pin_blocks": h7_2x["n_cap_pin_blocks"],
        },
        "UPGRADED_FUSED_CARRY_REGIME_H7_1X": _summarize_arm(up_1x),
        "UPGRADED_FUSED_CARRY_REGIME_H7_2X": _summarize_arm(up_2x),
        "UPGRADED_FUSED_CARRY_REGIME_H7_1D_LATE_1X": _summarize_arm(up_late_1x),
    }

    # Paired deltas
    paired_full_1x = compute_paired_delta_stats(full_dates, up_1x["daily_returns"], leg_1x["daily_returns"])
    paired_dev_1x = compute_paired_delta_stats(dev_dates, up_1x["daily_returns"], leg_1x["daily_returns"])
    paired_oos_1x = compute_paired_delta_stats(oos_dates, up_1x["daily_returns"], leg_1x["daily_returns"])
    paired_full_2x = compute_paired_delta_stats(full_dates, up_2x["daily_returns"], leg_2x["daily_returns"])
    paired_oos_2x = compute_paired_delta_stats(oos_dates, up_2x["daily_returns"], leg_2x["daily_returns"])

    # Prefix causality proof (mutate all future data strictly after midpoint)
    cut_date = full_dates[len(full_dates) // 2]
    mut_panel = _perturb_crypto_panel_after_cut(panel, cut_date)
    mut_raw_bn = build_causal_carry_raw_weights(mut_panel, rank_source="binance", signal_lag_days=0, cfg=cfg)
    mut_carry = simulate_carry_with_risk_policy(
        mut_panel,
        raw_weights_by_date=mut_raw_bn,
        throttle_mode="REGIME_GATE",
        stop_mode="ATR_4X",
        cost_multiplier=ONE,
        eval_start=eval_start,
        eval_end=eval_end,
        atr_window=atr_window,
        btc_ma_window=btc_ma_window,
    )
    mut_h7 = simulate_h7_basis_overlay(
        mut_panel,
        throttle_mult_by_date=mut_carry["daily_throttle_mult"],
        cost_multiplier=ONE,
        signal_lag_days=0,
        eval_start=eval_start,
        eval_end=eval_end,
    )
    mut_up = _combine_carry_h7(mut_carry, mut_h7)

    pref_before = hashlib.sha256(
        _canonical_json([row for row in up_1x["daily_audit"] if row["c"]["d"] <= cut_date]).encode("utf-8")
    ).hexdigest()
    pref_after = hashlib.sha256(
        _canonical_json([row for row in mut_up["daily_audit"] if row["c"]["d"] <= cut_date]).encode("utf-8")
    ).hexdigest()
    full_before = hashlib.sha256(_canonical_json(up_1x["daily_audit"]).encode("utf-8")).hexdigest()
    full_after = hashlib.sha256(_canonical_json(mut_up["daily_audit"]).encode("utf-8")).hexdigest()
    pref_ok = hmac.compare_digest(pref_before, pref_after)
    full_chg = not hmac.compare_digest(full_before, full_after)
    causality_s1 = {
        "cutoff_date": cut_date,
        "prefix_sha256_before": pref_before,
        "prefix_sha256_after": pref_after,
        "prefix_identical": pref_ok,
        "full_changed": full_chg,
        "ok": bool(pref_ok and full_chg),
    }

    # Unsoftened Study 1 bar verdicts
    leg_stops = D(arms_summary["LEGACY_HL_CARRY_DD25_STOP10_1X"]["full"]["stop_fires"])
    up_stops = D(arms_summary["UPGRADED_FUSED_CARRY_REGIME_H7_1X"]["full"]["stop_fires"])
    stop_cut_pct = ((leg_stops - up_stops) / leg_stops * HUNDRED) if leg_stops > ZERO else ZERO

    up_full_1x_sr = D(arms_summary["UPGRADED_FUSED_CARRY_REGIME_H7_1X"]["full"]["sharpe"])
    leg_full_1x_sr = D(arms_summary["LEGACY_HL_CARRY_DD25_STOP10_1X"]["full"]["sharpe"])
    up_oos_1x_sr = D(arms_summary["UPGRADED_FUSED_CARRY_REGIME_H7_1X"]["oos"]["sharpe"])
    leg_oos_1x_sr = D(arms_summary["LEGACY_HL_CARRY_DD25_STOP10_1X"]["oos"]["sharpe"])
    up_full_2x_sr = D(arms_summary["UPGRADED_FUSED_CARRY_REGIME_H7_2X"]["full"]["sharpe"])
    leg_full_2x_sr = D(arms_summary["LEGACY_HL_CARRY_DD25_STOP10_2X"]["full"]["sharpe"])
    up_oos_2x_sr = D(arms_summary["UPGRADED_FUSED_CARRY_REGIME_H7_2X"]["oos"]["sharpe"])
    leg_oos_2x_sr = D(arms_summary["LEGACY_HL_CARRY_DD25_STOP10_2X"]["oos"]["sharpe"])
    up_late_sr = D(arms_summary["UPGRADED_FUSED_CARRY_REGIME_H7_1D_LATE_1X"]["full"]["sharpe"])
    t_full = D(paired_full_1x["paired_t_stat"])

    s1_bars = {
        "s1_bar_1_beats_legacy_sharpe_1x_and_2x": "PASS" if (
            up_full_1x_sr > leg_full_1x_sr
            and up_oos_1x_sr > leg_oos_1x_sr
            and up_full_2x_sr > leg_full_2x_sr
            and up_oos_2x_sr > leg_oos_2x_sr
        ) else "FAIL",
        "s1_bar_2_paired_t_ge_2_0": "PASS" if t_full >= BAR_PAIRED_T else "FAIL",
        "s1_bar_3_oos_sharpe_ge_0_50": "PASS" if up_oos_1x_sr >= BAR_OOS_SHARPE else "FAIL",
        "s1_bar_4_2x_cost_and_1d_late_positive": "PASS" if (up_full_2x_sr > ZERO and up_late_sr > ZERO) else "FAIL",
        "s1_bar_5_stop_fires_cut_ge_75pct": "PASS" if stop_cut_pct >= BAR_STOP_CUT_PCT else "FAIL",
        "s1_bar_6_causality": "PASS" if causality_s1["ok"] else "FAIL",
    }

    return {
        "universe": {
            "coin_count": len(panel.coins),
            "coins": list(panel.coins),
            "eval_start": eval_start,
            "eval_end": eval_end,
            "full_days": len(full_dates),
            "dev_days": len(dev_dates),
            "oos_days": len(oos_dates),
        },
        "arms": arms_summary,
        "paired_delta_upgraded_minus_legacy": {
            "full_1x": paired_full_1x,
            "dev_1x": paired_dev_1x,
            "oos_1x": paired_oos_1x,
            "full_2x": paired_full_2x,
            "oos_2x": paired_oos_2x,
            "stop_fires_reduction_pct": str(_q2(stop_cut_pct)),
        },
        "causality_proof": causality_s1,
        "bars": s1_bars,
        "bars_passed": sum(1 for v in s1_bars.values() if v == "PASS"),
        "bars_total": len(s1_bars),
        "verdict": "PASS" if all(v == "PASS" for v in s1_bars.values()) else "FAIL",
        "_series": {
            "full_dates": full_dates,
            "dev_dates": dev_dates,
            "oos_dates": oos_dates,
            "legacy_1x": leg_1x,
            "legacy_2x": leg_2x,
            "bn_leg_risk_1x": bn_leg_risk_1x,
            "bn_atr4_reg_1x": bn_atr4_reg_1x,
            "bn_atr4_reg_2x": bn_atr4_reg_2x,
            "upgraded_1x": up_1x,
            "upgraded_2x": up_2x,
            "upgraded_late_1x": up_late_1x,
        },
    }


# --------------------------------------------------------------------------- Study 2: Filtered Weekend Fade Overlay
def _utc_date_to_ms(d: date, hour: int = 0) -> int:
    dt = datetime(d.year, d.month, d.day, hour, 0, 0, tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _xyz_friday_features(
    panel: XyzWeekendPanel,
) -> Tuple[
    Dict[str, Dict[str, Decimal]],
    Dict[str, Dict[str, Decimal]],
    Dict[str, Dict[str, Decimal]],
    Dict[str, Dict[str, Decimal]],
]:
    """Strictly causal daily rolling 30d median USD vol, 30d log-ret std, 5d log-ret std, and slip_bp."""
    dates = panel.daily_dates
    all_m = panel.all_markets

    med_usd: Dict[str, Dict[str, Decimal]] = {d: {} for d in dates}
    vol30: Dict[str, Dict[str, Decimal]] = {d: {} for d in dates}
    vol5: Dict[str, Dict[str, Decimal]] = {d: {} for d in dates}
    slip_bp: Dict[str, Dict[str, Decimal]] = {d: {} for d in dates}

    with localcontext(_CALC_CTX):
        for m in all_m:
            q_hist: List[Optional[Decimal]] = []
            lr_hist: List[Optional[Decimal]] = []
            prev_px: Optional[Decimal] = None
            c_map = panel.daily_close.get(m, {})
            q_map = panel.daily_usd_vol.get(m, {})
            for d in dates:
                px = c_map.get(d)
                qv = q_map.get(d)
                q_hist.append(qv)
                if px is not None and prev_px is not None:
                    lr_hist.append((px / prev_px).ln())
                else:
                    lr_hist.append(None)
                prev_px = px

                # 30d median USD vol (min_periods=10)
                q_win = [x for x in q_hist[-30:] if x is not None]
                if len(q_win) >= 10:
                    med_usd[d][m] = _dec_median(q_win)

                # 30d log-return sample std (min_periods=10)
                r30 = [x for x in lr_hist[-30:] if x is not None]
                if len(r30) >= 10:
                    n30 = D(len(r30))
                    m30 = sum(r30, ZERO) / n30
                    v30 = sum(((x - m30) ** 2 for x in r30), ZERO) / (n30 - ONE)
                    if v30 > ZERO:
                        vol30[d][m] = v30.sqrt()

                # 5d log-return sample std (strictly 5 valid returns)
                r5 = [x for x in lr_hist[-5:] if x is not None]
                if len(r5) == 5:
                    m5 = sum(r5, ZERO) / D("5")
                    v5 = sum(((x - m5) ** 2 for x in r5), ZERO) / D("4")
                    if v5 > ZERO:
                        vol5[d][m] = v5.sqrt()

        # Cross-sectional Friday volume rank -> slip_bp (top 10: 1bp, 11..30: 3bp, rest: 8bp)
        for d in dates:
            ranked = sorted(med_usd[d].items(), key=lambda kv: (-kv[1], kv[0]))
            for rank_idx, (m, _) in enumerate(ranked, start=1):
                if rank_idx <= 10:
                    slip_bp[d][m] = D("1.0")
                elif rank_idx <= 30:
                    slip_bp[d][m] = D("3.0")
                else:
                    slip_bp[d][m] = D("8.0")

    return med_usd, vol30, vol5, slip_bp


def _list_complete_sundays(panel: XyzWeekendPanel) -> List[date]:
    all_h4_ts: set[int] = set()
    for m in panel.xyz_markets:
        all_h4_ts.update(panel.h4_close.get(m, {}).keys())
    if not all_h4_ts:
        return []
    min_ts = min(all_h4_ts)
    max_ts = max(all_h4_ts)
    d0 = datetime.fromtimestamp(min_ts / 1000.0, tz=timezone.utc).date()
    d1 = datetime.fromtimestamp(max_ts / 1000.0, tz=timezone.utc).date()

    # Advance to first Sunday (weekday == 6)
    cur = d0 + timedelta(days=(6 - d0.weekday()) % 7)
    daily_set = set(panel.daily_dates)
    out: List[date] = []
    while cur <= d1:
        fri_str = (cur - timedelta(days=2)).isoformat()
        ref_ms = _utc_date_to_ms(cur) - 28 * _HOUR_MS
        entry_ms = _utc_date_to_ms(cur) + 16 * _HOUR_MS
        exit_ms = _utc_date_to_ms(cur) + 24 * _HOUR_MS
        if (
            fri_str in daily_set
            and ref_ms in all_h4_ts
            and entry_ms in all_h4_ts
            and exit_ms in all_h4_ts
            and max_ts >= exit_ms + XYZ_STOP_CONFIRM_H * _HOUR_MS
        ):
            out.append(cur)
        cur += timedelta(days=7)
    return out


def simulate_weekend_fade_book(
    panel: XyzWeekendPanel,
    *,
    filtered: bool,
    cost_multiplier: Decimal = ONE,
    standard_fee: bool = False,
    precomputed_features: Optional[
        Tuple[
            Dict[str, Dict[str, Decimal]],
            Dict[str, Dict[str, Decimal]],
            Dict[str, Dict[str, Decimal]],
            Dict[str, Dict[str, Decimal]],
        ]
    ] = None,
) -> Dict[str, Any]:
    """Pure-Decimal, strictly causal weekend fade simulator (unfiltered or stress-filtered)."""
    cm = _require_decimal(cost_multiplier, "cost_multiplier", allow_negative=False)
    med_usd, vol30, vol5, slip_bp = (
        precomputed_features if precomputed_features is not None else _xyz_friday_features(panel)
    )
    sundays = _list_complete_sundays(panel)

    weekend_returns: Dict[str, Decimal] = {}  # exit Monday ISO -> return
    weekend_traded: Dict[str, bool] = {}
    decision_audit: List[Dict[str, Any]] = []
    drop_counts = {
        "vol_outlier": 0,
        "cascade_accelerating": 0,
        "funding_stress": 0,
        "macro_shock_skip_weekends": 0,
        "vol_regime_half_weekends": 0,
    }
    total_fee_drag_frac = ZERO
    total_legs_traded = 0

    with localcontext(_CALC_CTX):
        for sun in sundays:
            mon_str = (sun + timedelta(days=1)).isoformat()
            fri_str = (sun - timedelta(days=2)).isoformat()
            sun0_ms = _utc_date_to_ms(sun)
            ref_ms = sun0_ms - 28 * _HOUR_MS           # Fri 20:00 open (Sat 00:00 close)
            late_start_ms = sun0_ms + 8 * _HOUR_MS     # Sun 08:00 open (Sun 12:00 close)
            entry_ms = sun0_ms + 16 * _HOUR_MS         # Sun 16:00 open (Sun 20:00 close)
            exit_ms = sun0_ms + 24 * _HOUR_MS          # Mon 00:00 open (Mon 04:00 close)
            pre_fund_start_ms = ref_ms + 4 * _HOUR_MS  # Sat 00:00 UTC
            entry_close_ms = entry_ms + 4 * _HOUR_MS   # Sun 20:00 UTC
            exit_close_ms = exit_ms + 4 * _HOUR_MS     # Mon 04:00 UTC
            last4h_start_ms = entry_close_ms - 4 * _HOUR_MS

            fri_med = med_usd.get(fri_str, {})
            fri_v30 = vol30.get(fri_str, {})
            fri_v5 = vol5.get(fri_str, {})
            fri_slip = slip_bp.get(fri_str, {})

            # Step 1: Strictly causal candidate qualification (zero lookahead to exit_ms!)
            raw_candidates: List[Tuple[str, Decimal, Decimal, int]] = []  # (coin, move, v30, side)
            for m in panel.xyz_markets:
                q_m = fri_med.get(m)
                v_m = fri_v30.get(m)
                if q_m is None or q_m < XYZ_MIN_USD or v_m is None or v_m <= ZERO:
                    continue
                h4_m = panel.h4_close.get(m, {})
                px_ref = h4_m.get(ref_ms)
                px_ent = h4_m.get(entry_ms)
                if px_ref is None or px_ent is None:
                    continue
                mv = (px_ent / px_ref).ln()
                if abs(mv) < XYZ_FADE_MIN_MOVE:
                    continue
                side = -1 if mv > ZERO else 1
                raw_candidates.append((m, mv, v_m, side))

            # Step 2: Optional strictly causal pre-entry vol / cascade / funding stress filter
            book_scale = ONE
            kept: List[Tuple[str, Decimal, Decimal, int]] = []
            dropped_this_wknd: Dict[str, str] = {}

            if not filtered:
                kept = list(raw_candidates)
            else:
                # Book-level macro shock check across raw qualified candidates
                n_raw = len(raw_candidates)
                if n_raw >= FADE_MACRO_SHOCK_MIN_LEGS:
                    pos_cnt = sum(1 for _, mv, _, _ in raw_candidates if mv > ZERO)
                    neg_cnt = n_raw - pos_cnt
                    same_share = D(max(pos_cnt, neg_cnt)) / D(n_raw)
                    med_abs_mv = _dec_median([abs(mv) for _, mv, _, _ in raw_candidates])
                    if same_share >= FADE_MACRO_SHOCK_SAME_SIGN and med_abs_mv >= FADE_MACRO_SHOCK_MEDIAN_MOVE:
                        book_scale = ZERO
                        drop_counts["macro_shock_skip_weekends"] += 1

                # Book-level vol-regime ratio across Friday eligible xyz: universe
                if book_scale > ZERO:
                    ratios: List[Decimal] = []
                    for m in panel.xyz_markets:
                        if fri_med.get(m, ZERO) >= XYZ_MIN_USD and m in fri_v5 and m in fri_v30 and fri_v30[m] > ZERO:
                            ratios.append(fri_v5[m] / fri_v30[m])
                    if len(ratios) >= FADE_VOL_REGIME_MIN_NAMES:
                        if _dec_median(ratios) >= FADE_VOL_REGIME_RATIO:
                            book_scale = FADE_VOL_REGIME_SCALE
                            drop_counts["vol_regime_half_weekends"] += 1

                # Leg-level causal gates
                if book_scale > ZERO:
                    for m, mv, v_m, side in raw_candidates:
                        # Gate A: Vol outlier (|move| / vol30 >= 4.0)
                        if (abs(mv) / v_m) >= FADE_VOL_OUTLIER_Z:
                            drop_counts["vol_outlier"] += 1
                            dropped_this_wknd[m] = "vol_outlier"
                            continue

                        # Gate B: Cascade accelerating into Sunday 20:00 UTC entry
                        h4_m = panel.h4_close.get(m, {})
                        px_late0 = h4_m.get(late_start_ms)
                        px_ent = h4_m.get(entry_ms)
                        if px_late0 is not None and px_ent is not None and abs(mv) >= FADE_CASCADE_MIN_MOVE:
                            mv_late = (px_ent / px_late0).ln()
                            same_dir = (mv_late > ZERO and mv > ZERO) or (mv_late < ZERO and mv < ZERO)
                            if same_dir and (abs(mv_late) / abs(mv)) >= FADE_CASCADE_LATE_SHARE:
                                drop_counts["cascade_accelerating"] += 1
                                dropped_this_wknd[m] = "cascade_accelerating"
                                continue

                        # Gate C: Pre-entry hourly funding stress strictly in (Sat 00:00, Sun 20:00]
                        f_map = panel.hourly_funding.get(m, {})
                        pre_prints = [
                            (ts, rate)
                            for ts, rate in f_map.items()
                            if pre_fund_start_ms < ts <= entry_close_ms
                        ]
                        if pre_prints:
                            pre_prints.sort(key=lambda kv: kv[0])
                            last_rate = pre_prints[-1][1]
                            last4h_max = max(
                                (abs(r) for ts, r in pre_prints if ts > last4h_start_ms),
                                default=ZERO,
                            )
                            adverse_rate = D(side) * last_rate
                            if last4h_max >= FADE_FUNDING_EXTREME_H or adverse_rate >= FADE_FUNDING_ADVERSE_H:
                                drop_counts["funding_stress"] += 1
                                dropped_this_wknd[m] = "funding_stress"
                                continue

                        kept.append((m, mv, v_m, side))

            # Build strictly causal decision record (depends ONLY on <= Sun 20:00 UTC)
            if book_scale == ZERO or not kept:
                decision_audit.append({
                    "sun": sun.isoformat(),
                    "scale": str(_q2(book_scale)),
                    "legs": {},
                    "dropped": dropped_this_wknd,
                })
                weekend_returns[mon_str] = ZERO
                weekend_traded[mon_str] = False
                continue

            inv_vols = {m: ONE / v_m for m, _, v_m, _ in kept}
            sum_iv = sum(inv_vols.values(), ZERO)
            weights = {m: (inv_vols[m] / sum_iv) * book_scale for m, _, _, _ in kept}
            sides = {m: side for m, _, _, side in kept}

            decision_audit.append({
                "sun": sun.isoformat(),
                "scale": str(_q2(book_scale)),
                "legs": {m: {"s": sides[m], "w": str(_q6(weights[m]))} for m in sorted(weights)},
                "dropped": dropped_this_wknd,
            })

            # Step 3: Realize weekend return over (Sun 20:00 UTC, Mon 04:00 UTC]
            wknd_ret = ZERO
            for m, _, _, side in kept:
                w = weights[m]
                h4_m = panel.h4_close.get(m, {})
                px_ent = h4_m[entry_ms]
                px_out = h4_m.get(exit_ms)
                delist_pen = ZERO
                if px_out is None:
                    # Causal delist/halt fallback: last 4h close in (entry, exit) or entry + delist penalty
                    inter = [ts for ts in h4_m if entry_ms < ts < exit_ms]
                    px_out = h4_m[max(inter)] if inter else px_ent
                    delist_pen = XYZ_DELIST_PENALTY_BP

                is_growth = bool(panel.growth_mode.get(m, False))
                fee_side = XYZ_GROWTH_TAKER_BP if (is_growth and not standard_fee) else XYZ_STANDARD_TAKER_BP
                slip_side = fri_slip.get(m, D("8.0"))
                cost_frac = (TWO * fee_side + D("3") * slip_side + delist_pen) * cm / TEN_THOUSAND

                f_map = panel.hourly_funding.get(m, {})
                held_fund = sum(
                    (r for ts, r in f_map.items() if entry_close_ms < ts <= exit_close_ms),
                    ZERO,
                )
                leg_ret = D(side) * (px_out / px_ent - ONE) - D(side) * held_fund - cost_frac
                wknd_ret += w * leg_ret
                total_fee_drag_frac += w * cost_frac

            weekend_returns[mon_str] = wknd_ret
            weekend_traded[mon_str] = True
            total_legs_traded += len(kept)

    # Expand to daily calendar series (flat non-Monday days = 0, matching fade_forward.daily)
    daily_returns: Dict[str, Decimal] = {}
    if weekend_returns:
        mondays = sorted(weekend_returns.keys())
        cur_d = _parse_iso_date(mondays[0])
        end_d = _parse_iso_date(mondays[-1])
        while cur_d <= end_d:
            ds = cur_d.isoformat()
            daily_returns[ds] = weekend_returns.get(ds, ZERO)
            cur_d += timedelta(days=1)

    return {
        "weekend_returns": weekend_returns,
        "weekend_traded": weekend_traded,
        "daily_returns": daily_returns,
        "decision_audit": decision_audit,
        "drop_counts": drop_counts,
        "total_fee_drag_bps": str(_q2(total_fee_drag_frac * TEN_THOUSAND)),
        "total_legs_traded": total_legs_traded,
    }


def _score_weekend_slice(
    weekend_returns: Mapping[str, Decimal],
    weekend_traded: Mapping[str, bool],
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Dict[str, Any]:
    mons = sorted(
        m for m in weekend_returns
        if (start_date is None or m >= start_date) and (end_date is None or m <= end_date)
    )
    if not mons:
        return {
            "weekends": 0,
            "traded_weekends": 0,
            "start_date": None,
            "end_date": None,
            "sharpe": "0.0000",
            "calmar": "0.0000",
            "cagr_pct": "0.00",
            "total_return_pct": "0.00",
            "max_dd_pct": "0.00",
            "worst_weekend_pct": "0.00",
            "mean_weekend_bps": "0.00",
            "t_stat": "0.0000",
            "psr": "0.0000",
            "dsr": "0.0000",
            "registry_trials": int(REGISTRY_TRIALS),
        }

    # Build contiguous daily slice between first and last Monday in slice (fade_forward.py:136-154)
    daily_dates: List[str] = []
    daily_rets: Dict[str, Decimal] = {}
    cur_d = _parse_iso_date(mons[0])
    end_d = _parse_iso_date(mons[-1])
    while cur_d <= end_d:
        ds = cur_d.isoformat()
        daily_dates.append(ds)
        daily_rets[ds] = weekend_returns.get(ds, ZERO)
        cur_d += timedelta(days=1)

    base = compute_return_metrics(daily_dates, daily_rets)
    w_rets = [weekend_returns[m] for m in mons]
    n_w = len(w_rets)
    n_tr = sum(1 for m in mons if weekend_traded.get(m, False))
    with localcontext(_CALC_CTX):
        worst_w = min(w_rets)
        mean_w = sum(w_rets, ZERO) / D(n_w)
        if n_w >= 2:
            var_w = sum(((x - mean_w) ** 2 for x in w_rets), ZERO) / D(n_w - 1)
            sd_w = var_w.sqrt() if var_w > ZERO else ZERO
            t_w = (mean_w / (sd_w / D(n_w).sqrt())) if sd_w > ZERO else ZERO
        else:
            t_w = ZERO

    return {
        "weekends": n_w,
        "traded_weekends": n_tr,
        "start_date": mons[0],
        "end_date": mons[-1],
        "sharpe": base["sharpe"],
        "calmar": base["calmar"],
        "cagr_pct": base["cagr_pct"],
        "total_return_pct": base["total_return_pct"],
        "max_dd_pct": base["max_dd_pct"],
        "worst_weekend_pct": str(_q2(worst_w * HUNDRED)),
        "mean_weekend_bps": str(_q2(mean_w * TEN_THOUSAND)),
        "t_stat": str(_q4(t_w)),
        "psr": base["psr"],
        "dsr": base["dsr"],
        "registry_trials": int(REGISTRY_TRIALS),
    }


def _perturb_xyz_panel_after_sunday(panel: XyzWeekendPanel, cutoff_sunday: date) -> XyzWeekendPanel:
    """Mutate ALL d1 bars > cutoff Friday, ALL h4 bars > cutoff Sun 16:00 open (incl. Mon exit!), and funding > Sun 20:00."""
    cutoff_fri = (cutoff_sunday - timedelta(days=2)).isoformat()
    cutoff_entry_ms = _utc_date_to_ms(cutoff_sunday) + 16 * _HOUR_MS
    cutoff_entry_close_ms = cutoff_entry_ms + 4 * _HOUR_MS

    new_d1_c: Dict[str, Dict[str, Decimal]] = {}
    new_d1_q: Dict[str, Dict[str, Decimal]] = {}
    new_h4: Dict[str, Dict[int, Decimal]] = {}
    new_hf: Dict[str, Dict[int, Decimal]] = {}

    with localcontext(_CALC_CTX):
        for mi, m in enumerate(panel.all_markets):
            mult = D("1.53") if mi % 2 == 0 else D("0.62")
            dc: Dict[str, Decimal] = {}
            dq: Dict[str, Decimal] = {}
            for d, px in panel.daily_close.get(m, {}).items():
                dc[d] = px if d <= cutoff_fri else _q6(px * mult)
            for d, qv in panel.daily_usd_vol.get(m, {}).items():
                dq[d] = qv if d <= cutoff_fri else _q4(qv * D("2.5"))
            new_d1_c[m] = dc
            new_d1_q[m] = dq

        for mi, m in enumerate(panel.xyz_markets):
            mult = D("1.47") if mi % 2 == 0 else D("0.68")
            h4m: Dict[int, Decimal] = {}
            for ts, px in panel.h4_close.get(m, {}).items():
                h4m[ts] = px if ts <= cutoff_entry_ms else _q6(px * mult)
            hfm: Dict[int, Decimal] = {}
            for ts, fr in panel.hourly_funding.get(m, {}).items():
                hfm[ts] = fr if ts <= cutoff_entry_close_ms else D("0.0018")
            new_h4[m] = h4m
            new_hf[m] = hfm

    return XyzWeekendPanel(
        daily_dates=panel.daily_dates,
        all_markets=panel.all_markets,
        xyz_markets=panel.xyz_markets,
        daily_close=new_d1_c,
        daily_usd_vol=new_d1_q,
        h4_close=new_h4,
        hourly_funding=new_hf,
        growth_mode=panel.growth_mode,
    )


def run_study_2_weekend_fade(
    panel: XyzWeekendPanel,
    *,
    dev_start: str = XYZ_DEV_START,
    dev_end: str = XYZ_DEV_END,
    oos_start: str = XYZ_OOS_START,
) -> Dict[str, Any]:
    """Run Study 2 (Filtered vs Unfiltered Weekend Fade on `xyz:` 4h bars) with stresses & causality proof."""
    feats = _xyz_friday_features(panel)
    unf_1x = simulate_weekend_fade_book(panel, filtered=False, cost_multiplier=ONE, standard_fee=False, precomputed_features=feats)
    flt_1x = simulate_weekend_fade_book(panel, filtered=True, cost_multiplier=ONE, standard_fee=False, precomputed_features=feats)
    unf_2x = simulate_weekend_fade_book(panel, filtered=False, cost_multiplier=TWO, standard_fee=False, precomputed_features=feats)
    flt_2x = simulate_weekend_fade_book(panel, filtered=True, cost_multiplier=TWO, standard_fee=False, precomputed_features=feats)
    unf_std = simulate_weekend_fade_book(panel, filtered=False, cost_multiplier=ONE, standard_fee=True, precomputed_features=feats)
    flt_std = simulate_weekend_fade_book(panel, filtered=True, cost_multiplier=ONE, standard_fee=True, precomputed_features=feats)

    mons = sorted(unf_1x["weekend_returns"].keys())
    dev_mons = [m for m in mons if dev_start <= m <= dev_end]
    oos_mons = [m for m in mons if m >= oos_start]
    if not dev_mons or not oos_mons:
        mid = len(mons) // 2
        d_start = mons[0] if mons else dev_start
        d_end = mons[mid - 1] if mid > 0 else dev_end
        o_start = mons[mid] if mid < len(mons) else oos_start
    else:
        d_start, d_end, o_start = dev_start, dev_end, oos_start

    def _summarize(book: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "full": _score_weekend_slice(book["weekend_returns"], book["weekend_traded"]),
            "dev": _score_weekend_slice(book["weekend_returns"], book["weekend_traded"], start_date=d_start, end_date=d_end),
            "oos": _score_weekend_slice(book["weekend_returns"], book["weekend_traded"], start_date=o_start),
            "forward_post_2026_11_29": _score_weekend_slice(
                book["weekend_returns"], book["weekend_traded"], start_date=XYZ_FORWARD_FROM
            ),
            "total_fee_drag_bps": book["total_fee_drag_bps"],
            "total_legs_traded": book["total_legs_traded"],
            "drop_counts": book["drop_counts"],
        }

    unf_sum_1x = _summarize(unf_1x)
    flt_sum_1x = _summarize(flt_1x)
    unf_sum_2x = _summarize(unf_2x)
    flt_sum_2x = _summarize(flt_2x)
    unf_sum_std = _summarize(unf_std)
    flt_sum_std = _summarize(flt_std)

    paired_wknd_1x = compute_paired_delta_stats(
        mons, flt_1x["weekend_returns"], unf_1x["weekend_returns"], periods_per_year=52
    )
    oos_mons_actual = [m for m in mons if m >= o_start]
    paired_wknd_oos_1x = compute_paired_delta_stats(
        oos_mons_actual, flt_1x["weekend_returns"], unf_1x["weekend_returns"], periods_per_year=52
    )

    # Causality proof: mutate ALL data after cutoff Sunday's entry close (including its own Monday exit!)
    sundays = _list_complete_sundays(panel)
    if len(sundays) >= 2:
        cut_sun = sundays[len(sundays) // 2]
        mut_xyz = _perturb_xyz_panel_after_sunday(panel, cut_sun)
        mut_flt = simulate_weekend_fade_book(mut_xyz, filtered=True, cost_multiplier=ONE, standard_fee=False)
        cut_s = cut_sun.isoformat()
        pb = hashlib.sha256(
            _canonical_json([r for r in flt_1x["decision_audit"] if r["sun"] <= cut_s]).encode("utf-8")
        ).hexdigest()
        pa = hashlib.sha256(
            _canonical_json([r for r in mut_flt["decision_audit"] if r["sun"] <= cut_s]).encode("utf-8")
        ).hexdigest()
        fb = hashlib.sha256(_canonical_json(flt_1x["decision_audit"]).encode("utf-8")).hexdigest()
        fa = hashlib.sha256(_canonical_json(mut_flt["decision_audit"]).encode("utf-8")).hexdigest()
        pref_ok = hmac.compare_digest(pb, pa)
        # Also verify post-cutoff returns or decisions changed under mutation
        ret_b = hashlib.sha256(_canonical_json(flt_1x["weekend_returns"]).encode("utf-8")).hexdigest()
        ret_a = hashlib.sha256(_canonical_json(mut_flt["weekend_returns"]).encode("utf-8")).hexdigest()
        full_chg = (not hmac.compare_digest(fb, fa)) or (not hmac.compare_digest(ret_b, ret_a))
        causality_s2 = {
            "cutoff_sunday": cut_s,
            "prefix_sha256_before": pb,
            "prefix_sha256_after": pa,
            "prefix_identical": pref_ok,
            "full_changed": full_chg,
            "ok": bool(pref_ok and full_chg),
        }
    else:
        causality_s2 = {
            "cutoff_sunday": None,
            "prefix_sha256_before": "",
            "prefix_sha256_after": "",
            "prefix_identical": False,
            "full_changed": False,
            "ok": False,
        }

    # Unsoftened Study 2 pass bars
    flt_calmar = D(flt_sum_1x["full"]["calmar"])
    unf_calmar = D(unf_sum_1x["full"]["calmar"])
    flt_worst = D(flt_sum_1x["full"]["worst_weekend_pct"])
    unf_worst = D(unf_sum_1x["full"]["worst_weekend_pct"])
    flt_dd = D(flt_sum_1x["full"]["max_dd_pct"])
    unf_dd = D(unf_sum_1x["full"]["max_dd_pct"])
    flt_oos_sr = D(flt_sum_1x["oos"]["sharpe"])
    flt_2x_sr = D(flt_sum_2x["full"]["sharpe"])

    s2_bars = {
        "s2_bar_1_improves_calmar": "PASS" if flt_calmar > unf_calmar else "FAIL",
        "s2_bar_2_improves_worst_weekend": "PASS" if flt_worst > unf_worst else "FAIL",
        "s2_bar_3_improves_max_dd": "PASS" if flt_dd < unf_dd else "FAIL",
        "s2_bar_4_oos_sharpe_ge_0_50": "PASS" if flt_oos_sr >= BAR_OOS_SHARPE else "FAIL",
        "s2_bar_5_2x_cost_positive": "PASS" if flt_2x_sr > ZERO else "FAIL",
        "s2_bar_6_causality": "PASS" if causality_s2["ok"] else "FAIL",
    }

    return {
        "universe": {
            "all_markets_count": len(panel.all_markets),
            "xyz_markets_count": len(panel.xyz_markets),
            "complete_weekends": len(mons),
            "first_exit_monday": mons[0] if mons else None,
            "last_exit_monday": mons[-1] if mons else None,
            "prior_exposure_note": (
                "Per apex/fade_forward.py, weekend_fade previously inspected xyz dates 2025-10-13..2026-11-06; "
                "results on those dates are reported honestly without claiming virgin OOS."
            ),
        },
        "books": {
            "UNFILTERED_WEEKEND_FADE_1X": unf_sum_1x,
            "FILTERED_WEEKEND_FADE_1X": flt_sum_1x,
            "UNFILTERED_WEEKEND_FADE_2X": unf_sum_2x,
            "FILTERED_WEEKEND_FADE_2X": flt_sum_2x,
            "UNFILTERED_WEEKEND_FADE_STD_FEE": unf_sum_std,
            "FILTERED_WEEKEND_FADE_STD_FEE": flt_sum_std,
        },
        "delta_filtered_minus_unfiltered_1x": {
            "calmar_delta": str(_q4(flt_calmar - unf_calmar)),
            "sharpe_delta": str(_q4(D(flt_sum_1x["full"]["sharpe"]) - D(unf_sum_1x["full"]["sharpe"]))),
            "max_dd_delta_pct": str(_q2(flt_dd - unf_dd)),
            "worst_weekend_delta_pct": str(_q2(flt_worst - unf_worst)),
            "paired_weekend_full": paired_wknd_1x,
            "paired_weekend_oos": paired_wknd_oos_1x,
        },
        "causality_proof": causality_s2,
        "bars": s2_bars,
        "bars_passed": sum(1 for v in s2_bars.values() if v == "PASS"),
        "bars_total": len(s2_bars),
        "verdict": "PASS" if all(v == "PASS" for v in s2_bars.values()) else "FAIL",
        "_series": {
            "unfiltered_1x": unf_1x,
            "filtered_1x": flt_1x,
            "unfiltered_2x": unf_2x,
            "filtered_2x": flt_2x,
        },
    }


# --------------------------------------------------------------------------- Study 3: Master Fund A/B Report
def _downsample_equity_series(
    ordered_dates: Sequence[str],
    legacy_returns: Mapping[str, Decimal],
    upgraded_returns: Mapping[str, Decimal],
    *,
    max_points: int = 180,
) -> List[Dict[str, str]]:
    """Build deterministic downsampled viewer-safe equity & drawdown series preserving endpoints & extremes."""
    if not ordered_dates:
        return []
    full_rows: List[Dict[str, str]] = []
    leg_eq = ONE
    up_eq = ONE
    sp_eq = ONE
    leg_pk = ONE
    up_pk = ONE
    max_leg_dd = (-ONE, 0)
    max_up_dd = (-ONE, 0)

    with localcontext(_CALC_CTX):
        for i, d in enumerate(ordered_dates):
            rl = legacy_returns.get(d, ZERO)
            ru = upgraded_returns.get(d, ZERO)
            leg_eq = max(ZERO, leg_eq * (ONE + rl))
            up_eq = max(ZERO, up_eq * (ONE + ru))
            sp_eq = max(ZERO, sp_eq * (ONE + (ru - rl)))
            if leg_eq > leg_pk:
                leg_pk = leg_eq
            if up_eq > up_pk:
                up_pk = up_eq
            l_dd = (ONE - leg_eq / leg_pk) * HUNDRED if leg_pk > ZERO else ZERO
            u_dd = (ONE - up_eq / up_pk) * HUNDRED if up_pk > ZERO else ZERO
            if l_dd > max_leg_dd[0]:
                max_leg_dd = (l_dd, i)
            if u_dd > max_up_dd[0]:
                max_up_dd = (u_dd, i)
            full_rows.append({
                "date": d,
                "legacy_equity": str(_q6(leg_eq)),
                "upgraded_equity": str(_q6(up_eq)),
                "spread_equity": str(_q6(sp_eq)),
                "legacy_dd_pct": str(_q2(l_dd)),
                "upgraded_dd_pct": str(_q2(u_dd)),
            })

    n = len(full_rows)
    if n <= max_points:
        return full_rows

    keep: set[int] = {0, n - 1, max_leg_dd[1], max_up_dd[1]}
    budget = max(2, max_points - len(keep))
    step = (n - 1) / float(budget)
    for k in range(budget + 1):
        idx = min(n - 1, int(round(k * step)))
        keep.add(idx)
    indices = sorted(keep)
    # Enforce hard max_points cap while always retaining 0 and n - 1
    while len(indices) > max_points:
        # Remove interior point closest to neighbors
        drop_pos = len(indices) // 2
        if drop_pos in (0, len(indices) - 1):
            break
        indices.pop(drop_pos)
    return [full_rows[i] for i in indices]


def _blend_daily_returns(
    ordered_dates: Sequence[str],
    crypto_returns: Mapping[str, Decimal],
    fade_returns: Mapping[str, Decimal],
    *,
    w_crypto: Decimal = W_CRYPTO,
    w_fade: Decimal = W_FADE,
) -> Dict[str, Decimal]:
    """Exact Decimal meta-portfolio return conservation: w_crypto * r_crypto + w_fade * r_fade."""
    wc = _require_decimal(w_crypto, "w_crypto", allow_negative=False)
    wf = _require_decimal(w_fade, "w_fade", allow_negative=False)
    if wc + wf != ONE:
        raise CompoundStudyValidationError("WEIGHT_CONSERVATION_ERROR", f"w_crypto ({wc}) + w_fade ({wf}) != 1.")
    out: Dict[str, Decimal] = {}
    with localcontext(_CALC_CTX):
        for d in ordered_dates:
            rc = _require_decimal(crypto_returns.get(d, ZERO), f"crypto_ret[{d}]")
            rf = _require_decimal(fade_returns.get(d, ZERO), f"fade_ret[{d}]")
            out[d] = wc * rc + wf * rf
    return out


def build_master_fund_ab_report(
    crypto_panel: CryptoCompoundPanel,
    xyz_panel: XyzWeekendPanel,
    *,
    dev_start: str = DEV_START,
    dev_end: str = DEV_END,
    oos_start: str = OOS_START,
    oos_end: str = OOS_END,
    xyz_dev_start: str = XYZ_DEV_START,
    xyz_dev_end: str = XYZ_DEV_END,
    xyz_oos_start: str = XYZ_OOS_START,
    cfg: CarryConfig = CarryConfig(),
    atr_window: int = ATR_WINDOW,
    btc_ma_window: int = BTC_MA200_WINDOW,
) -> Dict[str, Any]:
    """Build complete viewer-safe `apex.master_fund_ab.v1` report combining Studies 1, 2, and 3."""
    s1 = run_study_1_fused_crypto(
        crypto_panel,
        dev_start=dev_start,
        dev_end=dev_end,
        oos_start=oos_start,
        oos_end=oos_end,
        cfg=cfg,
        atr_window=atr_window,
        btc_ma_window=btc_ma_window,
    )
    s2 = run_study_2_weekend_fade(
        xyz_panel,
        dev_start=xyz_dev_start,
        dev_end=xyz_dev_end,
        oos_start=xyz_oos_start,
    )

    s1_ser = s1["_series"]
    s2_ser = s2["_series"]
    full_dates: List[str] = s1_ser["full_dates"]
    dev_dates: List[str] = s1_ser["dev_dates"]
    oos_dates: List[str] = s1_ser["oos_dates"]
    zero_map: Dict[str, Decimal] = {}

    # Aligned 1x & 2x meta-portfolio daily return series (exact Decimal conservation)
    leg_meta_1x = _blend_daily_returns(full_dates, s1_ser["legacy_1x"]["daily_returns"], s2_ser["unfiltered_1x"]["daily_returns"])
    up_meta_1x = _blend_daily_returns(full_dates, s1_ser["upgraded_1x"]["daily_returns"], s2_ser["filtered_1x"]["daily_returns"])
    up_unf_meta_1x = _blend_daily_returns(full_dates, s1_ser["upgraded_1x"]["daily_returns"], s2_ser["unfiltered_1x"]["daily_returns"])

    leg_meta_2x = _blend_daily_returns(full_dates, s1_ser["legacy_2x"]["daily_returns"], s2_ser["unfiltered_2x"]["daily_returns"])
    up_meta_2x = _blend_daily_returns(full_dates, s1_ser["upgraded_2x"]["daily_returns"], s2_ser["filtered_2x"]["daily_returns"])
    up_unf_meta_2x = _blend_daily_returns(full_dates, s1_ser["upgraded_2x"]["daily_returns"], s2_ser["unfiltered_2x"]["daily_returns"])

    # 8 pre-registered structural portfolio configurations for exact CSCV PBO
    cscv_configs_1x: Dict[str, Dict[str, Decimal]] = {
        "1_legacy_stack": leg_meta_1x,
        "2_legacy_crypto_only": _blend_daily_returns(full_dates, s1_ser["legacy_1x"]["daily_returns"], zero_map),
        "3_bn_carry_legacy_risk_unf_fade": _blend_daily_returns(
            full_dates, s1_ser["bn_leg_risk_1x"]["daily_returns"], s2_ser["unfiltered_1x"]["daily_returns"]
        ),
        "4_bn_carry_atr4_regime_unf_fade": _blend_daily_returns(
            full_dates, s1_ser["bn_atr4_reg_1x"]["daily_returns"], s2_ser["unfiltered_1x"]["daily_returns"]
        ),
        "5_bn_carry_atr4_regime_flt_fade": _blend_daily_returns(
            full_dates, s1_ser["bn_atr4_reg_1x"]["daily_returns"], s2_ser["filtered_1x"]["daily_returns"]
        ),
        "6_upgraded_fused_unf_fade": up_unf_meta_1x,
        "7_upgraded_master_fund": up_meta_1x,
        "8_upgraded_crypto_only": _blend_daily_returns(full_dates, s1_ser["upgraded_1x"]["daily_returns"], zero_map),
    }

    pbo_full = compute_cscv_pbo(full_dates, cscv_configs_1x, max_splits=16)
    pbo_oos = compute_cscv_pbo(oos_dates, cscv_configs_1x, max_splits=16)

    # Meta-portfolio fee drag (weighted sum of crypto fee drag + fade fee drag on exit Mondays)
    def _meta_fee_by_date(crypto_arm: Dict[str, Any], fade_book: Dict[str, Any]) -> Dict[str, Decimal]:
        # Distribute fade total fee drag proportionally or attach per traded Monday
        fade_wknds = fade_book["weekend_returns"]
        traded_mons = [m for m, tr in fade_book["weekend_traded"].items() if tr]
        per_mon_fee = (
            (D(fade_book["total_fee_drag_bps"]) / TEN_THOUSAND) / D(len(traded_mons))
            if traded_mons
            else ZERO
        )
        traded_set = set(traded_mons)
        out_f: Dict[str, Decimal] = {}
        with localcontext(_CALC_CTX):
            for d in full_dates:
                cf = crypto_arm["daily_fee_drag_frac"].get(d, ZERO)
                ff = per_mon_fee if (d in traded_set and d in fade_wknds) else ZERO
                out_f[d] = W_CRYPTO * cf + W_FADE * ff
        return out_f

    leg_fee_1x = _meta_fee_by_date(s1_ser["legacy_1x"], s2_ser["unfiltered_1x"])
    up_fee_1x = _meta_fee_by_date(s1_ser["upgraded_1x"], s2_ser["filtered_1x"])
    up_unf_fee_1x = _meta_fee_by_date(s1_ser["upgraded_1x"], s2_ser["unfiltered_1x"])
    leg_fee_2x = _meta_fee_by_date(s1_ser["legacy_2x"], s2_ser["unfiltered_2x"])
    up_fee_2x = _meta_fee_by_date(s1_ser["upgraded_2x"], s2_ser["filtered_2x"])
    up_unf_fee_2x = _meta_fee_by_date(s1_ser["upgraded_2x"], s2_ser["unfiltered_2x"])

    def _meta_block(
        rets_1x: Mapping[str, Decimal],
        rets_2x: Mapping[str, Decimal],
        crypto_1x: Dict[str, Any],
        crypto_2x: Dict[str, Any],
        fee_1x: Mapping[str, Decimal],
        fee_2x: Mapping[str, Decimal],
    ) -> Dict[str, Any]:
        return {
            "full_1x": _slice_crypto_summary(
                full_dates,
                rets_1x,
                stop_fires_by_date=crypto_1x["daily_stop_fires"],
                fee_drag_by_date=fee_1x,
                throttle_binding_by_date=crypto_1x["daily_throttle_binding"],
                active_flag_by_date=crypto_1x["daily_active_flag"],
            ),
            "dev_1x": _slice_crypto_summary(
                dev_dates,
                rets_1x,
                stop_fires_by_date=crypto_1x["daily_stop_fires"],
                fee_drag_by_date=fee_1x,
                throttle_binding_by_date=crypto_1x["daily_throttle_binding"],
                active_flag_by_date=crypto_1x["daily_active_flag"],
            ),
            "oos_1x": _slice_crypto_summary(
                oos_dates,
                rets_1x,
                stop_fires_by_date=crypto_1x["daily_stop_fires"],
                fee_drag_by_date=fee_1x,
                throttle_binding_by_date=crypto_1x["daily_throttle_binding"],
                active_flag_by_date=crypto_1x["daily_active_flag"],
            ),
            "full_2x": _slice_crypto_summary(
                full_dates,
                rets_2x,
                stop_fires_by_date=crypto_2x["daily_stop_fires"],
                fee_drag_by_date=fee_2x,
                throttle_binding_by_date=crypto_2x["daily_throttle_binding"],
                active_flag_by_date=crypto_2x["daily_active_flag"],
            ),
            "oos_2x": _slice_crypto_summary(
                oos_dates,
                rets_2x,
                stop_fires_by_date=crypto_2x["daily_stop_fires"],
                fee_drag_by_date=fee_2x,
                throttle_binding_by_date=crypto_2x["daily_throttle_binding"],
                active_flag_by_date=crypto_2x["daily_active_flag"],
            ),
        }

    legacy_block = _meta_block(leg_meta_1x, leg_meta_2x, s1_ser["legacy_1x"], s1_ser["legacy_2x"], leg_fee_1x, leg_fee_2x)
    upgraded_block = _meta_block(up_meta_1x, up_meta_2x, s1_ser["upgraded_1x"], s1_ser["upgraded_2x"], up_fee_1x, up_fee_2x)
    diag_unf_block = _meta_block(
        up_unf_meta_1x, up_unf_meta_2x, s1_ser["upgraded_1x"], s1_ser["upgraded_2x"], up_unf_fee_1x, up_unf_fee_2x
    )

    def _ab_delta_window(
        win_dates: Sequence[str],
        up_m: Mapping[str, Any],
        leg_m: Mapping[str, Any],
        up_r: Mapping[str, Decimal],
        leg_r: Mapping[str, Decimal],
    ) -> Dict[str, Any]:
        paired = compute_paired_delta_stats(win_dates, up_r, leg_r)
        leg_st = D(leg_m["stop_fires"])
        up_st = D(up_m["stop_fires"])
        st_red = ((leg_st - up_st) / leg_st * HUNDRED) if leg_st > ZERO else ZERO
        return {
            "sharpe_delta": str(_q4(D(up_m["sharpe"]) - D(leg_m["sharpe"]))),
            "calmar_delta": str(_q4(D(up_m["calmar"]) - D(leg_m["calmar"]))),
            "cagr_delta_pct": str(_q2(D(up_m["cagr_pct"]) - D(leg_m["cagr_pct"]))),
            "max_dd_delta_pct": str(_q2(D(up_m["max_dd_pct"]) - D(leg_m["max_dd_pct"]))),
            "worst_day_delta_pct": str(_q2(D(up_m["worst_day_pct"]) - D(leg_m["worst_day_pct"]))),
            "fee_drag_delta_bps": str(_q2(D(up_m["fee_drag_bps"]) - D(leg_m["fee_drag_bps"]))),
            "stop_fires_reduction_pct": str(_q2(st_red)),
            **paired,
        }

    paired_ab = {
        "full_1x": _ab_delta_window(full_dates, upgraded_block["full_1x"], legacy_block["full_1x"], up_meta_1x, leg_meta_1x),
        "dev_1x": _ab_delta_window(dev_dates, upgraded_block["dev_1x"], legacy_block["dev_1x"], up_meta_1x, leg_meta_1x),
        "oos_1x": _ab_delta_window(oos_dates, upgraded_block["oos_1x"], legacy_block["oos_1x"], up_meta_1x, leg_meta_1x),
        "full_2x": _ab_delta_window(full_dates, upgraded_block["full_2x"], legacy_block["full_2x"], up_meta_2x, leg_meta_2x),
        "oos_2x": _ab_delta_window(oos_dates, upgraded_block["oos_2x"], legacy_block["oos_2x"], up_meta_2x, leg_meta_2x),
    }

    # Meta-portfolio prefix causality proof: mutate BOTH crypto_panel & xyz_panel strictly after cut_date
    cut_date = full_dates[len(full_dates) // 2]
    mut_crypto = _perturb_crypto_panel_after_cut(crypto_panel, cut_date)
    # Find a Sunday <= cut_date if available, else cut_date itself
    cut_d_obj = _parse_iso_date(cut_date)
    mut_s1_raw = build_causal_carry_raw_weights(mut_crypto, rank_source="binance", signal_lag_days=0, cfg=cfg)
    mut_s1_carry = simulate_carry_with_risk_policy(
        mut_crypto,
        raw_weights_by_date=mut_s1_raw,
        throttle_mode="REGIME_GATE",
        stop_mode="ATR_4X",
        cost_multiplier=ONE,
        eval_start=full_dates[0],
        eval_end=full_dates[-1],
        atr_window=atr_window,
        btc_ma_window=btc_ma_window,
    )
    mut_s1_h7 = simulate_h7_basis_overlay(
        mut_crypto,
        throttle_mult_by_date=mut_s1_carry["daily_throttle_mult"],
        cost_multiplier=ONE,
        signal_lag_days=0,
        eval_start=full_dates[0],
        eval_end=full_dates[-1],
    )
    mut_s1_comb = {d: mut_s1_carry["daily_returns"][d] + mut_s1_h7["daily_returns"].get(d, ZERO) for d in full_dates}
    # For xyz fade: any Sunday whose Monday exit is > cut_date lies strictly after cut_date
    mut_xyz = _perturb_xyz_panel_after_sunday(xyz_panel, cut_d_obj)
    mut_s2 = simulate_weekend_fade_book(mut_xyz, filtered=True, cost_multiplier=ONE, standard_fee=False)
    mut_meta = _blend_daily_returns(full_dates, mut_s1_comb, mut_s2["daily_returns"])

    # Prefix strictly <= cut_date (note: any Monday exit <= cut_date has Sunday <= cut_date - 1d, so its exit bar <= cut_date 04:00)
    # Use cut_date - 1d for exact prefix comparison when cut_date itself is a Monday exit whose exit bar was perturbed at cut_date 00:00
    safe_meta_cut = (cut_d_obj - timedelta(days=1)).isoformat() if cut_d_obj.weekday() == 0 else cut_date
    mp_before = hashlib.sha256(
        _canonical_json([(d, str(_q8(up_meta_1x[d]))) for d in full_dates if d <= safe_meta_cut]).encode("utf-8")
    ).hexdigest()
    mp_after = hashlib.sha256(
        _canonical_json([(d, str(_q8(mut_meta[d]))) for d in full_dates if d <= safe_meta_cut]).encode("utf-8")
    ).hexdigest()
    mf_before = hashlib.sha256(_canonical_json([(d, str(_q8(up_meta_1x[d]))) for d in full_dates]).encode("utf-8")).hexdigest()
    mf_after = hashlib.sha256(_canonical_json([(d, str(_q8(mut_meta[d]))) for d in full_dates]).encode("utf-8")).hexdigest()
    mp_ok = hmac.compare_digest(mp_before, mp_after)
    mf_chg = not hmac.compare_digest(mf_before, mf_after)
    causality_meta = {
        "cutoff_date": safe_meta_cut,
        "prefix_sha256_before": mp_before,
        "prefix_sha256_after": mp_after,
        "prefix_identical": mp_ok,
        "full_changed": mf_chg,
        "ok": bool(mp_ok and mf_chg),
    }

    all_causal = bool(s1["causality_proof"]["ok"] and s2["causality_proof"]["ok"] and causality_meta["ok"])

    # Exact 10 unsoftened pre-registered bars (docs/pending/master_fund_compound_fusion.md §4.3)
    dev_sr_1x = D(upgraded_block["dev_1x"]["sharpe"])
    oos_sr_1x = D(upgraded_block["oos_1x"]["sharpe"])
    full_sr_2x = D(upgraded_block["full_2x"]["sharpe"])
    oos_sr_2x = D(upgraded_block["oos_2x"]["sharpe"])
    late_sr = D(s1["arms"]["UPGRADED_FUSED_CARRY_REGIME_H7_1D_LATE_1X"]["full"]["sharpe"])
    paired_t_full = D(paired_ab["full_1x"]["paired_t_stat"])
    oos_sr_delta = D(paired_ab["oos_1x"]["sharpe_delta"])
    full_dd_pct = D(upgraded_block["full_1x"]["max_dd_pct"])
    oos_dd_pct = D(upgraded_block["oos_1x"]["max_dd_pct"])
    stop_red_pct = D(paired_ab["full_1x"]["stop_fires_reduction_pct"])
    pbo_val = D(pbo_full["pbo"])
    dsr_val = D(upgraded_block["full_1x"]["dsr"])

    bars = {
        "bar_1_dev_sharpe_ge_0_75": "PASS" if dev_sr_1x >= BAR_DEV_SHARPE else "FAIL",
        "bar_2_oos_sharpe_ge_0_50": "PASS" if oos_sr_1x >= BAR_OOS_SHARPE else "FAIL",
        "bar_3_2x_cost_positive": "PASS" if (full_sr_2x > ZERO and oos_sr_2x > ZERO) else "FAIL",
        "bar_4_1d_late_positive": "PASS" if late_sr > ZERO else "FAIL",
        "bar_5_beats_legacy_paired_t": "PASS" if (paired_t_full >= BAR_PAIRED_T and oos_sr_delta > ZERO) else "FAIL",
        "bar_6_max_dd_lt_25pct": "PASS" if (full_dd_pct < BAR_MAX_DD_PCT and oos_dd_pct < BAR_MAX_DD_PCT) else "FAIL",
        "bar_7_stop_churn_reduction_ge_75pct": "PASS" if stop_red_pct >= BAR_STOP_CUT_PCT else "FAIL",
        "bar_8_cscv_pbo_lt_0_50": "PASS" if pbo_val < BAR_CSCV_PBO_MAX else "FAIL",
        "bar_9_dsr_ge_0_90": "PASS" if dsr_val >= BAR_DSR_MIN else "FAIL",
        "bar_10_causality_prefix_sha256": "PASS" if all_causal else "FAIL",
    }
    bars_passed = sum(1 for v in bars.values() if v == "PASS")
    bars_total = len(bars)
    overall_verdict = "PASS" if bars_passed == bars_total else "FAIL"
    ab_superior = bool(
        D(paired_ab["full_1x"]["sharpe_delta"]) > ZERO
        and D(paired_ab["oos_1x"]["sharpe_delta"]) > ZERO
        and D(paired_ab["full_2x"]["sharpe_delta"]) > ZERO
        and D(paired_ab["oos_2x"]["sharpe_delta"]) > ZERO
        and all_causal
    )

    # Strip internal `_series` before emitting viewer-safe report
    s1_public = {k: v for k, v in s1.items() if k != "_series"}
    s2_public = {k: v for k, v in s2.items() if k != "_series"}

    payload: Dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "viewer_safe": True,
        "registration_doc": REGISTRATION_DOC,
        "registry_trials": int(REGISTRY_TRIALS),
        "firm_sr_sd": str(FIRM_SR_SD),
        "allocation_weights": {
            "crypto_sleeve": str(W_CRYPTO),
            "weekend_fade_sleeve": str(W_FADE),
            "sum": str(W_CRYPTO + W_FADE),
        },
        "splits": {
            "dev_start": dev_dates[0] if dev_dates else None,
            "dev_end": dev_dates[-1] if dev_dates else None,
            "oos_start": oos_dates[0] if oos_dates else None,
            "oos_end": oos_dates[-1] if oos_dates else None,
            "full_start": full_dates[0] if full_dates else None,
            "full_end": full_dates[-1] if full_dates else None,
            "full_days": len(full_dates),
            "dev_days": len(dev_dates),
            "oos_days": len(oos_dates),
        },
        "study_1_fused_crypto_sleeve": s1_public,
        "study_2_filtered_weekend_fade": s2_public,
        "study_3_master_fund_ab": {
            "legacy_stack": legacy_block,
            "upgraded_master_fund": upgraded_block,
            "upgraded_crypto_unfiltered_fade_diagnostic": diag_unf_block,
            "paired_ab_delta": paired_ab,
            "cscv_pbo": {
                "full_1x": pbo_full,
                "oos_1x": pbo_oos,
            },
            "equity_series": _downsample_equity_series(full_dates, leg_meta_1x, up_meta_1x, max_points=180),
            "oos_equity_series": _downsample_equity_series(oos_dates, leg_meta_1x, up_meta_1x, max_points=120),
            "verdicts": {
                "bars": bars,
                "bars_passed": bars_passed,
                "bars_total": bars_total,
                "overall_verdict": overall_verdict,
                "ab_superiority_confirmed": ab_superior,
                "owner_approval_required_for_live_edit": True,
            },
        },
        "causality_proofs": {
            "study_1_crypto": s1["causality_proof"],
            "study_2_weekend_fade": s2["causality_proof"],
            "study_3_meta_portfolio": causality_meta,
            "all_causal_invariant": all_causal,
        },
    }
    payload["snapshot_sha256"] = compute_snapshot_sha256(payload)
    return payload


# --------------------------------------------------------------------------- local PC data loaders (read-only)
def resolve_local_data_dir(explicit: Optional[Path] = None) -> Path:
    """Locate local `data/` directory containing `funding/` and `hl/xyz/` (read-only)."""
    if explicit is not None:
        p = Path(explicit).resolve()
        if not (p / "funding").is_dir():
            raise FileNotFoundError(f"funding directory not found under {p}")
        return p

    candidates: List[Path] = [
        Path.cwd() / "data",
        Path(__file__).resolve().parent.parent / "data",
    ]
    git_marker = Path(__file__).resolve().parent.parent / ".git"
    if git_marker.is_file():
        try:
            text = git_marker.read_text(encoding="utf-8", errors="ignore").strip()
            if text.lower().startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (git_marker.parent / gitdir).resolve()
                if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                    candidates.append(gitdir.parent.parent.parent / "data")
        except OSError:
            pass

    for cand in candidates:
        if (cand / "funding").is_dir():
            return cand.resolve()
    raise FileNotFoundError("Could not locate local data/ directory; pass --data-dir PATH.")


def load_local_crypto_compound_panel(data_dir: Optional[Path] = None) -> CryptoCompoundPanel:
    """Load real local overlapping HL/Binance daily OHLC + hourly-funding panel (read-only)."""
    import pandas as pd

    root = resolve_local_data_dir(data_dir)
    fdir = root / "funding"
    hl_d1_dir = root / "hl" / "d1"
    bn_ohlcv_dir = root / "universe_ohlcv"
    bn_univ_dir = root / "universe"

    hl_coins = {f.stem[len("hyperliquid_"):] for f in fdir.glob("hyperliquid_*.parquet")}
    bn_coins = {
        f.stem[len("binance_"):].split("_")[0].removesuffix("USDT")
        for f in fdir.glob("binance_*USDT*.parquet")
    }
    overlap = sorted(hl_coins & bn_coins)
    if not overlap:
        raise CompoundStudyValidationError("NO_OVERLAP_COINS", f"No overlapping HL/Binance coins in {fdir}.")

    hl_ohlc: Dict[str, Dict[str, DailyOHLC]] = {}
    hl_funding: Dict[str, Dict[str, Decimal]] = {}
    bn_funding: Dict[str, Dict[str, Decimal]] = {}
    bn_closes: Dict[str, Dict[str, Decimal]] = {}
    hl_peak_abs: Dict[str, Dict[str, Decimal]] = {}
    hl_cap_pin: Dict[str, Dict[str, bool]] = {}
    all_dates: set[str] = set()
    kept_coins: List[str] = []

    for coin in overlap:
        hl_px_path = hl_d1_dir / f"{coin}.parquet"
        if not hl_px_path.is_file():
            continue
        df_px = pd.read_parquet(hl_px_path)
        if not {"o", "h", "l", "c"}.issubset(df_px.columns):
            continue
        idx = pd.to_datetime(df_px.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_convert("UTC").tz_localize(None)
        df_px = df_px.copy()
        df_px.index = idx.floor("D")
        df_px = df_px[~df_px.index.duplicated(keep="last")].sort_index()

        # HL hourly funding -> daily sum + daily peak |rate| + end-of-day cap-pin-accelerating guard
        df_hf = pd.read_parquet(fdir / f"hyperliquid_{coin}.parquet")
        if "rate" not in df_hf.columns or len(df_hf) == 0:
            continue
        hf_idx = pd.to_datetime(df_hf.index)
        if getattr(hf_idx, "tz", None) is not None:
            hf_idx = hf_idx.tz_convert("UTC").tz_localize(None)
        hf_s = df_hf["rate"].astype(float).copy()
        hf_s.index = hf_idx
        hf_s = hf_s[~hf_s.index.duplicated(keep="last")].sort_index()
        hf_days = (hf_s.index.round("h") - pd.Timedelta(hours=1)).floor("D")
        hf_daily = hf_s.groupby(hf_days).sum()
        hf_peak = hf_s.abs().groupby(hf_days).max()

        # Cap-pin accelerating check per day (strictly from that day's last two hourly settlements)
        c_pin: Dict[str, bool] = {}
        for day_ts, grp in hf_s.groupby(hf_days):
            vals = [float(x) for x in grp.tolist() if pd.notna(x) and math.isfinite(float(x))]
            if len(vals) >= 2:
                last_a = abs(vals[-1])
                prev_a = abs(vals[-2])
                c_pin[day_ts.strftime("%Y-%m-%d")] = bool(last_a >= float(H7_CAP_PIN_HOURLY) and last_a >= prev_a)
            elif len(vals) == 1:
                c_pin[day_ts.strftime("%Y-%m-%d")] = bool(abs(vals[-1]) >= float(H7_CAP_PIN_HOURLY))

        # Binance funding -> daily sum
        bf_files = sorted(fdir.glob(f"binance_{coin}USDT*.parquet"))
        if not bf_files:
            continue
        bf_parts = []
        for p in bf_files:
            df_b = pd.read_parquet(p)
            if "rate" in df_b.columns:
                bf_parts.append(df_b["rate"].astype(float))
        if not bf_parts:
            continue
        bf_s = pd.concat(bf_parts).sort_index()
        bf_idx = pd.to_datetime(bf_s.index)
        if getattr(bf_idx, "tz", None) is not None:
            bf_idx = bf_idx.tz_convert("UTC").tz_localize(None)
        bf_s.index = bf_idx
        bf_s = bf_s[~bf_s.index.duplicated(keep="last")].sort_index()
        bf_daily = bf_s.groupby(bf_s.index.round("h").floor("D")).sum()

        start_ts = max(hf_daily.index.min(), bf_daily.index.min(), df_px.index.min())
        end_ts = min(hf_daily.index.max(), bf_daily.index.max(), df_px.index.max())
        if start_ts >= end_ts:
            continue

        c_ohlc: Dict[str, DailyOHLC] = {}
        for ts, row in df_px[(df_px.index >= start_ts) & (df_px.index <= end_ts)].iterrows():
            ov, hv, lv, cv = float(row["o"]), float(row["h"]), float(row["l"]), float(row["c"])
            if not (math.isfinite(ov) and math.isfinite(hv) and math.isfinite(lv) and math.isfinite(cv)):
                continue
            if not (ov > 0 and hv > 0 and lv > 0 and cv > 0):
                continue
            ds = ts.strftime("%Y-%m-%d")
            hi_v = max(ov, hv, lv, cv)
            lo_v = min(ov, hv, lv, cv)
            c_ohlc[ds] = DailyOHLC(
                open=_decimal_from_parquet_scalar(ov, f"o[{coin}][{ds}]"),
                high=_decimal_from_parquet_scalar(hi_v, f"h[{coin}][{ds}]"),
                low=_decimal_from_parquet_scalar(lo_v, f"l[{coin}][{ds}]"),
                close=_decimal_from_parquet_scalar(cv, f"c[{coin}][{ds}]"),
            )

        c_hf: Dict[str, Decimal] = {}
        for ts, val in hf_daily[(hf_daily.index >= start_ts) & (hf_daily.index <= end_ts)].items():
            if pd.notna(val) and math.isfinite(float(val)):
                ds = ts.strftime("%Y-%m-%d")
                c_hf[ds] = _decimal_from_parquet_scalar(float(val), f"hf[{coin}][{ds}]")

        c_pk: Dict[str, Decimal] = {}
        for ts, val in hf_peak[(hf_peak.index >= start_ts) & (hf_peak.index <= end_ts)].items():
            if pd.notna(val) and math.isfinite(float(val)):
                ds = ts.strftime("%Y-%m-%d")
                c_pk[ds] = _decimal_from_parquet_scalar(float(val), f"pk[{coin}][{ds}]")

        c_bf: Dict[str, Decimal] = {}
        for ts, val in bf_daily[(bf_daily.index >= start_ts) & (bf_daily.index <= end_ts)].items():
            if pd.notna(val) and math.isfinite(float(val)):
                ds = ts.strftime("%Y-%m-%d")
                c_bf[ds] = _decimal_from_parquet_scalar(float(val), f"bf[{coin}][{ds}]")

        # Optional Binance daily closes for exact cross-venue H7 basis realization
        c_bc: Dict[str, Decimal] = {}
        p_bo = bn_ohlcv_dir / f"{coin}USDT.parquet"
        p_bu = bn_univ_dir / f"{coin}USDT.parquet"
        p_src = p_bo if p_bo.is_file() else (p_bu if p_bu.is_file() else None)
        if p_src is not None:
            df_bc = pd.read_parquet(p_src)
            col_c = "close" if "close" in df_bc.columns else ("c" if "c" in df_bc.columns else None)
            if col_c is not None:
                bidx = pd.to_datetime(df_bc.index)
                if getattr(bidx, "tz", None) is not None:
                    bidx = bidx.tz_convert("UTC").tz_localize(None)
                bs = df_bc[col_c].copy()
                bs.index = bidx.floor("D")
                bs = bs[~bs.index.duplicated(keep="last")].sort_index()
                for ts, val in bs[(bs.index >= start_ts) & (bs.index <= end_ts)].items():
                    if pd.notna(val) and math.isfinite(float(val)) and float(val) > 0:
                        ds = ts.strftime("%Y-%m-%d")
                        c_bc[ds] = _decimal_from_parquet_scalar(float(val), f"bc[{coin}][{ds}]")

        if not c_ohlc or not c_hf or not c_bf:
            continue

        hl_ohlc[coin] = c_ohlc
        hl_funding[coin] = c_hf
        bn_funding[coin] = c_bf
        bn_closes[coin] = c_bc
        hl_peak_abs[coin] = c_pk
        hl_cap_pin[coin] = c_pin
        all_dates.update(c_ohlc.keys())
        kept_coins.append(coin)

    if "BTC" not in hl_ohlc:
        raise CompoundStudyValidationError("MISSING_BTC", "BTC is required in HL/Binance overlap panel.")

    # Prepend causal pre-HL BTC daily closes from data/universe_ohlcv/BTCUSDT.parquet for MA200 warmup
    btc_closes: Dict[str, Decimal] = {d: b.close for d, b in hl_ohlc["BTC"].items()}
    min_hl_date = min(all_dates)
    max_hl_date = max(all_dates)
    warmup_start = "2023-06-01"
    p_btc_bn = bn_ohlcv_dir / "BTCUSDT.parquet"
    if p_btc_bn.is_file():
        df_btc = pd.read_parquet(p_btc_bn)
        col_c = "close" if "close" in df_btc.columns else ("c" if "c" in df_btc.columns else None)
        if col_c is not None:
            bidx = pd.to_datetime(df_btc.index)
            if getattr(bidx, "tz", None) is not None:
                bidx = bidx.tz_convert("UTC").tz_localize(None)
            bs = df_btc[col_c].copy()
            bs.index = bidx.floor("D")
            bs = bs[~bs.index.duplicated(keep="last")].sort_index()
            for ts, val in bs.loc[warmup_start:max_hl_date].items():
                ds = ts.strftime("%Y-%m-%d")
                if ds not in btc_closes and pd.notna(val) and math.isfinite(float(val)) and float(val) > 0:
                    btc_closes[ds] = _decimal_from_parquet_scalar(float(val), f"btc_warm[{ds}]")

    # Build strictly monotonic calendar dates where BTC close is present
    start_d = _parse_iso_date(min(btc_closes.keys()))
    end_d = _parse_iso_date(max_hl_date)
    full_dates: List[str] = []
    cur = start_d
    while cur <= end_d:
        ds = cur.isoformat()
        if ds in btc_closes:
            full_dates.append(ds)
        cur += timedelta(days=1)

    return CryptoCompoundPanel(
        dates=tuple(full_dates),
        coins=tuple(sorted(kept_coins)),
        hl_ohlc=hl_ohlc,
        hl_funding=hl_funding,
        binance_funding=bn_funding,
        binance_closes=bn_closes,
        btc_closes=btc_closes,
        hl_hourly_peak_abs=hl_peak_abs,
        hl_cap_pin_accelerating=hl_cap_pin,
    )


def load_local_xyz_weekend_panel(data_dir: Optional[Path] = None) -> XyzWeekendPanel:
    """Load real local `data/hl/xyz/` daily, 4h, and hourly-funding parquets in pure Decimal (read-only)."""
    import pandas as pd

    root = resolve_local_data_dir(data_dir)
    xyz_root = root / "hl" / "xyz"
    univ_path = xyz_root / "universe.json"
    if not univ_path.is_file():
        raise FileNotFoundError(f"Missing {univ_path}")

    listed = json.loads(univ_path.read_text(encoding="utf-8"))
    daily_close: Dict[str, Dict[str, Decimal]] = {}
    daily_usd: Dict[str, Dict[str, Decimal]] = {}
    h4_close: Dict[str, Dict[int, Decimal]] = {}
    hourly_fund: Dict[str, Dict[int, Decimal]] = {}
    growth_mode: Dict[str, bool] = {}
    all_markets: List[str] = []
    xyz_markets: List[str] = []
    all_d1_dates: set[str] = set()

    for dex in ("xyz", "io", "para"):
        for u in listed.get(dex, []):
            c = str(u["name"])
            growth_mode[c] = u.get("growthMode") == "enabled"
            fname = f"{c.replace(':', '_')}.parquet"

            p_d1 = xyz_root / "d1" / fname
            if p_d1.is_file():
                try:
                    df = pd.read_parquet(p_d1)
                except Exception:
                    df = None
                if df is not None and {"c", "v"}.issubset(df.columns) and len(df) > 0:
                    idx = pd.to_datetime(df.index)
                    if getattr(idx, "tz", None) is not None:
                        idx = idx.tz_convert("UTC").tz_localize(None)
                    df = df.copy()
                    df.index = idx.floor("D")
                    df = df[~df.index.duplicated(keep="last")].sort_index()
                    dc: Dict[str, Decimal] = {}
                    dq: Dict[str, Decimal] = {}
                    for ts, row in df.iterrows():
                        cv, vv = float(row["c"]), float(row["v"])
                        if math.isfinite(cv) and math.isfinite(vv) and cv > 0 and vv >= 0:
                            ds = ts.strftime("%Y-%m-%d")
                            dc[ds] = _decimal_from_parquet_scalar(cv, f"xyz_d1_c[{c}][{ds}]")
                            dq[ds] = _decimal_from_parquet_scalar(cv * vv, f"xyz_d1_q[{c}][{ds}]")
                    if dc:
                        daily_close[c] = dc
                        daily_usd[c] = dq
                        all_d1_dates.update(dc.keys())
                        all_markets.append(c)

            if c.startswith("xyz:"):
                p_h4 = xyz_root / "h4" / fname
                if p_h4.is_file():
                    try:
                        df4 = pd.read_parquet(p_h4)
                    except Exception:
                        df4 = None
                    if df4 is not None and "c" in df4.columns and len(df4) > 0:
                        idx4 = pd.to_datetime(df4.index)
                        if getattr(idx4, "tz", None) is not None:
                            idx4 = idx4.tz_convert("UTC").tz_localize(None)
                        s4 = df4["c"].copy()
                        s4.index = idx4
                        s4 = s4[~s4.index.duplicated(keep="last")].sort_index()
                        c4: Dict[int, Decimal] = {}
                        ts_ms_list = [int(ns // 1_000_000) for ns in s4.index.asi8.tolist()]
                        for ts_ms, val in zip(ts_ms_list, s4.tolist()):
                            if pd.notna(val) and math.isfinite(float(val)) and float(val) > 0:
                                c4[ts_ms] = _decimal_from_parquet_scalar(float(val), f"xyz_h4[{c}]")
                        if c4:
                            h4_close[c] = c4
                            xyz_markets.append(c)

                p_f = xyz_root / "funding" / fname
                if p_f.is_file():
                    try:
                        dff = pd.read_parquet(p_f)
                    except Exception:
                        dff = None
                    if dff is not None and "rate" in dff.columns and len(dff) > 0:
                        idxf = pd.to_datetime(dff.index)
                        if getattr(idxf, "tz", None) is not None:
                            idxf = idxf.tz_convert("UTC").tz_localize(None)
                        sf = dff["rate"].copy()
                        sf.index = idxf.floor("h")
                        sf = sf[~sf.index.duplicated(keep="last")].sort_index()
                        cf: Dict[int, Decimal] = {}
                        ts_ms_list = [int(ns // 1_000_000) for ns in sf.index.asi8.tolist()]
                        for ts_ms, val in zip(ts_ms_list, sf.tolist()):
                            if pd.notna(val) and math.isfinite(float(val)):
                                cf[ts_ms] = _decimal_from_parquet_scalar(float(val), f"xyz_f[{c}]")
                        if cf:
                            hourly_fund[c] = cf

    return XyzWeekendPanel(
        daily_dates=tuple(sorted(all_d1_dates)),
        all_markets=tuple(sorted(set(all_markets))),
        xyz_markets=tuple(sorted(set(xyz_markets))),
        daily_close=daily_close,
        daily_usd_vol=daily_usd,
        h4_close=h4_close,
        hourly_funding=hourly_fund,
        growth_mode=growth_mode,
    )


def _format_text_report(rep: Dict[str, Any]) -> str:
    s1 = rep["study_1_fused_crypto_sleeve"]
    s2 = rep["study_2_filtered_weekend_fade"]
    s3 = rep["study_3_master_fund_ab"]
    lines = [
        f"=== APEX Wave 28-C: Master Fund Compound Strategy Fusion & A/B ({rep['schema']}) ===",
        f"Mode: {rep['execution_mode']} | LIVE_ORDER_CAPABLE={rep['live_order_capable']} | DSR Trials={rep['registry_trials']}",
        f"Splits: Dev {rep['splits']['dev_start']}..{rep['splits']['dev_end']} ({rep['splits']['dev_days']}d) | "
        f"OOS {rep['splits']['oos_start']}..{rep['splits']['oos_end']} ({rep['splits']['oos_days']}d)",
        "",
        "--- STUDY 1: Fused Carry x Regime Throttle x H7 Basis Sleeve (Full / OOS) ---",
    ]
    for arm_name in (
        "LEGACY_HL_CARRY_DD25_STOP10_1X",
        "ABLATION_BN_CARRY_LEGACY_RISK_1X",
        "ABLATION_BN_CARRY_ATR4X_REGIME_1X",
        "ABLATION_H7_BASIS_SOLO_1X",
        "UPGRADED_FUSED_CARRY_REGIME_H7_1X",
        "UPGRADED_FUSED_CARRY_REGIME_H7_2X",
        "UPGRADED_FUSED_CARRY_REGIME_H7_1D_LATE_1X",
    ):
        a = s1["arms"][arm_name]
        f, o = a["full"], a["oos"]
        lines.append(
            f"  {arm_name:<42} | Full SR={f['sharpe']} Calmar={f['calmar']} DD={f['max_dd_pct']}% Stops={f['stop_fires']} "
            f"| OOS SR={o['sharpe']} DD={o['max_dd_pct']}%"
        )
    p1 = s1["paired_delta_upgraded_minus_legacy"]
    lines.append(
        f"  Paired Delta (1x Full): {p1['full_1x']['paired_spread_ann_bps']} bp/yr, t={p1['full_1x']['paired_t_stat']} "
        f"| OOS t={p1['oos_1x']['paired_t_stat']} | Stop Cut={p1['stop_fires_reduction_pct']}% | Verdict={s1['verdict']} ({s1['bars_passed']}/{s1['bars_total']})"
    )
    lines += ["", "--- STUDY 2: Filtered Weekend Fade Overlay (`xyz:` 4h bars) ---"]
    for bk in ("UNFILTERED_WEEKEND_FADE_1X", "FILTERED_WEEKEND_FADE_1X", "FILTERED_WEEKEND_FADE_2X", "FILTERED_WEEKEND_FADE_STD_FEE"):
        b = s2["books"][bk]
        f, o = b["full"], b["oos"]
        lines.append(
            f"  {bk:<32} | Full SR={f['sharpe']} Calmar={f['calmar']} DD={f['max_dd_pct']}% Worst={f['worst_weekend_pct']}% "
            f"Wknds={f['traded_weekends']}/{f['weekends']} | OOS SR={o['sharpe']}"
        )
    lines.append(f"  Study 2 Verdict={s2['verdict']} ({s2['bars_passed']}/{s2['bars_total']})")
    lines += ["", "--- STUDY 3: Legacy APEX Stack vs Upgraded Master Fund Meta-Portfolio (75% Crypto / 25% Fade) ---"]
    for label, blk in (
        ("LEGACY_APEX_STACK", s3["legacy_stack"]),
        ("UPGRADED_MASTER_FUND", s3["upgraded_master_fund"]),
        ("DIAG_UPGRADED_CRYPTO_UNF_FADE", s3["upgraded_crypto_unfiltered_fade_diagnostic"]),
    ):
        f1, o1, f2, o2 = blk["full_1x"], blk["oos_1x"], blk["full_2x"], blk["oos_2x"]
        lines.append(
            f"  {label:<30} | Full1x SR={f1['sharpe']} Cal={f1['calmar']} DD={f1['max_dd_pct']}% DSR={f1['dsr']} "
            f"| OOS1x SR={o1['sharpe']} DD={o1['max_dd_pct']}% | Full2x SR={f2['sharpe']} | OOS2x SR={o2['sharpe']}"
        )
    pd3 = s3["paired_ab_delta"]
    v3 = s3["verdicts"]
    lines += [
        f"  Paired A/B Full1x: dSR={pd3['full_1x']['sharpe_delta']} Spread={pd3['full_1x']['paired_spread_ann_bps']} bp/yr t={pd3['full_1x']['paired_t_stat']} | "
        f"OOS1x dSR={pd3['oos_1x']['sharpe_delta']} t={pd3['oos_1x']['paired_t_stat']}",
        f"  CSCV PBO (8 configs): Full={s3['cscv_pbo']['full_1x']['pbo']} (n={s3['cscv_pbo']['full_1x']['n_combinations']}) | "
        f"OOS={s3['cscv_pbo']['oos_1x']['pbo']}",
        f"  Causality prefix_sha256: all_ok={rep['causality_proofs']['all_causal_invariant']}",
        f"  Overall Meta Verdict: {v3['overall_verdict']} ({v3['bars_passed']}/{v3['bars_total']} bars) | ab_superiority_confirmed={v3['ab_superiority_confirmed']}",
        f"  snapshot_sha256: {rep['snapshot_sha256']}",
    ]
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Wave 28-C Master Fund Compound Strategy Fusion & A/B Study")
    ap.add_argument("--run-local-data", action="store_true", help="Run real local data/ A/B study")
    ap.add_argument("--data-dir", type=Path, default=None, help="Path to local data/ directory")
    ap.add_argument("--json", action="store_true", help="Emit canonical JSON report")
    args = ap.parse_args(argv)

    if not args.run_local_data:
        ap.print_help()
        return 0

    crypto_panel = load_local_crypto_compound_panel(args.data_dir)
    xyz_panel = load_local_xyz_weekend_panel(args.data_dir)
    report = build_master_fund_ab_report(crypto_panel, xyz_panel)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(_format_text_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
