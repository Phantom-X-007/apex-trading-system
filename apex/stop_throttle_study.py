"""Track F #5 — Stop/Throttle Regime Study (Freeing Books from 99%-Binding Throttle & Tight 10% Stops).

Pure, causal, deterministic, exact-`Decimal` comparative research harness implementing
`docs/APEX_MASTER_STRATEGY.md` Section 14C (Table A & Top-10 #5) and
`docs/pending/stop_throttle_regime_study.md`.

Why this exists:
  In `cap_study` (HL_EDGE #119, 2024-02-01..2025-11-10, 649 dev days):
    - The legacy continuous drawdown throttle (`dynamic.throttle`: k = mult * max(0, 1 - dd / 0.25))
      bound on 645 / 649 dev days (99.4%), starving the book whenever equity sat even slightly
      below peak so every evaluation measured the throttle instead of the strategy.
    - Flat 10% exchange stops fired 2,825 times across the multi-coin book in replay, bleeding
      massive taker+slippage whipsaw fee drag on routine crypto volatility.

Four policy regimes evaluated side-by-side on identical raw target weights & market data:
  1. `LEGACY_ALWAYS_ON_THROTTLE_10PCT_STOP` (baseline: continuous DD/25% throttle + flat 10% stop)
  2. `WIDER_ATR_STOP_3X_REGIME_THROTTLE` (causal 3.0x ATR(20) stop + regime throttle ONLY when
     BTC < MA200 OR Box-spread stress >= 100 bp)
  3. `WIDER_ATR_STOP_4X_REGIME_THROTTLE` (causal 4.0x ATR(20) stop + same regime throttle)
  4. `NO_THROTTLE_WIDER_STOP_CONTROL` (unthrottled control + causal 4.0x ATR(20) stop)

Hard invariants:
  - `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`. Zero `apex.live`,
    zero network I/O, zero keys, zero order paths.
  - Exact `decimal.Decimal` arithmetic (50-digit context); raw `float`, `bool`,
    `NaN`, `sNaN`, `Inf`, `-Inf`, non-positive prices, invalid OHLC ordering,
    negative ATR, and negative fees fail closed.
  - Risk reductions only: throttle multiplier strictly in [0, 1]; missing/stale
    box-spread stress fails closed to stressed throttle (`0.50x`).
  - No mid fills: stops fill at gap-adjusted trigger `min(trigger, open)` (long) or
    `max(trigger, open)` (short) plus stop-market exit fee+slippage, and re-entry pays
    rebalance taker+slippage.
  - Strictly causal `prefix_sha256` invariance proof across all 4 regimes.
  - Development window (`2024-02-01..2025-11-10`, 649 days) ONLY by default; holdout
    (`2025-11-11..2026-09-30`) remains LOCKED.

CLI:
  python -m apex.stop_throttle_study [--data-dir path/to/data] [--offline-sample] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from apex.trials import REGISTRY_TRIALS

# --------------------------------------------------------------------------- safety & schema markers
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.stop_throttle_study.v1"

# Exact policy regime identifiers (Task F #5 specification)
POLICY_LEGACY: str = "LEGACY_ALWAYS_ON_THROTTLE_10PCT_STOP"
POLICY_ATR3X_REGIME: str = "WIDER_ATR_STOP_3X_REGIME_THROTTLE"
POLICY_ATR4X_REGIME: str = "WIDER_ATR_STOP_4X_REGIME_THROTTLE"
POLICY_CONTROL_NO_THROTTLE: str = "NO_THROTTLE_WIDER_STOP_CONTROL"

ALL_POLICIES: Tuple[str, ...] = (
    POLICY_LEGACY,
    POLICY_ATR3X_REGIME,
    POLICY_ATR4X_REGIME,
    POLICY_CONTROL_NO_THROTTLE,
)

# --------------------------------------------------------------------------- numeric context & constants
_CALC_PREC: int = 50
_CALC_CTX = Context(prec=_CALC_PREC)

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_HALF = Decimal("0.5")
_HUNDRED = Decimal("100")
_TEN_THOUSAND = Decimal("10000")
_MAX_ABS = Decimal("1e18")

_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")
_Q8 = Decimal("0.00000001")

_SQRT2 = Decimal("1.4142135623730950488016887242096980785697")
_SQRT_PI = Decimal("1.7724538509055160272981674833411451827975")
_TWO_OVER_SQRT_PI = Decimal("1.1283791670955125738961589031215451716881")
_INV_SQRT_2PI = Decimal("0.3989422804014326779399460599343818684759")
_EULER_GAMMA = Decimal("0.5772156649015328606065120900824024310422")
_E = Decimal("2.7182818284590452353602874713526624977572")

DAY_COUNT_365 = Decimal("365")
SQRT_365 = _CALC_CTX.sqrt(DAY_COUNT_365)
FIRM_SR_SD = Decimal("0.91")
FIRM_VAR_SR_DAILY = (FIRM_SR_SD * FIRM_SR_SD) / DAY_COUNT_365

# Exact cap_study (#119) development / locked-holdout split
DEV_START: str = "2024-02-01"
DEV_END: str = "2025-11-10"
HOLDOUT_START: str = "2025-11-11"
HOLDOUT_END: str = "2026-09-30"

# One-shot holdout lock marker & unsoftened pre-registered verdict thresholds
HOLDOUT_MARKER: str = "HOLDOUT_OPENED_2026_11_29"
DEFAULT_HOLDOUT_DOC: Path = Path("docs/pending/stop_throttle_regime_study.md")
PRE_REGISTERED_WINNER: str = POLICY_ATR4X_REGIME
HOLDOUT_MIN_SHARPE = Decimal("0.50")                   # GROUND_TRUTH.md §5 holdout bar
HOLDOUT_MAX_BIND_PCT = Decimal("35")                   # docs/pending/stop_throttle_regime_study.md §2
HOLDOUT_MIN_STOP_REDUCTION_PCT = Decimal("75")         # >= 75% reduction in stop fires vs legacy
HOLDOUT_MIN_FEE_DRAG_REDUCTION_PCT = Decimal("75")     # >= 75% reduction in whipsaw fee drag vs legacy

# Policy parameters (fixed before any run, docs/pending/stop_throttle_regime_study.md)
LEGACY_TURBO_DD = Decimal("0.25")              # apex/live/dynamic.py:TURBO_DD = 25%
LEGACY_FLAT_STOP_PCT = Decimal("0.10")         # cap_study STUDY_STOP = 10%
ATR_WINDOW: int = 20                           # Causal ATR(20)
ATR_MULT_3X = Decimal("3.0")
ATR_MULT_4X = Decimal("4.0")
MIN_ATR_STOP_PCT = Decimal("0.05")             # Lower floor for quiet assets
MAX_ATR_STOP_PCT = Decimal("0.60")             # Upper cap for extreme-vol assets
FALLBACK_ATR_STOP_PCT = Decimal("0.20")        # Causal fallback during first < 20 bars

BTC_MA200_WINDOW: int = 200
BOX_STRESS_THRESHOLD_BP = Decimal("100")       # >= 100 bp triggers regime throttle
BOX_STRESS_CRISIS_BP = Decimal("130")          # >= 130 bp crisis level -> 0.25x
NY_FED_BASELINE_BOX_STRESS_BP = Decimal("35")  # NY Fed 1996-2023 average

REGIME_NORMAL_MULT = Decimal("1.00")
REGIME_STRESS_MULT = Decimal("0.50")           # Single trigger: BTC < MA200 OR box >= 100bp
REGIME_CRISIS_MULT = Decimal("0.25")           # Dual trigger: BOTH BTC < MA200 AND box >= 100bp, or box >= 130bp

# Realistic Hyperliquid execution costs (docs/GROUND_TRUTH.md §1.1)
HL_PERP_TAKER_BP = Decimal("4.5")
SLIP_LARGE_BP = Decimal("2.0")
SLIP_SMALL_BP = Decimal("6.0")
STOP_MARKET_SLIP_BP = Decimal("6.0")           # Conservative stop-market exit slippage

# Default real-data liquid perp basket (20 major liquid coins)
DEFAULT_LIQUID_COINS: Tuple[str, ...] = (
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT",
    "LTCUSDT", "DOTUSDT", "NEARUSDT", "ATOMUSDT", "AAVEUSDT",
    "UNIUSDT", "APTUSDT", "ARBUSDT", "OPUSDT", "INJUSDT",
)
TOP_LARGE_COINS: frozenset[str] = frozenset({
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT",
})


# --------------------------------------------------------------------------- exceptions
class StopThrottleValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic error code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


# --------------------------------------------------------------------------- strict Decimal helpers
def _require_decimal(
    value: Any,
    *,
    name: str,
    allow_zero: bool = True,
    allow_negative: bool = False,
) -> Decimal:
    """Reject raw Python floats, bools, NaN, sNaN, Inf, -Inf, and out-of-range values fail-closed."""
    if isinstance(value, bool):
        raise StopThrottleValidationError("INVALID_TYPE_BOOL", f"{name} must be Decimal/int/str, got bool.")
    if isinstance(value, float):
        raise StopThrottleValidationError(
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
            raise StopThrottleValidationError("EMPTY_DECIMAL_STRING", f"{name} is empty string.")
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise StopThrottleValidationError("INVALID_DECIMAL", f"{name}={value!r} is not a valid Decimal.") from exc
    else:
        raise StopThrottleValidationError("INVALID_TYPE", f"{name} must be Decimal/int/str, got {type(value).__name__}.")

    if dec.is_nan() or dec.is_snan() or dec.is_infinite():
        raise StopThrottleValidationError("NON_FINITE_DECIMAL", f"{name} is non-finite ({dec!r}).")
    if abs(dec) > _MAX_ABS:
        raise StopThrottleValidationError("OUT_OF_RANGE_DECIMAL", f"{name}={dec} exceeds safety bound.")
    if not allow_negative and dec < _ZERO:
        raise StopThrottleValidationError("NEGATIVE_VALUE", f"{name} must be non-negative, got {dec}.")
    if not allow_zero and dec == _ZERO:
        raise StopThrottleValidationError("ZERO_VALUE", f"{name} must be strictly positive, got 0.")
    return dec


def _q2(v: Decimal) -> Decimal:
    return v.quantize(_Q2, rounding=ROUND_HALF_EVEN)


def _q4(v: Decimal) -> Decimal:
    return v.quantize(_Q4, rounding=ROUND_HALF_EVEN)


def _q6(v: Decimal) -> Decimal:
    return v.quantize(_Q6, rounding=ROUND_HALF_EVEN)


def _q8(v: Decimal) -> Decimal:
    return v.quantize(_Q8, rounding=ROUND_HALF_EVEN)


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# --------------------------------------------------------------------------- pure Decimal normal CDF/PPF for DSR
def _dec_erf(x: Decimal) -> Decimal:
    if x == _ZERO:
        return _ZERO
    sign = -_ONE if x < _ZERO else _ONE
    z = abs(x)
    if z >= Decimal("10"):
        return sign
    with localcontext(_CALC_CTX):
        if z <= Decimal("3.5"):
            z2 = _TWO * z * z
            term = z
            total = z
            tol = Decimal("1e-28")
            k = 1
            while True:
                term = term * z2 / Decimal(2 * k + 1)
                total += term
                if term < tol:
                    break
                k += 1
            val = _TWO_OVER_SQRT_PI * (-(z * z)).exp() * total
            return sign * min(val, _ONE)
        tiny = Decimal("1e-36")
        tol = Decimal("1e-26")
        f = z
        c = f
        d = _ZERO
        for n in range(1, 150):
            a_n = Decimal(n) * _HALF
            d = z + a_n * d
            if d == _ZERO:
                d = tiny
            c = z + a_n / c
            if c == _ZERO:
                c = tiny
            d = _ONE / d
            delta = c * d
            f = f * delta
            if abs(delta - _ONE) < tol:
                break
        erfc_z = (-(z * z)).exp() / (_SQRT_PI * f)
        return sign * max(_ZERO, min(_ONE, _ONE - erfc_z))


def _dec_norm_cdf(x: Decimal) -> Decimal:
    with localcontext(_CALC_CTX):
        return _HALF * (_ONE + _dec_erf(x / _SQRT2))


def _dec_norm_pdf(x: Decimal) -> Decimal:
    with localcontext(_CALC_CTX):
        return _INV_SQRT_2PI * (-_HALF * x * x).exp()


def _dec_norm_ppf(p: Decimal) -> Decimal:
    if p == _HALF:
        return _ZERO
    with localcontext(_CALC_CTX):
        sign = _ONE if p > _HALF else -_ONE
        q = _ONE - p if p > _HALF else p
        t = (-_TWO * q.ln()).sqrt()
        x0 = t - (
            Decimal("2.515517") + Decimal("0.802853") * t + Decimal("0.010328") * t * t
        ) / (
            _ONE + Decimal("1.432788") * t + Decimal("0.189269") * t * t + Decimal("0.001308") * t * t * t
        )
        x = sign * x0
        for _ in range(10):
            err = _dec_norm_cdf(x) - p
            pdf = _dec_norm_pdf(x)
            if pdf == _ZERO:
                break
            step = err / pdf
            x -= step
            if abs(step) < Decimal("1e-22"):
                break
        return x


# --------------------------------------------------------------------------- data contracts
@dataclass(frozen=True)
class OHLCBar:
    """Validated daily OHLC bar in exact Decimal (fail-closed on inconsistent OHLC)."""
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal

    def __post_init__(self) -> None:
        o = _require_decimal(self.open, name="open", allow_zero=False, allow_negative=False)
        h = _require_decimal(self.high, name="high", allow_zero=False, allow_negative=False)
        lo = _require_decimal(self.low, name="low", allow_zero=False, allow_negative=False)
        c = _require_decimal(self.close, name="close", allow_zero=False, allow_negative=False)
        if lo > h:
            raise StopThrottleValidationError("INVALID_OHLC_LOW_GT_HIGH", f"low={lo} > high={h}.")
        if lo > o or lo > c:
            raise StopThrottleValidationError("INVALID_OHLC_LOW", f"low={lo} exceeds open={o} or close={c}.")
        if h < o or h < c:
            raise StopThrottleValidationError("INVALID_OHLC_HIGH", f"high={h} below open={o} or close={c}.")
        object.__setattr__(self, "open", o)
        object.__setattr__(self, "high", h)
        object.__setattr__(self, "low", lo)
        object.__setattr__(self, "close", c)


@dataclass(frozen=True)
class PolicySpec:
    """Immutable definition of one stop/throttle policy regime."""
    policy_id: str
    throttle_mode: str              # "LEGACY_DD" | "REGIME_GATE" | "NONE"
    stop_mode: str                  # "FLAT_PCT" | "ATR_MULT"
    flat_stop_pct: Decimal = LEGACY_FLAT_STOP_PCT
    atr_mult: Decimal = ATR_MULT_3X
    turbo_dd: Decimal = LEGACY_TURBO_DD
    box_stress_threshold_bp: Decimal = BOX_STRESS_THRESHOLD_BP
    box_stress_crisis_bp: Decimal = BOX_STRESS_CRISIS_BP
    regime_stress_mult: Decimal = REGIME_STRESS_MULT
    regime_crisis_mult: Decimal = REGIME_CRISIS_MULT
    min_atr_stop_pct: Decimal = MIN_ATR_STOP_PCT
    max_atr_stop_pct: Decimal = MAX_ATR_STOP_PCT
    fallback_atr_stop_pct: Decimal = FALLBACK_ATR_STOP_PCT

    def __post_init__(self) -> None:
        if self.throttle_mode not in ("LEGACY_DD", "REGIME_GATE", "NONE"):
            raise StopThrottleValidationError("INVALID_THROTTLE_MODE", f"Unknown throttle_mode={self.throttle_mode!r}.")
        if self.stop_mode not in ("FLAT_PCT", "ATR_MULT"):
            raise StopThrottleValidationError("INVALID_STOP_MODE", f"Unknown stop_mode={self.stop_mode!r}.")
        _require_decimal(self.flat_stop_pct, name="flat_stop_pct", allow_zero=False, allow_negative=False)
        _require_decimal(self.atr_mult, name="atr_mult", allow_zero=False, allow_negative=False)
        _require_decimal(self.turbo_dd, name="turbo_dd", allow_zero=False, allow_negative=False)
        _require_decimal(self.box_stress_threshold_bp, name="box_stress_threshold_bp", allow_zero=False, allow_negative=False)
        _require_decimal(self.box_stress_crisis_bp, name="box_stress_crisis_bp", allow_zero=False, allow_negative=False)
        sm = _require_decimal(self.regime_stress_mult, name="regime_stress_mult", allow_zero=True, allow_negative=False)
        cm = _require_decimal(self.regime_crisis_mult, name="regime_crisis_mult", allow_zero=True, allow_negative=False)
        if sm > _ONE or cm > _ONE:
            raise StopThrottleValidationError("THROTTLE_MULT_GT_ONE", "Risk throttle multipliers must be <= 1.0 (reductions only).")


def default_policy_specs() -> Dict[str, PolicySpec]:
    """Return the exact 4 registered Track F #5 policy regimes."""
    return {
        POLICY_LEGACY: PolicySpec(
            policy_id=POLICY_LEGACY,
            throttle_mode="LEGACY_DD",
            stop_mode="FLAT_PCT",
            flat_stop_pct=LEGACY_FLAT_STOP_PCT,
            turbo_dd=LEGACY_TURBO_DD,
        ),
        POLICY_ATR3X_REGIME: PolicySpec(
            policy_id=POLICY_ATR3X_REGIME,
            throttle_mode="REGIME_GATE",
            stop_mode="ATR_MULT",
            atr_mult=ATR_MULT_3X,
        ),
        POLICY_ATR4X_REGIME: PolicySpec(
            policy_id=POLICY_ATR4X_REGIME,
            throttle_mode="REGIME_GATE",
            stop_mode="ATR_MULT",
            atr_mult=ATR_MULT_4X,
        ),
        POLICY_CONTROL_NO_THROTTLE: PolicySpec(
            policy_id=POLICY_CONTROL_NO_THROTTLE,
            throttle_mode="NONE",
            stop_mode="ATR_MULT",
            atr_mult=ATR_MULT_4X,
        ),
    }


# --------------------------------------------------------------------------- causal indicators (ATR20, MA200, stop trigger)
def compute_causal_atr_pct_series(
    dates: Sequence[str],
    bars: Mapping[str, OHLCBar],
    *,
    window: int = ATR_WINDOW,
) -> Dict[str, Optional[Decimal]]:
    """Strictly causal ATR(window) / close series using ONLY bars <= date t."""
    if isinstance(window, bool) or not isinstance(window, int) or window < 1:
        raise StopThrottleValidationError("INVALID_ATR_WINDOW", f"window must be positive int, got {window!r}.")
    out: Dict[str, Optional[Decimal]] = {}
    tr_hist: List[Decimal] = []
    running_sum = _ZERO
    prev_close: Optional[Decimal] = None

    with localcontext(_CALC_CTX):
        for d in dates:
            bar = bars.get(d)
            if bar is None:
                out[d] = None
                prev_close = None
                continue
            if not isinstance(bar, OHLCBar):
                raise StopThrottleValidationError("INVALID_BAR_TYPE", f"Expected OHLCBar for date {d!r}.")
            if prev_close is None:
                tr = bar.high - bar.low
            else:
                tr = max(
                    bar.high - bar.low,
                    abs(bar.high - prev_close),
                    abs(bar.low - prev_close),
                )
            if tr < _ZERO:
                raise StopThrottleValidationError("NEGATIVE_TR", f"True range negative at {d}: {tr}.")
            tr_hist.append(tr)
            running_sum += tr
            if len(tr_hist) > window:
                running_sum -= tr_hist[len(tr_hist) - window - 1]
            if len(tr_hist) >= window:
                atr = running_sum / Decimal(window)
                out[d] = atr / bar.close
            else:
                out[d] = None
            prev_close = bar.close
    return out


def compute_causal_ma_series(
    dates: Sequence[str],
    closes: Mapping[str, Decimal],
    *,
    window: int = BTC_MA200_WINDOW,
) -> Dict[str, Optional[Decimal]]:
    """Strictly causal simple moving average using ONLY closes <= date t."""
    if isinstance(window, bool) or not isinstance(window, int) or window < 1:
        raise StopThrottleValidationError("INVALID_MA_WINDOW", f"window must be positive int, got {window!r}.")
    out: Dict[str, Optional[Decimal]] = {}
    hist: List[Decimal] = []
    running_sum = _ZERO
    with localcontext(_CALC_CTX):
        for d in dates:
            px = _require_decimal(closes[d], name=f"btc_close[{d}]", allow_zero=False, allow_negative=False)
            hist.append(px)
            running_sum += px
            if len(hist) > window:
                running_sum -= hist[len(hist) - window - 1]
            out[d] = (running_sum / Decimal(window)) if len(hist) >= window else None
    return out


def evaluate_stop_fill(
    weight: Decimal,
    prev_close: Decimal,
    bar: OHLCBar,
    stop_dist: Decimal,
) -> Optional[Decimal]:
    """Check if protective stop triggers on `bar` and return gap-adjusted raw move from prev_close.

    Long (weight > 0): triggers if low <= prev_close * (1 - stop_dist); fills at min(-stop_dist, open/prev_close - 1).
    Short (weight < 0): triggers if high >= prev_close * (1 + stop_dist); fills at max(+stop_dist, open/prev_close - 1).
    Returns None if stop does not trigger.
    """
    w = _require_decimal(weight, name="weight", allow_zero=True, allow_negative=True)
    prev = _require_decimal(prev_close, name="prev_close", allow_zero=False, allow_negative=False)
    dist = _require_decimal(stop_dist, name="stop_dist", allow_zero=False, allow_negative=False)
    if w == _ZERO:
        return None
    with localcontext(_CALC_CTX):
        if w > _ZERO:
            low_move = bar.low / prev - _ONE
            if low_move <= -dist:
                open_move = bar.open / prev - _ONE
                return min(-dist, open_move)
        else:
            high_move = bar.high / prev - _ONE
            if high_move >= dist:
                open_move = bar.open / prev - _ONE
                return max(dist, open_move)
    return None


def compute_throttle_multiplier(
    *,
    policy: PolicySpec,
    equity_dd: Decimal,
    btc_close: Decimal,
    btc_ma200: Optional[Decimal],
    box_stress_bp: Optional[Decimal],
) -> Tuple[Decimal, bool, str]:
    """Compute causal throttle multiplier in [0, 1] plus (is_binding, reason)."""
    dd = _require_decimal(equity_dd, name="equity_dd", allow_zero=True, allow_negative=False)
    btc = _require_decimal(btc_close, name="btc_close", allow_zero=False, allow_negative=False)

    with localcontext(_CALC_CTX):
        if policy.throttle_mode == "NONE":
            return REGIME_NORMAL_MULT, False, "UNTHROTTLED_CONTROL"

        if policy.throttle_mode == "LEGACY_DD":
            mult = max(_ZERO, _ONE - dd / policy.turbo_dd)
            if mult > _ONE:
                mult = _ONE
            binding = mult < _ONE
            return mult, binding, "LEGACY_DD_THROTTLE" if binding else "AT_PEAK"

        # REGIME_GATE: throttle ONLY when BTC < MA200 OR box_stress_bp >= 100bp (or missing stress fail-closed)
        btc_bear = (btc_ma200 is not None) and (btc < btc_ma200)
        if box_stress_bp is None:
            box_stress = True
            box_crisis = False
            stress_missing = True
        else:
            sb = _require_decimal(box_stress_bp, name="box_stress_bp", allow_zero=True, allow_negative=True)
            box_stress = sb >= policy.box_stress_threshold_bp
            box_crisis = sb >= policy.box_stress_crisis_bp
            stress_missing = False

        if box_crisis or (btc_bear and box_stress):
            reason = "CRISIS_BOX_AND_OR_BTC_BEAR"
            return policy.regime_crisis_mult, True, reason
        if btc_bear:
            return policy.regime_stress_mult, True, "BTC_BELOW_MA200"
        if box_stress:
            return (
                policy.regime_stress_mult,
                True,
                "MISSING_BOX_STRESS_FAIL_CLOSED" if stress_missing else "BOX_STRESS_GE_100BP",
            )
        return REGIME_NORMAL_MULT, False, "CALM_REGIME_UNTHROTTLED"


# --------------------------------------------------------------------------- core multi-asset simulation engine
def _compute_portfolio_metrics(
    ordered_dates: Sequence[str],
    daily_returns: Mapping[str, Decimal],
) -> Dict[str, Any]:
    rets = [daily_returns[d] for d in ordered_dates if d in daily_returns]
    n = len(rets)
    if n < 2:
        return {
            "days": n,
            "final_equity": "1.000000",
            "cagr_pct": "0.00",
            "sharpe": "0.0000",
            "calmar": "0.0000",
            "max_dd_pct": "0.00",
            "worst_day_pct": "0.00",
            "psr": "0.0000",
            "dsr": "0.0000",
            "registry_trials": int(REGISTRY_TRIALS),
        }

    with localcontext(_CALC_CTX):
        eq = _ONE
        peak = _ONE
        max_dd = _ZERO
        worst_day = _ZERO
        for r in rets:
            if r < worst_day:
                worst_day = r
            eq = eq * (_ONE + r)
            if eq < _ZERO:
                eq = _ZERO
            if eq > peak:
                peak = eq
            if peak > _ZERO:
                dd = _ONE - eq / peak
                if dd > max_dd:
                    max_dd = dd

        mean_r = sum(rets, _ZERO) / Decimal(n)
        var_r = sum(((r - mean_r) * (r - mean_r) for r in rets), _ZERO) / Decimal(n - 1)
        std_r = var_r.sqrt() if var_r > _ZERO else _ZERO
        sr_daily = (mean_r / std_r) if std_r > _ZERO else _ZERO
        sr_ann = sr_daily * SQRT_365

        years = Decimal(n) / DAY_COUNT_365
        cagr = ((eq.ln() / years).exp() - _ONE) if (eq > _ZERO and years > _ZERO) else -_ONE
        calmar = (cagr / max_dd) if max_dd > _ZERO else _ZERO

        psr = _ZERO
        dsr = _ZERO
        if n >= 10 and std_r > _ZERO:
            m3 = sum(((r - mean_r) ** 3 for r in rets), _ZERO) / Decimal(n)
            m4 = sum(((r - mean_r) ** 4 for r in rets), _ZERO) / Decimal(n)
            g3 = m3 / (std_r ** 3)
            g4 = m4 / (std_r ** 4)
            denom_sq = _ONE - g3 * sr_daily + ((g4 - _ONE) / Decimal("4")) * sr_daily * sr_daily
            if denom_sq < Decimal("1e-12"):
                denom_sq = Decimal("1e-12")
            denom = denom_sq.sqrt()
            sqrt_n1 = Decimal(n - 1).sqrt()
            psr = _dec_norm_cdf(sr_daily * sqrt_n1 / denom)

            n_tr = Decimal(int(REGISTRY_TRIALS))
            if n_tr > _ONE:
                z1 = _dec_norm_ppf(_ONE - _ONE / n_tr)
                z2 = _dec_norm_ppf(_ONE - _ONE / (n_tr * _E))
                sr_star = FIRM_VAR_SR_DAILY.sqrt() * ((_ONE - _EULER_GAMMA) * z1 + _EULER_GAMMA * z2)
                dsr = _dec_norm_cdf((sr_daily - sr_star) * sqrt_n1 / denom)

        return {
            "days": n,
            "final_equity": str(_q6(eq)),
            "cagr_pct": str(_q2(cagr * _HUNDRED)),
            "sharpe": str(_q4(sr_ann)),
            "calmar": str(_q4(calmar)),
            "max_dd_pct": str(_q2(max_dd * _HUNDRED)),
            "worst_day_pct": str(_q2(worst_day * _HUNDRED)),
            "psr": str(_q4(psr)),
            "dsr": str(_q4(dsr)),
            "registry_trials": int(REGISTRY_TRIALS),
        }


def run_stop_throttle_policy(
    *,
    dates: Sequence[str],
    ohlc_by_asset: Mapping[str, Mapping[str, OHLCBar]],
    raw_target_weights: Mapping[str, Mapping[str, Decimal]],
    btc_closes: Mapping[str, Decimal],
    box_stress_bp: Mapping[str, Optional[Decimal]],
    policy: PolicySpec,
    funding_by_asset: Optional[Mapping[str, Mapping[str, Decimal]]] = None,
    rebal_cost_bp_by_asset: Optional[Mapping[str, Decimal]] = None,
    stop_cost_bp: Decimal = HL_PERP_TAKER_BP + STOP_MARKET_SLIP_BP,
    eval_start: Optional[str] = None,
    eval_end: Optional[str] = None,
    atr_window: int = ATR_WINDOW,
    btc_ma_window: int = BTC_MA200_WINDOW,
    precomputed_atr_pct: Optional[Mapping[str, Mapping[str, Optional[Decimal]]]] = None,
    precomputed_btc_ma: Optional[Mapping[str, Optional[Decimal]]] = None,
) -> Dict[str, Any]:
    """Run one causal stop/throttle policy across any single- or multi-asset OHLC book.

    Strictly causal daily step at day t:
      1. Positions held from t-1 close earn day t price return (or gap-adjusted stop fill
         if intraday low/high crossed stop distance d_{i,t} computed at t-1 close) minus funding.
      2. Stopped positions pay stop exit cost and drop to 0 drifted weight into day t close.
      3. Equity and drawdown are updated through day t pre-rebalance.
      4. Throttle multiplier m_t is computed from strictly causal state <= t (dd_t for legacy,
         or BTC[t] vs MA200[t] & box_stress_bp[t] for regime throttle) and scales day t close
         raw targets `raw_target_weights[t]` -> `new_weights` for holding into day t+1.
      5. Rebalance turnover `|new_weights - drifted_weights|` pays explicit taker+slippage cost.
    """
    ordered = list(dates)
    if len(ordered) < 2:
        raise StopThrottleValidationError("INSUFFICIENT_DATES", f"Need >= 2 dates, got {len(ordered)}.")
    assets = sorted(ohlc_by_asset.keys())
    if not assets:
        raise StopThrottleValidationError("EMPTY_ASSETS", "ohlc_by_asset must have at least one asset.")
    stop_c_bp = _require_decimal(stop_cost_bp, name="stop_cost_bp", allow_zero=True, allow_negative=False)

    rebal_bp: Dict[str, Decimal] = {}
    for a in assets:
        if rebal_cost_bp_by_asset and a in rebal_cost_bp_by_asset:
            rebal_bp[a] = _require_decimal(rebal_cost_bp_by_asset[a], name=f"rebal_bp[{a}]", allow_zero=True, allow_negative=False)
        else:
            slip = SLIP_LARGE_BP if a in TOP_LARGE_COINS else SLIP_SMALL_BP
            rebal_bp[a] = HL_PERP_TAKER_BP + slip

    # Causal pre-computation (strictly prefix-dependent)
    atr_pct_map: Dict[str, Dict[str, Optional[Decimal]]] = {}
    if precomputed_atr_pct is not None:
        for a in assets:
            atr_pct_map[a] = dict(precomputed_atr_pct[a])
    else:
        for a in assets:
            atr_pct_map[a] = compute_causal_atr_pct_series(ordered, ohlc_by_asset[a], window=atr_window)

    btc_ma_map = dict(precomputed_btc_ma) if precomputed_btc_ma is not None else compute_causal_ma_series(
        ordered, btc_closes, window=btc_ma_window
    )

    # State variables (tracked over eval slice; warmup days prior to eval_start do not pollute peak/DD)
    held: Dict[str, Decimal] = {a: _ZERO for a in assets}
    prev_stop_dist: Dict[str, Decimal] = {a: policy.flat_stop_pct for a in assets}
    eq = _ONE
    peak = _ONE

    eval_daily_rets: Dict[str, Decimal] = {}
    daily_audit: List[Dict[str, Any]] = []

    throttle_binding_days = 0
    active_decision_days = 0
    throttle_mult_sum = _ZERO
    gross_sum = _ZERO
    turnover_sum = _ZERO

    stop_fires = 0
    stop_whipsaw_fires = 0
    stop_whipsaw_fee_drag_frac = _ZERO
    stop_net_vs_hold_frac = _ZERO
    worst_coin_day_loss = _ZERO

    with localcontext(_CALC_CTX):
        stop_c_frac = stop_c_bp / _TEN_THOUSAND
        rebal_frac = {a: rebal_bp[a] / _TEN_THOUSAND for a in assets}

        for i, d in enumerate(ordered):
            if eval_end is not None and d > eval_end:
                break
            in_eval = (eval_start is None or d >= eval_start)
            if not in_eval:
                # Only warm indicators; do not enter positions before eval_start so fresh eval starts at equity=1.0
                continue

            prev_d = ordered[i - 1] if i > 0 else None
            day_pnl = _ZERO
            day_stops = 0
            day_whipsaws = 0
            drifted: Dict[str, Decimal] = {a: _ZERO for a in assets}
            stopped_today: Dict[str, Decimal] = {}

            if prev_d is not None:
                for a in assets:
                    w = held[a]
                    if w == _ZERO:
                        continue
                    bar_t = ohlc_by_asset[a].get(d)
                    bar_prev = ohlc_by_asset[a].get(prev_d)
                    if bar_t is None or bar_prev is None:
                        continue

                    close_ret = bar_t.close / bar_prev.close - _ONE
                    fund_rate = _ZERO
                    if funding_by_asset and a in funding_by_asset and d in funding_by_asset[a]:
                        fund_rate = _require_decimal(
                            funding_by_asset[a][d], name=f"funding[{a}][{d}]", allow_zero=True, allow_negative=True
                        )

                    stop_mv = evaluate_stop_fill(w, bar_prev.close, bar_t, prev_stop_dist[a])
                    if stop_mv is not None:
                        exit_cost = abs(w) * stop_c_frac
                        leg_pnl = w * stop_mv - w * fund_rate - exit_cost
                        hold_pnl = w * close_ret - w * fund_rate
                        # Whipsaw: holding to close beat getting stopped out
                        if hold_pnl > (w * stop_mv - w * fund_rate):
                            stop_whipsaw_fires += 1
                            day_whipsaws += 1
                        stop_fires += 1
                        day_stops += 1
                        # Net vs holding to close includes exit + re-entry round-trip cost estimate
                        rt_cost = abs(w) * (stop_c_frac + rebal_frac[a])
                        stop_whipsaw_fee_drag_frac += rt_cost
                        stop_net_vs_hold_frac += (w * stop_mv - w * close_ret) - rt_cost
                        stopped_today[a] = abs(w)
                        drifted[a] = _ZERO
                    else:
                        leg_pnl = w * close_ret - w * fund_rate
                        drifted[a] = w * (_ONE + close_ret)

                    if -leg_pnl > worst_coin_day_loss:
                        worst_coin_day_loss = -leg_pnl
                    day_pnl += leg_pnl

                # Renormalize drifted weights by (1 + day_pnl)
                denom = _ONE + day_pnl
                if denom > _ZERO:
                    for a in assets:
                        if drifted[a] != _ZERO:
                            drifted[a] = drifted[a] / denom
                else:
                    drifted = {a: _ZERO for a in assets}

            eq_pre = max(_ZERO, eq * (_ONE + day_pnl))
            if eq_pre > peak:
                peak = eq_pre
            dd = (_ONE - eq_pre / peak) if peak > _ZERO else _ZERO

            # Causal throttle multiplier at day d close
            btc_px = _require_decimal(btc_closes[d], name=f"btc_close[{d}]", allow_zero=False, allow_negative=False)
            mult, is_binding, reason = compute_throttle_multiplier(
                policy=policy,
                equity_dd=dd,
                btc_close=btc_px,
                btc_ma200=btc_ma_map.get(d),
                box_stress_bp=box_stress_bp.get(d),
            )

            raw_w_map = raw_target_weights.get(d, {})
            new_w: Dict[str, Decimal] = {}
            next_stop_dist: Dict[str, Decimal] = {}
            raw_gross = _ZERO
            for a in assets:
                rw = _require_decimal(raw_w_map.get(a, _ZERO), name=f"raw_w[{d}][{a}]", allow_zero=True, allow_negative=True)
                raw_gross += abs(rw)
                new_w[a] = rw * mult
                if policy.stop_mode == "FLAT_PCT":
                    next_stop_dist[a] = policy.flat_stop_pct
                else:
                    ap = atr_pct_map[a].get(d)
                    if ap is None:
                        dist = policy.fallback_atr_stop_pct
                    else:
                        dist = max(policy.min_atr_stop_pct, min(policy.max_atr_stop_pct, policy.atr_mult * ap))
                    next_stop_dist[a] = dist

            # Rebalance cost (includes re-entry cost on any leg that stopped intraday)
            rebal_cost = _ZERO
            day_turnover = _ZERO
            for a in assets:
                delta_w = abs(new_w[a] - drifted[a])
                day_turnover += delta_w
                rebal_cost += delta_w * rebal_frac[a]

            eq = max(_ZERO, eq_pre * (_ONE - rebal_cost))
            if eq > peak:
                peak = eq
            net_day_ret = (_ONE + day_pnl) * (_ONE - rebal_cost) - _ONE
            eval_daily_rets[d] = net_day_ret

            if raw_gross > _ZERO:
                active_decision_days += 1
                if is_binding:
                    throttle_binding_days += 1
                throttle_mult_sum += mult
            eff_gross = sum((abs(v) for v in new_w.values()), _ZERO)
            gross_sum += eff_gross
            turnover_sum += day_turnover

            daily_audit.append(
                {
                    "d": d,
                    "r": str(_q8(net_day_ret)),
                    "eq": str(_q6(eq)),
                    "dd": str(_q6(dd)),
                    "m": str(_q4(mult)),
                    "bind": is_binding,
                    "st": day_stops,
                    "wh": day_whipsaws,
                }
            )
            held = new_w
            prev_stop_dist = next_stop_dist

    eval_dates = list(eval_daily_rets.keys())
    perf = _compute_portfolio_metrics(eval_dates, eval_daily_rets)
    n_eval = max(len(eval_dates), 1)
    years = Decimal(n_eval) / DAY_COUNT_365

    with localcontext(_CALC_CTX):
        bind_pct = (
            (Decimal(throttle_binding_days) / Decimal(active_decision_days)) * _HUNDRED
            if active_decision_days > 0
            else _ZERO
        )
        avg_mult = (throttle_mult_sum / Decimal(active_decision_days)) if active_decision_days > 0 else _ONE
        avg_gross = gross_sum / Decimal(n_eval)
        avg_turn = turnover_sum / Decimal(n_eval)
        fires_yr = Decimal(stop_fires) / years if years > _ZERO else _ZERO
        whipsaw_rate = (Decimal(stop_whipsaw_fires) / Decimal(stop_fires) * _HUNDRED) if stop_fires > 0 else _ZERO
        fee_drag_bps = stop_whipsaw_fee_drag_frac * _TEN_THOUSAND
        fee_drag_ann_bps = (fee_drag_bps / years) if years > _ZERO else _ZERO
        stop_net_bps = stop_net_vs_hold_frac * _TEN_THOUSAND

    return {
        "policy_id": policy.policy_id,
        "throttle_mode": policy.throttle_mode,
        "stop_mode": policy.stop_mode,
        "stop_param": str(policy.flat_stop_pct if policy.stop_mode == "FLAT_PCT" else policy.atr_mult),
        "active_decision_days": active_decision_days,
        "throttle_binding_days": throttle_binding_days,
        "throttle_binding_pct": str(_q2(bind_pct)),
        "avg_throttle_mult": str(_q4(avg_mult)),
        "avg_effective_gross": str(_q4(avg_gross)),
        "avg_daily_turnover": str(_q4(avg_turn)),
        "stop_fires": stop_fires,
        "stop_fires_per_year": str(_q2(fires_yr)),
        "stop_whipsaw_fires": stop_whipsaw_fires,
        "stop_whipsaw_rate_pct": str(_q2(whipsaw_rate)),
        "stop_whipsaw_fee_drag_bps": str(_q2(fee_drag_bps)),
        "stop_whipsaw_fee_drag_annual_bps": str(_q2(fee_drag_ann_bps)),
        "stop_net_vs_hold_bps": str(_q2(stop_net_bps)),
        "worst_coin_day_loss_pct": str(_q2(worst_coin_day_loss * _HUNDRED)),
        "metrics": perf,
        "daily_audit": daily_audit,
    }


# --------------------------------------------------------------------------- prefix_sha256 causality proof
def compute_stop_throttle_prefix_sha256(
    *,
    dates: Sequence[str],
    ohlc_by_asset: Mapping[str, Mapping[str, OHLCBar]],
    raw_target_weights: Mapping[str, Mapping[str, Decimal]],
    btc_closes: Mapping[str, Decimal],
    box_stress_bp: Mapping[str, Optional[Decimal]],
    cutoff_date: str,
    funding_by_asset: Optional[Mapping[str, Mapping[str, Decimal]]] = None,
    eval_start: Optional[str] = None,
    atr_window: int = ATR_WINDOW,
    btc_ma_window: int = BTC_MA200_WINDOW,
) -> str:
    """Hash ALL 4 regimes' daily returns, throttle multipliers, drawdowns, and stop fires <= cutoff_date."""
    ordered = list(dates)
    policies = default_policy_specs()
    # Precompute causal ATR and BTC MA once
    atr_map = {a: compute_causal_atr_pct_series(ordered, ohlc_by_asset[a], window=atr_window) for a in sorted(ohlc_by_asset)}
    btc_ma = compute_causal_ma_series(ordered, btc_closes, window=btc_ma_window)

    payload: Dict[str, Any] = {
        "cutoff_date": cutoff_date,
        "btc_ma_prefix": [
            {"d": d, "ma": str(_q6(btc_ma[d])) if btc_ma[d] is not None else None}
            for d in ordered
            if d <= cutoff_date
        ],
        "policies": {},
    }
    for pid in ALL_POLICIES:
        res = run_stop_throttle_policy(
            dates=ordered,
            ohlc_by_asset=ohlc_by_asset,
            raw_target_weights=raw_target_weights,
            btc_closes=btc_closes,
            box_stress_bp=box_stress_bp,
            policy=policies[pid],
            funding_by_asset=funding_by_asset,
            eval_start=eval_start,
            eval_end=cutoff_date,
            atr_window=atr_window,
            btc_ma_window=btc_ma_window,
            precomputed_atr_pct=atr_map,
            precomputed_btc_ma=btc_ma,
        )
        payload["policies"][pid] = [row for row in res["daily_audit"] if row["d"] <= cutoff_date]
    return _canonical_sha256(payload)


def verify_stop_throttle_causality(
    *,
    dates: Sequence[str],
    ohlc_by_asset: Mapping[str, Mapping[str, OHLCBar]],
    raw_target_weights: Mapping[str, Mapping[str, Decimal]],
    btc_closes: Mapping[str, Decimal],
    box_stress_bp: Mapping[str, Optional[Decimal]],
    cutoff_date: str,
    funding_by_asset: Optional[Mapping[str, Mapping[str, Decimal]]] = None,
    eval_start: Optional[str] = None,
    atr_window: int = ATR_WINDOW,
    btc_ma_window: int = BTC_MA200_WINDOW,
) -> Dict[str, Any]:
    """Prove strict lookahead invariance across ALL 4 policy regimes via future mutation AND truncation."""
    ordered = list(dates)
    h_orig = compute_stop_throttle_prefix_sha256(
        dates=ordered,
        ohlc_by_asset=ohlc_by_asset,
        raw_target_weights=raw_target_weights,
        btc_closes=btc_closes,
        box_stress_bp=box_stress_bp,
        cutoff_date=cutoff_date,
        funding_by_asset=funding_by_asset,
        eval_start=eval_start,
        atr_window=atr_window,
        btc_ma_window=btc_ma_window,
    )

    future_dates = [d for d in ordered if d > cutoff_date]
    mut_ohlc: Dict[str, Dict[str, OHLCBar]] = {a: dict(m) for a, m in ohlc_by_asset.items()}
    mut_weights: Dict[str, Dict[str, Decimal]] = {d: dict(w) for d, w in raw_target_weights.items()}
    mut_btc = dict(btc_closes)
    mut_box = dict(box_stress_bp)
    mut_fund: Optional[Dict[str, Dict[str, Decimal]]] = (
        {a: dict(m) for a, m in funding_by_asset.items()} if funding_by_asset is not None else None
    )

    for k, d in enumerate(future_dates):
        mult = Decimal("0.40") if (k % 2 == 0) else Decimal("2.20")
        mut_btc[d] = mut_btc[d] * mult
        mut_box[d] = Decimal("195") if (k % 2 == 0) else Decimal("15")
        if d in mut_weights:
            mut_weights[d] = {a: -w for a, w in mut_weights[d].items()}
        for a in mut_ohlc:
            if d in mut_ohlc[a]:
                b = mut_ohlc[a][d]
                mut_ohlc[a][d] = OHLCBar(
                    open=b.open * mult,
                    high=b.high * mult,
                    low=b.low * mult,
                    close=b.close * mult,
                )
        if mut_fund is not None:
            for a in mut_fund:
                if d in mut_fund[a]:
                    mut_fund[a][d] = Decimal("0.015") if (k % 2 == 0) else Decimal("-0.015")

    h_mut = compute_stop_throttle_prefix_sha256(
        dates=ordered,
        ohlc_by_asset=mut_ohlc,
        raw_target_weights=mut_weights,
        btc_closes=mut_btc,
        box_stress_bp=mut_box,
        cutoff_date=cutoff_date,
        funding_by_asset=mut_fund,
        eval_start=eval_start,
        atr_window=atr_window,
        btc_ma_window=btc_ma_window,
    )

    trunc_dates = [d for d in ordered if d <= cutoff_date]
    trunc_ohlc = {a: {d: m[d] for d in trunc_dates if d in m} for a, m in ohlc_by_asset.items()}
    trunc_weights = {d: raw_target_weights[d] for d in trunc_dates if d in raw_target_weights}
    trunc_btc = {d: btc_closes[d] for d in trunc_dates}
    trunc_box = {d: box_stress_bp.get(d) for d in trunc_dates}
    trunc_fund = (
        {a: {d: m[d] for d in trunc_dates if d in m} for a, m in funding_by_asset.items()}
        if funding_by_asset is not None
        else None
    )

    h_trunc = compute_stop_throttle_prefix_sha256(
        dates=trunc_dates,
        ohlc_by_asset=trunc_ohlc,
        raw_target_weights=trunc_weights,
        btc_closes=trunc_btc,
        box_stress_bp=trunc_box,
        cutoff_date=cutoff_date,
        funding_by_asset=trunc_fund,
        eval_start=eval_start,
        atr_window=atr_window,
        btc_ma_window=btc_ma_window,
    )

    invariant = hmac.compare_digest(h_orig, h_mut) and hmac.compare_digest(h_orig, h_trunc)
    return {
        "cutoff_date": cutoff_date,
        "future_days_mutated": len(future_dates),
        "prefix_sha256_original": h_orig,
        "prefix_sha256_mutated_future": h_mut,
        "prefix_sha256_truncated_future": h_trunc,
        "causality_invariant": invariant,
    }


# --------------------------------------------------------------------------- 4-regime comparative harness + single-series adapter
def compare_all_four_regimes(
    *,
    dates: Sequence[str],
    ohlc_by_asset: Mapping[str, Mapping[str, OHLCBar]],
    raw_target_weights: Mapping[str, Mapping[str, Decimal]],
    btc_closes: Mapping[str, Decimal],
    box_stress_bp: Mapping[str, Optional[Decimal]],
    funding_by_asset: Optional[Mapping[str, Mapping[str, Decimal]]] = None,
    rebal_cost_bp_by_asset: Optional[Mapping[str, Decimal]] = None,
    eval_start: Optional[str] = None,
    eval_end: Optional[str] = None,
    atr_window: int = ATR_WINDOW,
    btc_ma_window: int = BTC_MA200_WINDOW,
    book_label: str = "CUSTOM_BOOK",
    box_stress_source: str = "EXPLICIT_SERIES",
    holdout_locked: bool = True,
) -> Dict[str, Any]:
    """Evaluate all 4 registered stop/throttle policy regimes + causality proof + deterministic snapshot_sha256."""
    ordered = list(dates)
    policies = default_policy_specs()
    atr_map = {a: compute_causal_atr_pct_series(ordered, ohlc_by_asset[a], window=atr_window) for a in sorted(ohlc_by_asset)}
    btc_ma = compute_causal_ma_series(ordered, btc_closes, window=btc_ma_window)

    results: Dict[str, Dict[str, Any]] = {}
    for pid in ALL_POLICIES:
        res = run_stop_throttle_policy(
            dates=ordered,
            ohlc_by_asset=ohlc_by_asset,
            raw_target_weights=raw_target_weights,
            btc_closes=btc_closes,
            box_stress_bp=box_stress_bp,
            policy=policies[pid],
            funding_by_asset=funding_by_asset,
            rebal_cost_bp_by_asset=rebal_cost_bp_by_asset,
            eval_start=eval_start,
            eval_end=eval_end,
            atr_window=atr_window,
            btc_ma_window=btc_ma_window,
            precomputed_atr_pct=atr_map,
            precomputed_btc_ma=btc_ma,
        )
        results[pid] = {k: v for k, v in res.items() if k != "daily_audit"}

    eval_slice = [d for d in ordered if (eval_start is None or d >= eval_start) and (eval_end is None or d <= eval_end)]
    cutoff_date = eval_slice[len(eval_slice) // 2] if len(eval_slice) >= 4 else ordered[len(ordered) // 2]
    causality = verify_stop_throttle_causality(
        dates=ordered,
        ohlc_by_asset=ohlc_by_asset,
        raw_target_weights=raw_target_weights,
        btc_closes=btc_closes,
        box_stress_bp=box_stress_bp,
        cutoff_date=cutoff_date,
        funding_by_asset=funding_by_asset,
        eval_start=eval_start,
        atr_window=atr_window,
        btc_ma_window=btc_ma_window,
    )

    leg = results[POLICY_LEGACY]
    r3 = results[POLICY_ATR3X_REGIME]
    r4 = results[POLICY_ATR4X_REGIME]
    ctl = results[POLICY_CONTROL_NO_THROTTLE]

    with localcontext(_CALC_CTX):
        leg_fires = Decimal(leg["stop_fires"])
        r3_stop_reduction_pct = (
            ((leg_fires - Decimal(r3["stop_fires"])) / leg_fires * _HUNDRED) if leg_fires > _ZERO else _ZERO
        )
        r4_stop_reduction_pct = (
            ((leg_fires - Decimal(r4["stop_fires"])) / leg_fires * _HUNDRED) if leg_fires > _ZERO else _ZERO
        )
        leg_bind = Decimal(leg["throttle_binding_pct"])
        r3_bind = Decimal(r3["throttle_binding_pct"])

    report: Dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "book_label": book_label,
        "box_stress_source": box_stress_source,
        "eval_period": {
            "start": eval_start or ordered[0],
            "end": eval_end or ordered[-1],
            "eval_days": len(eval_slice),
            "assets": len(ohlc_by_asset),
            "holdout_locked": bool(holdout_locked),
        },
        "registry_trials": int(REGISTRY_TRIALS),
        "regimes": results,
        "delta_summary": {
            "legacy_throttle_binding_pct": leg["throttle_binding_pct"],
            "regime_throttle_binding_pct": r3["throttle_binding_pct"],
            "throttle_binding_reduction_pp": str(_q2(leg_bind - r3_bind)),
            "legacy_stop_fires": leg["stop_fires"],
            "atr3x_stop_fires": r3["stop_fires"],
            "atr4x_stop_fires": r4["stop_fires"],
            "atr3x_stop_reduction_pct": str(_q2(r3_stop_reduction_pct)),
            "atr4x_stop_reduction_pct": str(_q2(r4_stop_reduction_pct)),
            "legacy_whipsaw_fee_drag_bps": leg["stop_whipsaw_fee_drag_bps"],
            "atr3x_whipsaw_fee_drag_bps": r3["stop_whipsaw_fee_drag_bps"],
            "atr4x_whipsaw_fee_drag_bps": r4["stop_whipsaw_fee_drag_bps"],
            "legacy_sharpe": leg["metrics"]["sharpe"],
            "atr3x_sharpe": r3["metrics"]["sharpe"],
            "atr4x_sharpe": r4["metrics"]["sharpe"],
            "control_sharpe": ctl["metrics"]["sharpe"],
            "legacy_calmar": leg["metrics"]["calmar"],
            "atr3x_calmar": r3["metrics"]["calmar"],
            "atr4x_calmar": r4["metrics"]["calmar"],
            "control_max_dd_pct": ctl["metrics"]["max_dd_pct"],
            "atr4x_max_dd_pct": r4["metrics"]["max_dd_pct"],
        },
        "causality_proof": causality,
    }
    report["snapshot_sha256"] = _canonical_sha256(report)
    return report


def evaluate_single_series_policies(
    *,
    dates: Sequence[str],
    returns: Mapping[str, Decimal],
    intraday_low_draw_pct: Mapping[str, Decimal],
    intraday_high_spike_pct: Mapping[str, Decimal],
    btc_closes: Mapping[str, Decimal],
    box_stress_bp: Mapping[str, Optional[Decimal]],
    target_exposure: Mapping[str, Decimal],
    eval_start: Optional[str] = None,
    eval_end: Optional[str] = None,
    atr_window: int = ATR_WINDOW,
    btc_ma_window: int = BTC_MA200_WINDOW,
    asset_name: str = "BOOK",
) -> Dict[str, Any]:
    """Convenience adapter to run all 4 stop/throttle regimes on any single return/equity/range series."""
    ordered = list(dates)
    eq = Decimal("100")
    bars: Dict[str, OHLCBar] = {}
    weights: Dict[str, Dict[str, Decimal]] = {}
    with localcontext(_CALC_CTX):
        for d in ordered:
            r = _require_decimal(returns[d], name=f"returns[{d}]", allow_zero=True, allow_negative=True)
            lo_d = _require_decimal(intraday_low_draw_pct[d], name=f"low_draw[{d}]", allow_zero=True, allow_negative=False)
            hi_s = _require_decimal(intraday_high_spike_pct[d], name=f"high_spike[{d}]", allow_zero=True, allow_negative=False)
            if lo_d >= _ONE:
                raise StopThrottleValidationError("INVALID_LOW_DRAW", f"low_draw_pct must be < 1, got {lo_d}.")
            o = eq
            c = eq * (_ONE + r)
            if c <= _ZERO:
                raise StopThrottleValidationError("NON_POSITIVE_EQUITY", f"Return {r} produced non-positive equity at {d}.")
            lo = min(o, c, o * (_ONE - lo_d))
            hi = max(o, c, o * (_ONE + hi_s))
            bars[d] = OHLCBar(open=o, high=hi, low=lo, close=c)
            exp = _require_decimal(target_exposure[d], name=f"target_exposure[{d}]", allow_zero=True, allow_negative=True)
            weights[d] = {asset_name: exp}
            eq = c

    return compare_all_four_regimes(
        dates=ordered,
        ohlc_by_asset={asset_name: bars},
        raw_target_weights=weights,
        btc_closes=btc_closes,
        box_stress_bp=box_stress_bp,
        eval_start=eval_start,
        eval_end=eval_end,
        atr_window=atr_window,
        btc_ma_window=btc_ma_window,
        book_label=f"SINGLE_SERIES_{asset_name}",
    )


# --------------------------------------------------------------------------- real-data Carry+Trend proxy book loader
def _decimal_from_scalar(val: Any) -> Decimal:
    s = f"{val:.10f}".rstrip("0").rstrip(".")
    return Decimal(s if s and s != "-0" else "0")


def build_causal_carry_trend_weights(
    *,
    dates: Sequence[str],
    ohlc_by_asset: Mapping[str, Mapping[str, OHLCBar]],
    funding_by_asset: Mapping[str, Mapping[str, Decimal]],
    carry_gross_target: Decimal = Decimal("1.50"),
    trend_gross_target: Decimal = Decimal("0.40"),
    max_coin_weight: Decimal = Decimal("0.20"),
    max_gross: Decimal = Decimal("2.00"),
) -> Dict[str, Dict[str, Decimal]]:
    """Build strictly causal Carry (7d lagged Binance funding) + Trend (20d/60d MA) weights in exact Decimal.

    Mirrors `cap_study`'s carry + trend composition:
      - Carry: 1-day-lagged 7-day rolling Binance funding sum (`-sum(funding[t-7..t-1])`), long
        bottom-third (lowest/negative funding) / short top-third (highest positive funding),
        inverse-volatility weighted, rebalanced every 7 days (Monday-like cadence).
      - Trend: causal 20-day vs 60-day moving average momentum sleeve across the same liquid coins.
      - Per-coin clipped to `max_coin_weight` and gross scaled to `<= max_gross`.
      - Strictly causal: weights for day t close depend ONLY on closes & funding <= t.
    """
    assets = sorted(ohlc_by_asset.keys())
    weights_by_date: Dict[str, Dict[str, Decimal]] = {}

    close_hist: Dict[str, List[Decimal]] = {a: [] for a in assets}
    ret_hist: Dict[str, List[Decimal]] = {a: [] for a in assets}
    fund_hist: Dict[str, List[Decimal]] = {a: [] for a in assets}
    last_carry_w: Dict[str, Decimal] = {a: _ZERO for a in assets}

    with localcontext(_CALC_CTX):
        for idx, d in enumerate(dates):
            for a in assets:
                bar = ohlc_by_asset[a].get(d)
                f_val = funding_by_asset.get(a, {}).get(d, _ZERO)
                if bar is not None:
                    if close_hist[a]:
                        ret_hist[a].append(bar.close / close_hist[a][-1] - _ONE)
                    close_hist[a].append(bar.close)
                    fund_hist[a].append(f_val)

            # Recompute carry weights every 7 days using 1-day-lagged 7d funding (shift(1))
            if idx % 7 == 0 and idx >= 25:
                scores: List[Tuple[Decimal, str, Decimal]] = []
                for a in assets:
                    if len(fund_hist[a]) >= 8 and len(ret_hist[a]) >= 20:
                        # 1-day-lagged 7-day sum: fund_hist[a][-8:-1]
                        f7 = sum(fund_hist[a][-8:-1], _ZERO)
                        sig = -f7  # Negative funding -> long; positive funding -> short (collect funding)
                        rwin = ret_hist[a][-20:]
                        m_r = sum(rwin, _ZERO) / Decimal(len(rwin))
                        v_r = sum(((x - m_r) * (x - m_r) for x in rwin), _ZERO) / Decimal(len(rwin) - 1)
                        vol = max(v_r.sqrt() if v_r > _ZERO else Decimal("0.02"), Decimal("0.005"))
                        scores.append((sig, a, vol))
                if len(scores) >= 6:
                    scores.sort(key=lambda t: (t[0], t[1]))
                    k = len(scores) // 3
                    shorts = scores[:k]
                    longs = scores[-k:]
                    cw: Dict[str, Decimal] = {a: _ZERO for a in assets}
                    inv_l = sum((_ONE / vol for _, _, vol in longs), _ZERO)
                    inv_s = sum((_ONE / vol for _, _, vol in shorts), _ZERO)
                    half_c = carry_gross_target * _HALF
                    if inv_l > _ZERO:
                        for _, a, vol in longs:
                            cw[a] = half_c * (_ONE / vol) / inv_l
                    if inv_s > _ZERO:
                        for _, a, vol in shorts:
                            cw[a] = -half_c * (_ONE / vol) / inv_s
                    last_carry_w = cw

            # Causal trend sleeve (20d MA vs 60d MA)
            trend_raw: Dict[str, Decimal] = {a: _ZERO for a in assets}
            active_trend = 0
            for a in assets:
                ch = close_hist[a]
                if len(ch) >= 60:
                    ma20 = sum(ch[-20:], _ZERO) / Decimal("20")
                    ma60 = sum(ch[-60:], _ZERO) / Decimal("60")
                    if ma20 > ma60:
                        trend_raw[a] = _ONE
                        active_trend += 1
                    elif ma20 < ma60:
                        trend_raw[a] = -_ONE
                        active_trend += 1

            combined: Dict[str, Decimal] = {}
            for a in assets:
                tw = (trend_raw[a] * trend_gross_target / Decimal(active_trend)) if active_trend > 0 else _ZERO
                w = last_carry_w[a] + tw
                if w > max_coin_weight:
                    w = max_coin_weight
                elif w < -max_coin_weight:
                    w = -max_coin_weight
                combined[a] = w

            gross = sum((abs(v) for v in combined.values()), _ZERO)
            if gross > max_gross and gross > _ZERO:
                sc = max_gross / gross
                combined = {a: v * sc for a, v in combined.items()}
            weights_by_date[d] = combined

    return weights_by_date


def compute_causal_btc_stress_proxy_bp(
    dates: Sequence[str],
    btc_closes: Mapping[str, Decimal],
) -> Dict[str, Decimal]:
    """Causal offline box-stress proxy (bp over T-bill) from BTC 7d drawdown & 20d realized vol."""
    out: Dict[str, Decimal] = {}
    closes: List[Decimal] = []
    rets: List[Decimal] = []
    with localcontext(_CALC_CTX):
        for d in dates:
            px = _require_decimal(btc_closes[d], name=f"btc_close[{d}]", allow_zero=False, allow_negative=False)
            if closes:
                rets.append((px / closes[-1]).ln())
            closes.append(px)
            dd7 = _ZERO
            if len(closes) >= 8:
                pk7 = max(closes[-8:])
                if pk7 > _ZERO:
                    dd7 = max(_ZERO, _ONE - px / pk7)
            rv20 = Decimal("45")
            if len(rets) >= 20:
                w = rets[-20:]
                m = sum(w, _ZERO) / Decimal("20")
                v = sum(((x - m) * (x - m) for x in w), _ZERO) / Decimal("19")
                rv20 = (v.sqrt() if v > _ZERO else _ZERO) * SQRT_365 * _HUNDRED

            stress = NY_FED_BASELINE_BOX_STRESS_BP
            if dd7 > Decimal("0.10"):
                stress += (dd7 - Decimal("0.10")) * Decimal("1300")
            if rv20 > Decimal("80"):
                stress += (rv20 - Decimal("80")) * Decimal("4")
            out[d] = _q2(stress)
    return out


def load_local_carry_trend_book(
    data_dir: Path,
    *,
    coins: Sequence[str] = DEFAULT_LIQUID_COINS,
    dev_start: str = DEV_START,
    dev_end: str = DEV_END,
    eval_start: Optional[str] = None,
    eval_end: Optional[str] = None,
    allow_holdout: bool = False,
    min_eval_days: Optional[int] = None,
) -> Dict[str, Any]:
    """Load real local BTC + liquid alt OHLCV + daily funding.

    By default (`allow_holdout=False`) strictly truncates <= `DEV_END` and refuses any
    `target_end > DEV_END` so holdout stays locked. When `allow_holdout=True` (only via
    one-shot `--open-holdout`), loads causally from `2023-06-01` through `target_end`
    using the exact same causal dev-eligible coin universe (zero universe re-selection).
    """
    import pandas as pd

    target_start = eval_start if eval_start is not None else dev_start
    target_end = eval_end if eval_end is not None else dev_end
    if (not allow_holdout) and target_end > DEV_END:
        raise StopThrottleValidationError(
            "HOLDOUT_LOCKED",
            f"Requested end date {target_end!r} exceeds DEV_END={DEV_END!r} while allow_holdout=False.",
        )

    root = Path(data_dir)
    ohlcv_dir = root / "universe_ohlcv"
    univ_dir = root / "universe"
    hourly_dir = root / "hourly" / "hours"
    funding_dir = root / "funding"

    warmup_start = "2023-06-01"  # >= 240 days before 2024-02-01 for BTC MA200 + ATR(20) warmup
    ohlc_by_asset: Dict[str, Dict[str, OHLCBar]] = {}
    funding_by_asset: Dict[str, Dict[str, Decimal]] = {}
    common_dates: Optional[set[str]] = None
    data_sources: List[str] = []

    if ohlcv_dir.is_dir() and univ_dir.is_dir():
        data_sources.append("data/universe_ohlcv + data/universe (Binance USD-M daily OHLC + funding)")
        for sym in coins:
            po = ohlcv_dir / f"{sym}.parquet"
            pu = univ_dir / f"{sym}.parquet"
            if not (po.is_file() and pu.is_file()):
                continue
            dfo = pd.read_parquet(po)
            dfo.index = pd.to_datetime(dfo.index).normalize()
            dfo = dfo[~dfo.index.duplicated(keep="last")].sort_index().loc[warmup_start:target_end]
            dfu = pd.read_parquet(pu)
            dfu.index = pd.to_datetime(dfu.index).normalize()
            dfu = dfu[~dfu.index.duplicated(keep="last")].sort_index().loc[warmup_start:target_end]

            # Causal dev coverage gate (unchanged from dev study)
            dev_slice = dfo.loc[DEV_START:DEV_END]
            if len(dev_slice) < 600:
                continue
            if allow_holdout:
                req_days = min_eval_days if min_eval_days is not None else 250
                if len(dfo.loc[target_start:target_end]) < req_days:
                    continue

            bars: Dict[str, OHLCBar] = {}
            funds: Dict[str, Decimal] = {}
            for ts, row in dfo.iterrows():
                ds = ts.strftime("%Y-%m-%d")
                o_v, h_v, l_v, c_v = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
                if not (o_v > 0 and h_v > 0 and l_v > 0 and c_v > 0):
                    continue
                hi_v = max(o_v, h_v, l_v, c_v)
                lo_v = min(o_v, h_v, l_v, c_v)
                bars[ds] = OHLCBar(
                    open=_decimal_from_scalar(o_v),
                    high=_decimal_from_scalar(hi_v),
                    low=_decimal_from_scalar(lo_v),
                    close=_decimal_from_scalar(c_v),
                )
            for ts, row in dfu.iterrows():
                ds = ts.strftime("%Y-%m-%d")
                fv = row.get("funding")
                if pd.notna(fv):
                    funds[ds] = _decimal_from_scalar(float(fv))
            ohlc_by_asset[sym] = bars
            funding_by_asset[sym] = funds
            dset = set(bars.keys())
            common_dates = dset if common_dates is None else (common_dates & dset)
    elif hourly_dir.is_dir():
        data_sources.append("data/hourly/hours + data/funding (fallback BTC+ETH hourly resampled to daily OHLC)")
        for sym in ("BTCUSDT", "ETHUSDT"):
            ph = hourly_dir / f"{sym}.parquet"
            if not ph.is_file():
                continue
            hdf = pd.read_parquet(ph)
            hdf.index = pd.to_datetime(hdf.index)
            hdf = hdf.sort_index().loc[warmup_start:target_end]
            d_ohlc = hdf["close"].resample("1D").ohlc().dropna()
            bars = {}
            for ts, row in d_ohlc.iterrows():
                ds = ts.strftime("%Y-%m-%d")
                bars[ds] = OHLCBar(
                    open=_decimal_from_scalar(float(row["open"])),
                    high=_decimal_from_scalar(float(row["high"])),
                    low=_decimal_from_scalar(float(row["low"])),
                    close=_decimal_from_scalar(float(row["close"])),
                )
            funds = {}
            pf = funding_dir / f"binance_{sym}.parquet"
            if pf.is_file():
                fdf = pd.read_parquet(pf)
                fdf.index = pd.to_datetime(fdf.index)
                f_daily = fdf["rate"].resample("1D").sum().loc[warmup_start:target_end]
                for ts, fv in f_daily.items():
                    if pd.notna(fv):
                        funds[ts.strftime("%Y-%m-%d")] = _decimal_from_scalar(float(fv))
            ohlc_by_asset[sym] = bars
            funding_by_asset[sym] = funds
            dset = set(bars.keys())
            common_dates = dset if common_dates is None else (common_dates & dset)
    else:
        raise StopThrottleValidationError("MISSING_LOCAL_DATA", f"No universe_ohlcv or hourly data found under {root}.")

    if "BTCUSDT" not in ohlc_by_asset:
        raise StopThrottleValidationError("MISSING_BTC_SERIES", "BTCUSDT is required for BTC MA200 regime gate.")

    ordered_dates = sorted(common_dates or set())
    btc_closes = {d: ohlc_by_asset["BTCUSDT"][d].close for d in ordered_dates}
    raw_weights = build_causal_carry_trend_weights(
        dates=ordered_dates,
        ohlc_by_asset=ohlc_by_asset,
        funding_by_asset=funding_by_asset,
    )
    box_proxy = compute_causal_btc_stress_proxy_bp(ordered_dates, btc_closes)
    box_baseline = {d: NY_FED_BASELINE_BOX_STRESS_BP for d in ordered_dates}

    return {
        "dates": ordered_dates,
        "ohlc_by_asset": ohlc_by_asset,
        "funding_by_asset": funding_by_asset,
        "raw_target_weights": raw_weights,
        "btc_closes": btc_closes,
        "box_stress_proxy_bp": box_proxy,
        "box_stress_baseline_bp": box_baseline,
        "data_sources": data_sources,
        "data_root": str(root),
    }


def build_offline_sample_book(n_days: int = 360) -> Dict[str, Any]:
    """Deterministic multi-asset synthetic book demonstrating legacy 99% throttle & 10% stop whipsaw vs ATR+regime."""
    import datetime as dt

    start_d = dt.date(2024, 1, 1)
    dates: List[str] = []
    assets = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "AVAXUSDT")
    prices: Dict[str, Decimal] = {
        "BTCUSDT": Decimal("45000"),
        "ETHUSDT": Decimal("2400"),
        "SOLUSDT": Decimal("100"),
        "AVAXUSDT": Decimal("35"),
    }
    ohlc_by_asset: Dict[str, Dict[str, OHLCBar]] = {a: {} for a in assets}
    funding_by_asset: Dict[str, Dict[str, Decimal]] = {a: {} for a in assets}
    raw_weights: Dict[str, Dict[str, Decimal]] = {}
    btc_closes: Dict[str, Decimal] = {}
    box_bp: Dict[str, Optional[Decimal]] = {}

    with localcontext(_CALC_CTX):
        for i in range(n_days):
            d = (start_d + dt.timedelta(days=i)).isoformat()
            dates.append(d)
            # Days 0..249: healthy bull market with routine 11% intraday wicks on alts (whipsaws 10% stop!)
            # Days 250..295: BTC bear/stress regime (BTC < MA200 and Box stress 115 bp)
            # Days 296..359: calm recovery uptrend
            in_bear = 250 <= i < 296
            box_bp[d] = Decimal("115") if in_bear else Decimal("35")

            day_w: Dict[str, Decimal] = {}
            for j, a in enumerate(assets):
                p0 = prices[a]
                is_alt = a in ("SOLUSDT", "AVAXUSDT")
                if i == 212:
                    # Initial mild -4% drawdown dip so legacy DD throttle binds continuously thereafter
                    ret = Decimal("-0.045")
                elif in_bear:
                    ret = Decimal("-0.018") if ((i + j) % 3 != 0) else Decimal("0.010")
                else:
                    # Steady positive drift + carry with occasional noisy intraday wicks
                    ret = Decimal("0.0045") if ((i + j) % 4 != 0) else Decimal("-0.0025")

                p1 = _q4(p0 * (_ONE + ret))
                # Inject realistic crypto intraday whipsaw wicks (~11.5% on alts every 9 days) that recover by close!
                if is_alt and (not in_bear) and (i % 9 == 0):
                    lo = _q4(p0 * Decimal("0.885"))
                    hi = _q4(max(p0, p1) * Decimal("1.115"))
                elif in_bear and (i % 5 == 0):
                    lo = _q4(min(p0, p1) * Decimal("0.91"))
                    hi = _q4(max(p0, p1) * Decimal("1.04"))
                else:
                    lo = _q4(min(p0, p1) * Decimal("0.975"))
                    hi = _q4(max(p0, p1) * Decimal("1.025"))

                ohlc_by_asset[a][d] = OHLCBar(open=p0, high=hi, low=lo, close=p1)
                funding_by_asset[a][d] = Decimal("-0.0002") if not in_bear else Decimal("0.0001")
                prices[a] = p1
                day_w[a] = Decimal("0.45") if is_alt else Decimal("0.35")

            btc_closes[d] = prices["BTCUSDT"]
            raw_weights[d] = day_w

    return {
        "dates": dates,
        "ohlc_by_asset": ohlc_by_asset,
        "funding_by_asset": funding_by_asset,
        "raw_target_weights": raw_weights,
        "btc_closes": btc_closes,
        "box_stress_bp": box_bp,
        "eval_start": dates[205],
        "eval_end": dates[-1],
    }


# --------------------------------------------------------------------------- one-shot holdout opening
def _write_text_atomic(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via temp file + fsync + os.replace."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)


def evaluate_holdout_verdict(
    rep: Mapping[str, Any],
    *,
    winner_policy: str = PRE_REGISTERED_WINNER,
) -> Dict[str, Any]:
    """Apply strict, unsoftened pre-registered Track F #5 holdout criteria.

    Evaluates the pre-registered development winner (`WIDER_ATR_STOP_4X_REGIME_THROTTLE`)
    against `LEGACY_ALWAYS_ON_THROTTLE_10PCT_STOP` and `NO_THROTTLE_WIDER_STOP_CONTROL`.
    Zero thresholds are loosened on holdout.
    """
    regimes = rep["regimes"]
    if winner_policy not in regimes:
        raise StopThrottleValidationError("UNKNOWN_WINNER_POLICY", f"winner_policy={winner_policy!r} missing from regimes.")
    leg = regimes[POLICY_LEGACY]
    win = regimes[winner_policy]
    ctl = regimes[POLICY_CONTROL_NO_THROTTLE]

    with localcontext(_CALC_CTX):
        leg_bind = Decimal(str(leg["throttle_binding_pct"]))
        win_bind = Decimal(str(win["throttle_binding_pct"]))
        leg_fires = Decimal(int(leg["stop_fires"]))
        win_fires = Decimal(int(win["stop_fires"]))
        stop_red_pct = ((leg_fires - win_fires) / leg_fires * _HUNDRED) if leg_fires > _ZERO else _ZERO

        leg_drag = Decimal(str(leg["stop_whipsaw_fee_drag_bps"]))
        win_drag = Decimal(str(win["stop_whipsaw_fee_drag_bps"]))
        drag_red_pct = ((leg_drag - win_drag) / leg_drag * _HUNDRED) if leg_drag > _ZERO else _ZERO

        leg_sr = Decimal(str(leg["metrics"]["sharpe"]))
        win_sr = Decimal(str(win["metrics"]["sharpe"]))
        ctl_sr = Decimal(str(ctl["metrics"]["sharpe"]))

        leg_cal = Decimal(str(leg["metrics"]["calmar"]))
        win_cal = Decimal(str(win["metrics"]["calmar"]))

        win_dd = Decimal(str(win["metrics"]["max_dd_pct"]))
        ctl_dd = Decimal(str(ctl["metrics"]["max_dd_pct"]))

    causality_ok = bool(rep.get("causality_proof", {}).get("causality_invariant", False))
    checks: Dict[str, bool] = {
        "throttle_binding_lt_35pct": bool(win_bind < HOLDOUT_MAX_BIND_PCT),
        "stop_fires_reduction_ge_75pct": bool(leg_fires > _ZERO and stop_red_pct >= HOLDOUT_MIN_STOP_REDUCTION_PCT),
        "whipsaw_fee_drag_reduction_ge_75pct": bool(leg_drag > _ZERO and drag_red_pct >= HOLDOUT_MIN_FEE_DRAG_REDUCTION_PCT),
        "beats_legacy_sharpe": bool(win_sr > leg_sr),
        "beats_legacy_calmar": bool(win_cal > leg_cal),
        "lower_max_dd_than_control": bool(win_dd < ctl_dd),
        "holdout_sharpe_ge_0_50": bool(win_sr >= HOLDOUT_MIN_SHARPE),
        "causality_prefix_sha256_invariant": causality_ok,
    }
    passed = sum(1 for v in checks.values() if v)
    verdict = "PASS" if all(checks.values()) else "FAIL"
    return {
        "pre_registered_winner": winner_policy,
        "verdict": verdict,
        "pass": verdict == "PASS",
        "passed_checks": passed,
        "total_checks": len(checks),
        "checks": checks,
        "thresholds": {
            "max_throttle_binding_pct": str(HOLDOUT_MAX_BIND_PCT),
            "min_stop_fires_reduction_pct": str(HOLDOUT_MIN_STOP_REDUCTION_PCT),
            "min_fee_drag_reduction_pct": str(HOLDOUT_MIN_FEE_DRAG_REDUCTION_PCT),
            "min_holdout_sharpe": str(HOLDOUT_MIN_SHARPE),
        },
        "measured": {
            "winner_throttle_binding_pct": str(_q2(win_bind)),
            "legacy_throttle_binding_pct": str(_q2(leg_bind)),
            "stop_fires_reduction_pct": str(_q2(stop_red_pct)),
            "whipsaw_fee_drag_reduction_pct": str(_q2(drag_red_pct)),
            "winner_sharpe": str(_q4(win_sr)),
            "legacy_sharpe": str(_q4(leg_sr)),
            "control_sharpe": str(_q4(ctl_sr)),
            "winner_calmar": str(_q4(win_cal)),
            "legacy_calmar": str(_q4(leg_cal)),
            "winner_max_dd_pct": str(_q2(win_dd)),
            "control_max_dd_pct": str(_q2(ctl_dd)),
        },
    }


def format_holdout_markdown_section(
    rep: Mapping[str, Any],
    *,
    marker: str = HOLDOUT_MARKER,
) -> str:
    """Format permanent markdown section appended once to `docs/pending/stop_throttle_regime_study.md`."""
    ho = rep["holdout_opening"]
    ep = rep["eval_period"]
    cp = rep["causality_proof"]
    checks = ho["checks"]
    meas = ho["measured"]
    lines = [
        "---",
        "",
        f"## 4. One-Shot Holdout Opening (`{ep['start']}..{ep['end']}`, {ep['eval_days']} Days) — `{marker}`",
        "",
        f"**Permanent Lock Marker:** `{marker}` (one-shot holdout opened once with ZERO parameter re-tuning; subsequent `--open-holdout` runs refuse fail-closed).",
        "",
        f"- **Pre-registered dev winner evaluated:** `{ho['pre_registered_winner']}` (`4.0x ATR(20)` causal stop + regime throttle ONLY when `BTC < MA200` OR `box_stress >= 100 bp`)",
        f"- **Book / data:** `{rep['book_label']}` | **Box stress:** `{rep['box_stress_source']}` | **Assets:** `{ep['assets']}` | **Eval days:** `{ep['eval_days']}`",
        f"- **Causality `prefix_sha256` proof:** `causality_invariant = {cp['causality_invariant']}` (cutoff `{cp['cutoff_date']}`, future days mutated = `{cp['future_days_mutated']}`, hash `{cp['prefix_sha256_original'][:16]}...`)",
        f"- **Deterministic `snapshot_sha256`:** `{rep['snapshot_sha256']}`",
        "",
        "| Policy Regime | Throttle Bind% | Stop Fires | Whipsaws | Stop Fee Drag (bps) | Sharpe | Calmar | MaxDD% | Worst Day% | CAGR% | DSR |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for pid in ALL_POLICIES:
        r = rep["regimes"][pid]
        m = r["metrics"]
        lines.append(
            f"| `{pid}` | `{r['throttle_binding_pct']}%` | `{r['stop_fires']}` | `{r['stop_whipsaw_fires']}` | "
            f"`{r['stop_whipsaw_fee_drag_bps']}` | `{m['sharpe']}` | `{m['calmar']}` | `{m['max_dd_pct']}%` | "
            f"`{m['worst_day_pct']}%` | `{m['cagr_pct']}%` | `{m['dsr']}` |"
        )
    lines.extend(
        [
            "",
            "### Unsoftened Pre-Registered Holdout Checks (`WIDER_ATR_STOP_4X_REGIME_THROTTLE` vs Legacy vs Unthrottled Control)",
            "",
            "| Check | Threshold | Measured | Result |",
            "|---|---|---|---|",
            f"| `throttle_binding_lt_35pct` | `< 35%` | `{meas['winner_throttle_binding_pct']}%` (legacy `{meas['legacy_throttle_binding_pct']}%`) | `{'PASS' if checks['throttle_binding_lt_35pct'] else 'FAIL'}` |",
            f"| `stop_fires_reduction_ge_75pct` | `>= 75%` | `{meas['stop_fires_reduction_pct']}%` (`{rep['regimes'][POLICY_LEGACY]['stop_fires']} -> {rep['regimes'][ho['pre_registered_winner']]['stop_fires']}`) | `{'PASS' if checks['stop_fires_reduction_ge_75pct'] else 'FAIL'}` |",
            f"| `whipsaw_fee_drag_reduction_ge_75pct` | `>= 75%` | `{meas['whipsaw_fee_drag_reduction_pct']}%` (`{rep['regimes'][POLICY_LEGACY]['stop_whipsaw_fee_drag_bps']} -> {rep['regimes'][ho['pre_registered_winner']]['stop_whipsaw_fee_drag_bps']} bps`) | `{'PASS' if checks['whipsaw_fee_drag_reduction_ge_75pct'] else 'FAIL'}` |",
            f"| `beats_legacy_sharpe` | `winner > legacy` | `{meas['winner_sharpe']}` vs `{meas['legacy_sharpe']}` | `{'PASS' if checks['beats_legacy_sharpe'] else 'FAIL'}` |",
            f"| `beats_legacy_calmar` | `winner > legacy` | `{meas['winner_calmar']}` vs `{meas['legacy_calmar']}` | `{'PASS' if checks['beats_legacy_calmar'] else 'FAIL'}` |",
            f"| `lower_max_dd_than_control` | `winner < control` | `{meas['winner_max_dd_pct']}%` vs `{meas['control_max_dd_pct']}%` | `{'PASS' if checks['lower_max_dd_than_control'] else 'FAIL'}` |",
            f"| `holdout_sharpe_ge_0_50` | `>= 0.50` (`GROUND_TRUTH.md` §5) | `{meas['winner_sharpe']}` | `{'PASS' if checks['holdout_sharpe_ge_0_50'] else 'FAIL'}` |",
            f"| `causality_prefix_sha256_invariant` | `True` | `{cp['causality_invariant']}` | `{'PASS' if checks['causality_prefix_sha256_invariant'] else 'FAIL'}` |",
            "",
            f"**HONEST HOLDOUT VERDICT: `{ho['verdict']}` ({ho['passed_checks']}/{ho['total_checks']} checks passed)**",
            "",
            "Zero parameters were tuned on holdout, zero thresholds were loosened, and ZERO live runner files were modified (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).",
            "",
        ]
    )
    return "\n".join(lines)


def run_one_shot_holdout(
    *,
    doc_path: Path = DEFAULT_HOLDOUT_DOC,
    data_dir: Optional[Path] = None,
    box_mode: str = "proxy",
    offline_sample: bool = False,
    marker: str = HOLDOUT_MARKER,
    holdout_start: str = HOLDOUT_START,
    holdout_end: str = HOLDOUT_END,
) -> Dict[str, Any]:
    """Open the Track F #5 holdout ONCE, permanently stamping `marker` into `doc_path` before reading data.

    Refuses fail-closed (`HOLDOUT_ALREADY_OPENED`) if `marker` is already present in `doc_path`.
    Never re-tunes any parameter; evaluates the frozen pre-registered regimes strictly on holdout.
    """
    doc = Path(doc_path)
    base_text = doc.read_text(encoding="utf-8") if doc.is_file() else ""
    if marker in base_text:
        raise StopThrottleValidationError(
            "HOLDOUT_ALREADY_OPENED",
            f"Permanent one-shot holdout marker {marker!r} is already recorded in {doc}; refusing second holdout open.",
        )

    # Stamp the permanent lock marker BEFORE reading any holdout price bar (fail-closed one-shot guarantee)
    sep = "\n\n" if base_text and not base_text.endswith("\n\n") else ("\n" if base_text and not base_text.endswith("\n") else "")
    lock_stub = f"{base_text}{sep}<!-- {marker}: LOCKED_BEFORE_READ -->\n"
    _write_text_atomic(doc, lock_stub)

    if offline_sample:
        ds = build_offline_sample_book()
        rep = compare_all_four_regimes(
            dates=ds["dates"],
            ohlc_by_asset=ds["ohlc_by_asset"],
            raw_target_weights=ds["raw_target_weights"],
            btc_closes=ds["btc_closes"],
            box_stress_bp=ds["box_stress_bp"],
            funding_by_asset=ds["funding_by_asset"],
            eval_start=ds["eval_start"],
            eval_end=ds["eval_end"],
            book_label="SYNTHETIC_SAMPLE_4_COIN_HOLDOUT",
            box_stress_source="SYNTHETIC_SAMPLE",
            holdout_locked=False,
        )
    else:
        data_root = Path(data_dir) if data_dir else _resolve_default_data_dir()
        ds = load_local_carry_trend_book(
            data_root,
            eval_start=holdout_start,
            eval_end=holdout_end,
            allow_holdout=True,
        )
        box_series = ds["box_stress_proxy_bp"] if box_mode == "proxy" else ds["box_stress_baseline_bp"]
        box_src = (
            "CAUSAL_BTC_STRESS_PROXY_PENDING_R1_BOX_TAPE"
            if box_mode == "proxy"
            else "NY_FED_CALM_35BP_BASELINE_BTC_MA200_ONLY"
        )
        rep = compare_all_four_regimes(
            dates=ds["dates"],
            ohlc_by_asset=ds["ohlc_by_asset"],
            raw_target_weights=ds["raw_target_weights"],
            btc_closes=ds["btc_closes"],
            box_stress_bp=box_series,
            funding_by_asset=ds["funding_by_asset"],
            eval_start=holdout_start,
            eval_end=holdout_end,
            book_label=f"REAL_DATA_CARRY_TREND_HOLDOUT ({'; '.join(ds['data_sources'])})",
            box_stress_source=box_src,
            holdout_locked=False,
        )

    verdict_info = evaluate_holdout_verdict(rep, winner_policy=PRE_REGISTERED_WINNER)
    rep["holdout_opening"] = {
        "marker": marker,
        "doc_path": str(doc),
        **verdict_info,
    }
    rep["snapshot_sha256"] = _canonical_sha256(rep)

    # Permanently append formatted holdout results & verdict (still carrying `marker`)
    section = format_holdout_markdown_section(rep, marker=marker)
    final_text = f"{base_text.rstrip()}\n\n{section}" if base_text.strip() else section
    _write_text_atomic(doc, final_text)
    return rep


# --------------------------------------------------------------------------- CLI
def _format_summary(rep: Dict[str, Any]) -> str:
    lines = [
        f"=== Track F #5: Stop/Throttle Regime Study ({rep['schema']}) ===",
        f"Mode: PAPER_SHADOW_ONLY={rep['paper_shadow_only']} | LIVE_ORDER_CAPABLE={rep['live_order_capable']}",
        f"Book: {rep['book_label']} | Box stress: {rep['box_stress_source']}",
        f"Period: {rep['eval_period']['start']} .. {rep['eval_period']['end']} "
        f"({rep['eval_period']['eval_days']} days, {rep['eval_period']['assets']} assets, holdout_locked={rep['eval_period']['holdout_locked']})",
        "",
        f"{'Policy Regime':<38s} {'Bind%':>6s} {'Stops':>6s} {'Whips':>6s} {'FeeBp':>8s} {'SR':>7s} {'Calmar':>7s} {'MaxDD%':>7s} {'CAGR%':>7s}",
    ]
    for pid in ALL_POLICIES:
        r = rep["regimes"][pid]
        m = r["metrics"]
        lines.append(
            f"{pid:<38s} {r['throttle_binding_pct']:>6s} {r['stop_fires']:>6d} {r['stop_whipsaw_fires']:>6d} "
            f"{r['stop_whipsaw_fee_drag_bps']:>8s} {m['sharpe']:>7s} {m['calmar']:>7s} {m['max_dd_pct']:>7s} {m['cagr_pct']:>7s}"
        )
    ds = rep["delta_summary"]
    lines.extend(
        [
            "",
            f"Throttle binding reduction (Legacy -> Regime): {ds['legacy_throttle_binding_pct']}% -> {ds['regime_throttle_binding_pct']}% ({ds['throttle_binding_reduction_pp']} pp)",
            f"Stop churn reduction: 3x ATR = {ds['atr3x_stop_reduction_pct']}% fewer stops | 4x ATR = {ds['atr4x_stop_reduction_pct']}% fewer stops",
            f"Causality prefix_sha256 invariant: {rep['causality_proof']['causality_invariant']} "
            f"(cutoff={rep['causality_proof']['cutoff_date']}, future_days_mutated={rep['causality_proof']['future_days_mutated']})",
            f"snapshot_sha256: {rep['snapshot_sha256']}",
        ]
    )
    if "holdout_opening" in rep:
        ho = rep["holdout_opening"]
        lines.append(
            f"One-Shot Holdout ({ho['marker']}): VERDICT={ho['verdict']} "
            f"({ho['passed_checks']}/{ho['total_checks']} checks passed)"
        )
    return "\n".join(lines)


def _resolve_default_data_dir() -> Path:
    local = Path("data")
    if (local / "universe_ohlcv").is_dir() or (local / "hourly").is_dir():
        return local
    fallback = Path(r"C:\Users\User\apex-trading-system\data")
    if (fallback / "universe_ohlcv").is_dir() or (fallback / "hourly").is_dir():
        return fallback
    return local


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Track F #5 Stop/Throttle Regime Comparative Study")
    ap.add_argument("--data-dir", type=str, default=None, help="Path to local APEX data/ folder")
    ap.add_argument("--offline-sample", action="store_true", help="Run on deterministic offline sample book")
    ap.add_argument(
        "--open-holdout",
        action="store_true",
        help=f"Open the {HOLDOUT_START}..{HOLDOUT_END} holdout ONCE and record permanent {HOLDOUT_MARKER} lock",
    )
    ap.add_argument(
        "--holdout-doc",
        type=str,
        default=str(DEFAULT_HOLDOUT_DOC),
        help="Markdown registration file recording the permanent one-shot holdout marker and verdict",
    )
    ap.add_argument(
        "--box-mode",
        choices=("proxy", "baseline35bp"),
        default="proxy",
        help="proxy: causal BTC stress proxy; baseline35bp: NY Fed 35bp baseline (isolates BTC < MA200 throttle)",
    )
    ap.add_argument("--json", action="store_true", help="Emit full canonical JSON report")
    ap.add_argument("--out", type=str, default=None, help="Optional path to write JSON report")
    args = ap.parse_args(argv)

    if args.open_holdout:
        rep = run_one_shot_holdout(
            doc_path=Path(args.holdout_doc),
            data_dir=Path(args.data_dir) if args.data_dir else None,
            box_mode=args.box_mode,
            offline_sample=bool(args.offline_sample),
        )
    elif args.offline_sample:
        ds = build_offline_sample_book()
        rep = compare_all_four_regimes(
            dates=ds["dates"],
            ohlc_by_asset=ds["ohlc_by_asset"],
            raw_target_weights=ds["raw_target_weights"],
            btc_closes=ds["btc_closes"],
            box_stress_bp=ds["box_stress_bp"],
            funding_by_asset=ds["funding_by_asset"],
            eval_start=ds["eval_start"],
            eval_end=ds["eval_end"],
            book_label="SYNTHETIC_SAMPLE_4_COIN_BOOK",
            box_stress_source="SYNTHETIC_SAMPLE",
        )
    else:
        data_root = Path(args.data_dir) if args.data_dir else _resolve_default_data_dir()
        ds = load_local_carry_trend_book(data_root, dev_start=DEV_START, dev_end=DEV_END)
        box_series = ds["box_stress_proxy_bp"] if args.box_mode == "proxy" else ds["box_stress_baseline_bp"]
        box_src = (
            "CAUSAL_BTC_STRESS_PROXY_PENDING_R1_BOX_TAPE"
            if args.box_mode == "proxy"
            else "NY_FED_CALM_35BP_BASELINE_BTC_MA200_ONLY"
        )
        rep = compare_all_four_regimes(
            dates=ds["dates"],
            ohlc_by_asset=ds["ohlc_by_asset"],
            raw_target_weights=ds["raw_target_weights"],
            btc_closes=ds["btc_closes"],
            box_stress_bp=box_series,
            funding_by_asset=ds["funding_by_asset"],
            eval_start=DEV_START,
            eval_end=DEV_END,
            book_label=f"REAL_DATA_20COIN_CARRY_TREND_DEV_649D ({'; '.join(ds['data_sources'])})",
            box_stress_source=box_src,
        )

    if args.out:
        _write_text_atomic(Path(args.out), json.dumps(rep, indent=2, sort_keys=True))
    if args.json:
        print(json.dumps(rep, indent=2, sort_keys=True))
    else:
        print(_format_summary(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
