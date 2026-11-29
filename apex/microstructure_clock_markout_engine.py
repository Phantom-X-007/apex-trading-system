"""Information-Driven Microstructure Clock, Multi-Horizon Fill Markout & Toxicity
Engine, and Hyperliquid Cancel-Priority + Growth-Mode Advantage Pricer — Wave 31-C
(Pure Lane A).

Pure offline / paper-shadow microstructure, markout-attribution, and fee/quote
pricing layer bridging APEX alpha research and passive maker execution:
``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``, ``THREE_PLANE_ISOLATED = True``.

Zero ``apex.live`` imports, zero network I/O, zero key/signing/exchange-client
imports, zero wall-clock reads, exact ``decimal.Decimal`` money/price/bps math,
strict fail-closed validation, and ``prefix_sha256`` causal proofs.

Components
----------
1. ``InformationBarAggregator``:
   - López de Prado Volume Bars, Dollar Bars, and Tick-Imbalance Bars (TIBs)
     with strictly causal EWMA adaptive threshold updating.
   - Exact Decimal conservation of base volume, dollar notional, and tick count
     across completed bars + pending accumulator (and across VPIN buckets).
   - Bar-level signed Order-Flow Imbalance (OFI), volume-synchronized VPIN,
     and causal streaming Kyle's lambda (price impact per signed $1M flow).
2. ``MarkoutCurveAnalyzer``:
   - 7-horizon fill markout curve (``10ms``, ``100ms``, ``1s``, ``10s``,
     ``60s``, ``300s``, ``3600s``) with exact Decimal identity
     ``gross_spread == realized_spread + adverse_selection`` in USD and bps.
   - 4-regime live flow-toxicity classifier: ``BENIGN_RETAIL``,
     ``BALANCED_TWO_SIDED``, ``TOXIC_LATENCY_ARB``, ``CASCADE_ONE_WAY``
     (with direct step-aside & O2 cascade-follow handoff signal).
3. ``HyperliquidMicrostructurePricer``:
   - Explicitly prices Hyperliquid's intra-block Cancel-Priority Rule
     (cancels & ALO execute strictly ahead of incoming takers, even
     priority-tipped takers): computes exact ``free_cancel_option_bp``,
     ``cancel_priority_edge_vs_fifo_bp``, and optimal Avellaneda-Stoikov +
     inventory-skewed post-only (ALO) bid/ask quotes.
   - Models HIP-3 Growth Mode (``90%`` fee & rate-limit reduction), HL Spot
     ``2x`` weighted-volume multiplier, HYPE staking discounts, and per-fill
     maker tiers from ``-0.003%`` (``-0.30 bp``) to ``+0.015%`` (``+1.50 bp``),
     computing exact net-of-fee breakeven thresholds for ``hour_season``,
     ``lead_lag``, and ``xyz_mm``.
4. ``verify_information_clock_causality`` & ``build_microstructure_clock_snapshot``:
   - Bit-for-bit ``prefix_sha256`` lookahead-invariance proof across future
     truncation, shuffling, reversal, and shock perturbations.
   - Zero-secret, viewer-safe canonical snapshot ready for Control Center
     ``v21.12.0``.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
import hashlib
import json
import random
import re
from typing import Any

# ---------------------------------------------------------------------------
# Module-level lane, mode & safety boundaries
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.microstructure_clock_markout.w31c.v1"
CONTROL_CENTER_TARGET = "v21.12.0"

BAR_TYPE_VOLUME = "VOLUME"
BAR_TYPE_DOLLAR = "DOLLAR"
BAR_TYPE_TICK_IMBALANCE = "TICK_IMBALANCE"
BAR_TYPES: tuple[str, ...] = (BAR_TYPE_VOLUME, BAR_TYPE_DOLLAR, BAR_TYPE_TICK_IMBALANCE)

MARKOUT_HORIZONS_MS: tuple[int, ...] = (
    10,
    100,
    1_000,
    10_000,
    60_000,
    300_000,
    3_600_000,
)
MARKOUT_HORIZON_LABELS: dict[int, str] = {
    10: "10ms",
    100: "100ms",
    1_000: "1s",
    10_000: "10s",
    60_000: "60s",
    300_000: "300s",
    3_600_000: "3600s",
}

REGIME_BENIGN_RETAIL = "BENIGN_RETAIL"
REGIME_BALANCED_TWO_SIDED = "BALANCED_TWO_SIDED"
REGIME_TOXIC_LATENCY_ARB = "TOXIC_LATENCY_ARB"
REGIME_CASCADE_ONE_WAY = "CASCADE_ONE_WAY"
FLOW_REGIMES: tuple[str, ...] = (
    REGIME_BENIGN_RETAIL,
    REGIME_BALANCED_TWO_SIDED,
    REGIME_TOXIC_LATENCY_ARB,
    REGIME_CASCADE_ONE_WAY,
)

MARKET_CLASS_CORE_PERP = "CORE_PERP"
MARKET_CLASS_HIP3_GROWTH = "HIP3_GROWTH"
MARKET_CLASS_HIP3_STANDARD = "HIP3_STANDARD"
MARKET_CLASS_SPOT = "SPOT"
MARKET_CLASS_SPOT_STABLE = "SPOT_STABLE"
MARKET_CLASSES = frozenset({
    MARKET_CLASS_CORE_PERP,
    MARKET_CLASS_HIP3_GROWTH,
    MARKET_CLASS_HIP3_STANDARD,
    MARKET_CLASS_SPOT,
    MARKET_CLASS_SPOT_STABLE,
})

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HALF = _D("0.5")
_HUNDRED = _D("100")
_THOUSAND = _D("1000")
_BPS = _D("10000")
_MILLION = _D("1000000")
_EXP_FLOOR = _D("-200")
_MAX_EPOCH_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z

_BP_QUANT = _D("0.0001")
_PX_QUANT = _D("0.00000001")
_RATE_QUANT = _D("0.00000001")
_PROB_QUANT = _D("0.000000000001")
_USD_QUANT = _D("0.000001")

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

# Hyperliquid structural constants (see docs/GROUND_TRUTH.md §1.1 & STRUCTURE_MAP.md §4.1)
HIP3_GROWTH_MODE_DISCOUNT = _D("0.90")
HIP3_GROWTH_MODE_SCALE = _D("0.10")
HIP3_GROWTH_RATE_LIMIT_HEADROOM_MULT = _D("10")
HL_SPOT_VOLUME_MULTIPLIER = _D("2")
HL_CORE_MAKER_MIN_PCT = _D("-0.003")   # -0.30 bp (MM3 continuous rebate)
HL_CORE_MAKER_MAX_PCT = _D("0.015")    # +1.50 bp (Tier 0 base maker)
HL_SPOT_STABLE_DISCOUNT_SCALE = _D("0.20")  # -80% stable-stable spot pairs

SAMPLE_NOW_MS = 1_795_996_800_000  # 2026-11-30T00:00:00Z (deterministic offline stamp)

# Hyperliquid Core Perp 14-day weighted-volume tier table:
# (tier_name, min_14d_weighted_vol_usd, maker_bp, taker_bp, verified_in_repo_code)
HL_CORE_VOLUME_TIERS: tuple[tuple[str, Decimal, Decimal, Decimal, bool], ...] = (
    ("TIER_0_BASE", _D("0"), _D("1.50"), _D("4.50"), True),
    ("TIER_1", _D("5000000"), _D("1.20"), _D("4.00"), False),
    ("TIER_2", _D("25000000"), _D("0.80"), _D("3.50"), False),
    ("TIER_3", _D("100000000"), _D("0.40"), _D("3.00"), False),
    ("TIER_4", _D("500000000"), _D("0.00"), _D("2.80"), False),
    ("TIER_5", _D("2000000000"), _D("0.00"), _D("2.60"), False),
    ("TIER_6", _D("7000000000"), _D("0.00"), _D("2.40"), False),
)

# Hyperliquid Core Spot 14-day weighted-volume tier table:
# (tier_name, min_14d_weighted_vol_usd, maker_bp, taker_bp, verified_in_repo_code)
HL_SPOT_VOLUME_TIERS: tuple[tuple[str, Decimal, Decimal, Decimal, bool], ...] = (
    ("SPOT_TIER_0_BASE", _D("0"), _D("4.00"), _D("7.00"), True),
    ("SPOT_TIER_1", _D("5000000"), _D("3.00"), _D("6.00"), False),
    ("SPOT_TIER_2", _D("25000000"), _D("2.00"), _D("5.00"), False),
    ("SPOT_TIER_3", _D("100000000"), _D("1.00"), _D("4.00"), False),
    ("SPOT_TIER_4", _D("500000000"), _D("0.00"), _D("3.50"), False),
    ("SPOT_TIER_5", _D("2000000000"), _D("0.00"), _D("3.00"), False),
    ("SPOT_TIER_6", _D("7000000000"), _D("0.00"), _D("2.50"), False),
)

# Continuous maker-rebate tiers based on 14-day venue maker volume share (%):
# (mm_tier_name, min_maker_share_pct, maker_rebate_bp)
HL_MM_REBATE_TIERS: tuple[tuple[str, Decimal, Decimal], ...] = (
    ("MM_TIER_1", _D("0.5"), _D("-0.10")),
    ("MM_TIER_2", _D("1.5"), _D("-0.20")),
    ("MM_TIER_3", _D("3.0"), _D("-0.30")),
)

# HYPE staking fee-discount tiers (applies to positive fees only):
# (staking_tier, min_staked_hype, discount_fraction)
HL_STAKING_TIERS: tuple[tuple[str, Decimal, Decimal], ...] = (
    ("NONE", _D("0"), _D("0.00")),
    ("WOOD", _D("10"), _D("0.05")),
    ("BRONZE", _D("100"), _D("0.10")),
    ("SILVER", _D("1000"), _D("0.15")),
    ("GOLD", _D("10000"), _D("0.20")),
    ("PLATINUM", _D("100000"), _D("0.30")),
    ("DIAMOND", _D("500000"), _D("0.40")),
)

# Viewer-safety / three-plane isolation patterns
_HEX_ADDRESS_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_HEX_KEY64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_KEY_NORMALIZE_RE = re.compile(r"[^a-z0-9]")
_FORBIDDEN_EXACT_KEYS = frozenset({"token", "cookie", "seed", "jwt", "secret"})
_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "privatekey",
    "apikey",
    "apisecret",
    "signingkey",
    "walletkey",
    "mnemonic",
    "seedphrase",
    "passphrase",
    "password",
    "credential",
    "authorization",
    "accesstoken",
    "refreshtoken",
    "authtoken",
    "sessiontoken",
    "bearertoken",
    "customer",
    "clientorder",
    "clientid",
    "clientaccount",
    "userorder",
    "userid",
    "privateflow",
    "privatebook",
)


class MicrostructureClockError(ValueError):
    """Fail-closed validation error for Wave 31-C microstructure calculations."""


# ---------------------------------------------------------------------------
# Strict Decimal, clock, quantization & canonical JSON helpers
# ---------------------------------------------------------------------------


def _strict_decimal(value: Any, field: str) -> Decimal:
    """Parse finite exact Decimal from Decimal/int/str; reject bool, float, NaN, Inf."""
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise MicrostructureClockError(
            f"{field} must be a finite Decimal/int/str (floats and bools are forbidden)"
        )
    if isinstance(value, str):
        raw: Any = value.strip()
        if not raw:
            raise MicrostructureClockError(f"{field} cannot be an empty string")
    else:
        raw = value
    try:
        num = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise MicrostructureClockError(f"{field} is not a valid Decimal: {value!r}") from exc
    if not num.is_finite() or (num != _ZERO and abs(num.adjusted()) > 999):
        raise MicrostructureClockError(f"{field} must be a finite Decimal within safe range")
    return _ZERO if num == _ZERO else num


def _strict_positive(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num <= _ZERO:
        raise MicrostructureClockError(f"{field} must be strictly positive")
    return num


def _strict_nonneg(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < _ZERO:
        raise MicrostructureClockError(f"{field} must be non-negative")
    return num


def _strict_unit(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < _ZERO or num > _ONE:
        raise MicrostructureClockError(f"{field} must lie in [0, 1]")
    return num


def _strict_signed_unit(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < -_ONE or num > _ONE:
        raise MicrostructureClockError(f"{field} must lie in [-1, 1]")
    return num


def _strict_int(
    value: Any,
    field: str,
    min_val: int = 0,
    max_val: int = _MAX_EPOCH_MS,
) -> int:
    if type(value) is not int:
        raise MicrostructureClockError(f"{field} must be an exact int (got {type(value).__name__})")
    if value < min_val or value > max_val:
        raise MicrostructureClockError(f"{field} out of bounds [{min_val}, {max_val}]: {value}")
    return value


def _strict_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise MicrostructureClockError(f"{field} must be an exact bool (got {type(value).__name__})")
    return value


def _strict_symbol(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MicrostructureClockError(f"{field} must be a non-empty string")
    cleaned = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,63}", cleaned):
        raise MicrostructureClockError(f"{field} contains disallowed characters: {cleaned!r}")
    return cleaned


def _normalize_side(value: Any, field: str, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not value.strip():
        raise MicrostructureClockError(f"{field} must be 'BUY' or 'SELL'")
    up = value.strip().upper()
    if up in ("BUY", "B"):
        return "BUY"
    if up in ("SELL", "S"):
        return "SELL"
    raise MicrostructureClockError(f"{field} must be 'BUY' or 'SELL' (got {value!r})")


def _q_bp(value: Decimal) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(_BP_QUANT, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _q_px(value: Decimal) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(_PX_QUANT, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _q_rate(value: Decimal) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(_RATE_QUANT, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _q_prob(value: Decimal) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(_PROB_QUANT, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _q_usd(value: Decimal) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _dec_exp(x: Decimal) -> Decimal:
    with localcontext(_CTX):
        if x < _EXP_FLOOR:
            return _ZERO
        return x.exp()


def _dec_ln(x: Decimal) -> Decimal:
    with localcontext(_CTX):
        return x.ln()


def _floor_to_tick(value: Decimal, tick: Decimal) -> Decimal:
    with localcontext(_CTX):
        ticks = (value / tick).to_integral_value(rounding=ROUND_FLOOR)
        out = ticks * tick
        return _ZERO if out == _ZERO else out


def _ceil_to_tick(value: Decimal, tick: Decimal) -> Decimal:
    with localcontext(_CTX):
        ticks = (value / tick).to_integral_value(rounding=ROUND_CEILING)
        out = ticks * tick
        return _ZERO if out == _ZERO else out


def _dec_str(value: Decimal) -> str:
    if value == _ZERO:
        return "0"
    txt = format(value, "f")
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return "0" if txt in ("", "-0") else txt


def _serialize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return _dec_str(value)
    if isinstance(value, Mapping):
        return {str(k): _serialize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_value(v) for v in value]
    return value


def _canonical_json(payload: Any) -> str:
    return json.dumps(_serialize_value(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_canonical(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def assert_viewer_safe_snapshot(payload: Any) -> bool:
    """Fail closed if a snapshot or input contains secret keys or raw 0x addresses/keys."""
    stack: list[Any] = [payload]
    while stack:
        cur = stack.pop()
        if isinstance(cur, Mapping):
            for key, val in cur.items():
                if not isinstance(key, str):
                    raise MicrostructureClockError("Snapshot mapping keys must be strings")
                norm = _KEY_NORMALIZE_RE.sub("", key.lower())
                if norm in _FORBIDDEN_EXACT_KEYS or any(sub in norm for sub in _FORBIDDEN_KEY_SUBSTRINGS):
                    raise MicrostructureClockError(f"Forbidden secret/private field in payload: {key!r}")
                stack.append(val)
        elif isinstance(cur, (list, tuple)):
            stack.extend(cur)
        elif isinstance(cur, str):
            if _HEX_KEY64_RE.search(cur) or _HEX_ADDRESS_RE.search(cur):
                raise MicrostructureClockError("Raw 0x address or 64-hex key literal forbidden in viewer-safe payload")
        elif isinstance(cur, float):
            raise MicrostructureClockError("Lossy float forbidden in viewer-safe exact-Decimal payload")
    return True


# ---------------------------------------------------------------------------
# Pillar 1: Information-Driven Event Clocks (Volume, Dollar, Tick-Imbalance)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MarketTick:
    """Public trade tick with explicit exchange & receipt clock domains."""

    ts_ms: int
    symbol: str
    price: Decimal
    qty: Decimal
    aggressor_side: str | None = None
    recv_ts_ms: int | None = None
    trade_id: str | None = None

    def __post_init__(self) -> None:
        ts = _strict_int(self.ts_ms, "ts_ms", 0, _MAX_EPOCH_MS)
        sym = _strict_symbol(self.symbol, "symbol")
        px = _strict_positive(self.price, "price")
        qty = _strict_positive(self.qty, "qty")
        side = _normalize_side(self.aggressor_side, "aggressor_side", allow_none=True)
        recv = ts if self.recv_ts_ms is None else _strict_int(self.recv_ts_ms, "recv_ts_ms", 0, _MAX_EPOCH_MS)
        if recv < ts:
            raise MicrostructureClockError(
                f"recv_ts_ms ({recv}) cannot precede exchange event ts_ms ({ts})"
            )
        tid = None if self.trade_id is None else _strict_symbol(self.trade_id, "trade_id")
        object.__setattr__(self, "ts_ms", ts)
        object.__setattr__(self, "symbol", sym)
        object.__setattr__(self, "price", px)
        object.__setattr__(self, "qty", qty)
        object.__setattr__(self, "aggressor_side", side)
        object.__setattr__(self, "recv_ts_ms", recv)
        object.__setattr__(self, "trade_id", tid)

    @property
    def dollar_volume(self) -> Decimal:
        with localcontext(_CTX):
            return self.price * self.qty


@dataclass(frozen=True, slots=True)
class InformationBarConfig:
    """Configuration for Volume, Dollar, or Tick-Imbalance bar aggregation."""

    bar_type: str = BAR_TYPE_DOLLAR
    threshold: Decimal = _D("100000")
    vpin_bucket_volume: Decimal = _D("10")
    vpin_use_dollar_buckets: bool = False
    vpin_window_buckets: int = 10
    kyle_window_bars: int = 20
    kyle_min_bars: int = 3
    ewma_span_ticks: int = 10
    ewma_span_imbalance: int = 10
    initial_expected_imbalance: Decimal = _D("0.50")
    min_expected_imbalance: Decimal = _D("0.05")
    min_expected_ticks: Decimal = _D("2")
    max_expected_ticks: Decimal = _D("10000")
    min_tib_threshold: Decimal = _D("2")
    adaptive_threshold: bool = False
    adaptive_span: int = 10

    def __post_init__(self) -> None:
        if not isinstance(self.bar_type, str) or self.bar_type not in BAR_TYPES:
            raise MicrostructureClockError(f"bar_type must be one of {BAR_TYPES} (got {self.bar_type!r})")
        thr = _strict_positive(self.threshold, "threshold")
        vpin_bkt = _strict_positive(self.vpin_bucket_volume, "vpin_bucket_volume")
        vpin_usd = _strict_bool(self.vpin_use_dollar_buckets, "vpin_use_dollar_buckets")
        vpin_win = _strict_int(self.vpin_window_buckets, "vpin_window_buckets", 1, 10_000)
        kyle_win = _strict_int(self.kyle_window_bars, "kyle_window_bars", 2, 10_000)
        kyle_min = _strict_int(self.kyle_min_bars, "kyle_min_bars", 1, kyle_win)
        span_t = _strict_int(self.ewma_span_ticks, "ewma_span_ticks", 1, 10_000)
        span_b = _strict_int(self.ewma_span_imbalance, "ewma_span_imbalance", 1, 10_000)
        init_b = _strict_signed_unit(self.initial_expected_imbalance, "initial_expected_imbalance")
        min_b = _strict_unit(self.min_expected_imbalance, "min_expected_imbalance")
        if min_b <= _ZERO:
            raise MicrostructureClockError("min_expected_imbalance must be strictly positive")
        min_t = _strict_positive(self.min_expected_ticks, "min_expected_ticks")
        max_t = _strict_positive(self.max_expected_ticks, "max_expected_ticks")
        if max_t < min_t:
            raise MicrostructureClockError("max_expected_ticks must be >= min_expected_ticks")
        min_tib = _strict_positive(self.min_tib_threshold, "min_tib_threshold")
        adapt = _strict_bool(self.adaptive_threshold, "adaptive_threshold")
        adapt_span = _strict_int(self.adaptive_span, "adaptive_span", 1, 10_000)

        object.__setattr__(self, "threshold", thr)
        object.__setattr__(self, "vpin_bucket_volume", vpin_bkt)
        object.__setattr__(self, "vpin_use_dollar_buckets", vpin_usd)
        object.__setattr__(self, "vpin_window_buckets", vpin_win)
        object.__setattr__(self, "kyle_window_bars", kyle_win)
        object.__setattr__(self, "kyle_min_bars", kyle_min)
        object.__setattr__(self, "ewma_span_ticks", span_t)
        object.__setattr__(self, "ewma_span_imbalance", span_b)
        object.__setattr__(self, "initial_expected_imbalance", init_b)
        object.__setattr__(self, "min_expected_imbalance", min_b)
        object.__setattr__(self, "min_expected_ticks", min_t)
        object.__setattr__(self, "max_expected_ticks", max_t)
        object.__setattr__(self, "min_tib_threshold", min_tib)
        object.__setattr__(self, "adaptive_threshold", adapt)
        object.__setattr__(self, "adaptive_span", adapt_span)


@dataclass(frozen=True, slots=True)
class InformationBar:
    """Immutable completed information-driven bar with causal microstructure metrics."""

    bar_index: int
    bar_type: str
    symbol: str
    open_tick_index: int
    close_tick_index: int
    open_ts_ms: int
    close_ts_ms: int
    available_ts_ms: int
    open_px: Decimal
    high_px: Decimal
    low_px: Decimal
    close_px: Decimal
    vwap: Decimal
    tick_count: int
    volume: Decimal
    dollar_volume: Decimal
    buy_volume: Decimal
    sell_volume: Decimal
    buy_dollar_volume: Decimal
    sell_dollar_volume: Decimal
    signed_tick_imbalance: int
    signed_order_flow_imbalance: Decimal
    signed_dollar_flow: Decimal
    dollar_ofi: Decimal
    threshold_used: Decimal
    ewma_expected_ticks_pre: Decimal | None
    ewma_expected_imbalance_pre: Decimal | None
    vpin: Decimal | None
    kyle_lambda_bp_per_musd: Decimal | None
    kyle_lambda_px_per_usd: Decimal | None
    kyle_r2: Decimal | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bar_index": self.bar_index,
            "bar_type": self.bar_type,
            "symbol": self.symbol,
            "open_tick_index": self.open_tick_index,
            "close_tick_index": self.close_tick_index,
            "open_ts_ms": self.open_ts_ms,
            "close_ts_ms": self.close_ts_ms,
            "available_ts_ms": self.available_ts_ms,
            "open_px": _dec_str(self.open_px),
            "high_px": _dec_str(self.high_px),
            "low_px": _dec_str(self.low_px),
            "close_px": _dec_str(self.close_px),
            "vwap": _dec_str(self.vwap),
            "tick_count": self.tick_count,
            "volume": _dec_str(self.volume),
            "dollar_volume": _dec_str(self.dollar_volume),
            "buy_volume": _dec_str(self.buy_volume),
            "sell_volume": _dec_str(self.sell_volume),
            "buy_dollar_volume": _dec_str(self.buy_dollar_volume),
            "sell_dollar_volume": _dec_str(self.sell_dollar_volume),
            "signed_tick_imbalance": self.signed_tick_imbalance,
            "signed_order_flow_imbalance": _dec_str(self.signed_order_flow_imbalance),
            "signed_dollar_flow": _dec_str(self.signed_dollar_flow),
            "dollar_ofi": _dec_str(self.dollar_ofi),
            "threshold_used": _dec_str(self.threshold_used),
            "ewma_expected_ticks_pre": None if self.ewma_expected_ticks_pre is None else _dec_str(self.ewma_expected_ticks_pre),
            "ewma_expected_imbalance_pre": None if self.ewma_expected_imbalance_pre is None else _dec_str(self.ewma_expected_imbalance_pre),
            "vpin": None if self.vpin is None else _dec_str(self.vpin),
            "kyle_lambda_bp_per_musd": None if self.kyle_lambda_bp_per_musd is None else _dec_str(self.kyle_lambda_bp_per_musd),
            "kyle_lambda_px_per_usd": None if self.kyle_lambda_px_per_usd is None else _dec_str(self.kyle_lambda_px_per_usd),
            "kyle_r2": None if self.kyle_r2 is None else _dec_str(self.kyle_r2),
        }


class InformationBarAggregator:
    """Streaming causal Volume, Dollar, and Tick-Imbalance bar aggregator with VPIN & Kyle's lambda."""

    def __init__(self, config: InformationBarConfig | None = None) -> None:
        if config is not None and not isinstance(config, InformationBarConfig):
            raise MicrostructureClockError("config must be an InformationBarConfig instance")
        self.config: InformationBarConfig = config or InformationBarConfig()

        # Stream & tick-rule state
        self._symbol: str | None = None
        self._last_ts_ms: int | None = None
        self._last_price: Decimal | None = None
        self._last_tick_sign: int = 1
        self._tick_counter: int = 0

        # Exact total ingested accumulators (for conservation proofs)
        self._total_volume: Decimal = _ZERO
        self._total_dollar_volume: Decimal = _ZERO
        self._total_buy_volume: Decimal = _ZERO
        self._total_sell_volume: Decimal = _ZERO
        self._total_buy_dollar: Decimal = _ZERO
        self._total_sell_dollar: Decimal = _ZERO

        # Completed bar storage & sums
        self._completed_bars: list[InformationBar] = []
        self._completed_ticks: int = 0
        self._completed_volume: Decimal = _ZERO
        self._completed_dollar_volume: Decimal = _ZERO
        self._completed_buy_volume: Decimal = _ZERO
        self._completed_sell_volume: Decimal = _ZERO
        self._prev_bar_close_px: Decimal | None = None

        # Open (pending) bar accumulator
        self._reset_open_bar()

        # Causal EWMA adaptive threshold state (used strictly pre-bar)
        if self.config.bar_type == BAR_TYPE_TICK_IMBALANCE:
            clamped_t = min(self.config.max_expected_ticks, max(self.config.min_expected_ticks, self.config.threshold))
            self._ewma_expected_ticks: Decimal | None = clamped_t
            self._ewma_expected_imbalance: Decimal | None = self.config.initial_expected_imbalance
            eff_b = max(abs(self._ewma_expected_imbalance), self.config.min_expected_imbalance)
            with localcontext(_CTX):
                self._current_threshold: Decimal = max(
                    self.config.min_tib_threshold,
                    _q_rate(self._ewma_expected_ticks * eff_b),
                )
        else:
            self._ewma_expected_ticks = None
            self._ewma_expected_imbalance = None
            self._current_threshold = self.config.threshold

        # Volume-synchronized VPIN rolling bucket state
        self._vpin_open_buy: Decimal = _ZERO
        self._vpin_open_sell: Decimal = _ZERO
        self._vpin_open_total: Decimal = _ZERO
        self._vpin_completed_buckets: int = 0
        self._vpin_completed_metric: Decimal = _ZERO
        self._vpin_total_ingested_metric: Decimal = _ZERO
        self._vpin_abs_imbalances: deque[Decimal] = deque(maxlen=self.config.vpin_window_buckets)

        # Causal streaming Kyle's lambda rolling window: (flow_musd, ret_bp, flow_usd, delta_px)
        self._kyle_window: deque[tuple[Decimal, Decimal, Decimal, Decimal]] = deque(
            maxlen=self.config.kyle_window_bars
        )
        self._latest_kyle_bp_per_musd: Decimal | None = None
        self._latest_kyle_px_per_usd: Decimal | None = None
        self._latest_kyle_r2: Decimal | None = None

    def _reset_open_bar(self) -> None:
        self._bar_open_tick_index: int | None = None
        self._bar_open_ts_ms: int | None = None
        self._bar_close_ts_ms: int | None = None
        self._bar_avail_ts_ms: int | None = None
        self._bar_open_px: Decimal | None = None
        self._bar_high_px: Decimal | None = None
        self._bar_low_px: Decimal | None = None
        self._bar_close_px: Decimal | None = None
        self._bar_tick_count: int = 0
        self._bar_volume: Decimal = _ZERO
        self._bar_dollar_volume: Decimal = _ZERO
        self._bar_buy_volume: Decimal = _ZERO
        self._bar_sell_volume: Decimal = _ZERO
        self._bar_buy_dollar: Decimal = _ZERO
        self._bar_sell_dollar: Decimal = _ZERO
        self._bar_signed_ticks: int = 0

    @property
    def completed_bars(self) -> tuple[InformationBar, ...]:
        return tuple(self._completed_bars)

    def current_vpin(self) -> Decimal | None:
        """Rolling volume-synchronized VPIN in [0, 1] once full bucket window is populated."""
        if len(self._vpin_abs_imbalances) < self.config.vpin_window_buckets:
            return None
        with localcontext(_CTX):
            denom = Decimal(self.config.vpin_window_buckets) * self.config.vpin_bucket_volume
            total_abs = sum(self._vpin_abs_imbalances, _ZERO)
            return _q_prob(total_abs / denom)

    def current_kyle_lambda_bp_per_musd(self) -> Decimal | None:
        return self._latest_kyle_bp_per_musd

    def current_kyle_lambda_px_per_usd(self) -> Decimal | None:
        return self._latest_kyle_px_per_usd

    def current_signed_ofi(self) -> Decimal | None:
        if self._completed_bars:
            return self._completed_bars[-1].signed_order_flow_imbalance
        if self._bar_volume > _ZERO:
            with localcontext(_CTX):
                return _q_rate((self._bar_buy_volume - self._bar_sell_volume) / self._bar_volume)
        return None

    def _update_vpin_buckets(self, metric_amount: Decimal, sign: int) -> None:
        with localcontext(_CTX):
            self._vpin_total_ingested_metric += metric_amount
            remaining = metric_amount
            bucket_size = self.config.vpin_bucket_volume
            while remaining > _ZERO:
                space = bucket_size - self._vpin_open_total
                take = remaining if remaining <= space else space
                if sign == 1:
                    self._vpin_open_buy += take
                else:
                    self._vpin_open_sell += take
                self._vpin_open_total += take
                remaining -= take
                if self._vpin_open_total == bucket_size:
                    self._vpin_abs_imbalances.append(abs(self._vpin_open_buy - self._vpin_open_sell))
                    self._vpin_completed_buckets += 1
                    self._vpin_completed_metric += bucket_size
                    self._vpin_open_buy = _ZERO
                    self._vpin_open_sell = _ZERO
                    self._vpin_open_total = _ZERO

    def _compute_kyle_lambda(self) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
        n = len(self._kyle_window)
        if n < self.config.kyle_min_bars:
            return None, None, None
        with localcontext(_CTX):
            sum_x2 = _ZERO
            sum_xy = _ZERO
            sum_d2 = _ZERO
            sum_dp_d = _ZERO
            sum_y = _ZERO
            for x_musd, y_bp, d_usd, dp in self._kyle_window:
                sum_x2 += x_musd * x_musd
                sum_xy += x_musd * y_bp
                sum_d2 += d_usd * d_usd
                sum_dp_d += d_usd * dp
                sum_y += y_bp
            if sum_x2 == _ZERO or sum_d2 == _ZERO:
                return None, None, None
            lam_bp = sum_xy / sum_x2
            lam_px = sum_dp_d / sum_d2
            mean_y = sum_y / Decimal(n)
            ss_tot = _ZERO
            ss_res = _ZERO
            for x_musd, y_bp, _d_usd, _dp in self._kyle_window:
                resid = y_bp - lam_bp * x_musd
                ss_res += resid * resid
                diff_y = y_bp - mean_y
                ss_tot += diff_y * diff_y
            if ss_tot == _ZERO:
                r2 = _ONE if ss_res == _ZERO else _ZERO
            else:
                r2 = max(_ZERO, min(_ONE, _ONE - (ss_res / ss_tot)))
            return _q_bp(lam_bp), _q_rate(lam_px), _q_rate(r2)

    def _classify_tick_sign(self, tick: MarketTick) -> int:
        if tick.aggressor_side == "BUY":
            sign = 1
        elif tick.aggressor_side == "SELL":
            sign = -1
        else:
            if self._last_price is None:
                sign = 1
            elif tick.price > self._last_price:
                sign = 1
            elif tick.price < self._last_price:
                sign = -1
            else:
                sign = self._last_tick_sign
        self._last_price = tick.price
        self._last_tick_sign = sign
        return sign

    def ingest_tick(self, tick: MarketTick) -> InformationBar | None:
        """Process one public trade tick causally; return completed InformationBar if closed."""
        if not isinstance(tick, MarketTick):
            raise MicrostructureClockError("tick must be a MarketTick instance")
        if self._symbol is None:
            self._symbol = tick.symbol
        elif tick.symbol != self._symbol:
            raise MicrostructureClockError(
                f"Mixed symbols in single aggregator stream: expected {self._symbol!r}, got {tick.symbol!r}"
            )
        if self._last_ts_ms is not None and tick.ts_ms < self._last_ts_ms:
            raise MicrostructureClockError(
                f"Non-monotonic tick timestamp: {tick.ts_ms} < previous {self._last_ts_ms}"
            )
        self._last_ts_ms = tick.ts_ms

        tick_idx = self._tick_counter
        self._tick_counter += 1

        sign = self._classify_tick_sign(tick)
        notional = tick.dollar_volume
        avail_ms = tick.recv_ts_ms if tick.recv_ts_ms is not None else tick.ts_ms

        with localcontext(_CTX):
            # Update global ingested totals
            self._total_volume += tick.qty
            self._total_dollar_volume += notional
            if sign == 1:
                self._total_buy_volume += tick.qty
                self._total_buy_dollar += notional
            else:
                self._total_sell_volume += tick.qty
                self._total_sell_dollar += notional

            # Update volume-synchronized VPIN buckets
            vpin_metric = notional if self.config.vpin_use_dollar_buckets else tick.qty
            self._update_vpin_buckets(vpin_metric, sign)

            # Update open bar accumulator
            if self._bar_tick_count == 0:
                self._bar_open_tick_index = tick_idx
                self._bar_open_ts_ms = tick.ts_ms
                self._bar_open_px = tick.price
                self._bar_high_px = tick.price
                self._bar_low_px = tick.price
                self._bar_avail_ts_ms = avail_ms
            else:
                assert self._bar_high_px is not None and self._bar_low_px is not None
                assert self._bar_avail_ts_ms is not None
                if tick.price > self._bar_high_px:
                    self._bar_high_px = tick.price
                if tick.price < self._bar_low_px:
                    self._bar_low_px = tick.price
                if avail_ms > self._bar_avail_ts_ms:
                    self._bar_avail_ts_ms = avail_ms

            self._bar_close_ts_ms = tick.ts_ms
            self._bar_close_px = tick.price
            self._bar_tick_count += 1
            self._bar_volume += tick.qty
            self._bar_dollar_volume += notional
            if sign == 1:
                self._bar_buy_volume += tick.qty
                self._bar_buy_dollar += notional
            else:
                self._bar_sell_volume += tick.qty
                self._bar_sell_dollar += notional
            self._bar_signed_ticks += sign

            # Check causal bar-close trigger against pre-bar threshold
            if self.config.bar_type == BAR_TYPE_VOLUME:
                should_close = self._bar_volume >= self._current_threshold
            elif self.config.bar_type == BAR_TYPE_DOLLAR:
                should_close = self._bar_dollar_volume >= self._current_threshold
            else:
                should_close = Decimal(abs(self._bar_signed_ticks)) >= self._current_threshold

            if not should_close:
                return None

            # Finalize bar metrics strictly from closed bar + past state
            assert self._bar_open_tick_index is not None
            assert self._bar_open_ts_ms is not None and self._bar_close_ts_ms is not None
            assert self._bar_avail_ts_ms is not None
            assert self._bar_open_px is not None and self._bar_high_px is not None
            assert self._bar_low_px is not None and self._bar_close_px is not None

            vwap = _q_px(self._bar_dollar_volume / self._bar_volume)
            signed_ofi = _q_rate((self._bar_buy_volume - self._bar_sell_volume) / self._bar_volume)
            signed_dollar_flow = self._bar_buy_dollar - self._bar_sell_dollar
            dollar_ofi = _q_rate(signed_dollar_flow / self._bar_dollar_volume)

            ref_px = self._prev_bar_close_px if self._prev_bar_close_px is not None else self._bar_open_px
            delta_px = self._bar_close_px - ref_px
            ret_bp = (delta_px / ref_px) * _BPS
            flow_musd = signed_dollar_flow / _MILLION
            self._kyle_window.append((flow_musd, ret_bp, signed_dollar_flow, delta_px))
            lam_bp, lam_px, r2 = self._compute_kyle_lambda()
            self._latest_kyle_bp_per_musd = lam_bp
            self._latest_kyle_px_per_usd = lam_px
            self._latest_kyle_r2 = r2
            self._prev_bar_close_px = self._bar_close_px

            bar = InformationBar(
                bar_index=len(self._completed_bars),
                bar_type=self.config.bar_type,
                symbol=self._symbol,
                open_tick_index=self._bar_open_tick_index,
                close_tick_index=tick_idx,
                open_ts_ms=self._bar_open_ts_ms,
                close_ts_ms=self._bar_close_ts_ms,
                available_ts_ms=self._bar_avail_ts_ms,
                open_px=self._bar_open_px,
                high_px=self._bar_high_px,
                low_px=self._bar_low_px,
                close_px=self._bar_close_px,
                vwap=vwap,
                tick_count=self._bar_tick_count,
                volume=self._bar_volume,
                dollar_volume=self._bar_dollar_volume,
                buy_volume=self._bar_buy_volume,
                sell_volume=self._bar_sell_volume,
                buy_dollar_volume=self._bar_buy_dollar,
                sell_dollar_volume=self._bar_sell_dollar,
                signed_tick_imbalance=self._bar_signed_ticks,
                signed_order_flow_imbalance=signed_ofi,
                signed_dollar_flow=signed_dollar_flow,
                dollar_ofi=dollar_ofi,
                threshold_used=self._current_threshold,
                ewma_expected_ticks_pre=self._ewma_expected_ticks,
                ewma_expected_imbalance_pre=self._ewma_expected_imbalance,
                vpin=self.current_vpin(),
                kyle_lambda_bp_per_musd=lam_bp,
                kyle_lambda_px_per_usd=lam_px,
                kyle_r2=r2,
            )

            self._completed_bars.append(bar)
            self._completed_ticks += self._bar_tick_count
            self._completed_volume += self._bar_volume
            self._completed_dollar_volume += self._bar_dollar_volume
            self._completed_buy_volume += self._bar_buy_volume
            self._completed_sell_volume += self._bar_sell_volume

            # Post-bar causal EWMA threshold update for the NEXT bar only
            if self.config.bar_type == BAR_TYPE_TICK_IMBALANCE:
                assert self._ewma_expected_ticks is not None and self._ewma_expected_imbalance is not None
                alpha_t = _TWO / Decimal(self.config.ewma_span_ticks + 1)
                alpha_b = _TWO / Decimal(self.config.ewma_span_imbalance + 1)
                bar_mean_b = Decimal(self._bar_signed_ticks) / Decimal(self._bar_tick_count)
                next_t = (_ONE - alpha_t) * self._ewma_expected_ticks + alpha_t * Decimal(self._bar_tick_count)
                next_t = min(self.config.max_expected_ticks, max(self.config.min_expected_ticks, next_t))
                next_b = (_ONE - alpha_b) * self._ewma_expected_imbalance + alpha_b * bar_mean_b
                next_b = min(_ONE, max(-_ONE, next_b))
                self._ewma_expected_ticks = _q_rate(next_t)
                self._ewma_expected_imbalance = _q_rate(next_b)
                eff_abs_b = max(abs(self._ewma_expected_imbalance), self.config.min_expected_imbalance)
                self._current_threshold = max(
                    self.config.min_tib_threshold,
                    _q_rate(self._ewma_expected_ticks * eff_abs_b),
                )
            elif self.config.adaptive_threshold:
                alpha_a = _TWO / Decimal(self.config.adaptive_span + 1)
                obs_metric = self._bar_volume if self.config.bar_type == BAR_TYPE_VOLUME else self._bar_dollar_volume
                self._current_threshold = _q_rate(
                    (_ONE - alpha_a) * self._current_threshold + alpha_a * obs_metric
                )

            self._reset_open_bar()
            return bar

    def ingest_ticks(self, ticks: Sequence[MarketTick]) -> tuple[InformationBar, ...]:
        """Stream a sequence of ticks and return the newly closed bars in order."""
        emitted: list[InformationBar] = []
        for tick in ticks:
            bar = self.ingest_tick(tick)
            if bar is not None:
                emitted.append(bar)
        return tuple(emitted)

    def pending_state(self) -> dict[str, Any]:
        """Inspect exact open accumulator & causal rolling state."""
        return {
            "bar_type": self.config.bar_type,
            "symbol": self._symbol,
            "completed_bar_count": len(self._completed_bars),
            "pending_tick_count": self._bar_tick_count,
            "pending_volume": self._bar_volume,
            "pending_dollar_volume": self._bar_dollar_volume,
            "pending_buy_volume": self._bar_buy_volume,
            "pending_sell_volume": self._bar_sell_volume,
            "pending_signed_tick_imbalance": self._bar_signed_ticks,
            "next_threshold": self._current_threshold,
            "ewma_expected_ticks": self._ewma_expected_ticks,
            "ewma_expected_imbalance": self._ewma_expected_imbalance,
            "vpin_buckets_completed": self._vpin_completed_buckets,
            "vpin": self.current_vpin(),
            "kyle_lambda_bp_per_musd": self._latest_kyle_bp_per_musd,
            "kyle_lambda_px_per_usd": self._latest_kyle_px_per_usd,
            "kyle_r2": self._latest_kyle_r2,
        }

    def conservation_report(self) -> dict[str, Any]:
        """Prove exact Decimal conservation of volume, dollar notional, ticks, and VPIN buckets."""
        with localcontext(_CTX):
            sum_bar_vol = sum((b.volume for b in self._completed_bars), _ZERO)
            sum_bar_usd = sum((b.dollar_volume for b in self._completed_bars), _ZERO)
            sum_bar_ticks = sum(b.tick_count for b in self._completed_bars)
            sum_bar_buy_vol = sum((b.buy_volume for b in self._completed_bars), _ZERO)
            sum_bar_sell_vol = sum((b.sell_volume for b in self._completed_bars), _ZERO)

            vol_conserved = (sum_bar_vol + self._bar_volume) == self._total_volume
            usd_conserved = (sum_bar_usd + self._bar_dollar_volume) == self._total_dollar_volume
            ticks_conserved = (sum_bar_ticks + self._bar_tick_count) == self._tick_counter
            buy_vol_conserved = (sum_bar_buy_vol + self._bar_buy_volume) == self._total_buy_volume
            sell_vol_conserved = (sum_bar_sell_vol + self._bar_sell_volume) == self._total_sell_volume
            vpin_conserved = (self._vpin_completed_metric + self._vpin_open_total) == self._vpin_total_ingested_metric

            return {
                "bar_type": self.config.bar_type,
                "total_ingested_ticks": self._tick_counter,
                "completed_ticks": sum_bar_ticks,
                "pending_ticks": self._bar_tick_count,
                "total_ingested_volume": self._total_volume,
                "completed_volume": sum_bar_vol,
                "pending_volume": self._bar_volume,
                "total_ingested_dollar_volume": self._total_dollar_volume,
                "completed_dollar_volume": sum_bar_usd,
                "pending_dollar_volume": self._bar_dollar_volume,
                "volume_conserved": vol_conserved,
                "dollar_volume_conserved": usd_conserved,
                "ticks_conserved": ticks_conserved,
                "buy_sell_split_conserved": buy_vol_conserved and sell_vol_conserved,
                "vpin_bucket_volume_conserved": vpin_conserved,
                "all_exact": (
                    vol_conserved
                    and usd_conserved
                    and ticks_conserved
                    and buy_vol_conserved
                    and sell_vol_conserved
                    and vpin_conserved
                ),
            }


# ---------------------------------------------------------------------------
# Pillar 2: Multi-Horizon Fill Markout Curve & Flow-Toxicity Classifier
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FillRecord:
    """Maker or taker fill with multi-horizon post-fill reference mids."""

    fill_id: str
    symbol: str
    side: str
    role: str
    qty: Decimal
    exec_px: Decimal
    arrival_mid_px: Decimal
    fee_bp: Decimal
    exec_ts_ms: int
    markout_mids_ms: Mapping[int, Decimal]

    def __post_init__(self) -> None:
        fid = _strict_symbol(self.fill_id, "fill_id")
        sym = _strict_symbol(self.symbol, "symbol")
        side = _normalize_side(self.side, "side", allow_none=False)
        assert side is not None
        if not isinstance(self.role, str) or self.role.strip().upper() not in ("MAKER", "TAKER"):
            raise MicrostructureClockError(f"role must be 'MAKER' or 'TAKER' (got {self.role!r})")
        role = self.role.strip().upper()
        qty = _strict_positive(self.qty, "qty")
        exec_px = _strict_positive(self.exec_px, "exec_px")
        arrival_mid = _strict_positive(self.arrival_mid_px, "arrival_mid_px")
        fee_bp = _strict_decimal(self.fee_bp, "fee_bp")
        exec_ts = _strict_int(self.exec_ts_ms, "exec_ts_ms", 0, _MAX_EPOCH_MS)
        if not isinstance(self.markout_mids_ms, Mapping):
            raise MicrostructureClockError("markout_mids_ms must be a mapping of horizon_ms -> Decimal")
        clean_mids: dict[int, Decimal] = {}
        for h_ms, mid_val in self.markout_mids_ms.items():
            if type(h_ms) is not int or h_ms not in MARKOUT_HORIZON_LABELS:
                raise MicrostructureClockError(
                    f"Unsupported markout horizon {h_ms!r}; allowed: {MARKOUT_HORIZONS_MS}"
                )
            clean_mids[h_ms] = _strict_positive(mid_val, f"markout_mid[{h_ms}ms]")

        object.__setattr__(self, "fill_id", fid)
        object.__setattr__(self, "symbol", sym)
        object.__setattr__(self, "side", side)
        object.__setattr__(self, "role", role)
        object.__setattr__(self, "qty", qty)
        object.__setattr__(self, "exec_px", exec_px)
        object.__setattr__(self, "arrival_mid_px", arrival_mid)
        object.__setattr__(self, "fee_bp", fee_bp)
        object.__setattr__(self, "exec_ts_ms", exec_ts)
        object.__setattr__(self, "markout_mids_ms", clean_mids)


@dataclass(frozen=True, slots=True)
class HorizonMarkoutMetrics:
    """Exact Decimal markout decomposition for one horizon."""

    horizon_ms: int
    horizon_label: str
    fill_count: int
    total_arrival_notional_usd: Decimal
    gross_spread_usd: Decimal
    realized_spread_usd: Decimal
    adverse_selection_usd: Decimal
    fee_usd: Decimal
    net_pnl_usd: Decimal
    gross_spread_bp: Decimal
    realized_spread_bp: Decimal
    adverse_selection_bp: Decimal
    fee_bp: Decimal
    net_pnl_bp: Decimal
    identity_exact: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "horizon_ms": self.horizon_ms,
            "horizon_label": self.horizon_label,
            "fill_count": self.fill_count,
            "total_arrival_notional_usd": _dec_str(self.total_arrival_notional_usd),
            "gross_spread_usd": _dec_str(self.gross_spread_usd),
            "realized_spread_usd": _dec_str(self.realized_spread_usd),
            "adverse_selection_usd": _dec_str(self.adverse_selection_usd),
            "fee_usd": _dec_str(self.fee_usd),
            "net_pnl_usd": _dec_str(self.net_pnl_usd),
            "gross_spread_bp": _dec_str(self.gross_spread_bp),
            "realized_spread_bp": _dec_str(self.realized_spread_bp),
            "adverse_selection_bp": _dec_str(self.adverse_selection_bp),
            "fee_bp": _dec_str(self.fee_bp),
            "net_pnl_bp": _dec_str(self.net_pnl_bp),
            "identity_exact": self.identity_exact,
        }


@dataclass(frozen=True, slots=True)
class ToxicityRegimeClassification:
    """Live order-flow regime classification with passive ALO & O2 handoff directives."""

    regime: str
    quote_action: str
    alo_spread_multiplier: Decimal
    pull_quotes: bool
    feed_o2_cascade_follow: bool
    o2_cascade_direction: str
    severity_score: Decimal
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime": self.regime,
            "quote_action": self.quote_action,
            "alo_spread_multiplier": _dec_str(self.alo_spread_multiplier),
            "pull_quotes": self.pull_quotes,
            "feed_o2_cascade_follow": self.feed_o2_cascade_follow,
            "o2_cascade_direction": self.o2_cascade_direction,
            "severity_score": _dec_str(self.severity_score),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True, slots=True)
class ToxicityThresholds:
    """Explicit named thresholds for flow-toxicity regime classification."""

    cascade_vpin: Decimal = _D("0.75")
    cascade_vpin_extreme: Decimal = _D("0.85")
    cascade_ofi: Decimal = _D("0.65")
    cascade_adv_1s_bp: Decimal = _D("8.0")
    cascade_adv_60s_bp: Decimal = _D("15.0")
    cascade_adv_10s_bp: Decimal = _D("12.0")
    toxic_adv_fast_bp: Decimal = _D("2.5")
    toxic_vpin: Decimal = _D("0.55")
    toxic_lead_lag_bp_s: Decimal = _D("15.0")
    benign_max_adv_bp: Decimal = _D("0.5")
    benign_max_adv_share_of_gross: Decimal = _D("0.35")
    benign_max_vpin: Decimal = _D("0.30")
    benign_max_ofi: Decimal = _D("0.35")

    def __post_init__(self) -> None:
        for name in (
            "cascade_vpin",
            "cascade_vpin_extreme",
            "cascade_ofi",
            "toxic_vpin",
            "benign_max_adv_share_of_gross",
            "benign_max_vpin",
            "benign_max_ofi",
        ):
            object.__setattr__(self, name, _strict_unit(getattr(self, name), name))
        for name in (
            "cascade_adv_1s_bp",
            "cascade_adv_60s_bp",
            "cascade_adv_10s_bp",
            "toxic_adv_fast_bp",
            "toxic_lead_lag_bp_s",
            "benign_max_adv_bp",
        ):
            object.__setattr__(self, name, _strict_nonneg(getattr(self, name), name))


class MarkoutCurveAnalyzer:
    """Multi-horizon fill markout analyzer and 4-regime order-flow toxicity classifier."""

    def __init__(self, thresholds: ToxicityThresholds | None = None) -> None:
        if thresholds is not None and not isinstance(thresholds, ToxicityThresholds):
            raise MicrostructureClockError("thresholds must be a ToxicityThresholds instance")
        self.thresholds: ToxicityThresholds = thresholds or ToxicityThresholds()
        self._fills: list[FillRecord] = []

    @property
    def fills(self) -> tuple[FillRecord, ...]:
        return tuple(self._fills)

    def add_fill(self, fill: FillRecord) -> None:
        if not isinstance(fill, FillRecord):
            raise MicrostructureClockError("fill must be a FillRecord instance")
        self._fills.append(fill)

    def add_fills(self, fills: Sequence[FillRecord]) -> None:
        for fill in fills:
            self.add_fill(fill)

    @staticmethod
    def decompose_fill(
        fill: FillRecord,
        *,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Decompose a single fill across all observable horizons with exact Decimal identity."""
        if not isinstance(fill, FillRecord):
            raise MicrostructureClockError("fill must be a FillRecord instance")
        if now_ms is not None:
            now_i = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
            if fill.exec_ts_ms > now_i:
                raise MicrostructureClockError(
                    f"Fill exec_ts_ms ({fill.exec_ts_ms}) lies after now_ms ({now_i}): lookahead rejected"
                )
        else:
            now_i = None

        sign = _ONE if fill.side == "BUY" else -_ONE
        with localcontext(_CTX):
            arrival_notional = fill.qty * fill.arrival_mid_px
            exec_notional = fill.qty * fill.exec_px
            gross_usd = fill.qty * sign * (fill.arrival_mid_px - fill.exec_px)
            fee_usd = (exec_notional * fill.fee_bp) / _BPS
            gross_bp = _q_bp((gross_usd / arrival_notional) * _BPS)
            fee_bp_on_arrival = _q_bp((fee_usd / arrival_notional) * _BPS)

            horizons: dict[int, HorizonMarkoutMetrics] = {}
            for h_ms in MARKOUT_HORIZONS_MS:
                if h_ms not in fill.markout_mids_ms:
                    continue
                if now_i is not None and fill.exec_ts_ms + h_ms > now_i:
                    continue
                mid_h = fill.markout_mids_ms[h_ms]
                adverse_usd = fill.qty * sign * (fill.arrival_mid_px - mid_h)
                realized_usd = fill.qty * sign * (mid_h - fill.exec_px)
                net_usd = realized_usd - fee_usd

                adverse_bp = _q_bp((adverse_usd / arrival_notional) * _BPS)
                realized_bp = gross_bp - adverse_bp
                net_bp = realized_bp - fee_bp_on_arrival

                exact_ok = (gross_usd == realized_usd + adverse_usd) and (
                    gross_bp == realized_bp + adverse_bp
                )
                horizons[h_ms] = HorizonMarkoutMetrics(
                    horizon_ms=h_ms,
                    horizon_label=MARKOUT_HORIZON_LABELS[h_ms],
                    fill_count=1,
                    total_arrival_notional_usd=arrival_notional,
                    gross_spread_usd=gross_usd,
                    realized_spread_usd=realized_usd,
                    adverse_selection_usd=adverse_usd,
                    fee_usd=fee_usd,
                    net_pnl_usd=net_usd,
                    gross_spread_bp=gross_bp,
                    realized_spread_bp=realized_bp,
                    adverse_selection_bp=adverse_bp,
                    fee_bp=fee_bp_on_arrival,
                    net_pnl_bp=net_bp,
                    identity_exact=exact_ok,
                )

            return {
                "fill_id": fill.fill_id,
                "symbol": fill.symbol,
                "side": fill.side,
                "role": fill.role,
                "arrival_notional_usd": arrival_notional,
                "gross_spread_usd": gross_usd,
                "gross_spread_bp": gross_bp,
                "fee_usd": fee_usd,
                "fee_bp_on_arrival": fee_bp_on_arrival,
                "horizons": horizons,
            }

    def build_markout_curve(
        self,
        *,
        now_ms: int | None = None,
        role: str | None = None,
        symbol: str | None = None,
    ) -> dict[int, HorizonMarkoutMetrics]:
        """Aggregate exact notional-weighted markout curve across all 7 horizons."""
        if now_ms is not None:
            now_i: int | None = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
        else:
            now_i = None
        role_filter: str | None = None
        if role is not None:
            if not isinstance(role, str) or role.strip().upper() not in ("MAKER", "TAKER"):
                raise MicrostructureClockError(f"role filter must be 'MAKER', 'TAKER', or None (got {role!r})")
            role_filter = role.strip().upper()
        sym_filter = None if symbol is None else _strict_symbol(symbol, "symbol")

        selected: list[FillRecord] = []
        for fill in self._fills:
            if role_filter is not None and fill.role != role_filter:
                continue
            if sym_filter is not None and fill.symbol != sym_filter:
                continue
            if now_i is not None and fill.exec_ts_ms > now_i:
                continue
            selected.append(fill)

        curve: dict[int, HorizonMarkoutMetrics] = {}
        with localcontext(_CTX):
            for h_ms in MARKOUT_HORIZONS_MS:
                count = 0
                sum_notional = _ZERO
                sum_gross = _ZERO
                sum_realized = _ZERO
                sum_adverse = _ZERO
                sum_fee = _ZERO

                for fill in selected:
                    if h_ms not in fill.markout_mids_ms:
                        continue
                    if now_i is not None and fill.exec_ts_ms + h_ms > now_i:
                        continue
                    sign = _ONE if fill.side == "BUY" else -_ONE
                    mid_h = fill.markout_mids_ms[h_ms]
                    notional = fill.qty * fill.arrival_mid_px
                    exec_notional = fill.qty * fill.exec_px
                    gross_usd = fill.qty * sign * (fill.arrival_mid_px - fill.exec_px)
                    adverse_usd = fill.qty * sign * (fill.arrival_mid_px - mid_h)
                    realized_usd = fill.qty * sign * (mid_h - fill.exec_px)
                    fee_usd = (exec_notional * fill.fee_bp) / _BPS

                    count += 1
                    sum_notional += notional
                    sum_gross += gross_usd
                    sum_realized += realized_usd
                    sum_adverse += adverse_usd
                    sum_fee += fee_usd

                if count == 0:
                    continue

                sum_net = sum_realized - sum_fee
                gross_bp = _q_bp((sum_gross / sum_notional) * _BPS)
                adverse_bp = _q_bp((sum_adverse / sum_notional) * _BPS)
                realized_bp = gross_bp - adverse_bp
                fee_bp = _q_bp((sum_fee / sum_notional) * _BPS)
                net_bp = realized_bp - fee_bp
                exact_ok = (sum_gross == sum_realized + sum_adverse) and (
                    gross_bp == realized_bp + adverse_bp
                )

                curve[h_ms] = HorizonMarkoutMetrics(
                    horizon_ms=h_ms,
                    horizon_label=MARKOUT_HORIZON_LABELS[h_ms],
                    fill_count=count,
                    total_arrival_notional_usd=sum_notional,
                    gross_spread_usd=sum_gross,
                    realized_spread_usd=sum_realized,
                    adverse_selection_usd=sum_adverse,
                    fee_usd=sum_fee,
                    net_pnl_usd=sum_net,
                    gross_spread_bp=gross_bp,
                    realized_spread_bp=realized_bp,
                    adverse_selection_bp=adverse_bp,
                    fee_bp=fee_bp,
                    net_pnl_bp=net_bp,
                    identity_exact=exact_ok,
                )

        return curve

    def classify_flow_regime(
        self,
        *,
        curve: Mapping[int, HorizonMarkoutMetrics] | None = None,
        now_ms: int | None = None,
        vpin: Decimal | None = None,
        signed_ofi: Decimal | None = None,
        lead_lag_velocity_bp_s: Decimal | None = None,
    ) -> ToxicityRegimeClassification:
        """Classify live order-flow toxicity regime from markout curve and information-clock signals."""
        active_curve = self.build_markout_curve(now_ms=now_ms) if curve is None else curve
        vpin_val = None if vpin is None else _strict_unit(vpin, "vpin")
        ofi_val = None if signed_ofi is None else _strict_signed_unit(signed_ofi, "signed_ofi")
        lead_vel = None if lead_lag_velocity_bp_s is None else _strict_decimal(lead_lag_velocity_bp_s, "lead_lag_velocity_bp_s")
        th = self.thresholds

        def _metric(h_ms: int) -> HorizonMarkoutMetrics | None:
            return active_curve.get(h_ms)

        m_10ms = _metric(10)
        m_100ms = _metric(100)
        m_1s = _metric(1_000)
        m_10s = _metric(10_000)
        m_60s = _metric(60_000)

        fast_metrics = [m for m in (m_10ms, m_100ms, m_1s) if m is not None]
        adv_fast_bp = max((m.adverse_selection_bp for m in fast_metrics), default=_ZERO)
        gross_fast_bp = fast_metrics[0].gross_spread_bp if fast_metrics else _ZERO
        realized_fast_bp = min((m.realized_spread_bp for m in fast_metrics), default=_ZERO)

        adv_1s_bp = m_1s.adverse_selection_bp if m_1s is not None else adv_fast_bp
        adv_10s_bp = m_10s.adverse_selection_bp if m_10s is not None else adv_1s_bp
        adv_60s_bp = m_60s.adverse_selection_bp if m_60s is not None else adv_10s_bp

        # Infer cascade direction from signed OFI or net directional fill exposure
        if ofi_val is not None and ofi_val != _ZERO:
            cascade_dir = "UP" if ofi_val > _ZERO else "DOWN"
        elif lead_vel is not None and lead_vel != _ZERO:
            cascade_dir = "UP" if lead_vel > _ZERO else "DOWN"
        else:
            cascade_dir = "NEUTRAL"

        # 1. CASCADE_ONE_WAY (highest severity -> step aside & feed O2 cascade-follow)
        cascade_reasons: list[str] = []
        if vpin_val is not None and ofi_val is not None:
            if vpin_val >= th.cascade_vpin and abs(ofi_val) >= th.cascade_ofi:
                cascade_reasons.append(
                    f"VPIN {_dec_str(vpin_val)} >= {_dec_str(th.cascade_vpin)} with |OFI| {_dec_str(abs(ofi_val))} >= {_dec_str(th.cascade_ofi)}"
                )
        if vpin_val is not None and vpin_val >= th.cascade_vpin_extreme and adv_fast_bp > _ZERO:
            cascade_reasons.append(
                f"Extreme VPIN {_dec_str(vpin_val)} >= {_dec_str(th.cascade_vpin_extreme)} with adverse markout {_dec_str(adv_fast_bp)} bp"
            )
        if (
            adv_1s_bp >= th.cascade_adv_1s_bp
            and (
                (m_60s is not None and adv_60s_bp >= th.cascade_adv_60s_bp and adv_60s_bp >= adv_1s_bp)
                or (m_60s is None and m_10s is not None and adv_10s_bp >= th.cascade_adv_10s_bp and adv_10s_bp >= adv_1s_bp)
            )
        ):
            cascade_reasons.append(
                f"Sustained runaway adverse markout (1s={_dec_str(adv_1s_bp)} bp -> long={_dec_str(adv_60s_bp)} bp)"
            )

        if cascade_reasons:
            with localcontext(_CTX):
                vpin_comp = vpin_val if vpin_val is not None else _D("0.85")
                adv_comp = min(_ONE, adv_60s_bp / _D("20"))
                sev = _q_rate(max(_D("0.80"), min(_ONE, max(vpin_comp, adv_comp))))
            return ToxicityRegimeClassification(
                regime=REGIME_CASCADE_ONE_WAY,
                quote_action="STEP_ASIDE_FEED_O2_CASCADE",
                alo_spread_multiplier=_ZERO,
                pull_quotes=True,
                feed_o2_cascade_follow=True,
                o2_cascade_direction=cascade_dir,
                severity_score=sev,
                reasons=tuple(cascade_reasons),
            )

        # 2. TOXIC_LATENCY_ARB (widen/skew/pull stale side)
        toxic_reasons: list[str] = []
        if adv_fast_bp >= th.toxic_adv_fast_bp:
            toxic_reasons.append(
                f"Fast adverse selection {_dec_str(adv_fast_bp)} bp >= {_dec_str(th.toxic_adv_fast_bp)} bp"
            )
        if fast_metrics and gross_fast_bp > _ZERO and realized_fast_bp <= _ZERO:
            toxic_reasons.append(
                f"Fast adverse selection erased gross spread (realized={_dec_str(realized_fast_bp)} bp <= 0)"
            )
        if vpin_val is not None and vpin_val >= th.toxic_vpin:
            toxic_reasons.append(f"Elevated VPIN {_dec_str(vpin_val)} >= {_dec_str(th.toxic_vpin)}")
        if lead_vel is not None and abs(lead_vel) >= th.toxic_lead_lag_bp_s:
            toxic_reasons.append(
                f"High cross-venue lead-lag shock |v|={_dec_str(abs(lead_vel))} bp/s >= {_dec_str(th.toxic_lead_lag_bp_s)} bp/s"
            )

        if toxic_reasons:
            with localcontext(_CTX):
                adv_ratio = min(_ONE, adv_fast_bp / _D("8"))
                vpin_ratio = vpin_val if vpin_val is not None else _D("0.55")
                sev = _q_rate(max(_D("0.50"), min(_D("0.79"), max(adv_ratio, vpin_ratio))))
            return ToxicityRegimeClassification(
                regime=REGIME_TOXIC_LATENCY_ARB,
                quote_action="WIDEN_SKEW_PULL_STALE",
                alo_spread_multiplier=_D("1.75"),
                pull_quotes=True,
                feed_o2_cascade_follow=False,
                o2_cascade_direction="NEUTRAL",
                severity_score=sev,
                reasons=tuple(toxic_reasons),
            )

        # 3. BENIGN_RETAIL (tighten ALO quotes & harvest rebate)
        vpin_benign = vpin_val is None or vpin_val <= th.benign_max_vpin
        ofi_benign = ofi_val is None or abs(ofi_val) <= th.benign_max_ofi
        with localcontext(_CTX):
            markout_benign = bool(fast_metrics) and realized_fast_bp > _ZERO and (
                adv_fast_bp <= th.benign_max_adv_bp
                or (gross_fast_bp > _ZERO and adv_fast_bp <= th.benign_max_adv_share_of_gross * gross_fast_bp)
            )
        if markout_benign and vpin_benign and ofi_benign:
            with localcontext(_CTX):
                v_comp = vpin_val if vpin_val is not None else _D("0.15")
                sev = _q_rate(max(_ZERO, min(_D("0.25"), v_comp)))
            return ToxicityRegimeClassification(
                regime=REGIME_BENIGN_RETAIL,
                quote_action="TIGHTEN_ALO_HARVEST_REBATE",
                alo_spread_multiplier=_D("0.80"),
                pull_quotes=False,
                feed_o2_cascade_follow=False,
                o2_cascade_direction="NEUTRAL",
                severity_score=sev,
                reasons=(
                    f"Benign markout (fast AS={_dec_str(adv_fast_bp)} bp, realized={_dec_str(realized_fast_bp)} bp)",
                ),
            )

        # 4. BALANCED_TWO_SIDED (standard balanced quoting)
        with localcontext(_CTX):
            v_comp = vpin_val if vpin_val is not None else _D("0.35")
            sev = _q_rate(max(_D("0.26"), min(_D("0.49"), v_comp)))
        return ToxicityRegimeClassification(
            regime=REGIME_BALANCED_TWO_SIDED,
            quote_action="STANDARD_TWO_SIDED_ALO",
            alo_spread_multiplier=_ONE,
            pull_quotes=False,
            feed_o2_cascade_follow=False,
            o2_cascade_direction="NEUTRAL",
            severity_score=sev,
            reasons=("Two-sided order flow within balanced toxicity band",),
        )


# ---------------------------------------------------------------------------
# Pillar 3: Hyperliquid Cancel-Priority & Fee-Tier Structural Edge Pricer
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CancelPriorityInputs:
    """Inputs for pricing Hyperliquid Cancel-Priority option value & ALO quote offsets."""

    symbol: str
    mid_px: Decimal
    best_bid: Decimal
    best_ask: Decimal
    tick_size: Decimal
    lead_lag_velocity_bp_s: Decimal
    lat_cancel_ms: Decimal
    queue_depth_usd: Decimal
    sweep_intensity_usd_s: Decimal = _D("250000")
    block_time_ms: Decimal = _D("200")
    taker_latency_ms: Decimal = _D("80")
    toxic_arrival_prob: Decimal = _D("0.40")
    sigma_bp_sqrt_s: Decimal = _D("2.5")
    inventory_fraction: Decimal = _ZERO
    risk_aversion_gamma: Decimal = _D("0.15")
    order_arrival_kappa: Decimal = _D("1.50")
    horizon_s: Decimal = _D("30")
    maker_fee_bp: Decimal = _D("1.50")
    signed_lead_lag_velocity_bp_s: Decimal = _ZERO
    lead_beta: Decimal = _D("0.50")
    flow_regime: str = REGIME_BALANCED_TWO_SIDED

    def __post_init__(self) -> None:
        sym = _strict_symbol(self.symbol, "symbol")
        mid = _strict_positive(self.mid_px, "mid_px")
        bid = _strict_positive(self.best_bid, "best_bid")
        ask = _strict_positive(self.best_ask, "best_ask")
        tick = _strict_positive(self.tick_size, "tick_size")
        if bid >= ask:
            raise MicrostructureClockError(f"Crossed or locked book: best_bid ({bid}) >= best_ask ({ask})")
        if not (bid <= mid <= ask):
            raise MicrostructureClockError(f"mid_px ({mid}) must lie within [best_bid ({bid}), best_ask ({ask})]")
        vel = _strict_nonneg(self.lead_lag_velocity_bp_s, "lead_lag_velocity_bp_s")
        lat_c = _strict_nonneg(self.lat_cancel_ms, "lat_cancel_ms")
        q_depth = _strict_nonneg(self.queue_depth_usd, "queue_depth_usd")
        sweep = _strict_positive(self.sweep_intensity_usd_s, "sweep_intensity_usd_s")
        blk = _strict_positive(self.block_time_ms, "block_time_ms")
        lat_t = _strict_positive(self.taker_latency_ms, "taker_latency_ms")
        p_tox = _strict_unit(self.toxic_arrival_prob, "toxic_arrival_prob")
        sigma = _strict_positive(self.sigma_bp_sqrt_s, "sigma_bp_sqrt_s")
        inv_q = _strict_signed_unit(self.inventory_fraction, "inventory_fraction")
        gamma = _strict_positive(self.risk_aversion_gamma, "risk_aversion_gamma")
        kappa = _strict_positive(self.order_arrival_kappa, "order_arrival_kappa")
        tau = _strict_positive(self.horizon_s, "horizon_s")
        m_fee = _strict_decimal(self.maker_fee_bp, "maker_fee_bp")
        s_vel = _strict_decimal(self.signed_lead_lag_velocity_bp_s, "signed_lead_lag_velocity_bp_s")
        l_beta = _strict_nonneg(self.lead_beta, "lead_beta")
        if not isinstance(self.flow_regime, str) or self.flow_regime not in FLOW_REGIMES:
            raise MicrostructureClockError(f"flow_regime must be one of {FLOW_REGIMES} (got {self.flow_regime!r})")

        object.__setattr__(self, "symbol", sym)
        object.__setattr__(self, "mid_px", mid)
        object.__setattr__(self, "best_bid", bid)
        object.__setattr__(self, "best_ask", ask)
        object.__setattr__(self, "tick_size", tick)
        object.__setattr__(self, "lead_lag_velocity_bp_s", vel)
        object.__setattr__(self, "lat_cancel_ms", lat_c)
        object.__setattr__(self, "queue_depth_usd", q_depth)
        object.__setattr__(self, "sweep_intensity_usd_s", sweep)
        object.__setattr__(self, "block_time_ms", blk)
        object.__setattr__(self, "taker_latency_ms", lat_t)
        object.__setattr__(self, "toxic_arrival_prob", p_tox)
        object.__setattr__(self, "sigma_bp_sqrt_s", sigma)
        object.__setattr__(self, "inventory_fraction", inv_q)
        object.__setattr__(self, "risk_aversion_gamma", gamma)
        object.__setattr__(self, "order_arrival_kappa", kappa)
        object.__setattr__(self, "horizon_s", tau)
        object.__setattr__(self, "maker_fee_bp", m_fee)
        object.__setattr__(self, "signed_lead_lag_velocity_bp_s", s_vel)
        object.__setattr__(self, "lead_beta", l_beta)


@dataclass(frozen=True, slots=True)
class HyperliquidFeeProfile:
    """Account volume, staking, maker-share & HIP-3 Growth Mode profile."""

    perp_14d_vol_usd: Decimal = _ZERO
    spot_14d_vol_usd: Decimal = _ZERO
    maker_volume_share_pct: Decimal = _ZERO
    staked_hype: Decimal = _ZERO
    market_class: str = MARKET_CLASS_CORE_PERP
    growth_mode: bool = False
    aligned_quote_asset: bool = False

    def __post_init__(self) -> None:
        p_vol = _strict_nonneg(self.perp_14d_vol_usd, "perp_14d_vol_usd")
        s_vol = _strict_nonneg(self.spot_14d_vol_usd, "spot_14d_vol_usd")
        m_share = _strict_nonneg(self.maker_volume_share_pct, "maker_volume_share_pct")
        if m_share > _HUNDRED:
            raise MicrostructureClockError("maker_volume_share_pct cannot exceed 100")
        hype = _strict_nonneg(self.staked_hype, "staked_hype")
        if not isinstance(self.market_class, str) or self.market_class not in MARKET_CLASSES:
            raise MicrostructureClockError(f"market_class must be one of {sorted(MARKET_CLASSES)}")
        gm = _strict_bool(self.growth_mode, "growth_mode")
        aligned = _strict_bool(self.aligned_quote_asset, "aligned_quote_asset")
        if self.market_class == MARKET_CLASS_HIP3_GROWTH:
            gm = True
        elif self.market_class == MARKET_CLASS_HIP3_STANDARD and gm:
            raise MicrostructureClockError("HIP3_STANDARD conflicts with growth_mode=True")

        object.__setattr__(self, "perp_14d_vol_usd", p_vol)
        object.__setattr__(self, "spot_14d_vol_usd", s_vol)
        object.__setattr__(self, "maker_volume_share_pct", m_share)
        object.__setattr__(self, "staked_hype", hype)
        object.__setattr__(self, "growth_mode", gm)
        object.__setattr__(self, "aligned_quote_asset", aligned)


@dataclass(frozen=True, slots=True)
class StrategyCostProfile:
    """Strategy turnover, gross edge, and execution-cost profile for breakeven flip analysis."""

    strategy_name: str
    cluster_ref: str
    market_class: str
    gross_edge_per_turn_bp: Decimal
    funding_carry_per_turn_bp: Decimal
    base_adverse_and_slip_bp: Decimal
    maker_fill_ratio: Decimal
    cancel_priority_capture_ratio: Decimal
    annual_turnover_x: Decimal
    baseline_rejected_fee_bp: Decimal

    def __post_init__(self) -> None:
        name = _strict_symbol(self.strategy_name, "strategy_name")
        cref = _strict_symbol(self.cluster_ref, "cluster_ref")
        if not isinstance(self.market_class, str) or self.market_class not in MARKET_CLASSES:
            raise MicrostructureClockError(f"market_class must be one of {sorted(MARKET_CLASSES)}")
        gross = _strict_decimal(self.gross_edge_per_turn_bp, "gross_edge_per_turn_bp")
        fund = _strict_decimal(self.funding_carry_per_turn_bp, "funding_carry_per_turn_bp")
        adv = _strict_nonneg(self.base_adverse_and_slip_bp, "base_adverse_and_slip_bp")
        m_ratio = _strict_unit(self.maker_fill_ratio, "maker_fill_ratio")
        c_ratio = _strict_unit(self.cancel_priority_capture_ratio, "cancel_priority_capture_ratio")
        turn = _strict_positive(self.annual_turnover_x, "annual_turnover_x")
        base_fee = _strict_nonneg(self.baseline_rejected_fee_bp, "baseline_rejected_fee_bp")

        object.__setattr__(self, "strategy_name", name)
        object.__setattr__(self, "cluster_ref", cref)
        object.__setattr__(self, "gross_edge_per_turn_bp", gross)
        object.__setattr__(self, "funding_carry_per_turn_bp", fund)
        object.__setattr__(self, "base_adverse_and_slip_bp", adv)
        object.__setattr__(self, "maker_fill_ratio", m_ratio)
        object.__setattr__(self, "cancel_priority_capture_ratio", c_ratio)
        object.__setattr__(self, "annual_turnover_x", turn)
        object.__setattr__(self, "baseline_rejected_fee_bp", base_fee)


# Calibrated research profiles for the 3 previously cost-rejected APEX strategies
# (for fee-tier & cancel-priority breakeven sensitivity analysis; not live PnL claims)
CALIBRATED_STRATEGY_PROFILES: tuple[StrategyCostProfile, ...] = (
    StrategyCostProfile(
        strategy_name="hour_season",
        cluster_ref="C241",
        market_class=MARKET_CLASS_CORE_PERP,
        gross_edge_per_turn_bp=_D("2.80"),
        funding_carry_per_turn_bp=_D("-0.20"),
        base_adverse_and_slip_bp=_D("1.10"),
        maker_fill_ratio=_D("0.85"),
        cancel_priority_capture_ratio=_D("0.60"),
        annual_turnover_x=_D("365"),
        baseline_rejected_fee_bp=_D("4.50"),
    ),
    StrategyCostProfile(
        strategy_name="lead_lag",
        cluster_ref="C243",
        market_class=MARKET_CLASS_CORE_PERP,
        gross_edge_per_turn_bp=_D("3.10"),
        funding_carry_per_turn_bp=_D("-0.15"),
        base_adverse_and_slip_bp=_D("1.45"),
        maker_fill_ratio=_D("0.90"),
        cancel_priority_capture_ratio=_D("0.75"),
        annual_turnover_x=_D("280"),
        baseline_rejected_fee_bp=_D("4.50"),
    ),
    StrategyCostProfile(
        strategy_name="xyz_mm",
        cluster_ref="C274",
        market_class=MARKET_CLASS_HIP3_GROWTH,
        gross_edge_per_turn_bp=_D("2.10"),
        funding_carry_per_turn_bp=_D("0.00"),
        base_adverse_and_slip_bp=_D("1.90"),
        maker_fill_ratio=_D("1.00"),
        cancel_priority_capture_ratio=_D("0.85"),
        annual_turnover_x=_D("1800"),
        baseline_rejected_fee_bp=_D("3.00"),
    ),
)

_REGIME_SPREAD_MULT: dict[str, Decimal] = {
    REGIME_BENIGN_RETAIL: _D("0.80"),
    REGIME_BALANCED_TWO_SIDED: _ONE,
    REGIME_TOXIC_LATENCY_ARB: _D("1.75"),
    REGIME_CASCADE_ONE_WAY: _D("2.50"),
}


class HyperliquidMicrostructurePricer:
    """Prices Hyperliquid Cancel-Priority option value, ALO quote offsets, and fee-tier flips."""

    @staticmethod
    def price_cancel_priority_and_quotes(inputs: CancelPriorityInputs) -> dict[str, Any]:
        """Compute exact HL free-cancel option value (bps) and Avellaneda-Stoikov ALO quotes."""
        if not isinstance(inputs, CancelPriorityInputs):
            raise MicrostructureClockError("inputs must be a CancelPriorityInputs instance")

        with localcontext(_CTX):
            # Queue protection time (ms) from displayed depth ahead of our resting order
            queue_shield_ms = (inputs.queue_depth_usd / inputs.sweep_intensity_usd_s) * _THOUSAND
            w_fifo = inputs.taker_latency_ms + queue_shield_ms
            w_hl = inputs.block_time_ms + w_fifo

            # Expected adverse selection loss during an unprotected toxic impulse (bp)
            impulse_window_s = (inputs.block_time_ms + inputs.taker_latency_ms) / _THOUSAND
            unprotected_toxic_loss_bp = (
                inputs.toxic_arrival_prob * inputs.lead_lag_velocity_bp_s * impulse_window_s
            )

            # Survival probabilities:
            # P_HL(lat_c)   = exp(-lat_c / W_HL)
            # P_FIFO(lat_c) = (W_FIFO / W_HL) * exp(-lat_c / W_FIFO)
            # Both P_HL and (P_HL - P_FIFO) are strictly positive and strictly decreasing in lat_c.
            p_save_hl = _dec_exp(-(inputs.lat_cancel_ms / w_hl))
            p_save_fifo = (w_fifo / w_hl) * _dec_exp(-(inputs.lat_cancel_ms / w_fifo))
            p_priority_edge = max(_ZERO, p_save_hl - p_save_fifo)

            free_cancel_option_bp = unprotected_toxic_loss_bp * p_save_hl
            cancel_priority_edge_vs_fifo_bp = unprotected_toxic_loss_bp * p_priority_edge
            residual_adverse_selection_bp = unprotected_toxic_loss_bp * (_ONE - p_save_hl)

            # Avellaneda-Stoikov reservation skew & optimal half-spread (bp)
            sigma2_tau = (inputs.sigma_bp_sqrt_s * inputs.sigma_bp_sqrt_s) * inputs.horizon_s
            inventory_skew_bp = -inputs.inventory_fraction * inputs.risk_aversion_gamma * sigma2_tau
            lead_skew_bp = (
                inputs.lead_beta * inputs.signed_lead_lag_velocity_bp_s * (inputs.lat_cancel_ms / _THOUSAND)
            )
            reservation_offset_bp = inventory_skew_bp + lead_skew_bp

            as_half_spread_bp = (
                _HALF * inputs.risk_aversion_gamma * sigma2_tau
                + _dec_ln(_ONE + (inputs.risk_aversion_gamma / inputs.order_arrival_kappa))
                / inputs.risk_aversion_gamma
            )

            regime_mult = _REGIME_SPREAD_MULT[inputs.flow_regime]
            half_tick_bp = (_HALF * inputs.tick_size / inputs.mid_px) * _BPS
            effective_half_spread_bp = max(
                half_tick_bp,
                (as_half_spread_bp + residual_adverse_selection_bp) * regime_mult + inputs.maker_fee_bp,
            )

            # Quote offsets from mid (positive distance below mid for bid, above mid for ask)
            raw_bid_offset_bp = max(half_tick_bp, effective_half_spread_bp - reservation_offset_bp)
            raw_ask_offset_bp = max(half_tick_bp, effective_half_spread_bp + reservation_offset_bp)

            raw_bid_px = inputs.mid_px * (_ONE - raw_bid_offset_bp / _BPS)
            raw_ask_px = inputs.mid_px * (_ONE + raw_ask_offset_bp / _BPS)

            # Strict post-only (ALO) non-crossing outward rounding to tick_size
            max_alo_bid = _floor_to_tick(inputs.best_ask - inputs.tick_size, inputs.tick_size)
            min_alo_ask = _ceil_to_tick(inputs.best_bid + inputs.tick_size, inputs.tick_size)
            alo_bid_px = min(_floor_to_tick(raw_bid_px, inputs.tick_size), max_alo_bid)
            alo_ask_px = max(_ceil_to_tick(raw_ask_px, inputs.tick_size), min_alo_ask)
            if alo_bid_px <= _ZERO:
                alo_bid_px = inputs.tick_size
            if alo_bid_px >= alo_ask_px:
                alo_ask_px = alo_bid_px + inputs.tick_size

            step_aside_for_o2 = inputs.flow_regime == REGIME_CASCADE_ONE_WAY
            alo_quotes_active = not step_aside_for_o2

            return {
                "symbol": inputs.symbol,
                "flow_regime": inputs.flow_regime,
                "queue_shield_ms": _q_bp(queue_shield_ms),
                "hl_defense_window_ms": _q_bp(w_hl),
                "fifo_defense_window_ms": _q_bp(w_fifo),
                "unprotected_toxic_loss_bp": _q_bp(unprotected_toxic_loss_bp),
                "cancel_survival_prob_hl": _q_prob(p_save_hl),
                "cancel_survival_prob_fifo": _q_prob(p_save_fifo),
                "free_cancel_option_bp": _q_bp(free_cancel_option_bp),
                "cancel_priority_edge_vs_fifo_bp": _q_bp(cancel_priority_edge_vs_fifo_bp),
                "residual_adverse_selection_bp": _q_bp(residual_adverse_selection_bp),
                "inventory_skew_bp": _q_bp(inventory_skew_bp),
                "lead_skew_bp": _q_bp(lead_skew_bp),
                "reservation_offset_bp": _q_bp(reservation_offset_bp),
                "as_half_spread_bp": _q_bp(as_half_spread_bp),
                "effective_half_spread_bp": _q_bp(effective_half_spread_bp),
                "bid_offset_bp": _q_bp(raw_bid_offset_bp),
                "ask_offset_bp": _q_bp(raw_ask_offset_bp),
                "alo_bid_px": alo_bid_px,
                "alo_ask_px": alo_ask_px,
                "post_only_non_crossing": (
                    alo_bid_px < inputs.best_ask
                    and alo_ask_px > inputs.best_bid
                    and alo_bid_px < alo_ask_px
                ),
                "alo_quotes_active": alo_quotes_active,
                "step_aside_for_o2": step_aside_for_o2,
            }

    @staticmethod
    def compute_fee_schedule(profile: HyperliquidFeeProfile) -> dict[str, Any]:
        """Compute exact HL fee schedule with Spot 2x multiplier, staking, MM rebates, and HIP-3 Growth Mode."""
        if not isinstance(profile, HyperliquidFeeProfile):
            raise MicrostructureClockError("profile must be a HyperliquidFeeProfile instance")

        with localcontext(_CTX):
            # HL Spot 2x Volume Multiplier toward 14d weighted fee-tier volume
            weighted_14d_vol_usd = (
                profile.perp_14d_vol_usd + HL_SPOT_VOLUME_MULTIPLIER * profile.spot_14d_vol_usd
            )

            # Resolve HYPE staking tier
            staking_tier, _min_hype, staking_discount = HL_STAKING_TIERS[0]
            for st_name, min_h, disc in HL_STAKING_TIERS:
                if profile.staked_hype >= min_h:
                    staking_tier, _min_hype, staking_discount = st_name, min_h, disc

            # Resolve volume tier (Spot vs Perp/HIP-3)
            is_spot = profile.market_class in (MARKET_CLASS_SPOT, MARKET_CLASS_SPOT_STABLE)
            table = HL_SPOT_VOLUME_TIERS if is_spot else HL_CORE_VOLUME_TIERS
            tier_name, tier_min_vol, base_maker_bp, base_taker_bp, tier_verified = table[0]
            for t_name, min_v, m_bp, t_bp, verified in table:
                if weighted_14d_vol_usd >= min_v:
                    tier_name, tier_min_vol, base_maker_bp, base_taker_bp, tier_verified = (
                        t_name,
                        min_v,
                        m_bp,
                        t_bp,
                        verified,
                    )

            # Resolve continuous MM maker rebate tier (overrides positive maker fee on Core/Spot)
            mm_tier_name: str | None = None
            maker_bp = base_maker_bp
            for mm_name, min_share, rebate_bp in HL_MM_REBATE_TIERS:
                if profile.maker_volume_share_pct >= min_share:
                    mm_tier_name = mm_name
                    maker_bp = rebate_bp
                    tier_verified = False

            taker_bp = base_taker_bp

            # Apply HYPE staking discount to positive fees only (never shrinks negative rebates)
            if maker_bp > _ZERO:
                maker_bp = maker_bp * (_ONE - staking_discount)
            if taker_bp > _ZERO:
                taker_bp = taker_bp * (_ONE - staking_discount)

            # Aligned quote asset adjustments (STRUCTURE_MAP.md §4.1: -20% taker, +50% maker rebate)
            if profile.aligned_quote_asset:
                taker_bp = taker_bp * _D("0.80")
                if maker_bp < _ZERO:
                    maker_bp = maker_bp * _D("1.50")

            # Market-class scaling: Spot Stable (-80%) or HIP-3 Builder (2x Core, then 0.1x Growth Mode = -90%)
            is_hip3 = profile.market_class in (MARKET_CLASS_HIP3_GROWTH, MARKET_CLASS_HIP3_STANDARD)
            fee_scale = _ONE
            rate_limit_weight_multiplier = _ONE
            rate_limit_headroom_multiplier = _ONE

            if profile.market_class == MARKET_CLASS_SPOT_STABLE:
                fee_scale = HL_SPOT_STABLE_DISCOUNT_SCALE
                if maker_bp > _ZERO:
                    maker_bp = maker_bp * fee_scale
                taker_bp = taker_bp * fee_scale
            elif is_hip3:
                # Standard HIP-3 is 2x Core (base 3.00 / 9.00 bp); Growth Mode cuts 90% -> 0.30 / 0.90 bp
                if maker_bp > _ZERO:
                    maker_bp = maker_bp * _TWO
                taker_bp = taker_bp * _TWO
                if profile.growth_mode:
                    fee_scale = HIP3_GROWTH_MODE_SCALE
                    rate_limit_weight_multiplier = HIP3_GROWTH_MODE_SCALE
                    rate_limit_headroom_multiplier = HIP3_GROWTH_RATE_LIMIT_HEADROOM_MULT
                    if maker_bp > _ZERO:
                        maker_bp = maker_bp * fee_scale
                    taker_bp = taker_bp * fee_scale

            maker_bp_q = _q_bp(maker_bp)
            taker_bp_q = _q_bp(taker_bp)
            maker_pct = _q_rate(maker_bp_q / _HUNDRED)
            taker_pct = _q_rate(taker_bp_q / _HUNDRED)

            effective_tier = mm_tier_name if mm_tier_name is not None else tier_name
            if is_hip3:
                effective_tier = f"HIP3_{'GROWTH' if profile.growth_mode else 'STANDARD'}_{effective_tier}"

            return {
                "market_class": profile.market_class,
                "effective_tier": effective_tier,
                "volume_tier": tier_name,
                "mm_rebate_tier": mm_tier_name,
                "staking_tier": staking_tier,
                "staking_discount_pct": _q_bp(staking_discount * _HUNDRED),
                "perp_14d_vol_usd": profile.perp_14d_vol_usd,
                "spot_14d_vol_usd": profile.spot_14d_vol_usd,
                "spot_volume_multiplier": HL_SPOT_VOLUME_MULTIPLIER,
                "weighted_14d_vol_usd": weighted_14d_vol_usd,
                "tier_min_weighted_vol_usd": tier_min_vol,
                "growth_mode": profile.growth_mode,
                "growth_mode_fee_reduction_pct": _D("90") if (is_hip3 and profile.growth_mode) else _ZERO,
                "fee_scale": fee_scale,
                "rate_limit_weight_multiplier": rate_limit_weight_multiplier,
                "rate_limit_headroom_multiplier": rate_limit_headroom_multiplier,
                "maker_fee_bp": maker_bp_q,
                "taker_fee_bp": taker_bp_q,
                "maker_fee_pct": maker_pct,
                "taker_fee_pct": taker_pct,
                "tier_schedule_verified_in_live_code": tier_verified and staking_tier == "NONE" and not profile.aligned_quote_asset,
            }

    @classmethod
    def evaluate_strategy_breakeven(
        cls,
        strategy: StrategyCostProfile,
        fee_schedule: Mapping[str, Any],
        *,
        free_cancel_option_bp: Decimal = _ZERO,
    ) -> dict[str, Any]:
        """Compute exact net-of-fee breakeven thresholds & minimum unlocking Hyperliquid tier."""
        if not isinstance(strategy, StrategyCostProfile):
            raise MicrostructureClockError("strategy must be a StrategyCostProfile instance")
        cancel_opt = _strict_nonneg(free_cancel_option_bp, "free_cancel_option_bp")
        maker_bp = _strict_decimal(fee_schedule["maker_fee_bp"], "maker_fee_bp")
        taker_bp = _strict_decimal(fee_schedule["taker_fee_bp"], "taker_fee_bp")

        with localcontext(_CTX):
            w_m = strategy.maker_fill_ratio
            w_t = _ONE - w_m

            effective_fee_bp = w_m * maker_bp + w_t * taker_bp
            cancel_relief_bp = w_m * strategy.cancel_priority_capture_ratio * cancel_opt
            effective_adverse_bp = max(_ZERO, strategy.base_adverse_and_slip_bp - cancel_relief_bp)

            pre_fee_edge_bp = strategy.gross_edge_per_turn_bp + strategy.funding_carry_per_turn_bp - effective_adverse_bp
            net_edge_per_turn_bp = pre_fee_edge_bp - effective_fee_bp
            baseline_net_bp = (
                strategy.gross_edge_per_turn_bp
                + strategy.funding_carry_per_turn_bp
                - strategy.base_adverse_and_slip_bp
                - strategy.baseline_rejected_fee_bp
            )

            breakeven_side_fee_bp = pre_fee_edge_bp
            breakeven_maker_fee_bp = (
                None if w_m == _ZERO else (breakeven_side_fee_bp - w_t * taker_bp) / w_m
            )
            annualized_net_bp = net_edge_per_turn_bp * strategy.annual_turnover_x

            # Scan canonical Hyperliquid progression ladder to find minimum unlocking tier
            ladder_profiles: list[tuple[str, HyperliquidFeeProfile]]
            if strategy.market_class in (MARKET_CLASS_HIP3_GROWTH, MARKET_CLASS_HIP3_STANDARD):
                ladder_profiles = [
                    ("HIP3_STANDARD_BASE", HyperliquidFeeProfile(market_class=MARKET_CLASS_HIP3_STANDARD, growth_mode=False)),
                    ("HIP3_GROWTH_BASE", HyperliquidFeeProfile(market_class=MARKET_CLASS_HIP3_GROWTH, growth_mode=True)),
                    ("HIP3_GROWTH_SILVER", HyperliquidFeeProfile(staked_hype=_D("1000"), market_class=MARKET_CLASS_HIP3_GROWTH, growth_mode=True)),
                    ("HIP3_GROWTH_TIER_4", HyperliquidFeeProfile(perp_14d_vol_usd=_D("500000000"), market_class=MARKET_CLASS_HIP3_GROWTH, growth_mode=True)),
                    ("HIP3_GROWTH_MM_1", HyperliquidFeeProfile(maker_volume_share_pct=_D("0.5"), market_class=MARKET_CLASS_HIP3_GROWTH, growth_mode=True)),
                    ("HIP3_GROWTH_MM_3", HyperliquidFeeProfile(maker_volume_share_pct=_D("3.0"), market_class=MARKET_CLASS_HIP3_GROWTH, growth_mode=True)),
                ]
            else:
                ladder_profiles = [
                    ("CORE_TIER_0_BASE", HyperliquidFeeProfile(market_class=MARKET_CLASS_CORE_PERP)),
                    ("CORE_SILVER_STAKING", HyperliquidFeeProfile(staked_hype=_D("1000"), market_class=MARKET_CLASS_CORE_PERP)),
                    ("CORE_TIER_1", HyperliquidFeeProfile(perp_14d_vol_usd=_D("5000000"), market_class=MARKET_CLASS_CORE_PERP)),
                    ("CORE_TIER_2", HyperliquidFeeProfile(perp_14d_vol_usd=_D("25000000"), market_class=MARKET_CLASS_CORE_PERP)),
                    ("CORE_TIER_3", HyperliquidFeeProfile(perp_14d_vol_usd=_D("100000000"), market_class=MARKET_CLASS_CORE_PERP)),
                    ("CORE_TIER_4_ZERO_MAKER", HyperliquidFeeProfile(perp_14d_vol_usd=_D("500000000"), market_class=MARKET_CLASS_CORE_PERP)),
                    ("CORE_MM_1", HyperliquidFeeProfile(maker_volume_share_pct=_D("0.5"), market_class=MARKET_CLASS_CORE_PERP)),
                    ("CORE_MM_2", HyperliquidFeeProfile(maker_volume_share_pct=_D("1.5"), market_class=MARKET_CLASS_CORE_PERP)),
                    ("CORE_MM_3", HyperliquidFeeProfile(maker_volume_share_pct=_D("3.0"), market_class=MARKET_CLASS_CORE_PERP)),
                ]

            min_unlocking_tier: str | None = None
            req_weighted_vol: Decimal | None = None
            req_spot_only_vol: Decimal | None = None
            for label, lp in ladder_profiles:
                fs = cls.compute_fee_schedule(lp)
                eff_f = w_m * fs["maker_fee_bp"] + w_t * fs["taker_fee_bp"]
                if pre_fee_edge_bp - eff_f > _ZERO:
                    min_unlocking_tier = label
                    req_weighted_vol = fs["tier_min_weighted_vol_usd"]
                    req_spot_only_vol = req_weighted_vol / HL_SPOT_VOLUME_MULTIPLIER
                    break

            return {
                "strategy_name": strategy.strategy_name,
                "cluster_ref": strategy.cluster_ref,
                "market_class": strategy.market_class,
                "evaluated_tier": fee_schedule.get("effective_tier", "CUSTOM"),
                "gross_edge_per_turn_bp": _q_bp(strategy.gross_edge_per_turn_bp),
                "funding_carry_per_turn_bp": _q_bp(strategy.funding_carry_per_turn_bp),
                "base_adverse_and_slip_bp": _q_bp(strategy.base_adverse_and_slip_bp),
                "cancel_priority_relief_bp": _q_bp(cancel_relief_bp),
                "effective_adverse_bp": _q_bp(effective_adverse_bp),
                "effective_side_fee_bp": _q_bp(effective_fee_bp),
                "baseline_rejected_net_bp": _q_bp(baseline_net_bp),
                "net_edge_per_turn_bp": _q_bp(net_edge_per_turn_bp),
                "breakeven_side_fee_bp": _q_bp(breakeven_side_fee_bp),
                "breakeven_maker_fee_bp": None if breakeven_maker_fee_bp is None else _q_bp(breakeven_maker_fee_bp),
                "flips_net_positive": net_edge_per_turn_bp > _ZERO,
                "annualized_net_bp": _q_bp(annualized_net_bp),
                "minimum_unlocking_tier": min_unlocking_tier,
                "required_14d_weighted_vol_usd": req_weighted_vol,
                "required_spot_only_14d_vol_usd": req_spot_only_vol,
            }

    @classmethod
    def evaluate_default_strategies(
        cls,
        *,
        core_profile: HyperliquidFeeProfile | None = None,
        hip3_profile: HyperliquidFeeProfile | None = None,
        free_cancel_option_bp: Decimal = _D("1.20"),
    ) -> list[dict[str, Any]]:
        """Evaluate hour_season, lead_lag, and xyz_mm under current fee & cancel-priority regimes."""
        core_sched = cls.compute_fee_schedule(
            core_profile
            or HyperliquidFeeProfile(
                perp_14d_vol_usd=_D("50000000"),
                spot_14d_vol_usd=_D("25000000"),
                staked_hype=_D("1000"),
                market_class=MARKET_CLASS_CORE_PERP,
            )
        )
        hip3_sched = cls.compute_fee_schedule(
            hip3_profile
            or HyperliquidFeeProfile(
                perp_14d_vol_usd=_D("50000000"),
                spot_14d_vol_usd=_D("25000000"),
                staked_hype=_D("1000"),
                market_class=MARKET_CLASS_HIP3_GROWTH,
                growth_mode=True,
            )
        )
        results: list[dict[str, Any]] = []
        for strat in CALIBRATED_STRATEGY_PROFILES:
            sched = (
                hip3_sched
                if strat.market_class in (MARKET_CLASS_HIP3_GROWTH, MARKET_CLASS_HIP3_STANDARD)
                else core_sched
            )
            results.append(
                cls.evaluate_strategy_breakeven(
                    strat,
                    sched,
                    free_cancel_option_bp=free_cancel_option_bp,
                )
            )
        return results


# ---------------------------------------------------------------------------
# Deterministic Offline Fixtures, Causal Proof & Control Center Snapshot
# ---------------------------------------------------------------------------


def build_offline_sample_ticks(
    *,
    symbol: str = "BTC",
    start_ts_ms: int = SAMPLE_NOW_MS - 300_000,
    count: int = 96,
) -> tuple[MarketTick, ...]:
    """Deterministic zero-wall-clock multi-regime public trade tick stream for offline proofs."""
    sym = _strict_symbol(symbol, "symbol")
    start = _strict_int(start_ts_ms, "start_ts_ms", 0, _MAX_EPOCH_MS)
    n = _strict_int(count, "count", 12, 50_000)

    ticks: list[MarketTick] = []
    px = _D("60000.00")
    with localcontext(_CTX):
        for i in range(n):
            ts = start + i * 250
            # Phase 1 (balanced two-sided retail micro-waves), Phase 2 (mild drift), Phase 3 (toxic directional sweep)
            if i < n // 3:
                side = "BUY" if ((i // 6) % 2 == 0) else "SELL"
                qty = _D("0.80") + _D("0.15") * Decimal(i % 4)
                step = _D("1.50") if side == "BUY" else _D("-1.45")
            elif i < (2 * n) // 3:
                side = "BUY" if (i % 3 != 0) else "SELL"
                qty = _D("1.10") + _D("0.20") * Decimal(i % 5)
                step = _D("3.20") if side == "BUY" else _D("-2.10")
            else:
                side = "BUY" if (i % 8 != 0) else "SELL"
                qty = _D("1.80") + _D("0.35") * Decimal(i % 3)
                step = _D("7.50") if side == "BUY" else _D("-2.00")
            px = max(_D("100.00"), px + step)
            ticks.append(
                MarketTick(
                    ts_ms=ts,
                    recv_ts_ms=ts + 12,
                    symbol=sym,
                    price=px,
                    qty=qty,
                    aggressor_side=side,
                    trade_id=f"T{i:05d}",
                )
            )
    return tuple(ticks)


def build_offline_sample_fills(
    *,
    symbol: str = "BTC",
    base_ts_ms: int = SAMPLE_NOW_MS - 4_000_000,
) -> tuple[FillRecord, ...]:
    """Deterministic multi-horizon fill fixture covering all 7 horizons."""
    sym = _strict_symbol(symbol, "symbol")
    t0 = _strict_int(base_ts_ms, "base_ts_ms", 0, _MAX_EPOCH_MS)
    return (
        FillRecord(
            fill_id="F0001",
            symbol=sym,
            side="BUY",
            role="MAKER",
            qty=_D("0.50"),
            exec_px=_D("59994.00"),
            arrival_mid_px=_D("60000.00"),
            fee_bp=_D("0.30"),
            exec_ts_ms=t0,
            markout_mids_ms={
                10: _D("59999.40"),
                100: _D("59998.80"),
                1_000: _D("59998.20"),
                10_000: _D("59999.00"),
                60_000: _D("60001.50"),
                300_000: _D("60004.00"),
                3_600_000: _D("60012.00"),
            },
        ),
        FillRecord(
            fill_id="F0002",
            symbol=sym,
            side="SELL",
            role="MAKER",
            qty=_D("0.75"),
            exec_px=_D("60006.00"),
            arrival_mid_px=_D("60000.00"),
            fee_bp=_D("0.30"),
            exec_ts_ms=t0 + 5_000,
            markout_mids_ms={
                10: _D("60000.60"),
                100: _D("60001.20"),
                1_000: _D("60001.50"),
                10_000: _D("60000.80"),
                60_000: _D("59998.50"),
                300_000: _D("59996.00"),
                3_600_000: _D("59990.00"),
            },
        ),
        FillRecord(
            fill_id="F0003",
            symbol=sym,
            side="BUY",
            role="MAKER",
            qty=_D("0.40"),
            exec_px=_D("60014.00"),
            arrival_mid_px=_D("60020.00"),
            fee_bp=_D("-0.10"),
            exec_ts_ms=t0 + 12_000,
            markout_mids_ms={
                10: _D("60019.50"),
                100: _D("60019.00"),
                1_000: _D("60018.80"),
                10_000: _D("60019.20"),
                60_000: _D("60022.00"),
                300_000: _D("60026.00"),
                3_600_000: _D("60035.00"),
            },
        ),
    )


def _default_clock_configs(ticks: Sequence[MarketTick]) -> dict[str, InformationBarConfig]:
    """Build sensible bar thresholds scaled to sample stream (purely deterministic)."""
    with localcontext(_CTX):
        first = ticks[0]
        ref_vol = max(_D("1"), first.qty * _D("4"))
        ref_usd = max(_D("1000"), first.dollar_volume * _D("4"))
        vpin_bkt = max(_D("0.5"), first.qty * _D("2"))
    return {
        BAR_TYPE_VOLUME: InformationBarConfig(
            bar_type=BAR_TYPE_VOLUME,
            threshold=ref_vol,
            vpin_bucket_volume=vpin_bkt,
            vpin_window_buckets=6,
            kyle_window_bars=12,
            kyle_min_bars=3,
        ),
        BAR_TYPE_DOLLAR: InformationBarConfig(
            bar_type=BAR_TYPE_DOLLAR,
            threshold=ref_usd,
            vpin_bucket_volume=vpin_bkt,
            vpin_window_buckets=6,
            kyle_window_bars=12,
            kyle_min_bars=3,
        ),
        BAR_TYPE_TICK_IMBALANCE: InformationBarConfig(
            bar_type=BAR_TYPE_TICK_IMBALANCE,
            threshold=_D("6"),
            vpin_bucket_volume=vpin_bkt,
            vpin_window_buckets=6,
            kyle_window_bars=12,
            kyle_min_bars=3,
            ewma_span_ticks=6,
            ewma_span_imbalance=6,
            initial_expected_imbalance=_D("0.50"),
            min_expected_imbalance=_D("0.10"),
            min_tib_threshold=_D("2"),
        ),
    }


def verify_information_clock_causality(
    ticks: Sequence[MarketTick] | None = None,
    *,
    cut_index: int | None = None,
    seed: int = 7,
    configs: Mapping[str, InformationBarConfig] | None = None,
) -> dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 causality across Volume, Dollar, and Tick-Imbalance bars.

    Runs each aggregator to completion on the full tick stream and on 4 future-perturbed
    streams (truncate, shuffle, reverse, shock strictly after ``cut_index``) and verifies
    that every bar closed at ``close_tick_index < cut_index`` hashes identically while
    post-cut outputs strictly change (non-vacuous proof).
    """
    stream = list(build_offline_sample_ticks() if ticks is None else ticks)
    if len(stream) < 8:
        raise MicrostructureClockError("verify_information_clock_causality requires at least 8 ticks")
    seed_i = _strict_int(seed, "seed", 0, 2**31 - 1)
    cut = (len(stream) // 2) if cut_index is None else _strict_int(cut_index, "cut_index", 4, len(stream) - 4)

    clock_cfgs = dict(_default_clock_configs(stream) if configs is None else configs)
    if not clock_cfgs:
        raise MicrostructureClockError("configs must be non-empty")

    prefix = stream[:cut]
    suffix = stream[cut:]
    rng = random.Random(seed_i)

    def _retime_suffix(payload_ticks: Sequence[MarketTick], *, shock: bool = False) -> list[MarketTick]:
        out: list[MarketTick] = []
        with localcontext(_CTX):
            for orig, src in zip(suffix, payload_ticks):
                px = _q_px(src.price * _D("1.045")) if shock else src.price
                qty = _q_rate(src.qty * _D("2.25")) if shock else src.qty
                side = ("SELL" if src.aggressor_side == "BUY" else "BUY") if (shock and src.aggressor_side) else src.aggressor_side
                out.append(
                    MarketTick(
                        ts_ms=orig.ts_ms,
                        recv_ts_ms=orig.recv_ts_ms,
                        symbol=orig.symbol,
                        price=px,
                        qty=qty,
                        aggressor_side=side,
                        trade_id=orig.trade_id,
                    )
                )
        return out

    shuffled_payload = list(suffix)
    rng.shuffle(shuffled_payload)
    variants: dict[str, list[MarketTick]] = {
        "truncate": prefix,
        "shuffle": prefix + _retime_suffix(shuffled_payload, shock=False),
        "reverse": prefix + _retime_suffix(list(reversed(suffix)), shock=False),
        "shock": prefix + _retime_suffix(shuffled_payload, shock=True),
    }

    per_clock: dict[str, dict[str, Any]] = {}
    all_passed = True
    offending_clock: str | None = None

    for clock_name, cfg in clock_cfgs.items():
        base_agg = InformationBarAggregator(cfg)
        base_agg.ingest_ticks(stream)
        base_prefix_bars = [b.to_dict() for b in base_agg.completed_bars if b.close_tick_index < cut]
        base_suffix_state = {
            "suffix_bars": [b.to_dict() for b in base_agg.completed_bars if b.close_tick_index >= cut],
            "final_pending": base_agg.pending_state(),
        }
        base_prefix_hash = _sha256_canonical(base_prefix_bars)
        base_suffix_hash = _sha256_canonical(base_suffix_state)

        variant_hashes: dict[str, str] = {}
        future_changed = False
        clock_ok = True

        for vname, vstream in variants.items():
            agg = InformationBarAggregator(cfg)
            agg.ingest_ticks(vstream)
            obs_prefix_bars = [b.to_dict() for b in agg.completed_bars if b.close_tick_index < cut]
            obs_suffix_state = {
                "suffix_bars": [b.to_dict() for b in agg.completed_bars if b.close_tick_index >= cut],
                "final_pending": agg.pending_state(),
            }
            obs_hash = _sha256_canonical(obs_prefix_bars)
            variant_hashes[vname] = obs_hash
            if obs_hash != base_prefix_hash:
                clock_ok = False
            if vname != "truncate" and _sha256_canonical(obs_suffix_state) != base_suffix_hash:
                future_changed = True

        if not clock_ok or not future_changed:
            all_passed = False
            if offending_clock is None:
                offending_clock = clock_name

        per_clock[clock_name] = {
            "prefix_bar_count": len(base_prefix_bars),
            "suffix_bar_count": len(base_suffix_state["suffix_bars"]),
            "prefix_sha256": base_prefix_hash,
            "variant_prefix_sha256": variant_hashes,
            "prefix_equal": clock_ok,
            "future_changed_something": future_changed,
            "passed": clock_ok and future_changed,
        }

    combined_prefix_sha256 = _sha256_canonical(
        {k: v["prefix_sha256"] for k, v in sorted(per_clock.items())}
    )
    return {
        "passed": all_passed,
        "cut_index": cut,
        "total_ticks": len(stream),
        "variants_checked": tuple(variants.keys()),
        "prefix_sha256": combined_prefix_sha256,
        "clocks": per_clock,
        "offending_clock": offending_clock,
    }


def build_microstructure_clock_snapshot(
    ticks: Sequence[MarketTick] | None = None,
    fills: Sequence[FillRecord] | None = None,
    *,
    now_ms: int | None = None,
    cancel_inputs: CancelPriorityInputs | None = None,
    core_fee_profile: HyperliquidFeeProfile | None = None,
    hip3_fee_profile: HyperliquidFeeProfile | None = None,
) -> dict[str, Any]:
    """Build canonical, zero-secret, viewer-safe Control Center v21.12.0 snapshot."""
    tick_stream = tuple(build_offline_sample_ticks() if ticks is None else ticks)
    fill_stream = tuple(build_offline_sample_fills() if fills is None else fills)
    if not tick_stream:
        raise MicrostructureClockError("ticks cannot be empty")
    if not fill_stream:
        raise MicrostructureClockError("fills cannot be empty")

    clock_cfgs = _default_clock_configs(tick_stream)
    clock_results: dict[str, dict[str, Any]] = {}
    latest_vpin: Decimal | None = None
    latest_ofi: Decimal | None = None
    latest_kyle: Decimal | None = None

    for cname, cfg in clock_cfgs.items():
        agg = InformationBarAggregator(cfg)
        agg.ingest_ticks(tick_stream)
        cons = agg.conservation_report()
        pending = agg.pending_state()
        if cname == BAR_TYPE_DOLLAR:
            latest_vpin = agg.current_vpin()
            latest_ofi = agg.current_signed_ofi()
            latest_kyle = agg.current_kyle_lambda_bp_per_musd()
        clock_results[cname] = {
            "completed_bar_count": len(agg.completed_bars),
            "latest_bar": agg.completed_bars[-1].to_dict() if agg.completed_bars else None,
            "pending_state": _serialize_value(pending),
            "conservation": _serialize_value(cons),
        }

    # Multi-horizon markout curve & toxicity regime classification
    analyzer = MarkoutCurveAnalyzer()
    analyzer.add_fills(fill_stream)
    effective_now = (
        max(
            SAMPLE_NOW_MS,
            tick_stream[-1].ts_ms,
            max(f.exec_ts_ms + max(f.markout_mids_ms or {0: _ONE}) for f in fill_stream),
        )
        if now_ms is None
        else _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    )
    curve = analyzer.build_markout_curve(now_ms=effective_now)
    regime_obj = analyzer.classify_flow_regime(
        curve=curve,
        now_ms=effective_now,
        vpin=latest_vpin,
        signed_ofi=latest_ofi,
        lead_lag_velocity_bp_s=_D("8.0"),
    )

    # Hyperliquid Cancel-Priority & Fee-Tier Advantage Pricer
    last_px = tick_stream[-1].price
    with localcontext(_CTX):
        tick_sz = _ONE.scaleb(last_px.adjusted() - 4)
        default_cancel = CancelPriorityInputs(
            symbol=tick_stream[-1].symbol,
            mid_px=last_px,
            best_bid=last_px - tick_sz,
            best_ask=last_px + tick_sz,
            tick_size=tick_sz,
            lead_lag_velocity_bp_s=_D("18.0"),
            lat_cancel_ms=_D("45"),
            queue_depth_usd=_D("50000"),
            maker_fee_bp=_D("0.30"),
            inventory_fraction=_D("0.15"),
            flow_regime=regime_obj.regime,
        )
    active_cancel = default_cancel if cancel_inputs is None else cancel_inputs
    pricer = HyperliquidMicrostructurePricer()
    cancel_quote_out = pricer.price_cancel_priority_and_quotes(active_cancel)

    core_prof = core_fee_profile or HyperliquidFeeProfile(
        perp_14d_vol_usd=_D("50000000"),
        spot_14d_vol_usd=_D("25000000"),
        staked_hype=_D("1000"),
        market_class=MARKET_CLASS_CORE_PERP,
    )
    hip3_prof = hip3_fee_profile or HyperliquidFeeProfile(
        perp_14d_vol_usd=_D("50000000"),
        spot_14d_vol_usd=_D("25000000"),
        staked_hype=_D("1000"),
        market_class=MARKET_CLASS_HIP3_GROWTH,
        growth_mode=True,
    )
    core_sched = pricer.compute_fee_schedule(core_prof)
    hip3_sched = pricer.compute_fee_schedule(hip3_prof)
    strategy_flips = pricer.evaluate_default_strategies(
        core_profile=core_prof,
        hip3_profile=hip3_prof,
        free_cancel_option_bp=cancel_quote_out["free_cancel_option_bp"],
    )

    if len(tick_stream) >= 8:
        causality = verify_information_clock_causality(tick_stream, configs=clock_cfgs)
    else:
        causality = {
            "passed": False,
            "reason": "fewer_than_8_ticks_for_split_proof",
            "total_ticks": len(tick_stream),
        }

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "control_center_target": CONTROL_CENTER_TARGET,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "viewer_safe": True,
        "as_of_ms": effective_now,
        "symbol": tick_stream[-1].symbol,
        "summary": {
            "ticks_processed": len(tick_stream),
            "fills_analyzed": len(fill_stream),
            "dollar_vpin": None if latest_vpin is None else _dec_str(latest_vpin),
            "dollar_signed_ofi": None if latest_ofi is None else _dec_str(latest_ofi),
            "dollar_kyle_lambda_bp_per_musd": None if latest_kyle is None else _dec_str(latest_kyle),
            "flow_regime": regime_obj.regime,
            "quote_action": regime_obj.quote_action,
            "feed_o2_cascade_follow": regime_obj.feed_o2_cascade_follow,
            "free_cancel_option_bp": _dec_str(cancel_quote_out["free_cancel_option_bp"]),
            "cancel_priority_edge_vs_fifo_bp": _dec_str(cancel_quote_out["cancel_priority_edge_vs_fifo_bp"]),
            "hip3_growth_maker_bp": _dec_str(hip3_sched["maker_fee_bp"]),
            "causality_passed": causality["passed"],
            "all_markout_identities_exact": all(m.identity_exact for m in curve.values()),
        },
        "clocks": clock_results,
        "markout_analysis": {
            "horizons_ms": list(MARKOUT_HORIZONS_MS),
            "curve": {MARKOUT_HORIZON_LABELS[h]: m.to_dict() for h, m in curve.items()},
            "all_identities_exact": all(m.identity_exact for m in curve.values()),
            "toxicity_regime": regime_obj.to_dict(),
        },
        "hl_microstructure_pricer": {
            "cancel_priority_quote": _serialize_value(cancel_quote_out),
            "fee_schedules": {
                "core_perp": _serialize_value(core_sched),
                "hip3_growth": _serialize_value(hip3_sched),
            },
            "strategy_breakeven_flips": _serialize_value(strategy_flips),
        },
        "causality_proof": _serialize_value(causality),
    }

    assert_viewer_safe_snapshot(payload)
    payload["content_sha256"] = _sha256_canonical(payload)
    return payload
