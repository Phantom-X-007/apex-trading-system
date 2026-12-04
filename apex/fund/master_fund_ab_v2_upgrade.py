"""APEX Wave 52-6 (Pure Lane A): Master Fund A/B v2 Institutional Upgrade Lab.

Addresses ``MASTER FUND AB VERIFIED: AB SUPERIORITY CONFIRMED BUT BARS FAILED``
honestly, causally, and with exact ``decimal.Decimal`` accounting.

Compares on the exact same market bars and dates:
  - **Baseline A (Taker-Heavy / Unnetted / Unfiltered):**
      Standard Hyperliquid taker execution (``4.5 bp/side`` fee + ``2.0 bp/side``
      slippage = ``13.0 bp`` round-trip per ``docs/GROUND_TRUTH.md`` §1.1),
      zero Center Book internal crossing, zero crisis drawdown/vol governor,
      legacy crypto-concentrated unnetted allocation.
  - **Upgraded B (Institutional Full-Stack):**
      1. **Maker-ALO entry execution:** ``1.5 bp/side`` HL base maker fee with
         conservative ``0.60x`` adverse-selection fill haircut (``60%`` passive
         ALO fill at ``1.5 bp/side`` + ``40%`` adverse-selection/fallback taker
         drag at ``6.5 bp/side`` = ``3.50 bp/side`` / ``7.00 bp RT`` blended on
         non-urgent external flows; risk reductions execute ``100%`` immediately
         at taker ``6.50 bp/side`` and are NEVER blocked or delayed).
      2. **P13 Center Book internal crossing:** Nets opposing pod intents across
         pillars on overlapping assets at ``0 bp`` internal transfer cost with
         exact ``Decimal`` conservation
         (``gross_turnover == external_turnover + 2 * internal_crossed_one_side``,
         residual strictly ``0.00000000``).
      3. **P13 Causal BOCPD / Conformal drawdown & volatility targeting:**
         Strictly online Adams-MacKay NIG Bayesian Changepoint Detection +
         Gibbs-Candes Adaptive Conformal Inference + 20d realized vol targeting
         + smooth drawdown governor using ONLY observations at bars ``<= t``.
      4. **Diversified 5-pillar causal inverse-vol risk-parity allocation:**
         Uncorrelated pillars ``P01`` Core Perps, ``P03`` Funding/Basis,
         ``P06`` HIP-3/Gold/Macro, ``P05`` Events, and ``P14`` HL Maker Residual
         Stat-Arb.

Quant Honesty & Constitutional Mandates:
  - Pure signal/allocation/simulation math is completely separated from I/O.
  - Proves causal lookahead-shuffling ``prefix_sha256`` bit-for-bit invariance
    plus a deliberate leaky negative control that MUST fail invariance.
  - Evaluates exact ``Decimal`` purged walk-forward + firm-wide Deflated Sharpe
    Ratio importing ``REGISTRY_TRIALS`` (``N = 320``) from ``apex.trials``,
    CSCV PBO across 8 pre-registered structural portfolio configurations,
    Sharpe, CAGR, MaxDD, Calmar, paired t-stat, and exact net fee-bps saved.
  - Tags ``data_origin`` honestly (``REAL_LOCAL_LAKE`` vs
    ``OFFLINE_SYNTHETIC_FIXTURE``), NEVER fakes a passing verdict, reports exact
    ``bars_passed: bool``, ``failed_bars: [...]``, ``before_vs_after_delta``,
    and dual-sealed ``snapshot_sha256 == content_sha256`` with zero raw Python
    floats anywhere in the serialized output.
  - ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``
    (``live_order_capable = False``), zero ``apex.live`` imports, zero network
    I/O, zero private keys, refuses writing inside ``state/mainnet/`` or
    ``state/testnet/``.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import itertools
import json
import math
import os
import random
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import (
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    ROUND_HALF_EVEN,
    localcontext,
)
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from apex.fsutil import replace_retry
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional safety flags & schema constants
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
VIEWER_SAFE: bool = True
SCHEMA: str = "apex.master_fund_ab_v2.v1"
WAVE: str = "52-6"

ORIGIN_REAL_LOCAL_LAKE: str = "REAL_LOCAL_LAKE"
ORIGIN_OFFLINE_SYNTHETIC: str = "OFFLINE_SYNTHETIC_FIXTURE"
VALID_DATA_ORIGINS: frozenset[str] = frozenset({
    ORIGIN_REAL_LOCAL_LAKE,
    ORIGIN_OFFLINE_SYNTHETIC,
})

DEFAULT_AS_OF_MS: int = 1_796_200_000_000  # 2026-12-02T08:26:40Z deterministic offline default
MAX_EPOCH_MS: int = 253_402_300_799_999

# Pillar identifiers
PILLAR_P01: str = "P01_CORE_PERPS"
PILLAR_P03: str = "P03_FUNDING_BASIS"
PILLAR_P06: str = "P06_HIP3_GOLD_MACRO"
PILLAR_P05: str = "P05_EVENTS"
PILLAR_P14: str = "P14_HL_MAKER_RESIDUAL"
PILLAR_ORDER: Tuple[str, ...] = (
    PILLAR_P01,
    PILLAR_P03,
    PILLAR_P06,
    PILLAR_P05,
    PILLAR_P14,
)

# ---------------------------------------------------------------------------
# Exact Decimal arithmetic context & constants
# ---------------------------------------------------------------------------
_CALC_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_BOCPD_CTX = Context(
    prec=24,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

D = Decimal
ZERO = D("0")
ONE = D("1")
TWO = D("2")
HALF = D("0.5")
HUNDRED = D("100")
TEN_THOUSAND = D("10000")
Q2 = D("0.01")
Q4 = D("0.0001")
Q6 = D("0.000001")
Q8 = D("0.00000001")
_MAX_ABS = D("1e18")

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

# Execution cost parameters (docs/GROUND_TRUTH.md §1.1)
HL_TAKER_FEE_BP = D("4.5")
HL_TAKER_SLIP_BP = D("2.0")
HL_TAKER_ONE_WAY_BP = HL_TAKER_FEE_BP + HL_TAKER_SLIP_BP  # 6.5 bp/side = 13.0 bp RT
HL_TAKER_RT_BP = TWO * HL_TAKER_ONE_WAY_BP                # 13.0 bp RT

HL_MAKER_ALO_FEE_BP = D("1.5")                            # 1.5 bp/side HL base maker
MAKER_ALO_FILL_HAIRCUT = D("0.60")                        # conservative 0.60x passive fill capture
# Blended maker-ALO one-way cost: 60% passive fill at 1.5 bp + 40% adverse-sel/taker fallback at 6.5 bp = 3.50 bp/side (7.00 bp RT)
HL_MAKER_BLENDED_ONE_WAY_BP = (
    MAKER_ALO_FILL_HAIRCUT * HL_MAKER_ALO_FEE_BP
    + (ONE - MAKER_ALO_FILL_HAIRCUT) * HL_TAKER_ONE_WAY_BP
)
HL_MAKER_BLENDED_RT_BP = TWO * HL_MAKER_BLENDED_ONE_WAY_BP  # 7.00 bp RT
EVENT_SHORT_BORROW_BP_PER_DAY = D("2.0")                    # 2 bp/day financing on P05 event shorts

# Pre-registered institutional promotion bars (unsoftened; docs/GROUND_TRUTH.md §5 & master_fund_compound_study)
BAR_DEV_SHARPE_MIN = D("0.75")
BAR_OOS_SHARPE_MIN = D("0.50")
BAR_PAIRED_T_MIN = D("2.00")
BAR_MAX_DD_PCT_MAX = D("25.00")
BAR_CSCV_PBO_MAX = D("0.50")
BAR_DSR_MIN = D("0.90")

# Purged walk-forward configuration
WF_IS_FRACTION_NUM: int = 6
WF_IS_FRACTION_DEN: int = 10
WF_EMBARGO_DAYS: int = 5
WF_NUM_FOLDS: int = 5

# P13 Risk Spine parameters (fixed a priori, never fitted)
TARGET_ANN_VOL = D("0.10")
VOL_LOOKBACK_DAYS: int = 20
RP_VOL_LOOKBACK_DAYS: int = 60
RP_MIN_OBS: int = 20
RP_WEIGHT_FLOOR = D("0.05")
RP_WEIGHT_CAP = D("0.40")
GOVERNOR_MIN_MULT = D("0.15")
GOVERNOR_MAX_MULT = D("1.40")
DD_TAPER_START = D("0.04")
DD_TAPER_FULL = D("0.14")
DD_MULT_FLOOR = D("0.20")
BOCPD_HAZARD = D("0.04")
BOCPD_MAX_RUN_LENGTH: int = 20
GOVERNOR_REBALANCE_DEADBAND = D("0.08")
GOVERNOR_CRISIS_CUT_STEP = D("0.05")
CONFORMAL_TARGET_ALPHA = D("0.10")
CONFORMAL_GAMMA = D("0.05")
CONFORMAL_WINDOW: int = 30

# Local data safety & universe boundaries
FORBIDDEN_PATH_PARTS: frozenset[str] = frozenset({
    "m1_oos",
    "y2026",
    "y2026_ext",
    "mainnet",
    "testnet",
    ".git",
})
REAL_WINDOW_START: str = "2024-02-01"
# W62 F6: refusing the y2026 folder by name was not enough - hl/d1 read through 2026-09-30 covers the HL holdout (2025-07-01..2026-09-30)
# and Binance funding covers the 858-perp holdout (2025-01-01..2026-09-30). The real window now ends the day before the first sealed
# window of hl/d1 (apex.holdout_guard.SEALED_WINDOWS), and every loaded series is clipped to development and asserted clean.
REAL_WINDOW_END: str = "2025-06-30"
HOLDOUT_GUARD_PURPOSE: str = "master_fund_ab_v2_upgrade"
PREFERRED_CRYPTO_COINS: Tuple[str, ...] = (
    "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK",
    "ADA", "SUI", "AAVE", "ARB", "OP", "NEAR", "UNI", "LTC",
)
PREFERRED_MACRO_ASSETS: Tuple[str, ...] = (
    "GLD", "SLV", "SPY", "QQQ", "TLT", "USO", "UUP", "IEF",
)

# Viewer-safety patterns
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'`\\)\]}]+""", re.IGNORECASE)
_EVM_HEX_RE = re.compile(r"\b0x(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{40})\b")
_PEM_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_KEY_RE = re.compile(
    r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)"
)
_WIN_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+""")
_UNC_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+""")


class MasterFundABv2Error(ValueError):
    """Fail-closed validation, causality, or accounting error."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


# ---------------------------------------------------------------------------
# Pure numeric, serialization & viewer-safety helpers
# ---------------------------------------------------------------------------
def _require_decimal(
    value: Any,
    name: str,
    *,
    allow_negative: bool = True,
    allow_zero: bool = True,
) -> Decimal:
    """Strictly parse exact Decimal/int/numeric-str; reject raw float, bool, NaN, Inf."""
    if isinstance(value, bool) or value is None:
        raise MasterFundABv2Error("INVALID_DECIMAL_TYPE", f"{name} cannot be bool/None")
    if isinstance(value, float):
        raise MasterFundABv2Error("RAW_FLOAT_REJECTED", f"{name} received raw float ({value!r})")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = D(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise MasterFundABv2Error("EMPTY_DECIMAL", f"{name} is empty")
        try:
            dec = D(text)
        except InvalidOperation as exc:
            raise MasterFundABv2Error("INVALID_DECIMAL_STR", f"{name}={value!r}") from exc
    else:
        raise MasterFundABv2Error("UNSUPPORTED_TYPE", f"{name} unsupported type {type(value).__name__}")
    if not dec.is_finite() or abs(dec) > _MAX_ABS:
        raise MasterFundABv2Error("NON_FINITE_OR_OUT_OF_RANGE", f"{name}={dec!r}")
    if not allow_negative and dec < ZERO:
        raise MasterFundABv2Error("NEGATIVE_DISALLOWED", f"{name}={dec}")
    if not allow_zero and dec == ZERO:
        raise MasterFundABv2Error("ZERO_DISALLOWED", f"{name}=0")
    return dec


def _dec_from_boundary_scalar(value: Any, name: str) -> Decimal:
    """Convert raw numeric scalar strictly at the disk-parquet loader boundary to clean Decimal."""
    if isinstance(value, bool) or value is None:
        raise MasterFundABv2Error("INVALID_BOUNDARY_SCALAR", f"{name} is bool/None")
    if isinstance(value, Decimal):
        return _require_decimal(value, name)
    if isinstance(value, (int, float)):
        fval = float(value)
        if not math.isfinite(fval):
            raise MasterFundABv2Error("NON_FINITE_BOUNDARY_SCALAR", f"{name} is non-finite")
        text = f"{fval:.10f}".rstrip("0").rstrip(".")
        return D(text if text and text != "-0" else "0")
    raise MasterFundABv2Error("INVALID_BOUNDARY_TYPE", f"{name} type={type(value).__name__}")


def _q(val: Decimal, quantum: Decimal = Q4) -> Decimal:
    with localcontext(_CALC_CTX):
        out = val.quantize(quantum, rounding=ROUND_HALF_EVEN)
        return ZERO.quantize(quantum) if out == ZERO else out


def _ds(val: Decimal, quantum: Decimal = Q4) -> str:
    if not val.is_finite():
        raise MasterFundABv2Error("NON_FINITE_EXPORT", "refusing non-finite Decimal export")
    return format(_q(val, quantum), "f")


def _clamp(val: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


def _contains_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_contains_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_raw_float(v) for v in obj)
    return False


def _assert_viewer_safe(obj: Any, path: str = "root") -> None:
    if isinstance(obj, float):
        raise MasterFundABv2Error("RAW_FLOAT_IN_PAYLOAD", f"raw float found at {path}")
    if isinstance(obj, str):
        for pat, tag in (
            (_URL_RE, "url"),
            (_EVM_HEX_RE, "evm_hex"),
            (_PEM_RE, "pem_key"),
            (_BEARER_RE, "bearer_token"),
            (_API_KEY_RE, "api_token"),
            (_WIN_PATH_RE, "win_path"),
            (_UNC_PATH_RE, "unc_path"),
            (_UNIX_PATH_RE, "unix_path"),
        ):
            if pat.search(obj):
                raise MasterFundABv2Error("VIEWER_SAFETY_VIOLATION", f"{tag} detected at {path}")
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            ks = str(k)
            if any(bad in ks.lower() for bad in ("private_key", "secret_key", "mnemonic", "seed_phrase")):
                raise MasterFundABv2Error("VIEWER_SAFETY_VIOLATION", f"forbidden key {ks} at {path}")
            _assert_viewer_safe(v, f"{path}.{ks}")
    elif isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            _assert_viewer_safe(item, f"{path}[{i}]")


def canonical_json(obj: Any) -> str:
    def _enc(x: Any) -> Any:
        if isinstance(x, float):
            raise MasterFundABv2Error("RAW_FLOAT_SERIALIZATION", "raw float disallowed in canonical JSON")
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise MasterFundABv2Error("NON_FINITE_JSON", "non-finite Decimal")
            return str(x)
        if isinstance(x, Mapping):
            return {str(k): _enc(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
        if isinstance(x, (list, tuple)):
            return [_enc(v) for v in x]
        return x

    return json.dumps(_enc(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def compute_ab_v2_sha256(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k not in ("snapshot_sha256", "content_sha256")}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _iso_utc_from_ms(epoch_ms: int) -> str:
    if isinstance(epoch_ms, bool) or not isinstance(epoch_ms, int) or epoch_ms < 0 or epoch_ms > MAX_EPOCH_MS:
        raise MasterFundABv2Error("INVALID_EPOCH_MS", f"epoch_ms out of bounds: {epoch_ms!r}")
    return datetime.fromtimestamp(epoch_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Pure exact-Decimal statistical & normal-distribution math (50-digit context)
# ---------------------------------------------------------------------------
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


def _dec_mean(vals: Sequence[Decimal]) -> Decimal:
    if not vals:
        return ZERO
    with localcontext(_CALC_CTX):
        return sum(vals, ZERO) / D(len(vals))


def _dec_std(vals: Sequence[Decimal]) -> Decimal:
    n = len(vals)
    if n < 2:
        return ZERO
    with localcontext(_CALC_CTX):
        m = sum(vals, ZERO) / D(n)
        var = sum(((v - m) * (v - m) for v in vals), ZERO) / D(n - 1)
        return var.sqrt() if var > ZERO else ZERO


def _dec_corr(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal:
    n = len(xs)
    if n < 5 or n != len(ys):
        return ZERO
    with localcontext(_CALC_CTX):
        mx = sum(xs, ZERO) / D(n)
        my = sum(ys, ZERO) / D(n)
        sxx = sum(((x - mx) * (x - mx) for x in xs), ZERO)
        syy = sum(((y - my) * (y - my) for y in ys), ZERO)
        if sxx <= ZERO or syy <= ZERO:
            return ZERO
        sxy = sum(((x - mx) * (y - my) for x, y in zip(xs, ys)), ZERO)
        return _clamp(sxy / (sxx * syy).sqrt(), -ONE, ONE)


def _dec_quantile(vals: Sequence[Decimal], q: Decimal) -> Decimal:
    if not vals:
        return ZERO
    s = sorted(vals)
    if len(s) == 1:
        return s[0]
    with localcontext(_CALC_CTX):
        qc = _clamp(q, ZERO, ONE)
        idx_dec = qc * D(len(s) - 1)
        lo = int(idx_dec)
        hi = min(len(s) - 1, lo + 1)
        frac = idx_dec - D(lo)
        return s[lo] * (ONE - frac) + s[hi] * frac


def compute_return_metrics_decimal(
    ordered_dates: Sequence[str],
    daily_returns: Mapping[str, Decimal],
    *,
    n_trials: int = REGISTRY_TRIALS,
    fee_drag_by_date: Optional[Mapping[str, Decimal]] = None,
) -> Dict[str, Any]:
    """Compute exact Decimal return, Sharpe, CAGR, MaxDD, Calmar, PSR, and firm-trial DSR."""
    rets: List[Decimal] = []
    fees: List[Decimal] = []
    for d in ordered_dates:
        if d in daily_returns:
            rets.append(_require_decimal(daily_returns[d], f"ret[{d}]"))
            if fee_drag_by_date is not None:
                fees.append(_require_decimal(fee_drag_by_date.get(d, ZERO), f"fee[{d}]", allow_negative=False))
    n = len(rets)
    total_fee_bps = sum(fees, ZERO) * TEN_THOUSAND if fees else ZERO
    ann_fee_bps = (total_fee_bps * DAY_COUNT_365 / D(n)) if (n > 0 and fees) else ZERO

    if n < 2:
        return {
            "days": n,
            "start_date": ordered_dates[0] if ordered_dates else None,
            "end_date": ordered_dates[-1] if ordered_dates else None,
            "final_equity": "1.000000",
            "total_return_pct": "0.00",
            "cagr_pct": "0.00",
            "ann_vol_pct": "0.00",
            "sharpe": "0.0000",
            "calmar": "0.0000",
            "max_dd_pct": "0.00",
            "worst_day_pct": "0.00",
            "t_stat": "0.0000",
            "psr": "0.0000",
            "dsr": "0.0000",
            "sr_star_ann": "0.0000",
            "fee_drag_bps": _ds(total_fee_bps, Q2),
            "fee_drag_ann_bps": _ds(ann_fee_bps, Q2),
            "registry_trials": int(n_trials),
        }

    with localcontext(_CALC_CTX):
        eq = ONE
        peak = ONE
        max_dd = ZERO
        worst_day = ZERO
        for r in rets:
            if r < worst_day:
                worst_day = r
            eq = max(D("1e-12"), eq * (ONE + r))
            if eq > peak:
                peak = eq
            dd = ONE - eq / peak
            if dd > max_dd:
                max_dd = dd

        n_dec = D(n)
        mean_r = sum(rets, ZERO) / n_dec
        var_r = sum(((r - mean_r) * (r - mean_r) for r in rets), ZERO) / D(n - 1)
        std_r = var_r.sqrt() if var_r > ZERO else ZERO
        ann_vol = std_r * SQRT_365
        sr_daily = (mean_r / std_r) if std_r > ZERO else ZERO
        sr_ann = sr_daily * SQRT_365
        t_stat = (mean_r / (std_r / n_dec.sqrt())) if std_r > ZERO else ZERO

        years = n_dec / DAY_COUNT_365
        cagr = ((eq.ln() / years).exp() - ONE) if (eq > ZERO and years > ZERO) else -ONE
        calmar = (cagr / max_dd) if max_dd > ZERO else ZERO

        psr = ZERO
        dsr = ZERO
        sr_star_ann = ZERO
        if n >= 10 and std_r > ZERO:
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
                sr_star_daily = FIRM_VAR_SR_DAILY.sqrt() * ((ONE - _EULER_GAMMA) * z1 + _EULER_GAMMA * z2)
                sr_star_ann = sr_star_daily * SQRT_365
                dsr = _dec_norm_cdf((sr_daily - sr_star_daily) * sqrt_n1 / denom)

        return {
            "days": n,
            "start_date": ordered_dates[0],
            "end_date": ordered_dates[-1],
            "final_equity": _ds(eq, Q6),
            "total_return_pct": _ds((eq - ONE) * HUNDRED, Q2),
            "cagr_pct": _ds(cagr * HUNDRED, Q2),
            "ann_vol_pct": _ds(ann_vol * HUNDRED, Q2),
            "sharpe": _ds(sr_ann, Q4),
            "calmar": _ds(calmar, Q4),
            "max_dd_pct": _ds(max_dd * HUNDRED, Q2),
            "worst_day_pct": _ds(worst_day * HUNDRED, Q2),
            "t_stat": _ds(t_stat, Q4),
            "psr": _ds(psr, Q4),
            "dsr": _ds(dsr, Q4),
            "sr_star_ann": _ds(sr_star_ann, Q4),
            "fee_drag_bps": _ds(total_fee_bps, Q2),
            "fee_drag_ann_bps": _ds(ann_fee_bps, Q2),
            "registry_trials": int(n_trials),
        }


def compute_paired_delta_decimal(
    ordered_dates: Sequence[str],
    upgraded_returns: Mapping[str, Decimal],
    baseline_returns: Mapping[str, Decimal],
) -> Dict[str, Any]:
    """Exact Decimal paired return spread statistics (Upgraded B minus Baseline A)."""
    diffs: List[Decimal] = []
    for d in ordered_dates:
        if d in upgraded_returns and d in baseline_returns:
            diffs.append(
                _require_decimal(upgraded_returns[d], f"up[{d}]")
                - _require_decimal(baseline_returns[d], f"base[{d}]")
            )
    n = len(diffs)
    if n < 2:
        return {
            "paired_days": n,
            "paired_spread_ann_bps": "0.00",
            "paired_spread_sharpe": "0.0000",
            "paired_t_stat": "0.0000",
            "win_rate_pct": "0.00",
        }
    with localcontext(_CALC_CTX):
        n_dec = D(n)
        mean_d = sum(diffs, ZERO) / n_dec
        var_d = sum(((x - mean_d) ** 2 for x in diffs), ZERO) / D(n - 1)
        sd_d = var_d.sqrt() if var_d > ZERO else ZERO
        t_stat = (mean_d / (sd_d / n_dec.sqrt())) if sd_d > ZERO else ZERO
        sp_sr = (mean_d / sd_d) * SQRT_365 if sd_d > ZERO else ZERO
        ann_bps = mean_d * DAY_COUNT_365 * TEN_THOUSAND
        wins = sum(1 for x in diffs if x > ZERO)
        return {
            "paired_days": n,
            "paired_spread_ann_bps": _ds(ann_bps, Q2),
            "paired_spread_sharpe": _ds(sp_sr, Q4),
            "paired_t_stat": _ds(t_stat, Q4),
            "win_rate_pct": _ds(D(wins) / n_dec * HUNDRED, Q2),
        }


def compute_cscv_pbo_decimal(
    ordered_dates: Sequence[str],
    config_return_series: Mapping[str, Mapping[str, Decimal]],
    *,
    max_splits: int = 8,
) -> Dict[str, Any]:
    """Exact Decimal CSCV Probability of Backtest Overfitting (Bailey et al. 2015)."""
    names = sorted(config_return_series.keys())
    n_cfg = len(names)
    t_len = len(ordered_dates)
    if n_cfg < 2 or t_len < 16:
        return {
            "pbo": "1.0000",
            "lambda_median": "0.0000",
            "p_oos_loss": "1.0000",
            "n_splits": 0,
            "n_combinations": 0,
            "n_configs": n_cfg,
            "config_names": names,
        }

    s_splits = min(max_splits - (max_splits % 2), t_len // 4)
    s_splits -= s_splits % 2
    if s_splits < 4:
        s_splits = 4

    q_len, rem = divmod(t_len, s_splits)
    blocks: List[Tuple[int, int]] = []
    cur = 0
    for b in range(s_splits):
        sz = q_len + (1 if b < rem else 0)
        blocks.append((cur, cur + sz))
        cur += sz

    block_n: List[int] = [end - start for start, end in blocks]
    block_sum: List[List[Decimal]] = []
    block_sq: List[List[Decimal]] = []
    with localcontext(_CALC_CTX):
        for start, end in blocks:
            b_dates = ordered_dates[start:end]
            s_row: List[Decimal] = []
            q_row: List[Decimal] = []
            for name in names:
                cmap = config_return_series[name]
                acc = ZERO
                acc2 = ZERO
                for d in b_dates:
                    v = _require_decimal(cmap.get(d, ZERO), f"cscv[{name}][{d}]")
                    acc += v
                    acc2 += v * v
                s_row.append(acc)
                q_row.append(acc2)
            block_sum.append(s_row)
            block_sq.append(q_row)

        total_n = sum(block_n)
        total_sum = [sum((block_sum[b][j] for b in range(s_splits)), ZERO) for j in range(n_cfg)]
        total_sq = [sum((block_sq[b][j] for b in range(s_splits)), ZERO) for j in range(n_cfg)]

        half_s = s_splits // 2
        lambdas: List[Decimal] = []
        oos_losses = 0
        eps = D("1e-14")

        for combo in itertools.combinations(range(s_splits), half_s):
            is_n = sum(block_n[b] for b in combo)
            oos_n = total_n - is_n
            if is_n < 2 or oos_n < 2:
                continue
            is_n_d = D(is_n)
            oos_n_d = D(oos_n)
            is_sr: List[Decimal] = []
            oos_sr: List[Decimal] = []
            for j in range(n_cfg):
                s_is = sum((block_sum[b][j] for b in combo), ZERO)
                q_is = sum((block_sq[b][j] for b in combo), ZERO)
                s_oos = total_sum[j] - s_is
                q_oos = total_sq[j] - q_is

                m_is = s_is / is_n_d
                v_is = (q_is - is_n_d * m_is * m_is) / D(is_n - 1)
                sr_i = (m_is / v_is.sqrt()) if v_is > eps else ZERO

                m_oos = s_oos / oos_n_d
                v_oos = (q_oos - oos_n_d * m_oos * m_oos) / D(oos_n - 1)
                sr_o = (m_oos / v_oos.sqrt()) if v_oos > eps else ZERO

                is_sr.append(sr_i)
                oos_sr.append(sr_o)

            best_j = max(range(n_cfg), key=lambda idx: (is_sr[idx], -idx))
            best_oos = oos_sr[best_j]
            if best_oos <= ZERO:
                oos_losses += 1

            # Mid-rank of best_oos across all configs
            less = sum(1 for val in oos_sr if val < best_oos - eps)
            eq_cnt = sum(1 for val in oos_sr if abs(val - best_oos) <= eps)
            rank_1based = D(less) + HALF * D(eq_cnt + 1)
            w_bar = _clamp(rank_1based / D(n_cfg + 1), D("1e-6"), ONE - D("1e-6"))
            logit = (w_bar / (ONE - w_bar)).ln()
            lambdas.append(logit)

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
        overfit_cnt = sum(1 for lam in lambdas if lam <= ZERO)
        pbo = D(overfit_cnt) / D(n_comb)
        p_loss = D(oos_losses) / D(n_comb)
        lam_med = _dec_quantile(lambdas, HALF)
        return {
            "pbo": _ds(pbo, Q4),
            "lambda_median": _ds(lam_med, Q4),
            "p_oos_loss": _ds(p_loss, Q4),
            "n_splits": s_splits,
            "n_combinations": n_comb,
            "n_configs": n_cfg,
            "config_names": names,
        }


# ---------------------------------------------------------------------------
# Pure immutable market panel data structures
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BarOHLC:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal = ZERO


@dataclass(frozen=True)
class MultiPillarMarketPanel:
    """Strictly immutable, pure-Decimal multi-pillar daily market panel."""

    dates: Tuple[str, ...]
    crypto_coins: Tuple[str, ...]
    hl_ohlc: Mapping[str, Mapping[str, BarOHLC]]
    hl_funding: Mapping[str, Mapping[str, Decimal]]
    binance_funding: Mapping[str, Mapping[str, Decimal]]
    macro_assets: Tuple[str, ...]
    macro_closes: Mapping[str, Mapping[str, Decimal]]
    # Strictly causal event notices keyed by coin -> notice_date (<= decision bar t) -> scheduled unlock frac >= 0
    unlock_notices: Mapping[str, Mapping[str, Decimal]]
    data_origin: str
    source_summary: Mapping[str, Any]


# ---------------------------------------------------------------------------
# Pure causal signal generators (Zero I/O, strictly bars <= t)
# ---------------------------------------------------------------------------
def _close_return(series: Mapping[str, Decimal], d_prev: str, d_cur: str) -> Optional[Decimal]:
    p0 = series.get(d_prev)
    p1 = series.get(d_cur)
    if p0 is None or p1 is None or p0 <= ZERO or p1 <= ZERO:
        return None
    with localcontext(_CALC_CTX):
        return (p1 / p0) - ONE


def _trailing_returns(
    dates: Sequence[str],
    t_idx: int,
    series: Mapping[str, Decimal],
    window: int,
) -> List[Decimal]:
    start = max(1, t_idx - window + 1)
    out: List[Decimal] = []
    for k in range(start, t_idx + 1):
        r = _close_return(series, dates[k - 1], dates[k])
        if r is not None:
            out.append(r)
    return out


def _normalize_weights_with_cap(
    raw: Mapping[str, Decimal],
    *,
    per_asset_cap: Decimal,
    gross_cap: Decimal,
    dollar_neutral: bool = False,
) -> Dict[str, Decimal]:
    if not raw:
        return {}
    with localcontext(_CALC_CTX):
        w = {k: v for k, v in raw.items() if v != ZERO}
        if not w:
            return {}
        if dollar_neutral:
            if len(w) < 2:
                return {}
            mean_w = sum(w.values(), ZERO) / D(len(w))
            w = {k: v - mean_w for k, v in w.items()}
        # Apply per-asset cap proportionally if needed
        gross = sum((abs(v) for v in w.values()), ZERO)
        if gross <= ZERO:
            return {}
        scale = min(ONE, gross_cap / gross) if gross > gross_cap else (gross_cap / gross)
        w = {k: _clamp(v * scale, -per_asset_cap, per_asset_cap) for k, v in w.items()}
        if dollar_neutral:
            # Re-center longs and shorts symmetrically to exact 0 net exposure
            longs = {k: v for k, v in w.items() if v > ZERO}
            shorts = {k: -v for k, v in w.items() if v < ZERO}
            sl = sum(longs.values(), ZERO)
            ss = sum(shorts.values(), ZERO)
            if sl <= ZERO or ss <= ZERO:
                return {}
            half_cap = min(gross_cap * HALF, sl, ss)
            out_dn: Dict[str, Decimal] = {}
            for k, v in longs.items():
                out_dn[k] = _q(v * (half_cap / sl), Q6)
            for k, v in shorts.items():
                out_dn[k] = -_q(v * (half_cap / ss), Q6)
            return {k: v for k, v in out_dn.items() if v != ZERO}
        gross2 = sum((abs(v) for v in w.values()), ZERO)
        if gross2 > gross_cap and gross2 > ZERO:
            w = {k: v * (gross_cap / gross2) for k, v in w.items()}
        return {k: _q(v, Q6) for k, v in w.items() if _q(v, Q6) != ZERO}


def compute_p01_core_perps_weights(
    panel: MultiPillarMarketPanel,
    *,
    leaky: bool = False,
) -> Dict[str, Dict[str, Decimal]]:
    """P01 Core Perps: causal multi-horizon (20d/60d) vol-scaled trend across HL core perps."""
    dates = panel.dates
    closes_by_coin = {c: {d: b.close for d, b in panel.hl_ohlc[c].items()} for c in panel.crypto_coins}
    out: Dict[str, Dict[str, Decimal]] = {}
    prev_w: Dict[str, Decimal] = {}

    # Leaky negative control intentionally computes full-sample volatility (future leakage!)
    full_vol_leaky: Dict[str, Decimal] = {}
    if leaky:
        for c in panel.crypto_coins:
            all_r = _trailing_returns(dates, len(dates) - 1, closes_by_coin[c], len(dates))
            full_vol_leaky[c] = max(D("0.005"), _dec_std(all_r))

    sqrt20 = _CALC_CTX.sqrt(D("20"))
    sqrt60 = _CALC_CTX.sqrt(D("60"))

    with localcontext(_CALC_CTX):
        for t, d in enumerate(dates):
            if t < 60:
                out[d] = {}
                continue
            # Rebalance every 3 calendar days to control noise turnover causally
            if prev_w and (t % 3 != 0):
                out[d] = dict(prev_w)
                continue
            raw: Dict[str, Decimal] = {}
            for c in panel.crypto_coins:
                cs = closes_by_coin[c]
                p_now = cs.get(d)
                p_20 = cs.get(dates[t - 20])
                p_60 = cs.get(dates[t - 60])
                if p_now is None or p_20 is None or p_60 is None or p_20 <= ZERO or p_60 <= ZERO:
                    continue
                if leaky:
                    vol = full_vol_leaky[c]
                    # Intentional lookahead peek in leaky control only
                    p_fut = cs.get(dates[min(len(dates) - 1, t + 5)], p_now)
                    r20 = (p_fut / p_20) - ONE
                else:
                    rets20 = _trailing_returns(dates, t, cs, 20)
                    if len(rets20) < 12:
                        continue
                    vol = max(D("0.005"), _dec_std(rets20))
                    r20 = (p_now / p_20) - ONE
                r60 = (p_now / p_60) - ONE
                z20 = r20 / (vol * sqrt20)
                z60 = r60 / (vol * sqrt60)
                score = HALF * z20 + HALF * z60
                if abs(score) >= D("0.35"):
                    sign = ONE if score > ZERO else -ONE
                    raw[c] = sign * min(D("2.0"), abs(score)) / vol
            w = _normalize_weights_with_cap(raw, per_asset_cap=D("0.15"), gross_cap=ONE, dollar_neutral=False)
            prev_w = w
            out[d] = w
    return out


def compute_p03_funding_basis_weights(
    panel: MultiPillarMarketPanel,
) -> Dict[str, Dict[str, Decimal]]:
    """P03 Funding/Basis: causal 7d Binance-ranked funding carry + inverse-vol weighting (Study 1 rule)."""
    dates = panel.dates
    closes_by_coin = {c: {d: b.close for d, b in panel.hl_ohlc[c].items()} for c in panel.crypto_coins}
    out: Dict[str, Dict[str, Decimal]] = {}
    prev_w: Dict[str, Decimal] = {}

    with localcontext(_CALC_CTX):
        for t, d in enumerate(dates):
            if t < 20:
                out[d] = {}
                continue
            # Weekly rebalance on Monday UTC (matching APEX carry schedule)
            d_obj = date.fromisoformat(d)
            if prev_w and d_obj.weekday() != 0:
                out[d] = dict(prev_w)
                continue
            scores: Dict[str, Decimal] = {}
            inv_vols: Dict[str, Decimal] = {}
            for c in panel.crypto_coins:
                if d not in closes_by_coin.get(c, {}):
                    continue
                rets20 = _trailing_returns(dates, t, closes_by_coin[c], 20)
                if len(rets20) < 12:
                    continue
                vol20 = max(D("0.005"), _dec_std(rets20))
                hf_map = panel.hl_funding.get(c, {})
                bf_map = panel.binance_funding.get(c, {})
                bf_vals = [bf_map[dates[k]] for k in range(t - 6, t + 1) if dates[k] in bf_map]
                hf_vals = [hf_map[dates[k]] for k in range(t - 6, t + 1) if dates[k] in hf_map]
                if len(bf_vals) >= 4:
                    rank_f = _dec_mean(bf_vals)
                elif len(hf_vals) >= 4:
                    rank_f = _dec_mean(hf_vals)
                else:
                    continue
                # Short top positive funding (earn carry), long lowest funding; inverse-vol sized
                scores[c] = -rank_f
                inv_vols[c] = ONE / vol20
            if len(scores) < 4:
                out[d] = dict(prev_w)
                continue
            ranked = sorted(scores.items(), key=lambda kv: (kv[1], kv[0]))
            k_side = max(2, len(ranked) // 3)
            raw: Dict[str, Decimal] = {}
            for coin, _sc in ranked[:k_side]:
                raw[coin] = -inv_vols[coin]
            for coin, _sc in ranked[-k_side:]:
                raw[coin] = inv_vols[coin]
            w = _normalize_weights_with_cap(raw, per_asset_cap=D("0.15"), gross_cap=ONE, dollar_neutral=True)
            prev_w = w
            out[d] = w
    return out


def compute_p06_hip3_gold_macro_weights(
    panel: MultiPillarMarketPanel,
) -> Dict[str, Dict[str, Decimal]]:
    """P06 HIP-3/Gold/Macro: causal 20d/60d cross-asset trend & defensive gold/macro sleeve."""
    dates = panel.dates
    out: Dict[str, Dict[str, Decimal]] = {}
    prev_w: Dict[str, Decimal] = {}
    sqrt20 = _CALC_CTX.sqrt(D("20"))
    sqrt60 = _CALC_CTX.sqrt(D("60"))

    with localcontext(_CALC_CTX):
        for t, d in enumerate(dates):
            if t < 60 or not panel.macro_assets:
                out[d] = {}
                continue
            if prev_w and (t % 5 != 0):
                out[d] = dict(prev_w)
                continue
            raw: Dict[str, Decimal] = {}
            for asset in panel.macro_assets:
                cs = panel.macro_closes.get(asset, {})
                p_now = cs.get(d)
                p_20 = cs.get(dates[t - 20])
                p_60 = cs.get(dates[t - 60])
                if p_now is None or p_20 is None or p_60 is None or p_20 <= ZERO or p_60 <= ZERO:
                    continue
                rets20 = _trailing_returns(dates, t, cs, 20)
                if len(rets20) < 10:
                    continue
                vol = max(D("0.003"), _dec_std(rets20))
                z20 = ((p_now / p_20) - ONE) / (vol * sqrt20)
                z60 = ((p_now / p_60) - ONE) / (vol * sqrt60)
                score = HALF * z20 + HALF * z60
                if abs(score) >= D("0.25"):
                    sign = ONE if score > ZERO else -ONE
                    # Prefix macro keys with MACRO: so asset namespaces remain unambiguous
                    raw[f"MACRO:{asset}"] = sign * min(D("2.0"), abs(score)) / vol
            w = _normalize_weights_with_cap(raw, per_asset_cap=D("0.25"), gross_cap=ONE, dollar_neutral=False)
            prev_w = w
            out[d] = w
    return out


def compute_p05_events_weights(
    panel: MultiPillarMarketPanel,
) -> Dict[str, Dict[str, Decimal]]:
    """P05 Events: causal unlock-notice short sleeve beta-hedged with BTC (strictly notices <= t)."""
    dates = panel.dates
    closes_by_coin = {c: {d: b.close for d, b in panel.hl_ohlc[c].items()} for c in panel.crypto_coins}
    btc_closes = closes_by_coin.get("BTC", {})
    out: Dict[str, Dict[str, Decimal]] = {}

    with localcontext(_CALC_CTX):
        for t, d in enumerate(dates):
            if t < 30:
                out[d] = {}
                continue
            # Strictly inspect causal unlock notices with notice_date in [t-7 .. t] (NEVER > t!)
            window_dates = dates[max(0, t - 7) : t + 1]
            raw: Dict[str, Decimal] = {}
            btc_hedge = ZERO
            btc_rets = _trailing_returns(dates, t, btc_closes, 60) if btc_closes else []
            btc_var = ZERO
            btc_mean = ZERO
            if len(btc_rets) >= 20:
                btc_mean = _dec_mean(btc_rets)
                btc_var = sum(((r - btc_mean) ** 2 for r in btc_rets), ZERO) / D(len(btc_rets) - 1)

            for c in panel.crypto_coins:
                if c == "BTC" or d not in closes_by_coin.get(c, {}):
                    continue
                notices = panel.unlock_notices.get(c, {})
                active_step = ZERO
                for wd in window_dates:
                    step = notices.get(wd, ZERO)
                    if step >= D("0.01"):
                        active_step = max(active_step, step)
                if active_step < D("0.01"):
                    continue
                # Short 5% notional on unlock event, beta-hedged against BTC strictly using bars <= t
                w_short = -D("0.08")
                raw[c] = raw.get(c, ZERO) + w_short
                beta = ONE
                if btc_var > D("1e-10"):
                    # Align trailing 60d returns of coin & BTC strictly <= t
                    xs: List[Decimal] = []
                    ys: List[Decimal] = []
                    for k in range(max(1, t - 59), t + 1):
                        rc = _close_return(closes_by_coin[c], dates[k - 1], dates[k])
                        rb = _close_return(btc_closes, dates[k - 1], dates[k])
                        if rc is not None and rb is not None:
                            xs.append(rb)
                            ys.append(rc)
                    if len(xs) >= 20:
                        mx = _dec_mean(xs)
                        my = _dec_mean(ys)
                        vx = sum(((x - mx) ** 2 for x in xs), ZERO)
                        if vx > D("1e-10"):
                            cov = sum(((x - mx) * (y - my) for x, y in zip(xs, ys)), ZERO)
                            beta = _clamp(D("0.8") * (cov / vx) + D("0.2"), D("0.2"), D("2.0"))
                btc_hedge += (-w_short) * beta

            if raw and "BTC" in closes_by_coin and d in closes_by_coin["BTC"]:
                raw["BTC"] = raw.get("BTC", ZERO) + btc_hedge
            out[d] = _normalize_weights_with_cap(raw, per_asset_cap=D("0.25"), gross_cap=D("0.80"), dollar_neutral=False)
    return out


def compute_p14_hl_maker_residual_weights(
    panel: MultiPillarMarketPanel,
) -> Dict[str, Dict[str, Decimal]]:
    """P14 HL Maker Residual Stat-Arb: causal beta-neutral 3d MR + 20d(skip1) residual mom."""
    dates = panel.dates
    closes_by_coin = {c: {d: b.close for d, b in panel.hl_ohlc[c].items()} for c in panel.crypto_coins}
    out: Dict[str, Dict[str, Decimal]] = {}
    prev_w: Dict[str, Decimal] = {}

    # Precompute daily simple returns per coin strictly at bar k (close[k]/close[k-1] - 1)
    daily_ret: Dict[str, Dict[int, Decimal]] = {c: {} for c in panel.crypto_coins}
    for c in panel.crypto_coins:
        cs = closes_by_coin[c]
        for k in range(1, len(dates)):
            r = _close_return(cs, dates[k - 1], dates[k])
            if r is not None:
                daily_ret[c][k] = r

    # Benchmark daily return = equal-weight BTC+ETH when present else cross-sectional mean
    mkt_ret: Dict[int, Decimal] = {}
    for k in range(1, len(dates)):
        majors = [daily_ret[c][k] for c in ("BTC", "ETH") if c in daily_ret and k in daily_ret[c]]
        if majors:
            mkt_ret[k] = _dec_mean(majors)
        else:
            avail = [daily_ret[c][k] for c in panel.crypto_coins if k in daily_ret[c]]
            if avail:
                mkt_ret[k] = _dec_mean(avail)

    with localcontext(_CALC_CTX):
        for t, d in enumerate(dates):
            if t < 62:
                out[d] = {}
                continue
            # Rebalance every 2 days to keep maker turnover disciplined
            if prev_w and (t % 2 != 0):
                out[d] = dict(prev_w)
                continue
            mr_raw: Dict[str, Decimal] = {}
            mom_raw: Dict[str, Decimal] = {}
            for c in panel.crypto_coins:
                if d not in closes_by_coin[c]:
                    continue
                xs: List[Decimal] = []
                ys: List[Decimal] = []
                for k in range(t - 59, t + 1):
                    if k in daily_ret[c] and k in mkt_ret:
                        xs.append(mkt_ret[k])
                        ys.append(daily_ret[c][k])
                if len(xs) < 40:
                    continue
                mx = _dec_mean(xs)
                my = _dec_mean(ys)
                vx = sum(((x - mx) ** 2 for x in xs), ZERO)
                if vx > D("1e-10"):
                    cov = sum(((x - mx) * (y - my) for x, y in zip(xs, ys)), ZERO)
                    beta = _clamp(D("0.8") * (cov / vx) + D("0.2"), ZERO, D("3.0"))
                else:
                    beta = ONE

                # Causal residuals strictly for k <= t
                res_3 = ZERO
                ok_3 = True
                for k in range(t - 2, t + 1):
                    if k not in daily_ret[c] or k not in mkt_ret:
                        ok_3 = False
                        break
                    res_3 += daily_ret[c][k] - beta * mkt_ret[k]

                res_20 = ZERO
                cnt_20 = 0
                for k in range(t - 20, t):  # skip-1 day (k = t-20 .. t-1)
                    if k in daily_ret[c] and k in mkt_ret:
                        res_20 += daily_ret[c][k] - beta * mkt_ret[k]
                        cnt_20 += 1

                if ok_3:
                    mr_raw[c] = -res_3  # short-term residual mean-reversion
                if cnt_20 >= 15:
                    mom_raw[c] = res_20  # medium-term residual momentum

            common = sorted(set(mr_raw.keys()) & set(mom_raw.keys()))
            if len(common) < 6:
                out[d] = dict(prev_w)
                continue

            mr_vals = [mr_raw[c] for c in common]
            mom_vals = [mom_raw[c] for c in common]
            mr_m, mr_s = _dec_mean(mr_vals), max(D("1e-6"), _dec_std(mr_vals))
            mo_m, mo_s = _dec_mean(mom_vals), max(D("1e-6"), _dec_std(mom_vals))

            combined: Dict[str, Decimal] = {}
            for c in common:
                z_mr = (mr_raw[c] - mr_m) / mr_s
                z_mo = (mom_raw[c] - mo_m) / mo_s
                z = HALF * z_mr + HALF * z_mo
                if abs(z) >= D("0.40"):
                    combined[c] = z

            w = _normalize_weights_with_cap(combined, per_asset_cap=D("0.12"), gross_cap=ONE, dollar_neutral=True)
            prev_w = w
            out[d] = w
    return out


# ---------------------------------------------------------------------------
# P13 Causal BOCPD + Adaptive Conformal + Drawdown/Vol Risk Spine (pure Decimal)
# ---------------------------------------------------------------------------
class _CausalBOCPDConformalGovernor:
    """Pure exact-Decimal online BOCPD-NIG + Adaptive Conformal + Vol/DD risk spine.

    Updated STRICTLY after bar ``t`` returns are realized, producing the sizing
    multiplier applied to bar ``t+1`` (zero lookahead).
    """

    def __init__(self) -> None:
        # NIG prior hyperparameters for daily portfolio returns
        self.mu0 = ZERO
        self.kappa0 = ONE
        self.alpha0 = D("2.5")
        self.beta0 = D("0.0002")  # prior daily variance scale ~ (0.01)^2
        # Active run-length hypotheses: list of (prob, mu, kappa, alpha, beta)
        self.hyps: List[Tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = [
            (ONE, self.mu0, self.kappa0, self.alpha0, self.beta0)
        ]
        # Adaptive Conformal Inference state (Gibbs & Candes 2021)
        self.alpha_t = CONFORMAL_TARGET_ALPHA
        self.abs_residuals: List[Decimal] = []
        self.ret_history: List[Decimal] = []
        self.equity = ONE
        self.peak_equity = ONE

        self.last_cp_prob = ZERO
        self.last_bocpd_mult = ONE
        self.last_conformal_mult = ONE
        self.last_vol_mult = ONE
        self.last_dd_mult = ONE
        self.last_combined_mult = ONE
        self.cp_triggers_count = 0

    def _student_t_density(
        self,
        x: Decimal,
        mu: Decimal,
        kappa: Decimal,
        alpha: Decimal,
        beta: Decimal,
    ) -> Decimal:
        """Causal predictive Student-t density proportional score in exact Decimal."""
        with localcontext(_BOCPD_CTX):
            df = TWO * alpha
            scale_sq = (beta * (kappa + ONE)) / (alpha * kappa)
            if scale_sq < D("1e-14"):
                scale_sq = D("1e-14")
            z_sq = ((x - mu) * (x - mu)) / scale_sq
            exp_pow = -HALF * (df + ONE)
            base = ONE + z_sq / df
            log_kern = exp_pow * base.ln() - HALF * scale_sq.ln()
            norm_adj = (ONE - ONE / (D("4") * df)) / _SQRT2
            if log_kern < D("-50"):
                return D("1e-22")
            return max(D("1e-22"), norm_adj * log_kern.exp())

    def update(self, realized_ret: Decimal) -> Decimal:
        """Consume bar ``t`` realized return and return causal multiplier for bar ``t+1``."""
        x = _require_decimal(realized_ret, "realized_ret")
        with localcontext(_BOCPD_CTX):
            # 1. Online Adaptive Conformal nonconformity update (strictly against prior mean)
            prior_mean = _dec_mean(self.ret_history[-CONFORMAL_WINDOW:]) if self.ret_history else ZERO
            nonconf = abs(x - prior_mean)
            if len(self.abs_residuals) >= 10:
                window_nc = self.abs_residuals[-CONFORMAL_WINDOW:]
                q_level = _clamp(ONE - self.alpha_t, D("0.50"), D("0.99"))
                radius = _dec_quantile(window_nc, q_level)
                err_t = ONE if nonconf > radius else ZERO
                self.alpha_t = _clamp(
                    self.alpha_t + CONFORMAL_GAMMA * (CONFORMAL_TARGET_ALPHA - err_t),
                    D("0.01"),
                    D("0.40"),
                )
                med_nc = max(D("0.0005"), _dec_quantile(window_nc, HALF))
                uncert_ratio = radius / med_nc
                if uncert_ratio <= D("2.5"):
                    conf_mult = ONE
                else:
                    conf_mult = _clamp(ONE - (uncert_ratio - D("2.5")) * D("0.15"), D("0.45"), ONE)
            else:
                conf_mult = ONE
            self.abs_residuals.append(nonconf)

            # 2. Online BOCPD-NIG run-length posterior update
            cp_mass = ZERO
            next_hyps: List[Tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = []

            for prob, mu, kappa, alpha, beta in self.hyps:
                lik = self._student_t_density(x, mu, kappa, alpha, beta)
                w = prob * lik
                cp_mass += w * BOCPD_HAZARD
                k_new = kappa + ONE
                mu_new = (kappa * mu + x) / k_new
                a_new = alpha + HALF
                diff = x - mu
                b_new = beta + (kappa * diff * diff) / (TWO * k_new)
                next_hyps.append((w * (ONE - BOCPD_HAZARD), mu_new, k_new, a_new, b_new))

            all_hyps: List[Tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = [
                (cp_mass, self.mu0, self.kappa0, self.alpha0, self.beta0)
            ] + next_hyps

            if len(all_hyps) > BOCPD_MAX_RUN_LENGTH:
                tail_prob = sum((h[0] for h in all_hyps[BOCPD_MAX_RUN_LENGTH - 1 :]), ZERO)
                last_h = all_hyps[BOCPD_MAX_RUN_LENGTH - 1]
                all_hyps = all_hyps[: BOCPD_MAX_RUN_LENGTH - 1] + [
                    (tail_prob, last_h[1], last_h[2], last_h[3], last_h[4])
                ]

            norm_sum = sum((h[0] for h in all_hyps), ZERO)
            if norm_sum <= ZERO:
                self.hyps = [(ONE, self.mu0, self.kappa0, self.alpha0, self.beta0)]
            else:
                self.hyps = [(h[0] / norm_sum, h[1], h[2], h[3], h[4]) for h in all_hyps]

            cp_prob = sum((h[0] for h in self.hyps[:3]), ZERO)
            if cp_prob >= D("0.35"):
                self.cp_triggers_count += 1
            if cp_prob <= D("0.20"):
                bocpd_mult = ONE
            else:
                bocpd_mult = _clamp(ONE - (cp_prob - D("0.20")) * D("0.90"), D("0.45"), ONE)

            # 3. Causal 20d realized volatility targeting
            self.ret_history.append(x)
            if len(self.ret_history) >= VOL_LOOKBACK_DAYS:
                sd20 = _dec_std(self.ret_history[-VOL_LOOKBACK_DAYS:])
                ann_vol = sd20 * SQRT_365
                if ann_vol > D("0.01"):
                    vol_mult = _clamp(TARGET_ANN_VOL / ann_vol, D("0.30"), GOVERNOR_MAX_MULT)
                else:
                    vol_mult = GOVERNOR_MAX_MULT
            else:
                vol_mult = ONE

            # 4. Causal realized drawdown governor
            self.equity = max(D("1e-9"), self.equity * (ONE + x))
            if self.equity > self.peak_equity:
                self.peak_equity = self.equity
            dd = ONE - (self.equity / self.peak_equity)
            if dd <= DD_TAPER_START:
                dd_mult = ONE
            else:
                span = max(D("0.01"), DD_TAPER_FULL - DD_TAPER_START)
                taper = (dd - DD_TAPER_START) / span
                dd_mult = _clamp(ONE - taper * (ONE - DD_MULT_FLOOR), DD_MULT_FLOOR, ONE)

            target = _clamp(vol_mult * bocpd_mult * conf_mult * dd_mult, GOVERNOR_MIN_MULT, GOVERNOR_MAX_MULT)
            # Deadband prevents daily micro-jitter turnover; crisis cuts always execute immediately
            is_crisis_cut = target <= (self.last_combined_mult - GOVERNOR_CRISIS_CUT_STEP) or dd_mult < D("0.85")
            if is_crisis_cut or abs(target - self.last_combined_mult) >= GOVERNOR_REBALANCE_DEADBAND:
                self.last_combined_mult = target
            self.last_cp_prob = cp_prob
            self.last_bocpd_mult = bocpd_mult
            self.last_conformal_mult = conf_mult
            self.last_vol_mult = vol_mult
            self.last_dd_mult = dd_mult
            return self.last_combined_mult


# ---------------------------------------------------------------------------
# Pure causal portfolio simulation with P13 Center Book & Maker-ALO execution
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PortfolioPolicyConfig:
    name: str
    pillars: Tuple[str, ...]
    risk_parity: bool
    governor_enabled: bool
    center_book_enabled: bool
    maker_alo_enabled: bool
    cost_multiplier: Decimal = ONE
    fixed_weights: Optional[Mapping[str, Decimal]] = None


def _asset_next_day_return(
    panel: MultiPillarMarketPanel,
    asset: str,
    d_cur: str,
    d_next: str,
) -> Tuple[Decimal, Decimal]:
    """Return (price_return, funding_rate_for_long) from d_cur close to d_next close."""
    if asset.startswith("MACRO:"):
        mkey = asset[len("MACRO:") :]
        cs = panel.macro_closes.get(mkey, {})
        p0 = cs.get(d_cur)
        p1 = cs.get(d_next)
        if p0 is None or p1 is None or p0 <= ZERO or p1 <= ZERO:
            return ZERO, ZERO
        with localcontext(_CALC_CTX):
            return (p1 / p0) - ONE, ZERO
    b0 = panel.hl_ohlc.get(asset, {}).get(d_cur)
    b1 = panel.hl_ohlc.get(asset, {}).get(d_next)
    if b0 is None or b1 is None or b0.close <= ZERO or b1.close <= ZERO:
        return ZERO, ZERO
    with localcontext(_CALC_CTX):
        px_ret = (b1.close / b0.close) - ONE
    # Long pays positive HL funding; short receives positive HL funding
    f_rate = panel.hl_funding.get(asset, {}).get(d_next, ZERO)
    return px_ret, f_rate


def _compute_pillar_standalone_returns(
    panel: MultiPillarMarketPanel,
    pillar_weights: Mapping[str, Mapping[str, Decimal]],
    *,
    pillar_id: str,
    one_way_cost_bp: Decimal,
) -> Dict[str, Decimal]:
    """Pure causal standalone net daily returns of one pillar (for risk-parity vol & reporting)."""
    dates = panel.dates
    rets: Dict[str, Decimal] = {}
    prev_w: Dict[str, Decimal] = {}
    with localcontext(_CALC_CTX):
        for t in range(len(dates) - 1):
            d_cur = dates[t]
            d_next = dates[t + 1]
            cur_w = dict(pillar_weights.get(d_cur, {}))
            assets = set(prev_w.keys()) | set(cur_w.keys())
            turnover = sum((abs(cur_w.get(a, ZERO) - prev_w.get(a, ZERO)) for a in assets), ZERO)
            cost = turnover * (one_way_cost_bp / TEN_THOUSAND)
            gross_pnl = ZERO
            borrow_cost = ZERO
            for a, w in cur_w.items():
                if w == ZERO:
                    continue
                px_r, f_r = _asset_next_day_return(panel, a, d_cur, d_next)
                gross_pnl += w * px_r - w * f_r
                if pillar_id == PILLAR_P05 and w < ZERO and not a.startswith("MACRO:"):
                    borrow_cost += abs(w) * (EVENT_SHORT_BORROW_BP_PER_DAY / TEN_THOUSAND)
            rets[d_next] = gross_pnl - cost - borrow_cost
            prev_w = cur_w
    return rets


def simulate_portfolio_policy(
    panel: MultiPillarMarketPanel,
    pillar_weights_by_id: Mapping[str, Mapping[str, Mapping[str, Decimal]]],
    pillar_standalone_rets: Mapping[str, Mapping[str, Decimal]],
    policy: PortfolioPolicyConfig,
) -> Dict[str, Any]:
    """Strictly causal exact-Decimal portfolio simulation with Center Book & Maker-ALO accounting."""
    dates = panel.dates
    active_pillars = policy.pillars
    governor = _CausalBOCPDConformalGovernor() if policy.governor_enabled else None

    daily_returns: Dict[str, Decimal] = {}
    daily_fee_drag: Dict[str, Decimal] = {}
    daily_risk_mult: Dict[str, Decimal] = {}
    daily_pillar_alloc: Dict[str, Dict[str, Decimal]] = {}

    prev_pod_scaled: Dict[str, Dict[str, Decimal]] = {p: {} for p in active_pillars}
    prev_net_book: Dict[str, Decimal] = {}
    prev_gov_mult = ONE
    prev_alloc: Dict[str, Decimal] = {}

    total_gross_turnover = ZERO
    total_internal_crossed = ZERO
    total_external_turnover = ZERO
    max_conservation_residual = ZERO

    total_actual_fee_frac = ZERO
    total_unnetted_taker_equiv_fee_frac = ZERO
    total_center_book_saved_frac = ZERO
    total_maker_alo_saved_frac = ZERO
    total_borrow_cost_frac = ZERO
    risk_reduction_events = 0

    taker_one_way = (HL_TAKER_ONE_WAY_BP * policy.cost_multiplier) / TEN_THOUSAND
    maker_one_way = (HL_MAKER_BLENDED_ONE_WAY_BP * policy.cost_multiplier) / TEN_THOUSAND

    with localcontext(_CALC_CTX):
        for t in range(len(dates) - 1):
            d_cur = dates[t]
            d_next = dates[t + 1]

            # 1. Strictly causal weekly-rebalanced pillar allocation weights (ONLY returns <= d_cur)
            if policy.risk_parity:
                d_cur_obj = date.fromisoformat(d_cur)
                if prev_alloc and d_cur_obj.weekday() != 0:
                    alloc = prev_alloc
                else:
                    inv_vols: Dict[str, Decimal] = {}
                    for p in active_pillars:
                        p_rets = [
                            pillar_standalone_rets[p][dates[k]]
                            for k in range(max(1, t - RP_VOL_LOOKBACK_DAYS + 1), t + 1)
                            if dates[k] in pillar_standalone_rets[p]
                        ]
                        if len(p_rets) >= RP_MIN_OBS:
                            sd = _dec_std(p_rets)
                            if sd > D("0.0005"):
                                inv_vols[p] = ONE / sd
                    if len(inv_vols) == len(active_pillars):
                        inv_sum = sum(inv_vols.values(), ZERO)
                        raw_alloc = {p: _clamp(inv_vols[p] / inv_sum, RP_WEIGHT_FLOOR, RP_WEIGHT_CAP) for p in active_pillars}
                        s_alloc = sum(raw_alloc.values(), ZERO)
                        alloc = {p: raw_alloc[p] / s_alloc for p in active_pillars}
                    else:
                        eq_w = ONE / D(len(active_pillars))
                        alloc = {p: eq_w for p in active_pillars}
                    prev_alloc = alloc
            elif policy.fixed_weights is not None:
                alloc = {p: _require_decimal(policy.fixed_weights[p], f"w[{p}]", allow_negative=False) for p in active_pillars}
            else:
                eq_w = ONE / D(len(active_pillars))
                alloc = {p: eq_w for p in active_pillars}

            daily_pillar_alloc[d_cur] = {p: _q(alloc[p], Q6) for p in active_pillars}

            # 2. Causal risk multiplier from P13 BOCPD/Conformal/Vol/DD spine (strictly from <= d_cur)
            gov_mult = governor.last_combined_mult if governor is not None else ONE
            is_de_risking_bar = gov_mult <= (prev_gov_mult - GOVERNOR_CRISIS_CUT_STEP)
            daily_risk_mult[d_cur] = _q(gov_mult, Q4)

            # 3. Build per-pod scaled target weights at bar d_cur
            cur_pod_scaled: Dict[str, Dict[str, Decimal]] = {}
            all_assets: set[str] = set(prev_net_book.keys())
            for p in active_pillars:
                base_w = pillar_weights_by_id[p].get(d_cur, {})
                scale_p = alloc[p] * gov_mult
                scaled_map: Dict[str, Decimal] = {}
                for asset, w_raw in base_w.items():
                    w_sc = w_raw * scale_p
                    if w_sc != ZERO:
                        scaled_map[asset] = w_sc
                        all_assets.add(asset)
                cur_pod_scaled[p] = scaled_map
                all_assets.update(prev_pod_scaled[p].keys())

            # 4. P13 Center Book internal crossing & exact Decimal conservation check
            bar_fee_frac = ZERO
            bar_unnetted_taker_frac = ZERO
            bar_cb_saved_frac = ZERO
            bar_maker_saved_frac = ZERO
            bar_borrow_frac = ZERO

            new_net_book: Dict[str, Decimal] = {}
            for asset in sorted(all_assets):
                gross_buy = ZERO
                gross_sell = ZERO
                net_delta = ZERO
                for p in active_pillars:
                    dw_p = cur_pod_scaled[p].get(asset, ZERO) - prev_pod_scaled[p].get(asset, ZERO)
                    if dw_p > ZERO:
                        gross_buy += dw_p
                    elif dw_p < ZERO:
                        gross_sell += -dw_p
                    net_delta += dw_p

                gross_turn = gross_buy + gross_sell
                internal_one_side = min(gross_buy, gross_sell)
                internal_two_sided = TWO * internal_one_side
                external_turn = abs(net_delta)

                # Exact Decimal conservation invariant: gross == external + 2 * internal_one_side
                residual = abs(gross_turn - (external_turn + internal_two_sided))
                if residual > max_conservation_residual:
                    max_conservation_residual = residual

                total_gross_turnover += gross_turn
                if policy.center_book_enabled:
                    total_internal_crossed += internal_two_sided
                    total_external_turnover += external_turn
                    executed_ext_turn = external_turn
                else:
                    total_external_turnover += gross_turn
                    executed_ext_turn = gross_turn

                prev_w_a = prev_net_book.get(asset, ZERO)
                target_w_a = prev_w_a + net_delta
                new_net_book[asset] = target_w_a

                # Determine whether this asset delta is risk-reducing (NEVER delayed/blocked!)
                reducing = (
                    abs(target_w_a) < abs(prev_w_a)
                    and (prev_w_a == ZERO or target_w_a == ZERO or (target_w_a > ZERO) == (prev_w_a > ZERO))
                ) or is_de_risking_bar
                if reducing and executed_ext_turn > ZERO:
                    risk_reduction_events += 1

                # Unnetted taker benchmark fee on this asset
                unnetted_taker_fee = gross_turn * taker_one_way
                bar_unnetted_taker_frac += unnetted_taker_fee

                if policy.center_book_enabled:
                    cb_saved = internal_two_sided * taker_one_way
                    bar_cb_saved_frac += cb_saved
                else:
                    cb_saved = ZERO

                if policy.maker_alo_enabled and not reducing:
                    # Conservative 0.60x adverse-selection fill haircut:
                    # 60% fills passively as ALO at 1.5 bp/side; 40% incurs 6.5 bp/side taker/adverse-sel drag
                    actual_fee = executed_ext_turn * maker_one_way
                    maker_saved = executed_ext_turn * (taker_one_way - maker_one_way)
                    bar_maker_saved_frac += maker_saved
                else:
                    actual_fee = executed_ext_turn * taker_one_way

                bar_fee_frac += actual_fee

                # P05 short borrow financing cost
                p05_w = cur_pod_scaled.get(PILLAR_P05, {}).get(asset, ZERO)
                if p05_w < ZERO and not asset.startswith("MACRO:"):
                    bar_borrow_frac += abs(p05_w) * (EVENT_SHORT_BORROW_BP_PER_DAY / TEN_THOUSAND)

            # 5. Realize bar d_next return strictly from d_cur close -> d_next close + funding
            gross_pnl = ZERO
            for asset, w_net in new_net_book.items():
                if w_net == ZERO:
                    continue
                px_r, f_r = _asset_next_day_return(panel, asset, d_cur, d_next)
                gross_pnl += w_net * px_r - w_net * f_r

            net_ret = gross_pnl - bar_fee_frac - bar_borrow_frac
            daily_returns[d_next] = net_ret
            daily_fee_drag[d_next] = bar_fee_frac + bar_borrow_frac

            total_actual_fee_frac += bar_fee_frac
            total_unnetted_taker_equiv_fee_frac += bar_unnetted_taker_frac
            total_center_book_saved_frac += bar_cb_saved_frac
            total_maker_alo_saved_frac += bar_maker_saved_frac
            total_borrow_cost_frac += bar_borrow_frac

            # 6. Update causal governor STRICTLY AFTER d_next return is realized
            if governor is not None:
                governor.update(net_ret)

            prev_pod_scaled = cur_pod_scaled
            prev_net_book = {k: v for k, v in new_net_book.items() if v != ZERO}
            prev_gov_mult = gov_mult

    # Average causal pillar allocation weights across active days
    avg_alloc: Dict[str, str] = {}
    if daily_pillar_alloc:
        for p in active_pillars:
            avg_alloc[p] = _ds(_dec_mean([row[p] for row in daily_pillar_alloc.values()]), Q4)

    crossing_ratio_pct = (
        (total_internal_crossed / total_gross_turnover) * HUNDRED
        if total_gross_turnover > ZERO
        else ZERO
    )
    n_days = max(1, len(daily_returns))
    ann_factor = DAY_COUNT_365 / D(n_days)

    return {
        "policy_name": policy.name,
        "daily_returns": daily_returns,
        "daily_fee_drag": daily_fee_drag,
        "daily_risk_mult": daily_risk_mult,
        "avg_pillar_weights": avg_alloc,
        "execution_accounting": {
            "total_gross_turnover": _ds(total_gross_turnover, Q4),
            "total_internal_crossed_turnover": _ds(total_internal_crossed, Q4),
            "total_external_turnover": _ds(total_external_turnover, Q4),
            "internal_crossing_ratio_pct": _ds(crossing_ratio_pct, Q2),
            "crossing_conservation_residual": _ds(max_conservation_residual, Q8),
            "actual_fee_drag_bps": _ds(total_actual_fee_frac * TEN_THOUSAND, Q2),
            "actual_fee_drag_ann_bps": _ds(total_actual_fee_frac * TEN_THOUSAND * ann_factor, Q2),
            "unnetted_taker_equiv_fee_bps": _ds(total_unnetted_taker_equiv_fee_frac * TEN_THOUSAND, Q2),
            "center_book_fee_saved_bps": _ds(total_center_book_saved_frac * TEN_THOUSAND, Q2),
            "maker_alo_fee_saved_bps": _ds(total_maker_alo_saved_frac * TEN_THOUSAND, Q2),
            "total_fee_saved_vs_unnetted_taker_bps": _ds(
                (total_center_book_saved_frac + total_maker_alo_saved_frac) * TEN_THOUSAND, Q2
            ),
            "borrow_cost_bps": _ds(total_borrow_cost_frac * TEN_THOUSAND, Q2),
            "risk_reduction_events": int(risk_reduction_events),
            "bocpd_changepoint_triggers": int(governor.cp_triggers_count) if governor is not None else 0,
            "mean_risk_multiplier": _ds(_dec_mean(list(daily_risk_mult.values())), Q4) if daily_risk_mult else "1.0000",
            "min_risk_multiplier": _ds(min(daily_risk_mult.values()), Q4) if daily_risk_mult else "1.0000",
        },
    }


# ---------------------------------------------------------------------------
# Causal Lookahead-Shuffling Invariance Proof + Leaky Negative Control
# ---------------------------------------------------------------------------
def _perturb_panel_strictly_after(
    panel: MultiPillarMarketPanel,
    cutoff_date: str,
    *,
    seed: int = 520_601,
) -> MultiPillarMarketPanel:
    """Randomly mutate/shuffle ALL bars, funding, macro closes, and notices STRICTLY after cutoff_date."""
    rng = random.Random(seed)
    suffix_dates = [d for d in panel.dates if d > cutoff_date]
    if not suffix_dates:
        raise MasterFundABv2Error("VACUOUS_CUTOFF", f"No dates strictly after cutoff {cutoff_date}")

    # Deterministic derangement shuffle + scale shocks on suffix dates
    shuffled = list(suffix_dates)
    rng.shuffle(shuffled)
    if shuffled == suffix_dates and len(shuffled) >= 2:
        shuffled[0], shuffled[-1] = shuffled[-1], shuffled[0]
    remap = dict(zip(suffix_dates, shuffled))

    new_hl_ohlc: Dict[str, Dict[str, BarOHLC]] = {}
    new_hl_fund: Dict[str, Dict[str, Decimal]] = {}
    new_bn_fund: Dict[str, Dict[str, Decimal]] = {}
    new_notices: Dict[str, Dict[str, Decimal]] = {}

    with localcontext(_CALC_CTX):
        for c in panel.crypto_coins:
            oh = dict(panel.hl_ohlc.get(c, {}))
            hf = dict(panel.hl_funding.get(c, {}))
            bf = dict(panel.binance_funding.get(c, {}))
            nt = dict(panel.unlock_notices.get(c, {}))
            for d in suffix_dates:
                src_d = remap[d]
                mult = D(f"{rng.uniform(0.55, 1.85):.4f}")
                if src_d in panel.hl_ohlc.get(c, {}):
                    b = panel.hl_ohlc[c][src_d]
                    oh[d] = BarOHLC(
                        open=_q(b.open * mult, Q6),
                        high=_q(b.high * mult, Q6),
                        low=_q(b.low * mult, Q6),
                        close=_q(b.close * mult, Q6),
                        volume=b.volume,
                    )
                hf[d] = _q(D(f"{rng.uniform(-0.0025, 0.0030):.6f}"), Q6)
                bf[d] = _q(D(f"{rng.uniform(-0.0020, 0.0025):.6f}"), Q6)
                if rng.random() < 0.08:
                    nt[d] = D("0.0250")
                elif d in nt:
                    del nt[d]
            new_hl_ohlc[c] = oh
            new_hl_fund[c] = hf
            new_bn_fund[c] = bf
            new_notices[c] = nt

        new_macro: Dict[str, Dict[str, Decimal]] = {}
        for a in panel.macro_assets:
            mc = dict(panel.macro_closes.get(a, {}))
            for d in suffix_dates:
                src_d = remap[d]
                if src_d in panel.macro_closes.get(a, {}):
                    mult = D(f"{rng.uniform(0.70, 1.45):.4f}")
                    mc[d] = _q(panel.macro_closes[a][src_d] * mult, Q6)
            new_macro[a] = mc

    return MultiPillarMarketPanel(
        dates=panel.dates,
        crypto_coins=panel.crypto_coins,
        hl_ohlc=new_hl_ohlc,
        hl_funding=new_hl_fund,
        binance_funding=new_bn_fund,
        macro_assets=panel.macro_assets,
        macro_closes=new_macro,
        unlock_notices=new_notices,
        data_origin=panel.data_origin,
        source_summary=panel.source_summary,
    )


def _run_upgraded_b_pipeline(panel: MultiPillarMarketPanel, *, leaky_p01: bool = False) -> Dict[str, Decimal]:
    """Run full Upgraded B pipeline cleanly from raw panel -> daily return series."""
    pw = {
        PILLAR_P01: compute_p01_core_perps_weights(panel, leaky=leaky_p01),
        PILLAR_P03: compute_p03_funding_basis_weights(panel),
        PILLAR_P06: compute_p06_hip3_gold_macro_weights(panel),
        PILLAR_P05: compute_p05_events_weights(panel),
        PILLAR_P14: compute_p14_hl_maker_residual_weights(panel),
    }
    standalone = {
        p: _compute_pillar_standalone_returns(panel, pw[p], pillar_id=p, one_way_cost_bp=HL_MAKER_BLENDED_ONE_WAY_BP)
        for p in PILLAR_ORDER
    }
    policy = PortfolioPolicyConfig(
        name="UPGRADED_B_INSTITUTIONAL_FULL_STACK",
        pillars=PILLAR_ORDER,
        risk_parity=True,
        governor_enabled=True,
        center_book_enabled=True,
        maker_alo_enabled=True,
        cost_multiplier=ONE,
    )
    sim = simulate_portfolio_policy(panel, pw, standalone, policy)
    return sim["daily_returns"]


def prove_master_fund_ab_v2_causality(
    panel: MultiPillarMarketPanel,
    *,
    precomputed_base_returns: Optional[Mapping[str, Decimal]] = None,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 causal invariance AND verify leaky negative control fails."""
    eval_dates = list(panel.dates[1:])
    if len(eval_dates) < 120:
        raise MasterFundABv2Error("INSUFFICIENT_DATES", f"Need >= 120 dates for causality proof, got {len(eval_dates)}")
    cutoff_idx = len(panel.dates) // 2
    cutoff_date = panel.dates[cutoff_idx]

    mut_panel = _perturb_panel_strictly_after(panel, cutoff_date)

    # 1. Clean causal pipeline
    base_rets = precomputed_base_returns if precomputed_base_returns is not None else _run_upgraded_b_pipeline(panel, leaky_p01=False)
    mut_rets = _run_upgraded_b_pipeline(mut_panel, leaky_p01=False)

    prefix_dates = [d for d in eval_dates if d <= cutoff_date]
    p_before = hashlib.sha256(
        canonical_json([(d, _ds(base_rets[d], Q8)) for d in prefix_dates]).encode("utf-8")
    ).hexdigest()
    p_after = hashlib.sha256(
        canonical_json([(d, _ds(mut_rets[d], Q8)) for d in prefix_dates]).encode("utf-8")
    ).hexdigest()
    f_before = hashlib.sha256(
        canonical_json([(d, _ds(base_rets[d], Q8)) for d in eval_dates]).encode("utf-8")
    ).hexdigest()
    f_after = hashlib.sha256(
        canonical_json([(d, _ds(mut_rets[d], Q8)) for d in eval_dates]).encode("utf-8")
    ).hexdigest()

    prefix_identical = hmac.compare_digest(p_before, p_after)
    full_changed = not hmac.compare_digest(f_before, f_after)
    prefix_nonzero = any(base_rets[d] != ZERO for d in prefix_dates)

    # 2. Deliberate leaky negative control (must violate prefix_sha256 invariance!)
    leaky_base = _run_upgraded_b_pipeline(panel, leaky_p01=True)
    leaky_mut = _run_upgraded_b_pipeline(mut_panel, leaky_p01=True)
    lp_before = hashlib.sha256(
        canonical_json([(d, _ds(leaky_base[d], Q8)) for d in prefix_dates]).encode("utf-8")
    ).hexdigest()
    lp_after = hashlib.sha256(
        canonical_json([(d, _ds(leaky_mut[d], Q8)) for d in prefix_dates]).encode("utf-8")
    ).hexdigest()
    leaky_negative_control_detected = not hmac.compare_digest(lp_before, lp_after)

    ok = bool(prefix_identical and full_changed and prefix_nonzero and leaky_negative_control_detected)
    return {
        "cutoff_date": cutoff_date,
        "prefix_days": len(prefix_dates),
        "total_days": len(eval_dates),
        "prefix_sha256_before": p_before,
        "prefix_sha256_after": p_after,
        "prefix_identical": prefix_identical,
        "full_changed": full_changed,
        "prefix_non_vacuous": prefix_nonzero,
        "leaky_negative_control_prefix_before": lp_before,
        "leaky_negative_control_prefix_after": lp_after,
        "leaky_negative_control_detected": leaky_negative_control_detected,
        "ok": ok,
    }


# ---------------------------------------------------------------------------
# Purged walk-forward fold evaluator
# ---------------------------------------------------------------------------
def _evaluate_purged_walkforward(
    eval_dates: Sequence[str],
    base_rets: Mapping[str, Decimal],
    up_rets: Mapping[str, Decimal],
    *,
    n_folds: int = WF_NUM_FOLDS,
    embargo_days: int = WF_EMBARGO_DAYS,
) -> List[Dict[str, Any]]:
    n = len(eval_dates)
    if n < n_folds * 20:
        return []
    fold_size = n // n_folds
    folds: List[Dict[str, Any]] = []
    for f in range(n_folds):
        raw_start = f * fold_size
        start = raw_start + (embargo_days if f > 0 else 0)
        end = (f + 1) * fold_size if f < n_folds - 1 else n
        win = list(eval_dates[start:end])
        if len(win) < 10:
            continue
        m_a = compute_return_metrics_decimal(win, base_rets)
        m_b = compute_return_metrics_decimal(win, up_rets)
        delta = compute_paired_delta_decimal(win, up_rets, base_rets)
        folds.append({
            "fold": f + 1,
            "embargo_days_applied": embargo_days if f > 0 else 0,
            "start_date": win[0],
            "end_date": win[-1],
            "days": len(win),
            "baseline_a_sharpe": m_a["sharpe"],
            "upgraded_b_sharpe": m_b["sharpe"],
            "sharpe_delta": _ds(D(m_b["sharpe"]) - D(m_a["sharpe"]), Q4),
            "baseline_a_max_dd_pct": m_a["max_dd_pct"],
            "upgraded_b_max_dd_pct": m_b["max_dd_pct"],
            "paired_t_stat": delta["paired_t_stat"],
        })
    return folds


# ---------------------------------------------------------------------------
# Complete pure A/B v2 evaluation report builder (Zero I/O)
# ---------------------------------------------------------------------------
def build_master_fund_ab_v2_report(
    panel: MultiPillarMarketPanel,
    *,
    as_of_ms: int = DEFAULT_AS_OF_MS,
    v1_reference: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build complete viewer-safe, dual-sealed ``apex.master_fund_ab_v2.v1`` report."""
    if panel.data_origin not in VALID_DATA_ORIGINS:
        raise MasterFundABv2Error("INVALID_DATA_ORIGIN", f"Unsupported data_origin={panel.data_origin!r}")
    if len(panel.dates) < 160:
        raise MasterFundABv2Error("INSUFFICIENT_HISTORY", f"Need >= 160 daily bars, got {len(panel.dates)}")

    # 1. Pure causal signal generation across all 5 uncorrelated pillars
    pillar_weights: Dict[str, Dict[str, Dict[str, Decimal]]] = {
        PILLAR_P01: compute_p01_core_perps_weights(panel, leaky=False),
        PILLAR_P03: compute_p03_funding_basis_weights(panel),
        PILLAR_P06: compute_p06_hip3_gold_macro_weights(panel),
        PILLAR_P05: compute_p05_events_weights(panel),
        PILLAR_P14: compute_p14_hl_maker_residual_weights(panel),
    }

    # Standalone pillar return streams (used strictly causally for inverse-vol risk parity & attribution)
    pillar_standalone_taker = {
        p: _compute_pillar_standalone_returns(panel, pillar_weights[p], pillar_id=p, one_way_cost_bp=HL_TAKER_ONE_WAY_BP)
        for p in PILLAR_ORDER
    }
    pillar_standalone_maker = {
        p: _compute_pillar_standalone_returns(panel, pillar_weights[p], pillar_id=p, one_way_cost_bp=HL_MAKER_BLENDED_ONE_WAY_BP)
        for p in PILLAR_ORDER
    }

    # 2. Define Baseline A, step-by-step ablation ladder, Upgraded B (1x & 2x), and CSCV structural configs
    pol_baseline_a_1x = PortfolioPolicyConfig(
        name="BASELINE_A_TAKER_UNNETTED_UNFILTERED",
        pillars=(PILLAR_P01, PILLAR_P03),
        risk_parity=False,
        governor_enabled=False,
        center_book_enabled=False,
        maker_alo_enabled=False,
        cost_multiplier=ONE,
        fixed_weights={PILLAR_P01: D("0.60"), PILLAR_P03: D("0.40")},
    )
    pol_baseline_a_2x = PortfolioPolicyConfig(
        name="BASELINE_A_TAKER_2X_COST",
        pillars=(PILLAR_P01, PILLAR_P03),
        risk_parity=False,
        governor_enabled=False,
        center_book_enabled=False,
        maker_alo_enabled=False,
        cost_multiplier=TWO,
        fixed_weights={PILLAR_P01: D("0.60"), PILLAR_P03: D("0.40")},
    )
    pol_abl0_5p_eq_taker = PortfolioPolicyConfig(
        name="ABLATION_0_5PILLAR_EQUAL_TAKER_UNNETTED",
        pillars=PILLAR_ORDER,
        risk_parity=False,
        governor_enabled=False,
        center_book_enabled=False,
        maker_alo_enabled=False,
        cost_multiplier=ONE,
    )
    pol_abl1_5p_rp_taker = PortfolioPolicyConfig(
        name="ABLATION_1_5PILLAR_RISK_PARITY_TAKER",
        pillars=PILLAR_ORDER,
        risk_parity=True,
        governor_enabled=False,
        center_book_enabled=False,
        maker_alo_enabled=False,
        cost_multiplier=ONE,
    )
    pol_abl2_plus_gov = PortfolioPolicyConfig(
        name="ABLATION_2_PLUS_BOCPD_CONFORMAL_GOV",
        pillars=PILLAR_ORDER,
        risk_parity=True,
        governor_enabled=True,
        center_book_enabled=False,
        maker_alo_enabled=False,
        cost_multiplier=ONE,
    )
    pol_abl3_plus_cb = PortfolioPolicyConfig(
        name="ABLATION_3_PLUS_CENTER_BOOK_CROSS",
        pillars=PILLAR_ORDER,
        risk_parity=True,
        governor_enabled=True,
        center_book_enabled=True,
        maker_alo_enabled=False,
        cost_multiplier=ONE,
    )
    pol_upgraded_b_1x = PortfolioPolicyConfig(
        name="UPGRADED_B_INSTITUTIONAL_FULL_STACK",
        pillars=PILLAR_ORDER,
        risk_parity=True,
        governor_enabled=True,
        center_book_enabled=True,
        maker_alo_enabled=True,
        cost_multiplier=ONE,
    )
    pol_upgraded_b_2x = PortfolioPolicyConfig(
        name="UPGRADED_B_INSTITUTIONAL_2X_COST",
        pillars=PILLAR_ORDER,
        risk_parity=True,
        governor_enabled=True,
        center_book_enabled=True,
        maker_alo_enabled=True,
        cost_multiplier=TWO,
    )
    pol_3p_core_maker = PortfolioPolicyConfig(
        name="DIAG_3PILLAR_P01_P03_P06_MAKER_GOV",
        pillars=(PILLAR_P01, PILLAR_P03, PILLAR_P06),
        risk_parity=True,
        governor_enabled=True,
        center_book_enabled=True,
        maker_alo_enabled=True,
        cost_multiplier=ONE,
    )

    sim_base_1x = simulate_portfolio_policy(panel, pillar_weights, pillar_standalone_taker, pol_baseline_a_1x)
    sim_base_2x = simulate_portfolio_policy(panel, pillar_weights, pillar_standalone_taker, pol_baseline_a_2x)
    sim_abl0 = simulate_portfolio_policy(panel, pillar_weights, pillar_standalone_taker, pol_abl0_5p_eq_taker)
    sim_abl1 = simulate_portfolio_policy(panel, pillar_weights, pillar_standalone_taker, pol_abl1_5p_rp_taker)
    sim_abl2 = simulate_portfolio_policy(panel, pillar_weights, pillar_standalone_taker, pol_abl2_plus_gov)
    sim_abl3 = simulate_portfolio_policy(panel, pillar_weights, pillar_standalone_taker, pol_abl3_plus_cb)
    sim_up_1x = simulate_portfolio_policy(panel, pillar_weights, pillar_standalone_maker, pol_upgraded_b_1x)
    sim_up_2x = simulate_portfolio_policy(panel, pillar_weights, pillar_standalone_maker, pol_upgraded_b_2x)
    sim_3p = simulate_portfolio_policy(panel, pillar_weights, pillar_standalone_maker, pol_3p_core_maker)

    # 3. Purged chronological 60/40 Dev/OOS split (skip initial 62-day signal warmup so evaluation is live-active)
    active_dates = list(panel.dates[63:])
    split_idx = (len(active_dates) * WF_IS_FRACTION_NUM) // WF_IS_FRACTION_DEN
    dev_dates = active_dates[:split_idx]
    oos_dates = active_dates[min(len(active_dates) - 20, split_idx + WF_EMBARGO_DAYS) :]

    def _window_block(sim_1x: Mapping[str, Any], sim_2x: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "full_1x": compute_return_metrics_decimal(active_dates, sim_1x["daily_returns"], fee_drag_by_date=sim_1x["daily_fee_drag"]),
            "dev_1x": compute_return_metrics_decimal(dev_dates, sim_1x["daily_returns"], fee_drag_by_date=sim_1x["daily_fee_drag"]),
            "oos_1x": compute_return_metrics_decimal(oos_dates, sim_1x["daily_returns"], fee_drag_by_date=sim_1x["daily_fee_drag"]),
            "full_2x": compute_return_metrics_decimal(active_dates, sim_2x["daily_returns"], fee_drag_by_date=sim_2x["daily_fee_drag"]),
            "oos_2x": compute_return_metrics_decimal(oos_dates, sim_2x["daily_returns"], fee_drag_by_date=sim_2x["daily_fee_drag"]),
            "avg_pillar_weights": sim_1x["avg_pillar_weights"],
            "execution_accounting": sim_1x["execution_accounting"],
        }

    baseline_a_block = _window_block(sim_base_1x, sim_base_2x)
    upgraded_b_block = _window_block(sim_up_1x, sim_up_2x)

    # 4. Exact CSCV PBO across 8 pre-registered structural portfolio configurations
    cscv_configs: Dict[str, Mapping[str, Decimal]] = {
        "1_baseline_a_taker_unnetted": sim_base_1x["daily_returns"],
        "2_ablation_0_5p_equal_taker": sim_abl0["daily_returns"],
        "3_ablation_1_5p_risk_parity_taker": sim_abl1["daily_returns"],
        "4_ablation_2_plus_bocpd_conformal": sim_abl2["daily_returns"],
        "5_ablation_3_plus_center_book": sim_abl3["daily_returns"],
        "6_upgraded_b_full_stack_1x": sim_up_1x["daily_returns"],
        "7_upgraded_b_full_stack_2x": sim_up_2x["daily_returns"],
        "8_diag_3pillar_maker_gov": sim_3p["daily_returns"],
    }
    pbo_full = compute_cscv_pbo_decimal(active_dates, cscv_configs, max_splits=8)
    pbo_oos = compute_cscv_pbo_decimal(oos_dates, cscv_configs, max_splits=8)

    # 5. Paired deltas & before-vs-after attribution
    paired_full_1x = compute_paired_delta_decimal(active_dates, sim_up_1x["daily_returns"], sim_base_1x["daily_returns"])
    paired_dev_1x = compute_paired_delta_decimal(dev_dates, sim_up_1x["daily_returns"], sim_base_1x["daily_returns"])
    paired_oos_1x = compute_paired_delta_decimal(oos_dates, sim_up_1x["daily_returns"], sim_base_1x["daily_returns"])
    paired_full_2x = compute_paired_delta_decimal(active_dates, sim_up_2x["daily_returns"], sim_base_2x["daily_returns"])
    paired_oos_2x = compute_paired_delta_decimal(oos_dates, sim_up_2x["daily_returns"], sim_base_2x["daily_returns"])

    # Exact net fee-bps saved: compare unnetted taker cost vs Upgraded B actual fee drag AND Baseline A vs Upgraded B
    up_exec = upgraded_b_block["execution_accounting"]
    base_exec = baseline_a_block["execution_accounting"]
    net_fee_bps_saved_vs_unnetted = D(up_exec["total_fee_saved_vs_unnetted_taker_bps"])
    fee_drag_delta_vs_baseline = D(upgraded_b_block["full_1x"]["fee_drag_bps"]) - D(baseline_a_block["full_1x"]["fee_drag_bps"])

    # 6. Per-pillar standalone metrics + pairwise correlation matrix
    pillars_summary: Dict[str, Any] = {}
    for p in PILLAR_ORDER:
        pillars_summary[p] = {
            "standalone_taker_full_1x": compute_return_metrics_decimal(active_dates, pillar_standalone_taker[p]),
            "standalone_maker_full_1x": compute_return_metrics_decimal(active_dates, pillar_standalone_maker[p]),
            "avg_upgraded_b_weight": upgraded_b_block["avg_pillar_weights"].get(p, "0.0000"),
        }

    corr_matrix: Dict[str, Dict[str, str]] = {}
    off_diag_corrs: List[Decimal] = []
    for p1 in PILLAR_ORDER:
        corr_matrix[p1] = {}
        s1 = [pillar_standalone_maker[p1].get(d, ZERO) for d in active_dates]
        for p2 in PILLAR_ORDER:
            if p1 == p2:
                corr_matrix[p1][p2] = "1.0000"
            else:
                s2 = [pillar_standalone_maker[p2].get(d, ZERO) for d in active_dates]
                c_val = _dec_corr(s1, s2)
                corr_matrix[p1][p2] = _ds(c_val, Q4)
                if p1 < p2:
                    off_diag_corrs.append(c_val)
    avg_pairwise_corr = _dec_mean(off_diag_corrs) if off_diag_corrs else ZERO

    # 7. Step-by-step ablation ladder
    ablation_ladder: List[Dict[str, Any]] = []
    for step_idx, (label, sim_obj) in enumerate(
        (
            ("0_baseline_a_taker_unnetted", sim_base_1x),
            ("1_5pillar_equal_taker_unnetted", sim_abl0),
            ("2_5pillar_risk_parity_taker", sim_abl1),
            ("3_plus_bocpd_conformal_governor", sim_abl2),
            ("4_plus_center_book_crossing", sim_abl3),
            ("5_upgraded_b_plus_maker_alo_060x", sim_up_1x),
        )
    ):
        m_full = compute_return_metrics_decimal(active_dates, sim_obj["daily_returns"], fee_drag_by_date=sim_obj["daily_fee_drag"])
        m_oos = compute_return_metrics_decimal(oos_dates, sim_obj["daily_returns"], fee_drag_by_date=sim_obj["daily_fee_drag"])
        ablation_ladder.append({
            "step": step_idx,
            "stage": label,
            "full_sharpe": m_full["sharpe"],
            "oos_sharpe": m_oos["sharpe"],
            "full_cagr_pct": m_full["cagr_pct"],
            "full_max_dd_pct": m_full["max_dd_pct"],
            "full_dsr": m_full["dsr"],
            "fee_drag_bps": m_full["fee_drag_bps"],
            "center_book_fee_saved_bps": sim_obj["execution_accounting"]["center_book_fee_saved_bps"],
            "maker_alo_fee_saved_bps": sim_obj["execution_accounting"]["maker_alo_fee_saved_bps"],
        })

    # 8. Causal lookahead-shuffling proof (+ leaky negative control)
    causality_proof = prove_master_fund_ab_v2_causality(
        panel,
        precomputed_base_returns=sim_up_1x["daily_returns"],
    )

    # 9. Purged 5-fold walk-forward stability table
    wf_folds = _evaluate_purged_walkforward(active_dates, sim_base_1x["daily_returns"], sim_up_1x["daily_returns"])

    # 10. Unsoftened pre-registered institutional bars (NEVER faked!)
    dev_sr_b = D(upgraded_b_block["dev_1x"]["sharpe"])
    oos_sr_b = D(upgraded_b_block["oos_1x"]["sharpe"])
    full_sr_b_2x = D(upgraded_b_block["full_2x"]["sharpe"])
    oos_sr_b_2x = D(upgraded_b_block["oos_2x"]["sharpe"])
    full_dd_b = D(upgraded_b_block["full_1x"]["max_dd_pct"])
    oos_dd_b = D(upgraded_b_block["oos_1x"]["max_dd_pct"])
    paired_t_full = D(paired_full_1x["paired_t_stat"])
    oos_sr_delta = D(upgraded_b_block["oos_1x"]["sharpe"]) - D(baseline_a_block["oos_1x"]["sharpe"])
    full_sr_delta = D(upgraded_b_block["full_1x"]["sharpe"]) - D(baseline_a_block["full_1x"]["sharpe"])
    full_sr_2x_delta = D(upgraded_b_block["full_2x"]["sharpe"]) - D(baseline_a_block["full_2x"]["sharpe"])
    oos_sr_2x_delta = D(upgraded_b_block["oos_2x"]["sharpe"]) - D(baseline_a_block["oos_2x"]["sharpe"])
    pbo_val = D(pbo_full["pbo"])
    dsr_val = D(upgraded_b_block["full_1x"]["dsr"])
    cons_res = D(up_exec["crossing_conservation_residual"])

    bars: Dict[str, str] = {
        "bar_1_dev_sharpe_ge_0_75": "PASS" if dev_sr_b >= BAR_DEV_SHARPE_MIN else "FAIL",
        "bar_2_oos_sharpe_ge_0_50": "PASS" if oos_sr_b >= BAR_OOS_SHARPE_MIN else "FAIL",
        "bar_3_2x_cost_positive": "PASS" if (full_sr_b_2x > ZERO and oos_sr_b_2x > ZERO) else "FAIL",
        "bar_4_beats_baseline_paired_t": "PASS" if (paired_t_full >= BAR_PAIRED_T_MIN and oos_sr_delta > ZERO) else "FAIL",
        "bar_5_max_dd_lt_25pct": "PASS" if (full_dd_b < BAR_MAX_DD_PCT_MAX and oos_dd_b < BAR_MAX_DD_PCT_MAX) else "FAIL",
        "bar_6_cscv_pbo_lt_0_50": "PASS" if pbo_val < BAR_CSCV_PBO_MAX else "FAIL",
        "bar_7_dsr_ge_0_90": "PASS" if dsr_val >= BAR_DSR_MIN else "FAIL",
        "bar_8_causality_prefix_sha256": "PASS" if causality_proof["ok"] else "FAIL",
        "bar_9_center_book_conservation": "PASS" if (cons_res == ZERO and net_fee_bps_saved_vs_unnetted > ZERO) else "FAIL",
    }
    failed_bars = [name for name, status in bars.items() if status != "PASS"]
    bars_passed_count = len(bars) - len(failed_bars)
    bars_total_count = len(bars)
    bars_passed_bool = len(failed_bars) == 0
    overall_verdict = "PASS" if bars_passed_bool else "FAIL"

    ab_superiority_confirmed = bool(
        full_sr_delta > ZERO
        and oos_sr_delta > ZERO
        and full_sr_2x_delta > ZERO
        and oos_sr_2x_delta > ZERO
        and causality_proof["ok"]
    )
    # Synthetic fixture can NEVER be promoted to live capital even if all bars pass
    promotable = bool(bars_passed_bool and panel.data_origin == ORIGIN_REAL_LOCAL_LAKE)

    # Optional comparison delta vs prior v1 master_fund_ab.json anchor (read-only scalar extract)
    v1_comparison: Optional[Dict[str, Any]] = None
    if isinstance(v1_reference, Mapping) and v1_reference.get("schema") == "apex.master_fund_ab.v1":
        s3 = v1_reference.get("study_3_meta")
        if isinstance(s3, Mapping) and isinstance(s3.get("upgraded_full_1x"), Mapping):
            v1_up = s3["upgraded_full_1x"]
            try:
                v1_sr = _require_decimal(v1_up.get("sharpe", "0"), "v1_sharpe")
                v1_fee = _require_decimal(v1_up.get("fee_drag_bps", "0"), "v1_fee_drag_bps")
                v1_dd = _require_decimal(v1_up.get("max_dd_pct", "0"), "v1_max_dd_pct")
                v1_dsr = _require_decimal(v1_up.get("dsr", "0"), "v1_dsr")
                v1_comparison = {
                    "v1_schema": "apex.master_fund_ab.v1",
                    "v1_bars_passed": int(s3.get("bars_passed", 0)),
                    "v1_bars_total": int(s3.get("bars_total", 10)),
                    "v1_overall_verdict": str(s3.get("overall_verdict", "FAIL")),
                    "v1_upgraded_sharpe": _ds(v1_sr, Q4),
                    "v1_upgraded_fee_drag_bps": _ds(v1_fee, Q2),
                    "v1_upgraded_max_dd_pct": _ds(v1_dd, Q2),
                    "v1_upgraded_dsr": _ds(v1_dsr, Q4),
                    "v2_vs_v1_sharpe_delta": _ds(D(upgraded_b_block["full_1x"]["sharpe"]) - v1_sr, Q4),
                    "v2_vs_v1_fee_drag_delta_bps": _ds(D(upgraded_b_block["full_1x"]["fee_drag_bps"]) - v1_fee, Q2),
                    "v2_vs_v1_max_dd_delta_pct": _ds(D(upgraded_b_block["full_1x"]["max_dd_pct"]) - v1_dd, Q2),
                    "v2_vs_v1_dsr_delta": _ds(dsr_val - v1_dsr, Q4),
                }
            except MasterFundABv2Error:
                v1_comparison = None

    before_vs_after_delta: Dict[str, Any] = {
        "sharpe_delta_full_1x": _ds(full_sr_delta, Q4),
        "sharpe_delta_oos_1x": _ds(oos_sr_delta, Q4),
        "sharpe_delta_full_2x": _ds(full_sr_2x_delta, Q4),
        "sharpe_delta_oos_2x": _ds(oos_sr_2x_delta, Q4),
        "cagr_delta_full_1x_pct": _ds(
            D(upgraded_b_block["full_1x"]["cagr_pct"]) - D(baseline_a_block["full_1x"]["cagr_pct"]), Q2
        ),
        "max_dd_delta_full_1x_pct": _ds(
            D(upgraded_b_block["full_1x"]["max_dd_pct"]) - D(baseline_a_block["full_1x"]["max_dd_pct"]), Q2
        ),
        "calmar_delta_full_1x": _ds(
            D(upgraded_b_block["full_1x"]["calmar"]) - D(baseline_a_block["full_1x"]["calmar"]), Q4
        ),
        "dsr_delta_full_1x": _ds(
            D(upgraded_b_block["full_1x"]["dsr"]) - D(baseline_a_block["full_1x"]["dsr"]), Q4
        ),
        "fee_drag_delta_vs_baseline_a_bps": _ds(fee_drag_delta_vs_baseline, Q2),
        "net_fee_bps_saved": _ds(net_fee_bps_saved_vs_unnetted, Q2),
        "maker_alo_fee_saved_bps": up_exec["maker_alo_fee_saved_bps"],
        "center_book_fee_saved_bps": up_exec["center_book_fee_saved_bps"],
        "internal_crossing_ratio_pct": up_exec["internal_crossing_ratio_pct"],
        "paired_t_stat_full_1x": paired_full_1x["paired_t_stat"],
        "paired_t_stat_oos_1x": paired_oos_1x["paired_t_stat"],
        "paired_spread_ann_bps_full_1x": paired_full_1x["paired_spread_ann_bps"],
        "paired_spread_ann_bps_oos_1x": paired_oos_1x["paired_spread_ann_bps"],
        "cscv_pbo_full_1x": pbo_full["pbo"],
        "cscv_pbo_oos_1x": pbo_oos["pbo"],
        "baseline_a_fee_drag_bps": base_exec["actual_fee_drag_bps"],
        "upgraded_b_fee_drag_bps": up_exec["actual_fee_drag_bps"],
        "v1_anchor_comparison": v1_comparison,
    }

    if panel.data_origin == ORIGIN_OFFLINE_SYNTHETIC:
        honesty_note = (
            "OFFLINE_SYNTHETIC_FIXTURE run (deterministic CI/offline plumbing verification only; never market evidence). "
            f"Pre-registered bars: {bars_passed_count}/{bars_total_count} passed (failed={failed_bars}); "
            f"firm-trial DSR (N={REGISTRY_TRIALS}) = {upgraded_b_block['full_1x']['dsr']}. promotable=False."
        )
    elif bars_passed_bool:
        honesty_note = (
            f"REAL_LOCAL_LAKE run passed all {bars_passed_count}/{bars_total_count} pre-registered bars "
            f"(OOS Sharpe={upgraded_b_block['oos_1x']['sharpe']}, DSR={upgraded_b_block['full_1x']['dsr']} at N={REGISTRY_TRIALS}, "
            f"PBO={pbo_full['pbo']}). Offline paper-shadow proof only; live capital still requires explicit owner approval."
        )
    else:
        honesty_note = (
            f"REAL_LOCAL_LAKE run: ab_superiority_confirmed={ab_superiority_confirmed} (Upgraded B vs Baseline A), "
            f"but pre-registered verdict is FAIL ({bars_passed_count}/{bars_total_count} bars passed; "
            f"failed={failed_bars}; DSR={upgraded_b_block['full_1x']['dsr']} at N={REGISTRY_TRIALS} with "
            f"SR*={upgraded_b_block['full_1x']['sr_star_ann']}). Never softened; promotable=False."
        )

    payload: Dict[str, Any] = {
        "schema": SCHEMA,
        "wave": WAVE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "viewer_safe": VIEWER_SAFE,
        "as_of_ms": int(as_of_ms),
        "as_of_utc": _iso_utc_from_ms(int(as_of_ms)),
        "data_origin": panel.data_origin,
        "registry_trials": int(REGISTRY_TRIALS),
        "firm_sr_sd": _ds(FIRM_SR_SD, Q2),
        "cost_model": {
            "baseline_a_taker_fee_bp_side": _ds(HL_TAKER_FEE_BP, Q2),
            "baseline_a_slip_bp_side": _ds(HL_TAKER_SLIP_BP, Q2),
            "baseline_a_rt_bp": _ds(HL_TAKER_RT_BP, Q2),
            "upgraded_b_maker_alo_fee_bp_side": _ds(HL_MAKER_ALO_FEE_BP, Q2),
            "upgraded_b_maker_alo_fill_haircut": _ds(MAKER_ALO_FILL_HAIRCUT, Q2),
            "upgraded_b_maker_blended_one_way_bp": _ds(HL_MAKER_BLENDED_ONE_WAY_BP, Q2),
            "upgraded_b_maker_blended_rt_bp": _ds(HL_MAKER_BLENDED_RT_BP, Q2),
            "risk_reductions_immediate_taker": True,
            "event_short_borrow_bp_per_day": _ds(EVENT_SHORT_BORROW_BP_PER_DAY, Q2),
        },
        "source_summary": dict(panel.source_summary),
        "splits": {
            "full_start": active_dates[0],
            "full_end": active_dates[-1],
            "full_days": len(active_dates),
            "dev_start": dev_dates[0],
            "dev_end": dev_dates[-1],
            "dev_days": len(dev_dates),
            "embargo_days": WF_EMBARGO_DAYS,
            "oos_start": oos_dates[0],
            "oos_end": oos_dates[-1],
            "oos_days": len(oos_dates),
        },
        "bars_passed": bars_passed_bool,
        "bars_passed_count": bars_passed_count,
        "bars_total_count": bars_total_count,
        "failed_bars": failed_bars,
        "bars": bars,
        "overall_verdict": overall_verdict,
        "ab_superiority_confirmed": ab_superiority_confirmed,
        "promotable": promotable,
        "owner_approval_required_for_live_edit": True,
        "honesty_note": honesty_note,
        "before_vs_after_delta": before_vs_after_delta,
        "baseline_a": baseline_a_block,
        "upgraded_b": upgraded_b_block,
        "paired_ab_windows": {
            "full_1x": paired_full_1x,
            "dev_1x": paired_dev_1x,
            "oos_1x": paired_oos_1x,
            "full_2x": paired_full_2x,
            "oos_2x": paired_oos_2x,
        },
        "ablation_ladder": ablation_ladder,
        "purged_walkforward_folds": wf_folds,
        "cscv_pbo": {
            "full_1x": pbo_full,
            "oos_1x": pbo_oos,
        },
        "pillars": pillars_summary,
        "pillar_correlation_matrix": corr_matrix,
        "avg_pillar_pairwise_corr": _ds(avg_pairwise_corr, Q4),
        "causality_proof": causality_proof,
    }

    _assert_viewer_safe(payload)
    digest = compute_ab_v2_sha256(payload)
    payload["content_sha256"] = digest
    payload["snapshot_sha256"] = digest
    return payload


# ---------------------------------------------------------------------------
# Fail-closed verifier & safe atomic persistence
# ---------------------------------------------------------------------------
def verify_master_fund_ab_v2_snapshot(payload: Any) -> bool:
    """Fail-closed verifier for ``apex.master_fund_ab_v2.v1`` dual-sealed snapshots."""
    try:
        if not isinstance(payload, Mapping):
            return False
        if _contains_raw_float(payload):
            return False
        if payload.get("schema") != SCHEMA:
            return False
        if payload.get("paper_shadow_only") is not True:
            return False
        if payload.get("live_order_capable") is not False:
            return False
        if payload.get("execution_mode") != EXECUTION_MODE:
            return False
        if payload.get("viewer_safe") is not True:
            return False
        if payload.get("data_origin") not in VALID_DATA_ORIGINS:
            return False
        if payload.get("registry_trials") != int(REGISTRY_TRIALS):
            return False

        # Dual SHA-256 verification
        snap_sha = payload.get("snapshot_sha256")
        cont_sha = payload.get("content_sha256")
        if not isinstance(snap_sha, str) or not isinstance(cont_sha, str):
            return False
        if not _HEX64_RE.fullmatch(snap_sha) or not _HEX64_RE.fullmatch(cont_sha):
            return False
        if not hmac.compare_digest(snap_sha, cont_sha):
            return False
        expected = compute_ab_v2_sha256(payload)
        if not hmac.compare_digest(expected, snap_sha):
            return False

        # Viewer safety
        _assert_viewer_safe(payload)

        # Honest bar & verdict consistency
        bars = payload.get("bars")
        failed_bars = payload.get("failed_bars")
        bars_passed = payload.get("bars_passed")
        bars_passed_count = payload.get("bars_passed_count")
        bars_total_count = payload.get("bars_total_count")
        if (
            not isinstance(bars, Mapping)
            or not bars
            or not isinstance(failed_bars, list)
            or not isinstance(bars_passed, bool)
            or not isinstance(bars_passed_count, int)
            or not isinstance(bars_total_count, int)
        ):
            return False

        recomputed_failed = [k for k, v in bars.items() if v != "PASS"]
        if failed_bars != recomputed_failed:
            return False
        if bars_total_count != len(bars) or bars_passed_count != (len(bars) - len(recomputed_failed)):
            return False
        if bars_passed != (len(recomputed_failed) == 0):
            return False
        expected_verdict = "PASS" if bars_passed else "FAIL"
        if payload.get("overall_verdict") != expected_verdict:
            return False
        if payload.get("data_origin") == ORIGIN_OFFLINE_SYNTHETIC and payload.get("promotable") is not False:
            return False
        if not bars_passed and payload.get("promotable") is not False:
            return False

        # Center Book exact Decimal conservation check
        up_b = payload.get("upgraded_b")
        if not isinstance(up_b, Mapping):
            return False
        exec_acc = up_b.get("execution_accounting")
        if not isinstance(exec_acc, Mapping):
            return False
        if _require_decimal(exec_acc.get("crossing_conservation_residual"), "res") != ZERO:
            return False

        # Causality proof structure
        cp = payload.get("causality_proof")
        if not isinstance(cp, Mapping):
            return False
        for k in ("prefix_sha256_before", "prefix_sha256_after"):
            if not isinstance(cp.get(k), str) or not _HEX64_RE.fullmatch(cp[k]):
                return False

        # Required delta fields
        delta = payload.get("before_vs_after_delta")
        if not isinstance(delta, Mapping):
            return False
        for fkey in (
            "sharpe_delta_full_1x",
            "sharpe_delta_oos_1x",
            "net_fee_bps_saved",
            "maker_alo_fee_saved_bps",
            "center_book_fee_saved_bps",
            "paired_t_stat_full_1x",
            "cscv_pbo_full_1x",
        ):
            _require_decimal(delta.get(fkey), fkey)

        return True
    except Exception:
        return False


def _assert_safe_output_path(path: Path) -> None:
    raw_low = str(path).replace("\\", "/").lower()
    if "state/mainnet" in raw_low or "state/testnet" in raw_low:
        raise PermissionError(f"Refusing to write inside protected live/testnet path: {path}")
    resolved = path.resolve()
    parts = [p.lower() for p in resolved.parts]
    for idx, part in enumerate(parts[:-1]):
        if part == "state" and parts[idx + 1] in ("mainnet", "testnet"):
            raise PermissionError(f"Refusing to write inside protected state/{parts[idx + 1]} directory")
    if path.is_symlink():
        raise PermissionError(f"Refusing to write to symlink: {path}")
    if path.parent.exists() and path.parent.is_symlink():
        raise PermissionError(f"Refusing to write inside symlink parent: {path.parent}")


def write_master_fund_ab_v2_snapshot(payload: Mapping[str, Any], out_path: Path | str) -> Path:
    """Verify fail-closed and atomically persist ``apex.master_fund_ab_v2.v1`` JSON."""
    if not verify_master_fund_ab_v2_snapshot(payload):
        raise MasterFundABv2Error("VERIFY_FAILED", "Refusing to persist unverified Master Fund A/B v2 snapshot")
    dest = Path(out_path)
    _assert_safe_output_path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _assert_safe_output_path(dest)
    text = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        replace_retry(tmp, dest)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return dest


# ---------------------------------------------------------------------------
# I/O Boundary: Synthetic Multi-Regime Fixture & Real Local Lake Loader
# ---------------------------------------------------------------------------
def build_synthetic_multi_pillar_panel(
    *,
    num_days: int = 360,
    seed: int = 20261202,
) -> MultiPillarMarketPanel:
    """Deterministic multi-regime offline CI fixture across all 5 pillars (never market evidence)."""
    rng = random.Random(seed)
    start_d = date(2025, 10, 1)
    dates = tuple((start_d + timedelta(days=i)).isoformat() for i in range(num_days))
    crypto_coins = ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK", "ADA", "SUI", "AAVE", "ARB")
    macro_assets = ("GLD", "SLV", "SPY", "QQQ", "TLT", "UUP")

    # Latent market & regime factors (includes two distinct crypto crash/vol-shock episodes)
    mkt_factor: List[float] = []
    macro_factor: List[float] = []
    safe_haven_factor: List[float] = []
    trend_regime = 1.0
    for i in range(num_days):
        if i in (135, 255):
            trend_regime = -1.0
        elif i in (160, 280):
            trend_regime = 1.0
        is_crash = (135 <= i <= 152) or (255 <= i <= 268)
        if is_crash:
            m_r = -0.022 + rng.gauss(0.0, 0.032)
            sh_r = 0.008 + rng.gauss(0.0, 0.006)
        else:
            m_r = 0.0018 * trend_regime + rng.gauss(0.0, 0.016)
            sh_r = 0.0005 + rng.gauss(0.0, 0.0045)
        mac_r = 0.0006 + 0.15 * m_r + rng.gauss(0.0, 0.007)
        mkt_factor.append(m_r)
        macro_factor.append(mac_r)
        safe_haven_factor.append(sh_r)

    hl_ohlc: Dict[str, Dict[str, BarOHLC]] = {}
    hl_funding: Dict[str, Dict[str, Decimal]] = {}
    bn_funding: Dict[str, Dict[str, Decimal]] = {}
    unlock_notices: Dict[str, Dict[str, Decimal]] = {}

    coin_betas = {
        "BTC": 1.0, "ETH": 1.15, "SOL": 1.45, "XRP": 1.10, "DOGE": 1.55, "BNB": 0.90,
        "AVAX": 1.40, "LINK": 1.25, "ADA": 1.20, "SUI": 1.50, "AAVE": 1.20, "ARB": 1.35,
    }
    coin_base_px = {
        "BTC": 82000.0, "ETH": 3100.0, "SOL": 185.0, "XRP": 1.45, "DOGE": 0.22, "BNB": 640.0,
        "AVAX": 34.0, "LINK": 19.5, "ADA": 0.78, "SUI": 3.10, "AAVE": 240.0, "ARB": 0.95,
    }

    for idx_c, c in enumerate(crypto_coins):
        px = coin_base_px[c]
        beta = coin_betas[c]
        c_oh: Dict[str, BarOHLC] = {}
        c_hf: Dict[str, Decimal] = {}
        c_bf: Dict[str, Decimal] = {}
        c_nt: Dict[str, Decimal] = {}

        # Schedule deterministic unlock notices for alts (days 75 + offset, spaced every 55 days)
        event_windows: set[int] = set()
        if c not in ("BTC", "ETH"):
            base_ev = 72 + (idx_c * 7) % 35
            while base_ev < num_days - 10:
                c_nt[dates[base_ev]] = D("0.0250")
                for k_ev in range(base_ev + 1, min(num_days, base_ev + 9)):
                    event_windows.add(k_ev)
                base_ev += 58

        prev_idio = 0.0
        # Coin-specific carry regime (persistent positive vs negative funding tiers)
        carry_bias = 0.00055 if idx_c % 3 == 0 else (-0.00018 if idx_c % 3 == 1 else 0.00015)

        for i, d in enumerate(dates):
            # Mild idiosyncratic mean reversion + gentle unlock supply pressure on scheduled windows
            unlock_drag = -0.0045 if i in event_windows else 0.0
            idio = -0.20 * prev_idio + rng.gauss(0.0, 0.015) + unlock_drag
            prev_idio = idio
            r = max(-0.28, min(0.35, beta * mkt_factor[i] + idio))
            open_px = px
            close_px = max(0.001, px * (1.0 + r))
            hi_px = max(open_px, close_px) * (1.0 + abs(rng.gauss(0.0, 0.008)))
            lo_px = min(open_px, close_px) * max(0.7, 1.0 - abs(rng.gauss(0.0, 0.008)))
            c_oh[d] = BarOHLC(
                open=_dec_from_boundary_scalar(open_px, f"o[{c}][{d}]"),
                high=_dec_from_boundary_scalar(hi_px, f"h[{c}][{d}]"),
                low=_dec_from_boundary_scalar(lo_px, f"l[{c}][{d}]"),
                close=_dec_from_boundary_scalar(close_px, f"c[{c}][{d}]"),
                volume=D("50000000"),
            )
            px = close_px

            hf_f = carry_bias + 0.00015 * math.sin(i / 28.0 + idx_c) + rng.gauss(0.0, 0.00010)
            bf_f = 0.75 * hf_f + rng.gauss(0.0, 0.00008)
            c_hf[d] = _dec_from_boundary_scalar(hf_f, f"hf[{c}][{d}]")
            c_bf[d] = _dec_from_boundary_scalar(bf_f, f"bf[{c}][{d}]")

        hl_ohlc[c] = c_oh
        hl_funding[c] = c_hf
        bn_funding[c] = c_bf
        unlock_notices[c] = c_nt

    macro_closes: Dict[str, Dict[str, Decimal]] = {}
    macro_base_px = {"GLD": 245.0, "SLV": 30.0, "SPY": 565.0, "QQQ": 485.0, "TLT": 92.0, "UUP": 28.5}
    for m_idx, a in enumerate(macro_assets):
        px = macro_base_px[a]
        mc: Dict[str, Decimal] = {}
        is_defensive = a in ("GLD", "SLV", "TLT", "UUP")
        drift = 0.00055 if a in ("GLD", "SPY", "QQQ") else 0.00020
        for i, d in enumerate(dates):
            base_r = safe_haven_factor[i] if is_defensive else macro_factor[i]
            r = max(-0.08, min(0.08, drift + base_r + rng.gauss(0.0, 0.004 + 0.0005 * m_idx)))
            px = max(1.0, px * (1.0 + r))
            mc[d] = _dec_from_boundary_scalar(px, f"mc[{a}][{d}]")
        macro_closes[a] = mc

    return MultiPillarMarketPanel(
        dates=dates,
        crypto_coins=crypto_coins,
        hl_ohlc=hl_ohlc,
        hl_funding=hl_funding,
        binance_funding=bn_funding,
        macro_assets=macro_assets,
        macro_closes=macro_closes,
        unlock_notices=unlock_notices,
        data_origin=ORIGIN_OFFLINE_SYNTHETIC,
        source_summary={
            "mode": ORIGIN_OFFLINE_SYNTHETIC,
            "crypto_coins_count": len(crypto_coins),
            "macro_assets_count": len(macro_assets),
            "total_days": len(dates),
            "unlock_notices_count": sum(len(v) for v in unlock_notices.values()),
            "seed": seed,
        },
    )


def _assert_safe_read_path(path: Path) -> None:
    parts_low = {p.lower() for p in path.parts}
    bad = parts_low & FORBIDDEN_PATH_PARTS
    if bad:
        raise MasterFundABv2Error("FORBIDDEN_READ_PATH", f"Refusing forbidden path segment(s): {sorted(bad)}")


def resolve_local_data_dir(explicit: Optional[Path | str] = None) -> Optional[Path]:
    """Locate local ``data/`` lake read-only (including worktree parent checkout); returns None if absent."""
    if explicit is not None:
        p = Path(explicit).resolve()
        if (p / "hl" / "d1").is_dir() and (p / "funding").is_dir():
            return p
        return None

    candidates: List[Path] = [
        Path.cwd() / "data",
        Path(__file__).resolve().parents[2] / "data",
    ]
    git_marker = Path(__file__).resolve().parents[2] / ".git"
    if git_marker.is_file():
        try:
            text = git_marker.read_text(encoding="utf-8", errors="ignore").strip()
            if text.lower().startswith("gitdir:"):
                gd = Path(text.split(":", 1)[1].strip())
                if not gd.is_absolute():
                    gd = (git_marker.parent / gd).resolve()
                if gd.parent.name == "worktrees" and gd.parent.parent.name == ".git":
                    candidates.append(gd.parent.parent.parent / "data")
        except OSError:
            pass

    for cand in candidates:
        if (cand / "hl" / "d1").is_dir() and (cand / "funding").is_dir():
            return cand.resolve()
    return None


def _load_v1_master_fund_anchor(data_dir: Path) -> Optional[Dict[str, Any]]:
    """Optionally read viewer-safe scalar summary from state/master_fund_ab.json next to data/."""
    cand = data_dir.parent / "state" / "master_fund_ab.json"
    if not cand.is_file() or cand.is_symlink():
        return None
    try:
        blob = json.loads(cand.read_text(encoding="utf-8"))
        return blob if isinstance(blob, dict) and blob.get("schema") == "apex.master_fund_ab.v1" else None
    except Exception:
        return None


def load_real_local_lake_panel(
    data_dir: Path,
    *,
    start_date: str = REAL_WINDOW_START,
    end_date: str = REAL_WINDOW_END,
) -> MultiPillarMarketPanel:
    """Read-only loader for real local ``data/`` parquets across all 5 pillars (strictly exact Decimal)."""
    import pandas as pd

    from apex import holdout_guard as HG  # W62 F6: date-window guard, not only folder names

    def _dev_only(obj: Any, dataset: str) -> Any:
        clean = HG.clip_to_development(obj, dataset=dataset)
        HG.assert_no_holdout_rows(clean.index, HOLDOUT_GUARD_PURPOSE, dataset=dataset)
        return clean

    root = Path(data_dir).resolve()
    _assert_safe_read_path(root)
    hl_d1_dir = root / "hl" / "d1"
    fdir = root / "funding"
    if not hl_d1_dir.is_dir() or not fdir.is_dir():
        raise FileNotFoundError("Local data lake missing hl/d1 or funding directory")

    hl_fund_coins = {f.stem[len("hyperliquid_") :] for f in fdir.glob("hyperliquid_*.parquet")}
    selected_coins = [c for c in PREFERRED_CRYPTO_COINS if c in hl_fund_coins and (hl_d1_dir / f"{c}.parquet").is_file()]
    if len(selected_coins) < 8:
        extras = sorted(c for c in hl_fund_coins if c not in selected_coins and (hl_d1_dir / f"{c}.parquet").is_file())
        selected_coins.extend(extras[: max(0, 12 - len(selected_coins))])

    hl_ohlc: Dict[str, Dict[str, BarOHLC]] = {}
    hl_funding: Dict[str, Dict[str, Decimal]] = {}
    bn_funding: Dict[str, Dict[str, Decimal]] = {}
    unlock_notices: Dict[str, Dict[str, Decimal]] = {}
    kept_coins: List[str] = []
    all_dates_set: set[str] = set()

    for coin in selected_coins:
        p_px = hl_d1_dir / f"{coin}.parquet"
        p_hf = fdir / f"hyperliquid_{coin}.parquet"
        _assert_safe_read_path(p_px)
        _assert_safe_read_path(p_hf)
        df_px = pd.read_parquet(p_px)
        if not {"o", "h", "l", "c"}.issubset(df_px.columns):
            continue
        idx = pd.to_datetime(df_px.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_convert("UTC").tz_localize(None)
        df_px = df_px.copy()
        df_px.index = idx.floor("D")
        df_px = df_px[~df_px.index.duplicated(keep="last")].sort_index()
        df_px = _dev_only(df_px.loc[start_date:end_date], f"hl/d1/{coin}.parquet")
        if len(df_px) < 120:
            continue

        c_oh: Dict[str, BarOHLC] = {}
        for ts, row in df_px.iterrows():
            ov, hv, lv, cv = float(row["o"]), float(row["h"]), float(row["l"]), float(row["c"])
            vv = float(row["v"]) if "v" in df_px.columns and pd.notna(row["v"]) else 0.0
            if not (math.isfinite(ov) and math.isfinite(hv) and math.isfinite(lv) and math.isfinite(cv)):
                continue
            if not (ov > 0 and hv > 0 and lv > 0 and cv > 0):
                continue
            ds = ts.strftime("%Y-%m-%d")
            c_oh[ds] = BarOHLC(
                open=_dec_from_boundary_scalar(ov, f"o[{coin}][{ds}]"),
                high=_dec_from_boundary_scalar(max(ov, hv, lv, cv), f"h[{coin}][{ds}]"),
                low=_dec_from_boundary_scalar(min(ov, hv, lv, cv), f"l[{coin}][{ds}]"),
                close=_dec_from_boundary_scalar(cv, f"c[{coin}][{ds}]"),
                volume=_dec_from_boundary_scalar(max(0.0, vv if math.isfinite(vv) else 0.0), f"v[{coin}][{ds}]"),
            )

        df_hf = pd.read_parquet(p_hf)
        c_hf: Dict[str, Decimal] = {}
        if "rate" in df_hf.columns and len(df_hf) > 0:
            hf_idx = pd.to_datetime(df_hf.index)
            if getattr(hf_idx, "tz", None) is not None:
                hf_idx = hf_idx.tz_convert("UTC").tz_localize(None)
            hf_s = df_hf["rate"].astype(float).copy()
            hf_s.index = hf_idx
            hf_s = hf_s[~hf_s.index.duplicated(keep="last")].sort_index()
            hf_days = (hf_s.index.round("h") - pd.Timedelta(hours=1)).floor("D")
            hf_daily = _dev_only(hf_s.groupby(hf_days).sum().loc[start_date:end_date], f"funding/hyperliquid_{coin}.parquet")
            for ts, val in hf_daily.items():
                if pd.notna(val) and math.isfinite(float(val)):
                    c_hf[ts.strftime("%Y-%m-%d")] = _dec_from_boundary_scalar(float(val), f"hf[{coin}]")

        c_bf: Dict[str, Decimal] = {}
        bf_files = sorted(fdir.glob(f"binance_{coin}USDT*.parquet"))
        bf_parts = []
        for p_bf in bf_files:
            _assert_safe_read_path(p_bf)
            df_b = pd.read_parquet(p_bf)
            if "rate" in df_b.columns:
                bf_parts.append(df_b["rate"].astype(float))
        if bf_parts:
            bf_s = pd.concat(bf_parts).sort_index()
            bf_idx = pd.to_datetime(bf_s.index)
            if getattr(bf_idx, "tz", None) is not None:
                bf_idx = bf_idx.tz_convert("UTC").tz_localize(None)
            bf_s.index = bf_idx
            bf_s = bf_s[~bf_s.index.duplicated(keep="last")].sort_index()
            bf_daily = _dev_only(bf_s.groupby(bf_s.index.round("h").floor("D")).sum().loc[start_date:end_date], f"funding/binance_{coin}USDT.parquet")
            for ts, val in bf_daily.items():
                if pd.notna(val) and math.isfinite(float(val)):
                    c_bf[ts.strftime("%Y-%m-%d")] = _dec_from_boundary_scalar(float(val), f"bf[{coin}]")

        # Causal P05 unlock schedule notices stamped at T - 7 days
        c_nt: Dict[str, Decimal] = {}
        p_u = root / "unlocks" / f"{coin}.parquet"
        if p_u.is_file():
            _assert_safe_read_path(p_u)
            try:
                df_u = pd.read_parquet(p_u)
                col_u = "unlocked" if "unlocked" in df_u.columns else (df_u.columns[0] if len(df_u.columns) > 0 else None)
                if col_u is not None and len(df_u) > 2:
                    uidx = pd.to_datetime(df_u.index)
                    if getattr(uidx, "tz", None) is not None:
                        uidx = uidx.tz_convert("UTC").tz_localize(None)
                    us = df_u[col_u].astype(float).copy()
                    us.index = uidx.floor("D")
                    us = us[~us.index.duplicated(keep="last")].sort_index()
                    prev_v = us.shift(1)
                    step_frac = (us - prev_v) / prev_v.replace(0.0, float("nan"))
                    for ts, frac in step_frac.items():
                        if pd.notna(frac) and math.isfinite(float(frac)) and float(frac) >= 0.01:
                            notice_day = (ts - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
                            if start_date <= notice_day <= end_date:
                                c_nt[notice_day] = _dec_from_boundary_scalar(min(1.0, float(frac)), f"ul[{coin}]")
            except Exception:
                c_nt = {}

        if c_oh and c_hf:
            hl_ohlc[coin] = c_oh
            hl_funding[coin] = c_hf
            bn_funding[coin] = c_bf
            unlock_notices[coin] = c_nt
            kept_coins.append(coin)
            all_dates_set.update(c_oh.keys())

    if "BTC" not in hl_ohlc or len(kept_coins) < 6:
        raise MasterFundABv2Error("REAL_LAKE_INSUFFICIENT_COINS", f"Found only {len(kept_coins)} valid HL coins")

    # Build contiguous calendar dates from BTC closes
    btc_dates = sorted(hl_ohlc["BTC"].keys())
    if len(btc_dates) < 160:
        raise MasterFundABv2Error("REAL_LAKE_INSUFFICIENT_DAYS", f"BTC has only {len(btc_dates)} days in window")

    # Load P06 Gold / Macro ETFs (forward-filled across weekends strictly causally from prior close)
    macro_closes: Dict[str, Dict[str, Decimal]] = {}
    kept_macro: List[str] = []
    etf_live_dir = root / "etf_live"
    etf_dir = root / "etf"
    for sym in PREFERRED_MACRO_ASSETS:
        df_m = None
        p_pq = etf_live_dir / f"{sym}_D1.parquet"
        p_csv = etf_dir / f"{sym}_D1.csv"
        if p_pq.is_file():
            _assert_safe_read_path(p_pq)
            df_m = pd.read_parquet(p_pq)
        elif p_csv.is_file():
            _assert_safe_read_path(p_csv)
            df_m = pd.read_csv(p_csv, index_col=0, parse_dates=True)
        if df_m is None or len(df_m) < 60:
            continue
        col_c = next((c for c in ("close", "Close", "c") if c in df_m.columns), None)
        if col_c is None:
            continue
        midx = pd.to_datetime(df_m.index)
        if getattr(midx, "tz", None) is not None:
            midx = midx.tz_convert("UTC").tz_localize(None)
        ms = df_m[col_c].astype(float).copy()
        ms.index = midx.floor("D")
        ms = ms[~ms.index.duplicated(keep="last")].sort_index()
        # Causal forward-fill onto crypto daily calendar (weekends carry Friday's closed bar strictly)
        raw_map: Dict[str, Decimal] = {}
        for ts, val in ms.loc["2023-12-01":end_date].items():
            if pd.notna(val) and math.isfinite(float(val)) and float(val) > 0:
                raw_map[ts.strftime("%Y-%m-%d")] = _dec_from_boundary_scalar(float(val), f"m[{sym}]")
        if not raw_map:
            continue
        aligned: Dict[str, Decimal] = {}
        last_px: Optional[Decimal] = None
        # Seed last_px strictly from dates <= btc_dates[0]
        pre_days = [k for k in sorted(raw_map.keys()) if k <= btc_dates[0]]
        if pre_days:
            last_px = raw_map[pre_days[-1]]
        for ds in btc_dates:
            if ds in raw_map:
                last_px = raw_map[ds]
            if last_px is not None:
                aligned[ds] = last_px
        if len(aligned) >= 120:
            macro_closes[sym] = aligned
            kept_macro.append(sym)

    return MultiPillarMarketPanel(
        dates=tuple(btc_dates),
        crypto_coins=tuple(sorted(kept_coins)),
        hl_ohlc=hl_ohlc,
        hl_funding=hl_funding,
        binance_funding=bn_funding,
        macro_assets=tuple(kept_macro),
        macro_closes=macro_closes,
        unlock_notices=unlock_notices,
        data_origin=ORIGIN_REAL_LOCAL_LAKE,
        source_summary={
            "mode": ORIGIN_REAL_LOCAL_LAKE,
            "crypto_coins_count": len(kept_coins),
            "macro_assets_count": len(kept_macro),
            "total_days": len(btc_dates),
            "unlock_notices_count": sum(len(v) for v in unlock_notices.values()),
            "window_start": btc_dates[0],
            "window_end": btc_dates[-1],
        },
    )


def run_master_fund_ab_v2_upgrade(
    *,
    data_dir: Optional[Path | str] = None,
    as_of_ms: int = DEFAULT_AS_OF_MS,
    force_synthetic: bool = False,
    out_path: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Run the full Master Fund A/B v2 upgrade experiment (real local lake or deterministic CI fixture)."""
    v1_ref: Optional[Dict[str, Any]] = None
    if force_synthetic:
        panel = build_synthetic_multi_pillar_panel()
    else:
        resolved = resolve_local_data_dir(data_dir)
        if resolved is not None:
            try:
                panel = load_real_local_lake_panel(resolved)
                v1_ref = _load_v1_master_fund_anchor(resolved)
            except Exception:
                panel = build_synthetic_multi_pillar_panel()
        else:
            panel = build_synthetic_multi_pillar_panel()

    report = build_master_fund_ab_v2_report(panel, as_of_ms=as_of_ms, v1_reference=v1_ref)
    if not verify_master_fund_ab_v2_snapshot(report):
        raise MasterFundABv2Error("SELF_VERIFY_FAILED", "Generated Master Fund A/B v2 snapshot failed verification")
    if out_path is not None:
        write_master_fund_ab_v2_snapshot(report, out_path)
    return report


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.fund.master_fund_ab_v2_upgrade",
        description="APEX Wave 52-6 Master Fund A/B v2 Institutional Upgrade Lab (Pure Lane A, PAPER_SHADOW_ONLY).",
    )
    parser.add_argument("--data-dir", type=Path, default=None, help="Optional read-only local data/ directory")
    parser.add_argument("--synthetic", action="store_true", help="Force deterministic OFFLINE_SYNTHETIC_FIXTURE")
    parser.add_argument("--as-of-ms", type=int, default=DEFAULT_AS_OF_MS, help="Deterministic UTC epoch ms")
    parser.add_argument("--out", type=Path, default=None, help="Optional output JSON path")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print full sealed JSON to stdout")
    args = parser.parse_args(argv)

    rep = run_master_fund_ab_v2_upgrade(
        data_dir=args.data_dir,
        as_of_ms=args.as_of_ms,
        force_synthetic=args.synthetic,
        out_path=args.out,
    )
    if args.as_json:
        print(json.dumps(rep, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False))
    else:
        d = rep["before_vs_after_delta"]
        print(
            f"{SCHEMA} | origin={rep['data_origin']} | verdict={rep['overall_verdict']} | "
            f"bars={rep['bars_passed_count']}/{rep['bars_total_count']} (passed={rep['bars_passed']}) | "
            f"ab_superior={rep['ab_superiority_confirmed']} | "
            f"sr_delta={d['sharpe_delta_full_1x']} | oos_sr_delta={d['sharpe_delta_oos_1x']} | "
            f"fee_saved_bps={d['net_fee_bps_saved']} | pbo={d['cscv_pbo_full_1x']} | "
            f"dsr={rep['upgraded_b']['full_1x']['dsr']} | sha12={rep['snapshot_sha256'][:12]}"
        )
        if rep["failed_bars"]:
            print(f"  failed_bars: {', '.join(rep['failed_bars'])}")
    return 0


__all__ = [
    "BAR_CSCV_PBO_MAX",
    "BAR_DEV_SHARPE_MIN",
    "BAR_DSR_MIN",
    "BAR_MAX_DD_PCT_MAX",
    "BAR_OOS_SHARPE_MIN",
    "BAR_PAIRED_T_MIN",
    "BarOHLC",
    "DEFAULT_AS_OF_MS",
    "EXECUTION_MODE",
    "HL_MAKER_ALO_FEE_BP",
    "HL_MAKER_BLENDED_ONE_WAY_BP",
    "HL_MAKER_BLENDED_RT_BP",
    "HL_TAKER_FEE_BP",
    "HL_TAKER_ONE_WAY_BP",
    "HL_TAKER_RT_BP",
    "HL_TAKER_SLIP_BP",
    "LIVE_ORDER_CAPABLE",
    "MAKER_ALO_FILL_HAIRCUT",
    "MasterFundABv2Error",
    "MultiPillarMarketPanel",
    "ORIGIN_OFFLINE_SYNTHETIC",
    "ORIGIN_REAL_LOCAL_LAKE",
    "PAPER_SHADOW_ONLY",
    "PILLAR_ORDER",
    "PILLAR_P01",
    "PILLAR_P03",
    "PILLAR_P05",
    "PILLAR_P06",
    "PILLAR_P14",
    "PortfolioPolicyConfig",
    "SCHEMA",
    "VALID_DATA_ORIGINS",
    "VIEWER_SAFE",
    "WAVE",
    "build_master_fund_ab_v2_report",
    "build_synthetic_multi_pillar_panel",
    "canonical_json",
    "compute_ab_v2_sha256",
    "compute_cscv_pbo_decimal",
    "compute_p01_core_perps_weights",
    "compute_p03_funding_basis_weights",
    "compute_p05_events_weights",
    "compute_p06_hip3_gold_macro_weights",
    "compute_p14_hl_maker_residual_weights",
    "compute_paired_delta_decimal",
    "compute_return_metrics_decimal",
    "live_order_capable",
    "load_real_local_lake_panel",
    "main",
    "prove_master_fund_ab_v2_causality",
    "resolve_local_data_dir",
    "run_master_fund_ab_v2_upgrade",
    "simulate_portfolio_policy",
    "verify_master_fund_ab_v2_snapshot",
    "write_master_fund_ab_v2_snapshot",
]

if __name__ == "__main__":
    raise SystemExit(main())
