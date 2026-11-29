"""Track F #7/#9 — `round_numbers_maker_only`: Post-Only Maker Fade of Pre-Fixed Psychological Round Levels.

Pre-registered BEFORE reading any real data in `docs/pending/round_numbers_maker_only.md`
(from `docs/VENUE_AND_COST_RETRIAGE_2026-11-29.md` §B, the sole surviving cost-rejected REJECT family).

Core physics & invariants:
  - `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`.
  - Zero `apex.live`, zero network I/O, zero subprocesses, zero key reads.
  - Pure exact `decimal.Decimal` arithmetic (50-digit context); raw Python `float`, `bool`,
    `NaN`, `sNaN`, `Inf`, `-Inf`, non-positive prices, invalid OHLC ordering, and negative fees
    fail closed (`RoundNumbersValidationError`).
  - Pre-fixed psychological round-number ladder generated solely from powers of 10 (`10^k`,
    `k in [-6..7]`) BEFORE reading a single price, sealed by `levels_sha256()`.
  - Post-only (ALO) maker entries & exits with strict **adverse-selection fill model**:
      * ALO rejects any entry quote where the next bar opens at or past the limit price.
      * Fill occurs ONLY when price trades strictly through the resting level by `>= 1 bp`
        (`FILL_THROUGH_BP = 1`). Favorable touches that bounce without trading through remain
        unfilled — the adverse case is the test.
      * Same-bar take-profit is forbidden on the entry bar (hourly OHLC cannot resolve intra-bar
        sequencing). Resting maker take-profit (`EXIT_REVERT_BP = 50`) activates from bar `t+1`,
        also requiring strict `1 bp` trade-through, with unconditional time-stop at `HOLD_HOURS = 12`.
  - Evaluates `gross` (0 bp, no funding), `maker` (1.5 bp/side + funding, verdict scenario),
    `vip_maker` (0.0 bp/side + funding), `maker_double_cost` (3.0 bp/side + funding),
    `taker_ref` (4.5 bp/side + funding), `maker_taker_timeout` (1.5 bp maker / 6.5 bp timeout),
    `maker_one_bar_late`, `breakeven_side_bp`, `non_round_midpoint_control`, and 200-draw
    `random_side_control` (symmetric opposite-side TP/timeout trace).
  - Strict `prefix_sha256` lookahead causality proof under both future mutation and truncation.

CLI:
  python -m apex.round_numbers_maker_study [--data-root path/to/data] [--offline-sample] [--json]
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import hashlib
import hmac
import json
import os
import random
from collections import deque
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from apex.trials import REGISTRY_TRIALS

# --------------------------------------------------------------------------- safety & schema markers
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.round_numbers_maker_study.v1"
STUDY_NAME: str = "round_numbers_maker_only"
REGISTRATION_DOC: str = "docs/pending/round_numbers_maker_only.md"

# --------------------------------------------------------------------------- exact Decimal context & constants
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
_Q3 = Decimal("0.001")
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
HOURS_PER_YEAR = Decimal("8760")  # 24 * 365
SQRT_365 = _CALC_CTX.sqrt(DAY_COUNT_365)
SQRT_8760 = _CALC_CTX.sqrt(HOURS_PER_YEAR)
FIRM_SR_SD = Decimal("0.91")
FIRM_VAR_SR_DAILY = (FIRM_SR_SD * FIRM_SR_SD) / DAY_COUNT_365

# --------------------------------------------------------------------------- pre-registered fixed strategy parameters
# Committed in docs/pending/round_numbers_maker_only.md BEFORE reading any real data.
DECADE_MIN_EXP: int = -6
DECADE_MAX_EXP: int = 7

MIN_QUOTE_DIST_BP = Decimal("10")       # 0.10% minimum passive distance from close
MAX_QUOTE_DIST_BP = Decimal("200")      # 2.00% maximum approach proximity
FILL_THROUGH_BP = Decimal("1")          # 1 bp strict trade-through for adverse-selection fill
EXIT_REVERT_BP = Decimal("50")          # 50 bp (0.50%) resting maker take-profit reversion
HOLD_HOURS: int = 12                    # 12h unconditional max hold time-stop
COOLDOWN_HOURS: int = 1                 # 1h cooldown after exit bar

VOL_WINDOW: int = 720                   # 30 days of hourly returns
MIN_VOL_PERIODS: int = 360              # 15 days minimum warmup
TARGET_VOL = Decimal("0.40")            # 40% annual vol target (matching lead_lag)
MAX_COIN_MULT = Decimal("2.0")          # 2x cap per coin before / N_t
MIN_HOURLY_VOL = Decimal("0.0001")      # Lower vol guard against division by zero

# Cost scenarios (bp per side on turnover)
GROSS_BP = Decimal("0.0")
MAKER_BP = Decimal("1.5")               # Hyperliquid base-tier maker (verdict scenario)
VIP_MAKER_BP = Decimal("0.0")           # 0 bp VIP maker (information only)
MAKER_DOUBLE_BP = Decimal("3.0")        # 2x maker cost stress
TAKER_REF_BP = Decimal("4.5")           # Hyperliquid base-tier taker reference
TIMEOUT_TAKER_SLIP_BP = Decimal("6.5")  # 4.5 bp taker + 2.0 bp slippage on timeout stress

SCENARIOS: Dict[str, Tuple[Decimal, Decimal, Decimal, bool]] = {
    # name -> (entry_bp, tp_exit_bp, timeout_exit_bp, charge_funding)
    "gross": (GROSS_BP, GROSS_BP, GROSS_BP, False),
    "maker": (MAKER_BP, MAKER_BP, MAKER_BP, True),
    "vip_maker": (VIP_MAKER_BP, VIP_MAKER_BP, VIP_MAKER_BP, True),
    "maker_double_cost": (MAKER_DOUBLE_BP, MAKER_DOUBLE_BP, MAKER_DOUBLE_BP, True),
    "taker_ref": (TAKER_REF_BP, TAKER_REF_BP, TAKER_REF_BP, True),
    "maker_taker_timeout": (MAKER_BP, MAKER_BP, TIMEOUT_TAKER_SLIP_BP, True),
}

PERIODS: Tuple[str, ...] = ("build", "test", "y2026")
JUDGED_PERIODS: Tuple[str, ...] = ("test", "y2026")
BAR_SHARPE: Dict[str, Decimal] = {"test": Decimal("0.75"), "y2026": Decimal("0.50")}
MIN_TRADES_BAR: int = 100
CONTROL_DRAWS: int = 200
CONTROL_SEED_BASE: int = 260_100
WARM_FROM_Y2026: str = "2025-10-01 00:00:00"
SCORE_FROM_Y2026: str = "2026-01-01 00:00:00"


# --------------------------------------------------------------------------- exceptions & Decimal validation
class RoundNumbersValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic error code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


def _require_decimal(
    value: Any,
    *,
    name: str,
    allow_zero: bool = True,
    allow_negative: bool = False,
) -> Decimal:
    """Reject raw Python floats, bools, NaN, sNaN, Inf, -Inf, and out-of-range values fail-closed."""
    if isinstance(value, bool):
        raise RoundNumbersValidationError("INVALID_TYPE_BOOL", f"{name} must be Decimal/int/str, got bool.")
    if isinstance(value, float):
        raise RoundNumbersValidationError(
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
            raise RoundNumbersValidationError("EMPTY_DECIMAL_STRING", f"{name} is empty string.")
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise RoundNumbersValidationError("INVALID_DECIMAL", f"{name}={value!r} is not a valid Decimal.") from exc
    else:
        raise RoundNumbersValidationError("INVALID_TYPE", f"{name} must be Decimal/int/str, got {type(value).__name__}.")

    if dec.is_nan() or dec.is_snan() or dec.is_infinite():
        raise RoundNumbersValidationError("NON_FINITE_DECIMAL", f"{name} is non-finite ({dec!r}).")
    if abs(dec) > _MAX_ABS:
        raise RoundNumbersValidationError("OUT_OF_RANGE_DECIMAL", f"{name}={dec} exceeds safety bound.")
    if not allow_negative and dec < _ZERO:
        raise RoundNumbersValidationError("NEGATIVE_VALUE", f"{name} must be non-negative, got {dec}.")
    if not allow_zero and dec == _ZERO:
        raise RoundNumbersValidationError("ZERO_VALUE", f"{name} must be strictly positive, got 0.")
    return dec


def _q2(v: Decimal) -> Decimal:
    return v.quantize(_Q2, rounding=ROUND_HALF_EVEN)


def _q3(v: Decimal) -> Decimal:
    return v.quantize(_Q3, rounding=ROUND_HALF_EVEN)


def _q4(v: Decimal) -> Decimal:
    return v.quantize(_Q4, rounding=ROUND_HALF_EVEN)


def _q6(v: Decimal) -> Decimal:
    return v.quantize(_Q6, rounding=ROUND_HALF_EVEN)


def _q8(v: Decimal) -> Decimal:
    return v.quantize(_Q8, rounding=ROUND_HALF_EVEN)


def _decimal_from_scalar(val: Any) -> Decimal:
    """Convert numeric parquet scalar at the I/O boundary cleanly into exact Decimal."""
    s = f"{float(val):.10f}".rstrip("0").rstrip(".")
    return Decimal(s if s and s != "-0" else "0")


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
class HourlyBar:
    """Validated hourly OHLC bar in exact Decimal (fail-closed on bad ordering/types)."""
    ts: str              # ISO-like UTC timestamp "YYYY-MM-DD HH:MM:SS"
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.ts, str) or len(self.ts.strip()) < 10:
            raise RoundNumbersValidationError("INVALID_TIMESTAMP", f"ts must be non-empty ISO string, got {self.ts!r}.")
        o = _require_decimal(self.open, name="open", allow_zero=False, allow_negative=False)
        h = _require_decimal(self.high, name="high", allow_zero=False, allow_negative=False)
        lo = _require_decimal(self.low, name="low", allow_zero=False, allow_negative=False)
        c = _require_decimal(self.close, name="close", allow_zero=False, allow_negative=False)
        if lo > h:
            raise RoundNumbersValidationError("INVALID_OHLC_LOW_GT_HIGH", f"low={lo} > high={h} at {self.ts}.")
        if lo > o or lo > c:
            raise RoundNumbersValidationError("INVALID_OHLC_LOW", f"low={lo} > open={o} or close={c} at {self.ts}.")
        if h < o or h < c:
            raise RoundNumbersValidationError("INVALID_OHLC_HIGH", f"high={h} < open={o} or close={c} at {self.ts}.")
        object.__setattr__(self, "ts", self.ts.strip())
        object.__setattr__(self, "open", o)
        object.__setattr__(self, "high", h)
        object.__setattr__(self, "low", lo)
        object.__setattr__(self, "close", c)

    @property
    def day(self) -> str:
        return self.ts[:10]


@dataclass(frozen=True)
class TradePath:
    """One exact mark-to-market return & funding path for a single directional realization."""
    exit_bar_ts: str
    exit_day: str
    exit_price: Decimal
    exit_reason: str                                       # "TP_MAKER" | "TIMEOUT"
    hold_bars: int
    mtm_by_day: Tuple[Tuple[str, Decimal], ...]            # unscaled directional price return fraction per day
    funding_by_day: Tuple[Tuple[str, Decimal], ...]        # signed funding PnL fraction (-side * rate) per day


@dataclass(frozen=True)
class FilledTradeRecord:
    """Completed filled trade with both primary fade path and symmetric opposite-side control path."""
    coin: str
    decision_ts: str
    entry_ts: str
    entry_day: str
    level: Decimal
    side: int                                              # +1 (fade long at L_below) or -1 (fade short at L_above)
    weight: Decimal                                        # positive capital weight allocated to this leg
    primary: TradePath
    opposite: TradePath


# --------------------------------------------------------------------------- pre-fixed round-number ladder
_DECADE_MANTISSAS: Tuple[Decimal, ...] = (
    Decimal("1.0"), Decimal("1.1"), Decimal("1.2"), Decimal("1.3"), Decimal("1.4"),
    Decimal("1.5"), Decimal("1.6"), Decimal("1.7"), Decimal("1.8"), Decimal("1.9"),
    Decimal("2.0"), Decimal("2.1"), Decimal("2.2"), Decimal("2.3"), Decimal("2.4"),
    Decimal("2.5"), Decimal("2.75"), Decimal("3.0"), Decimal("3.25"), Decimal("3.5"),
    Decimal("3.75"), Decimal("4.0"), Decimal("4.25"), Decimal("4.5"), Decimal("4.75"),
    Decimal("5.0"), Decimal("5.5"), Decimal("6.0"), Decimal("6.5"), Decimal("7.0"),
    Decimal("7.5"), Decimal("8.0"), Decimal("8.5"), Decimal("9.0"), Decimal("9.5"),
)


def generate_prefixed_round_levels(
    min_exp: int = DECADE_MIN_EXP,
    max_exp: int = DECADE_MAX_EXP,
) -> Tuple[Decimal, ...]:
    """Generate the exact pre-fixed psychological round-number ladder purely from powers of 10."""
    if isinstance(min_exp, bool) or isinstance(max_exp, bool) or min_exp > max_exp:
        raise RoundNumbersValidationError("INVALID_DECADE_RANGE", f"Invalid decade exponents ({min_exp}, {max_exp}).")
    levels: List[Decimal] = []
    with localcontext(_CALC_CTX):
        for exp in range(min_exp, max_exp + 1):
            scale = Decimal(10) ** exp
            for m in _DECADE_MANTISSAS:
                levels.append((m * scale).normalize())
        levels.append((Decimal(10) ** (max_exp + 1)).normalize())
    return tuple(sorted(set(levels)))


def generate_midpoint_control_levels(base_levels: Sequence[Decimal]) -> Tuple[Decimal, ...]:
    """Exact arithmetic midpoints strictly halfway between adjacent pre-fixed round levels."""
    if len(base_levels) < 2:
        raise RoundNumbersValidationError("INSUFFICIENT_LEVELS", "Need >= 2 base levels to build midpoints.")
    mids: List[Decimal] = []
    with localcontext(_CALC_CTX):
        for i in range(len(base_levels) - 1):
            mids.append(((base_levels[i] + base_levels[i + 1]) * _HALF).normalize())
    return tuple(mids)


def levels_sha256(levels: Sequence[Decimal]) -> str:
    """Deterministic SHA-256 fingerprint of a pre-fixed level ladder."""
    encoded = ",".join(format(lv.normalize(), "f") for lv in levels).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


PREFIXED_ROUND_LEVELS: Tuple[Decimal, ...] = generate_prefixed_round_levels()
PREFIXED_MIDPOINT_LEVELS: Tuple[Decimal, ...] = generate_midpoint_control_levels(PREFIXED_ROUND_LEVELS)
PREFIXED_ROUND_LEVELS_SHA256: str = levels_sha256(PREFIXED_ROUND_LEVELS)
PREFIXED_MIDPOINT_LEVELS_SHA256: str = levels_sha256(PREFIXED_MIDPOINT_LEVELS)


# --------------------------------------------------------------------------- pure causal quoting & adverse-selection fills
def bracketing_levels(close_px: Decimal, levels: Sequence[Decimal]) -> Tuple[Optional[Decimal], Optional[Decimal]]:
    """Return `(L_below, L_above)` strictly bracketing `close_px` via binary search."""
    px = _require_decimal(close_px, name="close_px", allow_zero=False, allow_negative=False)
    idx = bisect.bisect_left(levels, px)
    l_below = levels[idx - 1] if idx > 0 else None
    if idx < len(levels) and levels[idx] == px:
        l_above = levels[idx + 1] if (idx + 1) < len(levels) else None
    else:
        l_above = levels[idx] if idx < len(levels) else None
    return l_below, l_above


def select_post_only_quote(
    close_px: Decimal,
    levels: Sequence[Decimal] = PREFIXED_ROUND_LEVELS,
    *,
    min_dist_bp: Decimal = MIN_QUOTE_DIST_BP,
    max_dist_bp: Decimal = MAX_QUOTE_DIST_BP,
) -> Optional[Tuple[int, Decimal]]:
    """Select causal post-only resting quote `(side, level)` from bar close `close_px`, or None.

    side = -1 -> resting post-only sell limit at L_above (fade resistance)
    side = +1 -> resting post-only buy limit at L_below (fade support)
    """
    px = _require_decimal(close_px, name="close_px", allow_zero=False, allow_negative=False)
    min_f = _require_decimal(min_dist_bp, name="min_dist_bp", allow_zero=False, allow_negative=False) / _TEN_THOUSAND
    max_f = _require_decimal(max_dist_bp, name="max_dist_bp", allow_zero=False, allow_negative=False) / _TEN_THOUSAND
    if min_f > max_f:
        raise RoundNumbersValidationError("INVALID_QUOTE_BAND", f"min_dist_bp={min_dist_bp} > max_dist_bp={max_dist_bp}.")

    l_below, l_above = bracketing_levels(px, levels)
    with localcontext(_CALC_CTX):
        d_up = ((l_above - px) / px) if l_above is not None else None
        d_dn = ((px - l_below) / px) if l_below is not None else None

        up_ok = d_up is not None and (min_f <= d_up <= max_f)
        dn_ok = d_dn is not None and (min_f <= d_dn <= max_f)

        if up_ok and dn_ok:
            assert d_up is not None and d_dn is not None and l_above is not None and l_below is not None
            if d_up < d_dn:
                return (-1, l_above)
            if d_dn < d_up:
                return (1, l_below)
            return None
        if up_ok and l_above is not None:
            return (-1, l_above)
        if dn_ok and l_below is not None:
            return (1, l_below)
        return None


def check_adverse_entry_fill(
    side: int,
    level: Decimal,
    bar: HourlyBar,
    *,
    fill_through_bp: Decimal = FILL_THROUGH_BP,
) -> Tuple[bool, str]:
    """Strict ALO + adverse-selection trade-through entry check on `bar`.

    - Post-only ALO rejects if `bar.open` crosses or equals the resting limit price.
    - Fill occurs ONLY when price trades strictly through `level` by `fill_through_bp`.
    """
    if side not in (-1, 1):
        raise RoundNumbersValidationError("INVALID_SIDE", f"side must be -1 or +1, got {side!r}.")
    lv = _require_decimal(level, name="level", allow_zero=False, allow_negative=False)
    ft = _require_decimal(fill_through_bp, name="fill_through_bp", allow_zero=True, allow_negative=False) / _TEN_THOUSAND
    if not isinstance(bar, HourlyBar):
        raise RoundNumbersValidationError("INVALID_BAR_TYPE", f"Expected HourlyBar, got {type(bar).__name__}.")

    with localcontext(_CALC_CTX):
        if side == -1:
            if bar.open >= lv:
                return False, "ALO_REJECTED_OPEN_CROSSED"
            if bar.high > lv * (_ONE + ft):
                return True, "FILLED_TRADE_THROUGH"
            return False, "UNFILLED_NO_TRADE_THROUGH"
        if bar.open <= lv:
            return False, "ALO_REJECTED_OPEN_CROSSED"
        if bar.low < lv * (_ONE - ft):
            return True, "FILLED_TRADE_THROUGH"
        return False, "UNFILLED_NO_TRADE_THROUGH"


def check_adverse_tp_fill(
    side: int,
    tp_level: Decimal,
    bar: HourlyBar,
    *,
    fill_through_bp: Decimal = FILL_THROUGH_BP,
) -> bool:
    """Strict trade-through fill check for a resting post-only take-profit limit."""
    if side not in (-1, 1):
        raise RoundNumbersValidationError("INVALID_SIDE", f"side must be -1 or +1, got {side!r}.")
    tp = _require_decimal(tp_level, name="tp_level", allow_zero=False, allow_negative=False)
    ft = _require_decimal(fill_through_bp, name="fill_through_bp", allow_zero=True, allow_negative=False) / _TEN_THOUSAND
    with localcontext(_CALC_CTX):
        if side == 1:
            return bool(bar.high > tp * (_ONE + ft))
        return bool(bar.low < tp * (_ONE - ft))


def _trace_trade_path(
    bars: Sequence[HourlyBar],
    entry_idx: int,
    entry_price: Decimal,
    side: int,
    *,
    funding_events: Sequence[Tuple[str, Decimal]],
    funding_ts_list: Sequence[str],
    exit_revert_bp: Decimal = EXIT_REVERT_BP,
    fill_through_bp: Decimal = FILL_THROUGH_BP,
    hold_hours: int = HOLD_HOURS,
) -> Tuple[int, TradePath]:
    """Trace exact mark-to-market daily returns & funding accruals from `entry_idx` to TP or timeout."""
    n_bars = len(bars)
    side_d = Decimal(side)
    rev_frac = exit_revert_bp / _TEN_THOUSAND

    with localcontext(_CALC_CTX):
        tp_price = entry_price * (_ONE + side_d * rev_frac)
        full_timeout_idx = entry_idx + hold_hours - 1
        max_exit_idx = min(full_timeout_idx, n_bars - 1)
        default_exit_reason = "TIMEOUT" if max_exit_idx == full_timeout_idx else "END_OF_SERIES"
        mtm_day_acc: Dict[str, Decimal] = {}

        entry_bar = bars[entry_idx]
        if entry_idx == max_exit_idx:
            # Edge case: entry occurs on the very last bar of the series
            exit_idx = entry_idx
            exit_price = entry_bar.close
            exit_reason = default_exit_reason
            mtm_day_acc[entry_bar.day] = side_d * (exit_price - entry_price) / entry_price
        else:
            # Entry bar MTM (no same-bar TP allowed)
            mtm_day_acc[entry_bar.day] = side_d * (entry_bar.close - entry_price) / entry_price
            prev_close = entry_bar.close
            exit_idx = max_exit_idx
            exit_price = bars[max_exit_idx].close
            exit_reason = default_exit_reason

            for k in range(entry_idx + 1, max_exit_idx + 1):
                bk = bars[k]
                if check_adverse_tp_fill(side, tp_price, bk, fill_through_bp=fill_through_bp):
                    exit_idx = k
                    exit_price = tp_price
                    exit_reason = "TP_MAKER"
                    delta = side_d * (exit_price - prev_close) / entry_price
                    mtm_day_acc[bk.day] = mtm_day_acc.get(bk.day, _ZERO) + delta
                    break
                delta = side_d * (bk.close - prev_close) / entry_price
                mtm_day_acc[bk.day] = mtm_day_acc.get(bk.day, _ZERO) + delta
                prev_close = bk.close

        # Funding strictly in (entry_ts, exit_ts] (GROUND_TRUTH.md §2)
        entry_ts = bars[entry_idx].ts
        exit_ts = bars[exit_idx].ts
        fund_day_acc: Dict[str, Decimal] = {}
        if funding_ts_list:
            lo = bisect.bisect_right(funding_ts_list, entry_ts)
            hi = bisect.bisect_right(funding_ts_list, exit_ts)
            for j in range(lo, hi):
                fts, rate = funding_events[j]
                fday = fts[:10]
                # Long (+1) pays positive rate (-rate); Short (-1) receives positive rate (+rate)
                fund_day_acc[fday] = fund_day_acc.get(fday, _ZERO) + (-side_d * rate)

        path = TradePath(
            exit_bar_ts=exit_ts,
            exit_day=bars[exit_idx].day,
            exit_price=exit_price,
            exit_reason=exit_reason,
            hold_bars=(exit_idx - entry_idx + 1),
            mtm_by_day=tuple(sorted(mtm_day_acc.items())),
            funding_by_day=tuple(sorted(fund_day_acc.items())),
        )
        return exit_idx, path


# --------------------------------------------------------------------------- panel trade extraction (strictly causal)
def extract_panel_trades(
    bars_by_coin: Mapping[str, Sequence[HourlyBar]],
    *,
    funding_by_coin: Optional[Mapping[str, Mapping[str, Decimal]]] = None,
    levels: Sequence[Decimal] = PREFIXED_ROUND_LEVELS,
    score_start_ts: Optional[str] = None,
    one_bar_late: bool = False,
    vol_window: int = VOL_WINDOW,
    min_vol_periods: int = MIN_VOL_PERIODS,
    min_quote_dist_bp: Decimal = MIN_QUOTE_DIST_BP,
    max_quote_dist_bp: Decimal = MAX_QUOTE_DIST_BP,
    fill_through_bp: Decimal = FILL_THROUGH_BP,
    exit_revert_bp: Decimal = EXIT_REVERT_BP,
    hold_hours: int = HOLD_HOURS,
    cooldown_hours: int = COOLDOWN_HOURS,
) -> Dict[str, Any]:
    """Extract all strictly causal quotes, ALO rejections, unfilled quotes, and filled trades across a panel."""
    if not bars_by_coin:
        raise RoundNumbersValidationError("EMPTY_PANEL", "bars_by_coin cannot be empty.")
    if hold_hours < 1 or cooldown_hours < 0 or vol_window < 2 or min_vol_periods < 2:
        raise RoundNumbersValidationError("INVALID_WINDOW_PARAM", "Window/hold parameters must be positive.")

    coins = sorted(bars_by_coin.keys())
    # Pass 1 (strictly causal): count how many coins have >= min_vol_periods prior returns at each timestamp ts
    live_count_by_ts: Dict[str, int] = {}
    for c in coins:
        bars = bars_by_coin[c]
        for idx, b in enumerate(bars):
            if idx >= min_vol_periods:
                live_count_by_ts[b.ts] = live_count_by_ts.get(b.ts, 0) + 1

    trades: List[FilledTradeRecord] = []
    quotes_posted = 0
    alo_rejected = 0
    unfilled_no_through = 0
    tp_exits = 0
    timeout_exits = 0
    quote_audit: List[Dict[str, Any]] = []

    with localcontext(_CALC_CTX):
        for c in coins:
            bars = list(bars_by_coin[c])
            n_b = len(bars)
            if n_b < min_vol_periods + 2:
                continue

            # Sorted funding timeline for O(log M) settlement lookup
            fmap = funding_by_coin.get(c, {}) if funding_by_coin else {}
            funding_events: List[Tuple[str, Decimal]] = []
            for fts, fr in sorted(fmap.items()):
                funding_events.append((fts, _require_decimal(fr, name=f"funding[{c}][{fts}]", allow_zero=True, allow_negative=True)))
            funding_ts_list = [x[0] for x in funding_events]

            # Causal O(1) rolling return mean & variance window
            ret_q: deque[Decimal] = deque()
            sum_r = _ZERO
            sum_r2 = _ZERO

            # Track causal per-bar vol eligibility & quote decisions
            # Decision made at bar `dec_idx` close applies to `fill_idx = dec_idx + (2 if one_bar_late else 1)`
            lag = 2 if one_bar_late else 1
            busy_until_idx = -1  # Coin cannot enter before index > busy_until_idx
            pending_quotes: Dict[int, Tuple[int, str, int, Decimal, Decimal]] = {}
            # pending_quotes[fill_idx] = (dec_idx, dec_ts, side, level, weight)

            for i in range(n_b):
                if i > 0:
                    r_i = bars[i].close / bars[i - 1].close - _ONE
                    ret_q.append(r_i)
                    sum_r += r_i
                    sum_r2 += r_i * r_i
                    if len(ret_q) > vol_window:
                        old = ret_q.popleft()
                        sum_r -= old
                        sum_r2 -= old * old

                # 1. Check if a pending resting quote matures on bar i (and coin is flat/outside cooldown)
                pq = pending_quotes.pop(i, None)
                if pq is not None and i > busy_until_idx:
                    dec_idx, dec_ts, side, level, weight = pq
                    in_scored = (score_start_ts is None) or (bars[i].ts >= score_start_ts)
                    if in_scored:
                        quotes_posted += 1
                        filled, status = check_adverse_entry_fill(side, level, bars[i], fill_through_bp=fill_through_bp)
                        if not filled:
                            if status == "ALO_REJECTED_OPEN_CROSSED":
                                alo_rejected += 1
                            else:
                                unfilled_no_through += 1
                        else:
                            exit_idx, primary_path = _trace_trade_path(
                                bars, i, level, side,
                                funding_events=funding_events,
                                funding_ts_list=funding_ts_list,
                                exit_revert_bp=exit_revert_bp,
                                fill_through_bp=fill_through_bp,
                                hold_hours=hold_hours,
                            )
                            _, opp_path = _trace_trade_path(
                                bars, i, level, -side,
                                funding_events=funding_events,
                                funding_ts_list=funding_ts_list,
                                exit_revert_bp=exit_revert_bp,
                                fill_through_bp=fill_through_bp,
                                hold_hours=hold_hours,
                            )
                            if primary_path.exit_reason == "TP_MAKER":
                                tp_exits += 1
                            else:
                                timeout_exits += 1
                            tr = FilledTradeRecord(
                                coin=c,
                                decision_ts=dec_ts,
                                entry_ts=bars[i].ts,
                                entry_day=bars[i].day,
                                level=level,
                                side=side,
                                weight=weight,
                                primary=primary_path,
                                opposite=opp_path,
                            )
                            trades.append(tr)
                            quote_audit.append({
                                "c": c,
                                "dt": dec_ts,
                                "et": bars[i].ts,
                                "xt": primary_path.exit_bar_ts,
                                "s": side,
                                "lv": str(_q6(level)),
                                "w": str(_q6(weight)),
                                "er": primary_path.exit_reason,
                            })
                            busy_until_idx = exit_idx + cooldown_hours

                # 2. At bar i close, if coin is flat (i > busy_until_idx) and has vol warmup, decide resting quote for i + lag
                if i > busy_until_idx and len(ret_q) >= min_vol_periods and (i + lag) < n_b:
                    q_sel = select_post_only_quote(
                        bars[i].close,
                        levels,
                        min_dist_bp=min_quote_dist_bp,
                        max_dist_bp=max_quote_dist_bp,
                    )
                    if q_sel is not None:
                        side, level = q_sel
                        m_len = Decimal(len(ret_q))
                        mean_r = sum_r / m_len
                        var_num = sum_r2 - m_len * mean_r * mean_r
                        if var_num < _ZERO:
                            var_num = _ZERO
                        std_h = (var_num / (m_len - _ONE)).sqrt() if var_num > _ZERO else MIN_HOURLY_VOL
                        if std_h < MIN_HOURLY_VOL:
                            std_h = MIN_HOURLY_VOL
                        ann_vol = std_h * SQRT_8760
                        vscale = min(MAX_COIN_MULT, TARGET_VOL / ann_vol)
                        n_live = max(live_count_by_ts.get(bars[i].ts, 1), 1)
                        weight = vscale / Decimal(n_live)
                        pending_quotes[i + lag] = (i, bars[i].ts, side, level, weight)

    fill_rate_pct = _ZERO
    with localcontext(_CALC_CTX):
        if quotes_posted > 0:
            fill_rate_pct = Decimal(len(trades)) / Decimal(quotes_posted) * _HUNDRED

    return {
        "trades": trades,
        "quotes_posted": quotes_posted,
        "alo_rejected": alo_rejected,
        "unfilled_no_through": unfilled_no_through,
        "filled_trades": len(trades),
        "fill_rate_pct": str(_q2(fill_rate_pct)),
        "tp_exits": tp_exits,
        "timeout_exits": timeout_exits,
        "quote_audit": quote_audit,
    }


# --------------------------------------------------------------------------- daily portfolio scoring & metrics
def _all_scored_days(bars_by_coin: Mapping[str, Sequence[HourlyBar]], score_start_ts: Optional[str]) -> List[str]:
    days_set = set()
    start_day = score_start_ts[:10] if score_start_ts else None
    for bars in bars_by_coin.values():
        for b in bars:
            d = b.day
            if start_day is None or d >= start_day:
                days_set.add(d)
    if not days_set:
        return []
    d0 = dt.date.fromisoformat(min(days_set))
    d1 = dt.date.fromisoformat(max(days_set))
    out: List[str] = []
    cur = d0
    while cur <= d1:
        out.append(cur.isoformat())
        cur += dt.timedelta(days=1)
    return out


def score_trades_daily(
    trades: Sequence[FilledTradeRecord],
    scored_days: Sequence[str],
    *,
    entry_bp: Decimal,
    tp_exit_bp: Decimal,
    timeout_exit_bp: Decimal,
    charge_funding: bool,
    use_opposite_mask: Optional[Sequence[bool]] = None,
) -> Tuple[Dict[str, Decimal], Decimal]:
    """Compute exact daily portfolio return map and total turnover across `scored_days`."""
    daily_pnl: Dict[str, Decimal] = {d: _ZERO for d in scored_days}
    day_set = set(scored_days)
    total_turnover = _ZERO

    with localcontext(_CALC_CTX):
        e_frac = entry_bp / _TEN_THOUSAND
        tp_frac = tp_exit_bp / _TEN_THOUSAND
        to_frac = timeout_exit_bp / _TEN_THOUSAND

        for idx, tr in enumerate(trades):
            path = tr.opposite if (use_opposite_mask is not None and use_opposite_mask[idx]) else tr.primary
            w = tr.weight
            total_turnover += _TWO * w

            for d, mtm_f in path.mtm_by_day:
                if d in day_set:
                    daily_pnl[d] += w * mtm_f

            if charge_funding:
                for d, fund_f in path.funding_by_day:
                    if d in day_set:
                        daily_pnl[d] += w * fund_f

            if tr.entry_day in day_set and e_frac != _ZERO:
                daily_pnl[tr.entry_day] -= w * e_frac
            x_frac = tp_frac if path.exit_reason == "TP_MAKER" else to_frac
            if path.exit_day in day_set and x_frac != _ZERO:
                daily_pnl[path.exit_day] -= w * x_frac

    return daily_pnl, total_turnover


def compute_daily_metrics(
    scored_days: Sequence[str],
    daily_pnl: Mapping[str, Decimal],
) -> Dict[str, Any]:
    """Compute exact Decimal annualized Sharpe (sqrt(365)), annual %, CAGR %, MaxDD %, PSR, DSR."""
    rets = [daily_pnl[d] for d in scored_days]
    n = len(rets)
    if n < 2:
        return {
            "days": n,
            "sharpe": "0.0000",
            "annual_pct": "0.00",
            "cagr_pct": "0.00",
            "max_dd_pct": "0.00",
            "total_return_pct": "0.00",
            "psr": "0.0000",
            "dsr": "0.0000",
            "registry_trials": int(REGISTRY_TRIALS),
        }

    with localcontext(_CALC_CTX):
        eq = _ONE
        peak = _ONE
        max_dd = _ZERO
        sum_r = _ZERO
        for r in rets:
            sum_r += r
            eq = eq * (_ONE + r)
            if eq < _ZERO:
                eq = _ZERO
            if eq > peak:
                peak = eq
            if peak > _ZERO:
                dd = _ONE - eq / peak
                if dd > max_dd:
                    max_dd = dd

        mean_r = sum_r / Decimal(n)
        var_r = sum(((r - mean_r) * (r - mean_r) for r in rets), _ZERO) / Decimal(n - 1)
        std_r = var_r.sqrt() if var_r > _ZERO else _ZERO
        sr_daily = (mean_r / std_r) if std_r > _ZERO else _ZERO
        sr_ann = sr_daily * SQRT_365
        ann_pct = mean_r * DAY_COUNT_365 * _HUNDRED

        years = Decimal(n) / DAY_COUNT_365
        cagr = ((eq.ln() / years).exp() - _ONE) if (eq > _ZERO and years > _ZERO) else -_ONE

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
            "sharpe": str(_q4(sr_ann)),
            "annual_pct": str(_q2(ann_pct)),
            "cagr_pct": str(_q2(cagr * _HUNDRED)),
            "max_dd_pct": str(_q2(max_dd * _HUNDRED)),
            "total_return_pct": str(_q2((eq - _ONE) * _HUNDRED)),
            "psr": str(_q4(psr)),
            "dsr": str(_q4(dsr)),
            "registry_trials": int(REGISTRY_TRIALS),
        }


def compute_breakeven_side_bp(
    trades: Sequence[FilledTradeRecord],
    scored_days: Sequence[str],
) -> Optional[str]:
    """Exact per-side bp at which net P&L (funding included) equals zero: (PnL before fees / turnover) * 10000."""
    daily_zero, turnover = score_trades_daily(
        trades, scored_days,
        entry_bp=_ZERO, tp_exit_bp=_ZERO, timeout_exit_bp=_ZERO,
        charge_funding=True,
    )
    if turnover <= _ZERO:
        return None
    with localcontext(_CALC_CTX):
        net_before_fees = sum(daily_zero.values(), _ZERO)
        be_bp = (net_before_fees / turnover) * _TEN_THOUSAND
        return str(_q3(be_bp))


def _fast_sharpe_from_daily(rets: Sequence[Decimal]) -> Decimal:
    n = len(rets)
    if n < 2:
        return _ZERO
    with localcontext(_CALC_CTX):
        mean_r = sum(rets, _ZERO) / Decimal(n)
        var_r = sum(((r - mean_r) * (r - mean_r) for r in rets), _ZERO) / Decimal(n - 1)
        if var_r <= _ZERO:
            return _ZERO
        return (mean_r / var_r.sqrt()) * SQRT_365


def run_random_side_control(
    trades: Sequence[FilledTradeRecord],
    scored_days: Sequence[str],
    *,
    draws: int = CONTROL_DRAWS,
    seed: int = CONTROL_SEED_BASE,
    side_bp: Decimal = MAKER_BP,
) -> Dict[str, Any]:
    """200-draw symmetric random-side control at `side_bp` maker cost + funding (exact Decimal)."""
    if not trades or draws < 1 or len(scored_days) < 2:
        return {"draws": 0, "seed": seed, "p95": None, "median": None, "mean": None}

    day_index = {d: idx for idx, d in enumerate(scored_days)}
    n_days = len(scored_days)
    # Pre-pack per-trade daily net contributions for primary vs opposite path for ultra-fast exact Decimal draws
    primary_deltas: List[List[Tuple[int, Decimal]]] = []
    opposite_deltas: List[List[Tuple[int, Decimal]]] = []

    with localcontext(_CALC_CTX):
        fee_frac = side_bp / _TEN_THOUSAND
        for tr in trades:
            w = tr.weight
            for path, bucket in ((tr.primary, primary_deltas), (tr.opposite, opposite_deltas)):
                acc: Dict[int, Decimal] = {}
                for d, m in path.mtm_by_day:
                    di = day_index.get(d)
                    if di is not None:
                        acc[di] = acc.get(di, _ZERO) + w * m
                for d, f in path.funding_by_day:
                    di = day_index.get(d)
                    if di is not None:
                        acc[di] = acc.get(di, _ZERO) + w * f
                ei = day_index.get(tr.entry_day)
                if ei is not None:
                    acc[ei] = acc.get(ei, _ZERO) - w * fee_frac
                xi = day_index.get(path.exit_day)
                if xi is not None:
                    acc[xi] = acc.get(xi, _ZERO) - w * fee_frac
                bucket.append(list(acc.items()))

        rng = random.Random(seed)
        sharpes: List[Decimal] = []
        n_tr = len(trades)
        for _ in range(draws):
            vec = [_ZERO] * n_days
            for j in range(n_tr):
                items = primary_deltas[j] if rng.getrandbits(1) else opposite_deltas[j]
                for di, val in items:
                    vec[di] += val
            sharpes.append(_fast_sharpe_from_daily(vec))

        sharpes.sort()
        # Exact linear interpolation for 95th percentile and median in Decimal
        def _percentile(sorted_vals: Sequence[Decimal], pct: Decimal) -> Decimal:
            m = len(sorted_vals)
            if m == 1:
                return sorted_vals[0]
            pos = (pct / _HUNDRED) * Decimal(m - 1)
            lo = int(pos)
            hi = min(lo + 1, m - 1)
            frac = pos - Decimal(lo)
            return sorted_vals[lo] * (_ONE - frac) + sorted_vals[hi] * frac

        p95 = _percentile(sharpes, Decimal("95"))
        med = _percentile(sharpes, Decimal("50"))
        mean_s = sum(sharpes, _ZERO) / Decimal(len(sharpes))
        return {
            "draws": len(sharpes),
            "seed": seed,
            "p95": str(_q4(p95)),
            "median": str(_q4(med)),
            "mean": str(_q4(mean_s)),
        }


# --------------------------------------------------------------------------- strict prefix_sha256 causality proof
def compute_prefix_sha256(
    bars_by_coin: Mapping[str, Sequence[HourlyBar]],
    *,
    cutoff_ts: str,
    funding_by_coin: Optional[Mapping[str, Mapping[str, Decimal]]] = None,
    levels: Sequence[Decimal] = PREFIXED_ROUND_LEVELS,
    score_start_ts: Optional[str] = None,
    vol_window: int = VOL_WINDOW,
    min_vol_periods: int = MIN_VOL_PERIODS,
) -> str:
    """Hash all causal quotes, entry fills, weights, and daily maker returns strictly <= cutoff_ts."""
    ext = extract_panel_trades(
        bars_by_coin,
        funding_by_coin=funding_by_coin,
        levels=levels,
        score_start_ts=score_start_ts,
        vol_window=vol_window,
        min_vol_periods=min_vol_periods,
    )
    # Only include trades whose decision & entry occurred <= cutoff_ts AND whose exit occurred <= cutoff_ts
    # plus entry-side decisions <= cutoff_ts (since exit after cutoff depends on future bars > cutoff).
    entry_prefix = [
        {
            "c": tr.coin,
            "dt": tr.decision_ts,
            "et": tr.entry_ts,
            "s": tr.side,
            "lv": str(_q6(tr.level)),
            "w": str(_q6(tr.weight)),
        }
        for tr in ext["trades"]
        if tr.entry_ts <= cutoff_ts
    ]
    completed_prefix = [
        {
            "c": tr.coin,
            "et": tr.entry_ts,
            "xt": tr.primary.exit_bar_ts,
            "xp": str(_q6(tr.primary.exit_price)),
            "er": tr.primary.exit_reason,
        }
        for tr in ext["trades"]
        if tr.primary.exit_bar_ts <= cutoff_ts and tr.primary.exit_reason != "END_OF_SERIES"
    ]
    return _canonical_sha256({
        "cutoff_ts": cutoff_ts,
        "entries_le_cutoff": entry_prefix,
        "completed_le_cutoff": completed_prefix,
    })


def verify_causality(
    bars_by_coin: Mapping[str, Sequence[HourlyBar]],
    *,
    cutoff_ts: str,
    funding_by_coin: Optional[Mapping[str, Mapping[str, Decimal]]] = None,
    levels: Sequence[Decimal] = PREFIXED_ROUND_LEVELS,
    score_start_ts: Optional[str] = None,
    vol_window: int = VOL_WINDOW,
    min_vol_periods: int = MIN_VOL_PERIODS,
) -> Dict[str, Any]:
    """Prove bit-for-bit lookahead invariance via BOTH future mutation AND future truncation."""
    h_orig = compute_prefix_sha256(
        bars_by_coin, cutoff_ts=cutoff_ts, funding_by_coin=funding_by_coin,
        levels=levels, score_start_ts=score_start_ts,
        vol_window=vol_window, min_vol_periods=min_vol_periods,
    )
    ext_orig = extract_panel_trades(
        bars_by_coin, funding_by_coin=funding_by_coin, levels=levels,
        score_start_ts=score_start_ts, vol_window=vol_window, min_vol_periods=min_vol_periods,
    )
    future_orig = [row for row in ext_orig["quote_audit"] if row["et"] > cutoff_ts]

    # Mutate all bars strictly after cutoff_ts (keep timestamps, sharply alter prices)
    mut_bars: Dict[str, List[HourlyBar]] = {}
    future_bars_mutated = 0
    with localcontext(_CALC_CTX):
        for c, bars in bars_by_coin.items():
            out_b: List[HourlyBar] = []
            for idx, b in enumerate(bars):
                if b.ts > cutoff_ts:
                    future_bars_mutated += 1
                    mult = Decimal("1.37") if (idx % 2 == 0) else Decimal("0.71")
                    o = _q6(b.open * mult)
                    h = _q6(b.high * mult * Decimal("1.03"))
                    lo = _q6(b.low * mult * Decimal("0.97"))
                    cl = _q6(b.close * mult)
                    out_b.append(HourlyBar(ts=b.ts, open=o, high=max(o, h, lo, cl), low=min(o, h, lo, cl), close=cl))
                else:
                    out_b.append(b)
            mut_bars[c] = out_b

    h_mut = compute_prefix_sha256(
        mut_bars, cutoff_ts=cutoff_ts, funding_by_coin=funding_by_coin,
        levels=levels, score_start_ts=score_start_ts,
        vol_window=vol_window, min_vol_periods=min_vol_periods,
    )
    ext_mut = extract_panel_trades(
        mut_bars, funding_by_coin=funding_by_coin, levels=levels,
        score_start_ts=score_start_ts, vol_window=vol_window, min_vol_periods=min_vol_periods,
    )
    future_mut = [row for row in ext_mut["quote_audit"] if row["et"] > cutoff_ts]

    # Truncate all bars strictly after cutoff_ts
    trunc_bars: Dict[str, List[HourlyBar]] = {
        c: [b for b in bars if b.ts <= cutoff_ts]
        for c, bars in bars_by_coin.items()
    }
    h_trunc = compute_prefix_sha256(
        trunc_bars, cutoff_ts=cutoff_ts, funding_by_coin=funding_by_coin,
        levels=levels, score_start_ts=score_start_ts,
        vol_window=vol_window, min_vol_periods=min_vol_periods,
    )

    invariant = hmac.compare_digest(h_orig, h_mut) and hmac.compare_digest(h_orig, h_trunc)
    future_changed = (future_orig != future_mut)
    return {
        "cutoff_ts": cutoff_ts,
        "future_bars_mutated": future_bars_mutated,
        "prefix_sha256_original": h_orig,
        "prefix_sha256_mutated_future": h_mut,
        "prefix_sha256_truncated_future": h_trunc,
        "causality_invariant": bool(invariant),
        "future_changed_something": bool(future_changed),
    }


# --------------------------------------------------------------------------- period & full study evaluation
def evaluate_period(
    bars_by_coin: Mapping[str, Sequence[HourlyBar]],
    *,
    funding_by_coin: Optional[Mapping[str, Mapping[str, Decimal]]] = None,
    score_start_ts: Optional[str] = None,
    controls: int = CONTROL_DRAWS,
    control_seed: int = CONTROL_SEED_BASE,
    with_control: bool = True,
    vol_window: int = VOL_WINDOW,
    min_vol_periods: int = MIN_VOL_PERIODS,
) -> Dict[str, Any]:
    """Evaluate all pre-registered scenarios, break-even fee, midpoint control, and random-side control."""
    scored_days = _all_scored_days(bars_by_coin, score_start_ts)
    n_days = max(len(scored_days), 1)

    ext = extract_panel_trades(
        bars_by_coin,
        funding_by_coin=funding_by_coin,
        levels=PREFIXED_ROUND_LEVELS,
        score_start_ts=score_start_ts,
        one_bar_late=False,
        vol_window=vol_window,
        min_vol_periods=min_vol_periods,
    )
    trades = ext["trades"]

    scenario_stats: Dict[str, Dict[str, Any]] = {}
    total_turnover = _ZERO
    for name, (e_bp, tp_bp, to_bp, chg_f) in SCENARIOS.items():
        dpnl, turn = score_trades_daily(
            trades, scored_days,
            entry_bp=e_bp, tp_exit_bp=tp_bp, timeout_exit_bp=to_bp,
            charge_funding=chg_f,
        )
        total_turnover = turn
        scenario_stats[name] = compute_daily_metrics(scored_days, dpnl)

    # One-bar-late stress at 1.5 bp maker + funding
    ext_late = extract_panel_trades(
        bars_by_coin,
        funding_by_coin=funding_by_coin,
        levels=PREFIXED_ROUND_LEVELS,
        score_start_ts=score_start_ts,
        one_bar_late=True,
        vol_window=vol_window,
        min_vol_periods=min_vol_periods,
    )
    late_dpnl, _ = score_trades_daily(
        ext_late["trades"], scored_days,
        entry_bp=MAKER_BP, tp_exit_bp=MAKER_BP, timeout_exit_bp=MAKER_BP,
        charge_funding=True,
    )
    maker_late_stats = compute_daily_metrics(scored_days, late_dpnl)

    # Shifted non-round midpoint control at 1.5 bp maker + funding
    ext_mid = extract_panel_trades(
        bars_by_coin,
        funding_by_coin=funding_by_coin,
        levels=PREFIXED_MIDPOINT_LEVELS,
        score_start_ts=score_start_ts,
        one_bar_late=False,
        vol_window=vol_window,
        min_vol_periods=min_vol_periods,
    )
    mid_dpnl, _ = score_trades_daily(
        ext_mid["trades"], scored_days,
        entry_bp=MAKER_BP, tp_exit_bp=MAKER_BP, timeout_exit_bp=MAKER_BP,
        charge_funding=True,
    )
    mid_stats = compute_daily_metrics(scored_days, mid_dpnl)

    with localcontext(_CALC_CTX):
        ann_turnover = total_turnover / Decimal(n_days) * DAY_COUNT_365

    out: Dict[str, Any] = {
        "days": len(scored_days),
        "coins": len(bars_by_coin),
        "quotes_posted": ext["quotes_posted"],
        "alo_rejected": ext["alo_rejected"],
        "unfilled_no_through": ext["unfilled_no_through"],
        "filled_trades": ext["filled_trades"],
        "fill_rate_pct": ext["fill_rate_pct"],
        "tp_exits": ext["tp_exits"],
        "timeout_exits": ext["timeout_exits"],
        "turnover_x_capital_a_year": str(_q2(ann_turnover)),
        "scenarios": scenario_stats,
        "maker_one_bar_late": maker_late_stats,
        "non_round_midpoint_control": {
            "filled_trades": ext_mid["filled_trades"],
            "fill_rate_pct": ext_mid["fill_rate_pct"],
            **mid_stats,
        },
        "breakeven_side_bp": compute_breakeven_side_bp(trades, scored_days),
    }
    if with_control:
        out["random_side_control"] = run_random_side_control(
            trades, scored_days, draws=controls, seed=control_seed, side_bp=MAKER_BP,
        )
    return out


def evaluate_verdict(res: Mapping[str, Any]) -> Dict[str, Any]:
    """Strict, unsoftened pre-registered bar from `docs/pending/round_numbers_maker_only.md`."""
    checks: Dict[str, bool] = {}
    for per in JUDGED_PERIODS:
        r = res.get(per)
        need_sr = BAR_SHARPE[per]
        if not isinstance(r, Mapping):
            for tag in (
                f"sharpe_ge_{need_sr}",
                "above_control_p95",
                "beats_non_round_midpoint",
                "double_cost_positive",
                "one_bar_late_positive",
                "min_trades_ge_100",
            ):
                checks[f"{per}_{tag}"] = False
            continue
        maker_sr = Decimal(str(r["scenarios"]["maker"]["sharpe"]))
        dbl_sr = Decimal(str(r["scenarios"]["maker_double_cost"]["sharpe"]))
        late_sr = Decimal(str(r["maker_one_bar_late"]["sharpe"]))
        mid_sr = Decimal(str(r["non_round_midpoint_control"]["sharpe"]))
        p95_raw = (r.get("random_side_control") or {}).get("p95")
        p95_sr = Decimal(str(p95_raw)) if p95_raw is not None else None

        checks[f"{per}_sharpe_ge_{need_sr}"] = bool(maker_sr >= need_sr)
        checks[f"{per}_above_control_p95"] = bool(p95_sr is not None and maker_sr > p95_sr)
        checks[f"{per}_beats_non_round_midpoint"] = bool(maker_sr > mid_sr)
        checks[f"{per}_double_cost_positive"] = bool(dbl_sr > _ZERO)
        checks[f"{per}_one_bar_late_positive"] = bool(late_sr > _ZERO)
        checks[f"{per}_min_trades_ge_100"] = bool(int(r.get("filled_trades", 0)) >= MIN_TRADES_BAR)

    caus_ok = bool((res.get("causality_proof") or {}).get("causality_invariant", False))
    checks["causality_prefix_sha256_invariant"] = caus_ok
    passed = sum(1 for v in checks.values() if v)
    ok = bool(checks) and all(checks.values())
    return {
        "verdict": "PASS" if ok else "FAIL",
        "pass": ok,
        "passed_checks": passed,
        "total_checks": len(checks),
        "checks": checks,
    }


# --------------------------------------------------------------------------- local data/lab loader
def _resolve_default_data_root() -> Path:
    local = Path("data")
    if (local / "lab" / "test").is_dir():
        return local
    fallback = Path(r"C:\Users\User\apex-trading-system\data")
    if (fallback / "lab" / "test").is_dir():
        return fallback
    return local


def _df_to_hourly_bars(df: Any) -> List[HourlyBar]:
    bars: List[HourlyBar] = []
    # Fast columnar extraction, validated strictly at the Decimal boundary
    idx_list = df.index
    opens = df["open"].to_numpy()
    highs = df["high"].to_numpy()
    lows = df["low"].to_numpy()
    closes = df["close"].to_numpy()
    for i in range(len(df)):
        o_f, h_f, l_f, c_f = float(opens[i]), float(highs[i]), float(lows[i]), float(closes[i])
        if not (o_f > 0 and h_f > 0 and l_f > 0 and c_f > 0):
            continue
        hi_f = max(o_f, h_f, l_f, c_f)
        lo_f = min(o_f, h_f, l_f, c_f)
        ts_str = idx_list[i].strftime("%Y-%m-%d %H:%M:%S")
        bars.append(
            HourlyBar(
                ts=ts_str,
                open=_decimal_from_scalar(o_f),
                high=_decimal_from_scalar(hi_f),
                low=_decimal_from_scalar(lo_f),
                close=_decimal_from_scalar(c_f),
            )
        )
    return bars


def load_lab_period(root: Path, period: str) -> Tuple[Dict[str, List[HourlyBar]], Optional[str], Dict[str, Any]]:
    """Load real Binance hourly bars from `<root>/lab/<period>` with y2026 warm-up from build."""
    import pandas as pd

    if period not in PERIODS:
        raise RoundNumbersValidationError("UNKNOWN_PERIOD", f"Unknown period {period!r}.")
    lab_dir = Path(root) / "lab" / period
    if not lab_dir.is_dir():
        raise RoundNumbersValidationError("MISSING_LAB_DIR", f"Lab period folder not found: {lab_dir}")

    raw_dfs: Dict[str, Any] = {}
    for fp in sorted(lab_dir.glob("*.parquet")):
        df = pd.read_parquet(fp)
        df.index = pd.to_datetime(df.index)
        df = df[~df.index.duplicated(keep="last")].sort_index()
        raw_dfs[fp.stem] = df

    score_start: Optional[str] = None
    if period == "y2026":
        score_start = SCORE_FROM_Y2026
        build_dir = Path(root) / "lab" / "build"
        if build_dir.is_dir():
            warm_ts = pd.Timestamp(WARM_FROM_Y2026)
            score_ts = pd.Timestamp(SCORE_FROM_Y2026)
            for coin in list(raw_dfs.keys()):
                bfp = build_dir / f"{coin}.parquet"
                if bfp.is_file():
                    bdf = pd.read_parquet(bfp)
                    bdf.index = pd.to_datetime(bdf.index)
                    bdf = bdf[~bdf.index.duplicated(keep="last")].sort_index()
                    pre = bdf[(bdf.index >= warm_ts) & (bdf.index < score_ts)]
                    if len(pre):
                        comb = pd.concat([pre, raw_dfs[coin]])
                        raw_dfs[coin] = comb[~comb.index.duplicated(keep="last")].sort_index()

    bars_by_coin: Dict[str, List[HourlyBar]] = {}
    for coin, df in raw_dfs.items():
        bars = _df_to_hourly_bars(df)
        if bars:
            bars_by_coin[coin] = bars

    if "BTC" not in bars_by_coin:
        raise RoundNumbersValidationError("MISSING_BTC_LAB", f"No BTC bars loaded from {lab_dir}")

    btc_bars = bars_by_coin["BTC"]
    btc_hash = hashlib.sha256(
        ",".join(f"{b.ts}:{b.close}" for b in btc_bars).encode("utf-8")
    ).hexdigest()
    fp_info = {
        "coins": len(bars_by_coin),
        "btc_bars": len(btc_bars),
        "first_ts": btc_bars[0].ts,
        "last_ts": btc_bars[-1].ts,
        "btc_close_sha256": btc_hash,
    }
    return bars_by_coin, score_start, fp_info


def load_lab_funding(root: Path, coin: str) -> Dict[str, Decimal]:
    """Load Binance per-settlement funding from `<root>/funding_early` and `<root>/funding`."""
    import pandas as pd

    root = Path(root)
    parts = []
    fe = root / "funding_early"
    if fe.is_dir():
        for fp in sorted(fe.glob(f"{coin}.parquet")):
            parts.append(pd.read_parquet(fp)["rate"])
    fd = root / "funding"
    if fd.is_dir():
        for fp in sorted(fd.glob(f"binance_{coin}USDT*.parquet")):
            parts.append(pd.read_parquet(fp)["rate"])
    if not parts:
        return {}
    s = pd.concat(parts).sort_index()
    s.index = pd.to_datetime(s.index).floor("s")
    s = s[~s.index.duplicated(keep="last")]
    out: Dict[str, Decimal] = {}
    for ts, val in s.items():
        if pd.notna(val):
            out[ts.strftime("%Y-%m-%d %H:%M:%S")] = _decimal_from_scalar(float(val))
    return out


# --------------------------------------------------------------------------- deterministic offline sample panel
def build_offline_sample_panel(n_hours: int = 900) -> Dict[str, Any]:
    """Deterministic multi-coin synthetic hourly fixture for offline testing & CLI smoke runs."""
    t0 = dt.datetime(2025, 1, 1, 0, 0, 0)
    specs = (
        ("BTC", Decimal("59500"), Decimal("60000"), Decimal("55000")),
        ("ETH", Decimal("2960"), Decimal("3000"), Decimal("2750")),
        ("SOL", Decimal("197"), Decimal("200"), Decimal("190")),
    )
    bars_by_coin: Dict[str, List[HourlyBar]] = {}
    funding_by_coin: Dict[str, Dict[str, Decimal]] = {}

    with localcontext(_CALC_CTX):
        for j, (coin, base_px, upper_lv, lower_lv) in enumerate(specs):
            bars: List[HourlyBar] = []
            fmap: Dict[str, Decimal] = {}
            px = base_px
            for i in range(n_hours):
                ts = (t0 + dt.timedelta(hours=i)).strftime("%Y-%m-%d %H:%M:%S")
                phase = (i + j * 7) % 24
                # Oscillate gently near psychological levels with realistic trade-through wicks
                if phase == 10:
                    # Approach just under upper round level
                    cl = _q4(upper_lv * Decimal("0.992"))
                    o = px
                    hi = max(o, cl) * Decimal("1.002")
                    lo = min(o, cl) * Decimal("0.998")
                elif phase == 11:
                    # Wick strictly through upper round level (+0.4%), close slightly below
                    o = px
                    hi = _q4(upper_lv * Decimal("1.004"))
                    cl = _q4(upper_lv * Decimal("0.997"))
                    lo = min(o, cl) * Decimal("0.997")
                elif phase == 13:
                    # Mean-revert 0.8% below upper round level -> hits maker TP
                    o = px
                    cl = _q4(upper_lv * Decimal("0.991"))
                    lo = _q4(upper_lv * Decimal("0.989"))
                    hi = max(o, cl) * Decimal("1.001")
                elif phase == 20:
                    # Approach just above lower round level
                    o = px
                    cl = _q4(lower_lv * Decimal("1.008"))
                    hi = max(o, cl) * Decimal("1.002")
                    lo = min(o, cl) * Decimal("0.998")
                elif phase == 21:
                    # Wick strictly through lower round level (-0.4%)
                    o = px
                    lo = _q4(lower_lv * Decimal("0.996"))
                    cl = _q4(lower_lv * Decimal("1.002"))
                    hi = max(o, cl) * Decimal("1.003")
                elif phase == 23:
                    # Bounce +0.8% above lower round level
                    o = px
                    cl = _q4(lower_lv * Decimal("1.009"))
                    hi = _q4(lower_lv * Decimal("1.011"))
                    lo = min(o, cl) * Decimal("0.999")
                else:
                    step = Decimal("1.0015") if ((i + j) % 2 == 0) else Decimal("0.9985")
                    o = px
                    cl = _q4(px * step)
                    hi = _q4(max(o, cl) * Decimal("1.002"))
                    lo = _q4(min(o, cl) * Decimal("0.998"))

                bars.append(HourlyBar(ts=ts, open=o, high=max(o, hi, lo, cl), low=min(o, hi, lo, cl), close=cl))
                if i % 8 == 0:
                    fmap[ts] = Decimal("0.0001")
                px = cl
            bars_by_coin[coin] = bars
            funding_by_coin[coin] = fmap

    return {
        "bars_by_coin": bars_by_coin,
        "funding_by_coin": funding_by_coin,
        "vol_window": 48,
        "min_vol_periods": 24,
    }


# --------------------------------------------------------------------------- full study runner
def run_study(
    data_root: Path,
    *,
    controls: int = CONTROL_DRAWS,
    periods: Sequence[str] = PERIODS,
) -> Dict[str, Any]:
    """Run the complete pre-registered `round_numbers_maker_only` study on real local `data/lab`."""
    root = Path(data_root)
    funding_cache: Dict[str, Dict[str, Decimal]] = {}
    res: Dict[str, Any] = {
        "schema": SCHEMA,
        "study": STUDY_NAME,
        "registration": REGISTRATION_DOC,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "registry_trials": int(REGISTRY_TRIALS),
        "levels_count": len(PREFIXED_ROUND_LEVELS),
        "levels_sha256": PREFIXED_ROUND_LEVELS_SHA256,
        "midpoint_levels_sha256": PREFIXED_MIDPOINT_LEVELS_SHA256,
        "parameters": {
            "min_quote_dist_bp": str(MIN_QUOTE_DIST_BP),
            "max_quote_dist_bp": str(MAX_QUOTE_DIST_BP),
            "fill_through_bp": str(FILL_THROUGH_BP),
            "exit_revert_bp": str(EXIT_REVERT_BP),
            "hold_hours": HOLD_HOURS,
            "cooldown_hours": COOLDOWN_HOURS,
            "vol_window": VOL_WINDOW,
            "min_vol_periods": MIN_VOL_PERIODS,
            "target_vol": str(TARGET_VOL),
            "max_coin_mult": str(MAX_COIN_MULT),
        },
        "data_root": str(root),
        "data": {},
    }

    for per in periods:
        bars_by_coin, score_start, fp_info = load_lab_period(root, per)
        for c in bars_by_coin:
            if c not in funding_cache:
                funding_cache[c] = load_lab_funding(root, c)
        res["data"][per] = fp_info
        seed = CONTROL_SEED_BASE + (10_000 if per == "y2026" else 0)
        res[per] = evaluate_period(
            bars_by_coin,
            funding_by_coin={c: funding_cache[c] for c in bars_by_coin},
            score_start_ts=score_start,
            controls=controls,
            control_seed=seed,
            with_control=(per in JUDGED_PERIODS),
        )
        if per == "test":
            btc_bars = bars_by_coin["BTC"]
            cutoff_ts = btc_bars[len(btc_bars) // 2].ts
            res["causality_proof"] = verify_causality(
                bars_by_coin,
                cutoff_ts=cutoff_ts,
                funding_by_coin={c: funding_cache[c] for c in bars_by_coin},
                score_start_ts=score_start,
            )

    res["verdict"] = evaluate_verdict(res)
    res["snapshot_sha256"] = _canonical_sha256(res)
    return res


def _write_text_atomic(path: Path, text: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)


def _format_summary(rep: Mapping[str, Any]) -> str:
    lines = [
        f"=== Track F #7/#9: {rep['study']} ({rep['schema']}) ===",
        f"Mode: PAPER_SHADOW_ONLY={rep['paper_shadow_only']} | LIVE_ORDER_CAPABLE={rep['live_order_capable']}",
        f"Pre-fixed round levels: {rep['levels_count']} levels (sha256={rep['levels_sha256'][:16]}...)",
        "",
        f"{'Period':<8s} {'Trades':>7s} {'Fill%':>6s} {'Gross':>7s} {'Maker':>7s} {'VIP0':>7s} {'2xCost':>7s} {'Late1h':>7s} {'MidCtl':>7s} {'BE_bp':>8s}",
    ]
    for per in PERIODS:
        if per not in rep:
            continue
        r = rep[per]
        sc = r["scenarios"]
        lines.append(
            f"{per:<8s} {r['filled_trades']:>7d} {r['fill_rate_pct']:>6s} "
            f"{sc['gross']['sharpe']:>7s} {sc['maker']['sharpe']:>7s} {sc['vip_maker']['sharpe']:>7s} "
            f"{sc['maker_double_cost']['sharpe']:>7s} {r['maker_one_bar_late']['sharpe']:>7s} "
            f"{r['non_round_midpoint_control']['sharpe']:>7s} {str(r['breakeven_side_bp']):>8s}"
        )
    if "causality_proof" in rep:
        cp = rep["causality_proof"]
        lines.append(
            f"\nCausality prefix_sha256 invariant: {cp['causality_invariant']} "
            f"(cutoff={cp['cutoff_ts']}, future_changed={cp['future_changed_something']})"
        )
    if "verdict" in rep:
        v = rep["verdict"]
        lines.append(f"VERDICT: {v['verdict']} ({v['passed_checks']}/{v['total_checks']} checks passed)")
    lines.append(f"snapshot_sha256: {rep['snapshot_sha256']}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Track F #7/#9 Round Numbers Maker-Only Study")
    ap.add_argument("--data-root", type=str, default=None, help="Directory holding lab/, funding/, funding_early/")
    ap.add_argument("--offline-sample", action="store_true", help="Run on deterministic offline synthetic panel")
    ap.add_argument("--controls", type=int, default=CONTROL_DRAWS, help="Random-side control draws (default 200)")
    ap.add_argument("--json", action="store_true", help="Emit full canonical JSON report")
    ap.add_argument("--out", type=str, default=None, help="Optional JSON output path")
    args = ap.parse_args(argv)

    if args.offline_sample:
        ds = build_offline_sample_panel()
        bars = ds["bars_by_coin"]
        fund = ds["funding_by_coin"]
        vw, mvp = ds["vol_window"], ds["min_vol_periods"]
        per_res = evaluate_period(
            bars, funding_by_coin=fund, controls=min(args.controls, 40),
            control_seed=CONTROL_SEED_BASE, with_control=True,
            vol_window=vw, min_vol_periods=mvp,
        )
        btc = bars["BTC"]
        caus = verify_causality(
            bars, cutoff_ts=btc[len(btc) // 2].ts, funding_by_coin=fund,
            vol_window=vw, min_vol_periods=mvp,
        )
        rep: Dict[str, Any] = {
            "schema": SCHEMA,
            "study": STUDY_NAME,
            "registration": REGISTRATION_DOC,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "execution_mode": EXECUTION_MODE,
            "registry_trials": int(REGISTRY_TRIALS),
            "levels_count": len(PREFIXED_ROUND_LEVELS),
            "levels_sha256": PREFIXED_ROUND_LEVELS_SHA256,
            "midpoint_levels_sha256": PREFIXED_MIDPOINT_LEVELS_SHA256,
            "offline_sample": True,
            "test": per_res,
            "y2026": per_res,
            "causality_proof": caus,
        }
        rep["verdict"] = evaluate_verdict(rep)
        rep["snapshot_sha256"] = _canonical_sha256(rep)
    else:
        data_root = Path(args.data_root) if args.data_root else _resolve_default_data_root()
        rep = run_study(data_root, controls=args.controls)

    if args.out:
        _write_text_atomic(Path(args.out), json.dumps(rep, indent=2, sort_keys=True))
    if args.json:
        print(json.dumps(rep, indent=2, sort_keys=True))
    else:
        print(_format_summary(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
