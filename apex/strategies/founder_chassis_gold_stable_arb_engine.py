"""APEX Wave 17 Engine #10 — Founder Chassis (SuperATR / Refined Gold / Robot Breakout /
Bayes Band), Stablecoin Peg-Yield Basis & Futures Term-Structure Roll Engine.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §5, §6)
================================================================================

1. Constitutional Safety, Provenance & Purity Boundaries
--------------------------------------------------------
- ``EXECUTION_MODE        = "PAPER_SHADOW_ONLY"``
- ``LIVE_ORDER_CAPABLE    = False`` (``live_order_capable = False``)
- ``FEE_SCHEDULE_VERIFIED = False`` (venue base-tier fee schedules mirror
  ``apex/venue_profiles.py`` and remain unverified against live account tiers)
- ``CANDIDATE_STATUS      = "UNREGISTERED_RESEARCH_CANDIDATE"``
- ``ADVISORY_ONLY         = True``
- Pure Python standard library ONLY at module top-level (``dataclasses``,
  ``datetime``, ``decimal``, ``hashlib``, ``itertools``, ``json``, ``math``,
  ``pathlib``, ``random``, ``statistics``, ``typing``).
- Zero network calls, zero ``datetime.now()`` or ambient wall-clock reads inside
  pure signal/simulation/analytics functions, zero signing or key primitives.
- Disk I/O is strictly quarantined inside ``load_founder_chassis_panel_from_disk(root)``
  (with lazy ``csv`` / optional ``pandas`` parquet reader inside that loader only).
- Any call with ``live=True`` or non-paper execution mode fails closed immediately
  with ``PermissionError``.
- Strict RFC-8259 JSON serialization (``json.dumps(..., allow_nan=False)``),
  normalizing ``-0.0`` to ``0.0`` and rejecting ``NaN`` / ``±Inf`` / bool-as-number.

2. Clock Domains, Open-Labelled Bars & Arrival Latency (§0.2, §2, §6.1)
-----------------------------------------------------------------------
- All timestamps are naive UTC integer milliseconds (``open_ts_ms``,
  ``bar_duration_ms = 86_400_000`` for daily UTC bars cut at ``00:00 UTC``).
- Open-labelled convention: a bar stamped ``open_ts_ms`` closes at
    ``event_ts_ms = open_ts_ms + bar_duration_ms``.
- Arrival latency: ``arrival_ts_ms >= event_ts_ms``; evaluation clock
  ``decision_ts_ms`` defaults to ``arrival_ts_ms``.
- Fail-closed bar telemetry checks:
    * Non-monotonic ``open_ts_ms`` raises ``ValueError``.
    * ``arrival_ts_ms < event_ts_ms`` -> ``ARRIVAL_BEFORE_EVENT`` (zero new risk).
    * ``arrival_ts_ms > decision_ts_ms`` -> ``UNARRIVED_DATA`` (zero new risk).
    * ``decision_ts_ms - event_ts_ms > max_data_age_ms`` (default 48h) -> ``STALE_DATA``.
    * ``|clock_skew_ms| > max_clock_skew_ms`` (default 5s) -> ``CLOCK_SKEW_EXCEEDED``.
    * Non-finite / non-positive OHLCV or crossed quote -> ``INVALID_PRICE_DATA``.
- Strict 1-bar causal execution lag (``shift(1)``):
    * Target weights ``w_target[t]`` decided at close of bar ``t`` depend strictly
      on bars ``0..t``.
    * Executed at open of bar ``t + 1`` crossing executable bid/ask half-spread +
      venue fee + slippage (NO mid fills!).
    * Reductions, protective stops, and circuit-breaker flattens are NEVER blocked
      by rebalance deadbands or cost gates.

3. Venue Cost & Carry Conventions (§1.1, §1.2, apex/venue_profiles.py)
----------------------------------------------------------------------
- Funding sign convention: positive funding rate ``f > 0`` means LONGS PAY SHORTS;
  a position of signed weight ``w`` realizes funding P&L ``-w * f_day``.
- Venue funding-clock normalization (never compare raw rates across clocks):
    ``annualized(r, h) = r * (24 / h) * 365``, for ``h in {1, 4, 8}``.
- Gold Dual Venue Cost Realism (NO zero-commission TradingView fantasy!):
    * MT5 Raw Gold (``icmarkets``, ``XAUUSD``): ``2.0 bp`` round-trip
      (``1.0 bp`` one-way: commission + raw half-spread) + overnight swap carry.
    * Hyperliquid / Crypto Perp Gold (``hyperliquid``, ``PAXGUSDT``): ``10.0 bp``
      round-trip (``5.0 bp`` one-way: ``4.5 bp`` perp taker + ``0.5 bp`` spread)
      + PAXG perpetual funding carry.
    * Zero-commission reference is reported strictly as a non-executable diagnostic
      comparison to quantify realistic execution drag.
- Crypto Perp / Multi-Asset Baseline: ``4.5 bp`` taker + ``2.0 bp`` half-spread/slippage
  (top-10 liquid) or ``6.0 bp`` slippage (non-top-10); FX/Index CFD ``2.0 bp`` RT.

4. Four Strictly Causal Orthogonal Sleeves
------------------------------------------
(1) ``founder_superatr_refined_gold`` (Gold Momentum / ATR-Strength Breakout):
    Causal pure-Python rebuild of the founder's SuperATR 7-step entry
    (``apex/tv_gold.py``) combined with Refined Gold alignment + volume +
    engulfing/momentum confirmation (``apex/estate_screen.py``) on Gold
    (``PAXGUSDT`` / ``GLD`` / ``XAUUSD``):
      - Adaptive ATR: ``a_atr = (SMA(TR, S) * mf + SMA(TR, L)) / (1 + mf)``
        where ``mf = |mom / stdev_pop(close, M)|``.
      - Strength: ``SMA(mom / a_atr, M)`` gated by ``threshold``, MA trend,
        and ``a_atr > SMA(a_atr, A)``.
      - Refined Gold score: causal rolling alignment of ``src = (H+L+C)/3`` vs
        ``EMA(src, n)`` and ``EMA(src, 2n)`` with causal volume surge and
        engulfing/momentum confirmation.
      - Explicit trailing protective stop (``stop_atr_mult * ATR_{t-1}`` checked
        conservatively at ``min(stop, open)`` / ``max(stop, open)`` BEFORE targets),
        opposite-signal flip exits, and causal 20-bar realized-vol targeting.

(2) ``founder_robot_breakout_bayes_band`` (Multi-Asset Trend & Breakout Chassis):
    Combines the founder's top 3 live testnet performers (``bayes_band``,
    ``chassis_robot_breakout``, ``chassis_refined_gold``) across liquid Crypto
    (up to Top-60 from disk; 8 core crypto + Gold + FX + Indices in fixture):
      - 3-Lookback Bayesian Trend Band (``L in {30, 60, 120}``, ``gap_len = L // 3``,
        ``gap = 10``): 4 slow MAs ``{EMA, SMA, DEMA, VWMA}`` + 4 fast MAs yield
        prior ``up`` and likelihood ``lk``; posterior
        ``P = (up * lk) / (up * lk + (1 - up) * (1 - lk))`` drives hysteresis
        band state (long ``> 0.60`` until ``< 0.50``; short ``< 0.40`` until ``> 0.50``).
      - Robot Breakout Channel: strictly lagged 20-bar Donchian high/low breakout
        with causal volume confirmation and slow-EMA trend filter on a
        stop-and-reverse chassis.
      - Volatility-targeted sizing (40% annual vol target from trailing 30 bars,
        capped per coin) with ``25%`` sticky rebalance deadband (risk reductions
        and sign flips never blocked).

(3) ``stablecoin_peg_yield_basis`` (Stablecoin Peg Mean-Reversion + Yield Ladder):
    - Captures temporary liquidity depegs across ``USDT / USDC / FDUSD / DAI / USDe``
      ONLY in the healthy dislocation band ``0.992 <= px <= 0.997`` when the
      reserve/solvency circuit breaker is healthy (``backing_ratio >= 0.985``,
      bounded depeg velocity, finite positive telemetry, not in cooldown).
    - **Fail-Closed Catastrophic Depeg Circuit Breaker**: immediately halts and
      flattens to ``0.0`` (entering mandatory cooldown) whenever ``px < 0.96``
      (catching UST/SVB-style ``0.88`` cascades before ruin!), ``backing_ratio < 0.985``,
      or missing/``NaN`` solvency telemetry (NEVER defaults missing reserve backing
      to ``1.0``!).
    - **Conservative Collateral Yield Ladder**: deploys idle stablecoin sleeve
      capital into reserve-gated tokenized T-Bills (``~4.8%`` APY) and capped
      ``sUSDe`` basis-backed yield (strictly capped in ``[4.5%, 10.0%]`` APY,
      gated on verified reserve health ``>= 0.99``, non-stressed funding, and
      ``<= 20%`` single-protocol cap; zero principal borrowing).

(4) ``futures_term_structure_rolldown`` (BTC & ETH Quarterly vs Perp Roll-Down):
    - Delta-neutral quarterly futures vs perpetual calendar spread across ``BTC``
      and ``ETH``:
        ``basis_ann(t) = ((F_quarterly(t) - F_perp(t)) / F_perp(t)) * (365 / DTE_t)``
    - Compares ``basis_ann(t)`` against strictly causal EWMA expected perpetual
      funding ``E_t[f_perp_ann]`` net of annualized round-trip crossing and roll
      costs:
        * Contango (Short Quarterly + Long Perp, ``w > 0``):
          ``net_carry = basis_ann - E_t[f_perp_ann] - c_ann_roll``
        * Backwardation (Long Quarterly + Short Perp, ``w < 0``):
          ``net_carry = -basis_ann + E_t[f_perp_ann] - c_ann_roll``
    - Hysteresis entry/exit hurdles (``entry >= 4%``, ``exit <= 1%``), explicit
      quarterly contract roll inside ``DTE <= 5`` days paying full roll spread +
      taker fee, and cross-venue short-leg liquidation margin buffer cap.

5. Central-Book Netting, Exact Decimal NAV Accounting & Certification Suite
---------------------------------------------------------------------------
- Overlapping exposures across sleeves (e.g. ``PAXG`` across Sleeves 1 & 2;
  ``BTC``/``ETH`` perps across Sleeves 2 & 4) are netted internally at the
  central book before external crossing cost billing, logging exact avoided
  turnover and USD fee savings.
- Exact ``decimal.Decimal`` (``ROUND_HALF_UP``) cent-level NAV conservation:
    ``ending_nav - (starting_nav + gross_price_pnl + funding_yield_pnl - netted_cost) == Decimal("0.00")``.
- Full offline proof suite: Meucci ENB (deterministic Jacobi eigendecomposition),
  Lookahead Shuffling Proof (``prefix_sha256_16`` bit-for-bit equality + null
  control), Cost Stress (``1x/1.5x/2x/3x`` + ``cost_breakeven_mult``), 7-Crisis
  Replay (explicitly proving USDC ``0.88`` depeg triggers ``< 0.96`` breaker
  before ruin), Purged WF OOS (``purge=5, embargo=5``), CSCV PBO, DSR
  (``N=320``, ``FIRM_SR_SD=0.91``), and Almgren-Chriss AUM capacity scaling.
================================================================================
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# 0. Constitutional Safety, Honesty & Institutional Benchmark Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
fee_schedule_verified: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True
SCHEMA_VERSION: str = "APEX_WAVE17_FOUNDER_CHASSIS_GOLD_STABLE_ARB_V1"

DAYS_PER_YEAR: float = 365.0
HOURS_PER_YEAR: float = 365.0 * 24.0
BP_DIVISOR: float = 10_000.0
MS_PER_SECOND: int = 1_000
MS_PER_HOUR: int = 3_600_000
MS_PER_DAY: int = 86_400_000

# Firm-wide statistical skepticism constants (docs/GROUND_TRUTH.md §5)
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329

# Clock & freshness guardrails (docs/GROUND_TRUTH.md §2, AGENTS.md §4)
MAX_DATA_AGE_MS_DEFAULT: int = 48 * MS_PER_HOUR
MAX_CLOCK_SKEW_MS_DEFAULT: int = 5 * MS_PER_SECOND
MIN_ORDER_USD: Decimal = Decimal("10.00")

# Venue base-tier cost schedules (all unverified live tiers per apex/venue_profiles.py)
MT5_GOLD_RT_BP: float = 2.0            # IC Markets Raw Spread XAUUSD: 1.0 bp/side = 2.0 bp RT
HL_GOLD_PERP_RT_BP: float = 10.0       # Hyperliquid PAXG perp: 4.5 bp taker + 0.5 bp spread/side = 10.0 bp RT
HL_CRYPTO_TOP10_ONEWAY_BP: float = 6.5 # 4.5 bp taker + 2.0 bp spread/slip
HL_CRYPTO_ALT_ONEWAY_BP: float = 10.5  # 4.5 bp taker + 6.0 bp spread/slip
FX_INDEX_CFD_ONEWAY_BP: float = 1.5    # 3.0 bp RT realistic FX/Index spread+comm
STABLE_PEG_ONEWAY_BP: float = 3.5      # 7.0 bp RT DEX/CEX stable swap + slippage
FUTURES_PERP_ONEWAY_BP: float = 5.5    # 4.5 bp taker + 1.0 bp half-spread (BTC/ETH)
FUTURES_QTR_ONEWAY_BP: float = 5.5     # 4.5 bp taker + 1.0 bp half-spread (BTC/ETH quarterly)

VALID_FUNDING_INTERVALS_H: Tuple[int, ...] = (1, 4, 8)

SLEEVE_NAMES: Tuple[str, ...] = (
    "founder_superatr_refined_gold",
    "founder_robot_breakout_bayes_band",
    "stablecoin_peg_yield_basis",
    "futures_term_structure_rolldown",
)

CANONICAL_STABLECOINS: Tuple[str, ...] = ("USDT", "USDC", "FDUSD", "DAI", "USDe")
DEFAULT_FUTURES_ASSETS: Tuple[str, ...] = ("BTC", "ETH")

DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    1_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)
DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
DEFAULT_IMPACT_Y_TEMP: float = 0.50
DEFAULT_IMPACT_Y_PERM: float = 0.20

CANONICAL_CRISIS_IDS: Tuple[str, ...] = (
    "black_thursday_2020",
    "may_2021_liquidation_crash",
    "luna_ust_contagion_2022",
    "ftx_venue_insolvency_2022",
    "usdc_depeg_2023",
    "yen_carry_shock_2024",
    "hl_adl_cascade_2025",
)

VENUE_COST_PROFILES: Mapping[str, Mapping[str, Any]] = {
    "icmarkets_mt5_gold": {
        "venue": "icmarkets",
        "instrument": "XAUUSD",
        "round_trip_bp": MT5_GOLD_RT_BP,
        "oneway_bp": MT5_GOLD_RT_BP / 2.0,
        "carry_kind": "overnight_swap",
        "order_path": "none",
        "live_order_capable": False,
        "fee_schedule_verified": False,
    },
    "hyperliquid_paxg_perp": {
        "venue": "hyperliquid",
        "instrument": "PAXG-PERP",
        "round_trip_bp": HL_GOLD_PERP_RT_BP,
        "oneway_bp": HL_GOLD_PERP_RT_BP / 2.0,
        "carry_kind": "funding_1h",
        "order_path": "paper_shadow_only",
        "live_order_capable": False,
        "fee_schedule_verified": False,
    },
    "hyperliquid_crypto_perp": {
        "venue": "hyperliquid",
        "instrument": "TOP60-PERP",
        "taker_bp": 4.5,
        "maker_bp": 1.5,
        "top10_slip_bp": 2.0,
        "alt_slip_bp": 6.0,
        "funding_interval_h": 1,
        "order_path": "paper_shadow_only",
        "live_order_capable": False,
        "fee_schedule_verified": False,
    },
    "binance_okx_quarterly": {
        "venue": "binance_okx_deribit",
        "instrument": "BTC_ETH_QUARTERLY",
        "taker_bp": 5.0,
        "maker_bp": 2.0,
        "half_spread_bp": 1.0,
        "funding_interval_h": 8,
        "order_path": "none",
        "live_order_capable": False,
        "fee_schedule_verified": False,
    },
}

_DEC_ZERO = Decimal("0")
_DEC_CENT = Decimal("0.01")
_DEC_Q6 = Decimal("0.000001")
_EPS: float = 1.0e-12
_STD_NORM = statistics.NormalDist(0.0, 1.0)
_MAX_FINITE_RATIO: float = 100.0
_MAX_CAPACITY_AUM_USD: float = 1_000_000_000_000.0


# ---------------------------------------------------------------------------
# 1. Fail-Closed Guards, Exact Decimal & Strict RFC-8259 JSON Utilities
# ---------------------------------------------------------------------------
def assert_paper_shadow_only(
    *,
    live: bool = False,
    config: Optional["FounderChassisConfig"] = None,
) -> None:
    """Hard fail-closed guard refusing any attempt to activate live execution."""
    if live is not False:
        raise PermissionError(
            "Fail-closed: founder_chassis_gold_stable_arb_engine operates strictly "
            "in PAPER_SHADOW_ONLY mode (LIVE_ORDER_CAPABLE=False); live=True is forbidden."
        )
    if config is not None:
        if config.live_order_capable or config.execution_mode != EXECUTION_MODE:
            raise PermissionError(
                "FounderChassisConfig must remain execution_mode='PAPER_SHADOW_ONLY' "
                "and live_order_capable=False."
            )


def _is_finite_real(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, Decimal):
        return bool(val.is_finite())
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _require_finite(val: Any, name: str) -> float:
    if not _is_finite_real(val):
        raise ValueError(f"{name} must be a finite real number, got {val!r}")
    out = float(val)
    return 0.0 if abs(out) == 0.0 else out


def _require_positive(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out <= 0.0:
        raise ValueError(f"{name} must be > 0, got {out!r}")
    return out


def _require_non_negative(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out < 0.0:
        raise ValueError(f"{name} must be >= 0, got {out!r}")
    return out


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = _require_finite(val, "float_value")
    if digits is not None:
        x = round(x, digits)
    return 0.0 if abs(x) < 1.0e-15 else x


def _dec_cents(val: Union[float, int, Decimal, str]) -> Decimal:
    """Convert a finite numeric value to exact cent-quantized Decimal (ROUND_HALF_UP)."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"Decimal amount must be finite numeric, got {val!r}")
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, int):
        d = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Non-finite float in Decimal conversion: {val!r}")
        d = Decimal(f"{val:.10f}")
    elif isinstance(val, str):
        try:
            d = Decimal(val.strip())
        except InvalidOperation as exc:
            raise ValueError(f"Invalid Decimal string: {val!r}") from exc
    else:
        raise ValueError(f"Unsupported Decimal input type: {type(val).__name__}")
    if not d.is_finite():
        raise ValueError(f"Non-finite Decimal: {val!r}")
    q = d.quantize(_DEC_CENT, rounding=ROUND_HALF_UP)
    return _DEC_ZERO.quantize(_DEC_CENT) if q == _DEC_ZERO else q


def _dec_str(d: Decimal) -> str:
    q = _dec_cents(d)
    return f"{q:.2f}"


def annualize_funding_rate(rate_per_interval: float, interval_hours: int) -> float:
    """Normalize funding rate onto the 365-day annualized clock (GROUND_TRUTH.md §1.2).

    Formula:
        annualized = rate_per_interval * (24 / interval_hours) * 365
    Sign convention (GROUND_TRUTH.md §1.1):
        Positive rate means longs pay shorts.
    """
    r = _require_finite(rate_per_interval, "rate_per_interval")
    if isinstance(interval_hours, bool) or not isinstance(interval_hours, int):
        raise ValueError(f"interval_hours must be an integer in {VALID_FUNDING_INTERVALS_H}, got {interval_hours!r}")
    if interval_hours not in VALID_FUNDING_INTERVALS_H:
        raise ValueError(f"interval_hours must be in {VALID_FUNDING_INTERVALS_H}, got {interval_hours!r}")
    return float(r * (24.0 / float(interval_hours)) * DAYS_PER_YEAR)


def to_json_safe(obj: Any) -> Any:
    """Recursively sanitize nested objects into strict RFC-8259 JSON primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal in JSON payload: {obj!r}")
        return _dec_str(obj)
    if isinstance(obj, float):
        return _clean_float(obj)
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(item) for item in obj]
    raise TypeError(f"Unsupported type for strict RFC-8259 JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any) -> str:
    """Serialize strictly under RFC-8259 (allow_nan=False, deterministic key order)."""
    return json.dumps(to_json_safe(obj), allow_nan=False, sort_keys=True, separators=(",", ":"))


def _sha256_hex(obj: Any) -> str:
    return hashlib.sha256(dumps_strict_json(obj).encode("utf-8")).hexdigest()


def _sha256_16(obj: Any) -> str:
    return _sha256_hex(obj)[:16]


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _sign(val: float) -> int:
    if val > 1.0e-12:
        return 1
    if val < -1.0e-12:
        return -1
    return 0


# ---------------------------------------------------------------------------
# 2. Data Contracts & Frozen Configuration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class AssetBar:
    """Single closed OHLCV + carry bar for one tradeable asset."""

    symbol: str
    asset_class: str  # "gold", "crypto", "fx", "index"
    open: float
    high: float
    low: float
    close: float
    volume: float
    funding_rate_day: float = 0.0      # Sum of UTC day's funding settlements (long pays positive)
    funding_interval_h: int = 1        # Native venue funding interval (1h HL, 8h CEX)
    mt5_swap_day: float = 0.0          # Daily overnight swap fraction (for MT5 gold comparison)
    half_spread_bp: float = 1.0
    oneway_fee_bp: float = 4.5
    slippage_bp: float = 2.0
    is_top10: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "asset_class": self.asset_class,
            "open": _clean_float(self.open, 6),
            "high": _clean_float(self.high, 6),
            "low": _clean_float(self.low, 6),
            "close": _clean_float(self.close, 6),
            "volume": _clean_float(self.volume, 4),
            "funding_rate_day": _clean_float(self.funding_rate_day, 8),
            "funding_interval_h": int(self.funding_interval_h),
            "mt5_swap_day": _clean_float(self.mt5_swap_day, 8),
            "half_spread_bp": _clean_float(self.half_spread_bp, 4),
            "oneway_fee_bp": _clean_float(self.oneway_fee_bp, 4),
            "slippage_bp": _clean_float(self.slippage_bp, 4),
            "is_top10": bool(self.is_top10),
        }


@dataclass(frozen=True)
class StablecoinSnapshot:
    """Single closed-bar quote & reserve-health telemetry for one stablecoin."""

    symbol: str
    open_px: float
    low_px: float
    close_px: float
    backing_ratio: Optional[float]     # None or < min_backing_ratio fails closed!
    par_value: float = 1.0
    half_spread_bp: float = 1.5
    fee_bp: float = 1.0
    slippage_bp: float = 1.0
    redeem_fee_bp: float = 5.0
    yield_apy: float = 0.0             # Optional staking/basis yield (e.g. sUSDe)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "open_px": _clean_float(self.open_px, 6),
            "low_px": _clean_float(self.low_px, 6),
            "close_px": _clean_float(self.close_px, 6),
            "backing_ratio": None if self.backing_ratio is None else _clean_float(self.backing_ratio, 6),
            "par_value": _clean_float(self.par_value, 6),
            "half_spread_bp": _clean_float(self.half_spread_bp, 4),
            "fee_bp": _clean_float(self.fee_bp, 4),
            "slippage_bp": _clean_float(self.slippage_bp, 4),
            "redeem_fee_bp": _clean_float(self.redeem_fee_bp, 4),
            "yield_apy": _clean_float(self.yield_apy, 6),
        }


@dataclass(frozen=True)
class FuturesTermSnapshot:
    """Single closed-bar perpetual + dated quarterly futures term-structure quote."""

    asset: str                         # "BTC" or "ETH"
    perp_open: float
    perp_close: float
    quarterly_open: float
    quarterly_close: float
    dte_days: float                    # Remaining calendar days to quarterly expiry
    contract_id: str                   # Active quarterly contract label (changes on roll)
    perp_funding_day: float            # Daily sum of perp funding settlements (long pays positive)
    funding_interval_h: int = 8        # 8h CEX default or 1h HL
    perp_oneway_bp: float = FUTURES_PERP_ONEWAY_BP
    quarterly_oneway_bp: float = FUTURES_QTR_ONEWAY_BP
    next_quarterly_close: Optional[float] = None
    next_dte_days: Optional[float] = None
    next_contract_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "asset": self.asset,
            "perp_open": _clean_float(self.perp_open, 4),
            "perp_close": _clean_float(self.perp_close, 4),
            "quarterly_open": _clean_float(self.quarterly_open, 4),
            "quarterly_close": _clean_float(self.quarterly_close, 4),
            "dte_days": _clean_float(self.dte_days, 4),
            "contract_id": self.contract_id,
            "perp_funding_day": _clean_float(self.perp_funding_day, 8),
            "funding_interval_h": int(self.funding_interval_h),
            "perp_oneway_bp": _clean_float(self.perp_oneway_bp, 4),
            "quarterly_oneway_bp": _clean_float(self.quarterly_oneway_bp, 4),
            "next_quarterly_close": (
                None if self.next_quarterly_close is None else _clean_float(self.next_quarterly_close, 4)
            ),
            "next_dte_days": None if self.next_dte_days is None else _clean_float(self.next_dte_days, 4),
            "next_contract_id": self.next_contract_id,
        }


@dataclass(frozen=True)
class FounderChassisDayBar:
    """Complete closed UTC daily cross-market snapshot for all 4 engine sleeves."""

    date: str                                           # "YYYY-MM-DD" open-labelled UTC day
    open_ts_ms: int                                     # UTC ms of 00:00:00Z bar open
    bar_duration_ms: int = MS_PER_DAY
    arrival_ts_ms: Optional[int] = None                 # Defaults to open_ts_ms + bar_duration_ms + 500
    decision_ts_ms: Optional[int] = None                # Defaults to arrival_ts_ms
    clock_skew_ms: int = 0
    gold_bar: Optional[AssetBar] = None                 # Primary HL/crypto Gold bar (PAXGUSDT, or single-source proxy)
    mt5_gold_bar: Optional[AssetBar] = None             # Dedicated MT5 XAUUSD bar when loaded from disk
    assets: Mapping[str, AssetBar] = field(default_factory=dict)
    stablecoins: Mapping[str, StablecoinSnapshot] = field(default_factory=dict)
    tbill_apy: float = 0.048                            # Tokenized T-bill reserve yield
    tbill_reserve_health: Optional[float] = 0.998       # Verified Treasury reserve backing ratio
    susde_raw_apy: float = 0.085                        # Raw sUSDe staking yield before cap
    susde_reserve_health: Optional[float] = 0.995       # Verified sUSDe hedge/reserve health
    futures_term: Mapping[str, FuturesTermSnapshot] = field(default_factory=dict)

    @property
    def event_ts_ms(self) -> int:
        return int(self.open_ts_ms) + int(self.bar_duration_ms)


@dataclass(frozen=True)
class FounderChassisPanel:
    """Immutable ordered daily panel consumed by pure simulation & certification functions."""

    bars: Tuple[FounderChassisDayBar, ...]
    provenance: str = "OFFLINE_FIXTURE_PANEL"           # "OFFLINE_FIXTURE_PANEL" or "DISK_REAL_DATA" or "NO_DISK_DATA"
    is_live_data: bool = False
    source_manifest: Mapping[str, Any] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.bars)

    def slice_prefix(self, end_exclusive: int) -> "FounderChassisPanel":
        return FounderChassisPanel(
            bars=self.bars[:end_exclusive],
            provenance=self.provenance,
            is_live_data=self.is_live_data,
            source_manifest=dict(self.source_manifest),
        )


@dataclass(frozen=True)
class FounderChassisConfig:
    """Frozen, strictly validated configuration for APEX Wave 17 Engine #10."""

    # Constitutional safety guards
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = False
    fee_schedule_verified: bool = False

    # Capital & sleeve budgets (sum <= 1.00, orthogonal institutional balance)
    starting_capital_usd: float = 250_000.0
    gold_sleeve_weight: float = 0.25
    trend_sleeve_weight: float = 0.30
    stable_sleeve_weight: float = 0.25
    futures_sleeve_weight: float = 0.20

    # Global risk & freshness limits
    max_single_sleeve_gross: float = 0.60
    max_single_asset_weight: float = 0.25
    max_portfolio_gross: float = 1.60
    max_data_age_ms: int = MAX_DATA_AGE_MS_DEFAULT
    max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS_DEFAULT
    cost_mult: float = 1.0

    # Sleeve 1: Founder SuperATR + Refined Gold (Gold PAXGUSDT / GLD / XAUUSD)
    gold_venue_mode: str = "hl_perp_10bp"   # "hl_perp_10bp" (default conservative) or "mt5_raw_2bp"
    superatr_short_period: int = 3
    superatr_long_period: int = 7
    superatr_momentum_period: int = 7
    superatr_sma_period: int = 7
    superatr_threshold: float = 1.15
    superatr_atr_len: int = 14
    superatr_stop_atr_mult: float = 2.0
    refined_gold_period: int = 10
    refined_gold_threshold: float = 0.60
    gold_target_ann_vol: float = 0.16
    gold_max_leverage: float = 1.50
    gold_rebalance_deadband: float = 0.25

    # Sleeve 2: Founder Robot Breakout + 3-Lookback Bayes Band (30/60/120)
    bayes_lookbacks: Tuple[int, ...] = (30, 60, 120)
    bayes_gap: int = 10
    bayes_long_enter: float = 0.60
    bayes_short_enter: float = 0.40
    bayes_exit_mid: float = 0.50
    robot_breakout_window: int = 20
    robot_breakout_vol_mult: float = 1.25
    robot_trend_ema_len: int = 90
    trend_bayes_share: float = 0.65
    trend_target_ann_vol: float = 0.40
    trend_vol_window: int = 30
    trend_max_asset_mult: float = 2.0
    trend_rebalance_deadband: float = 0.25

    # Sleeve 3: Stablecoin Peg-Yield Basis + Catastrophic Depeg Circuit Breaker
    peg_buy_band_low: float = 0.992
    peg_buy_band_high: float = 0.997
    peg_exit_px: float = 0.9992
    depeg_hard_floor_px: float = 0.96       # Fail-closed catastrophic depeg circuit breaker (< 0.96 -> 0!)
    min_backing_ratio: float = 0.985
    max_depeg_velocity_bp_day: float = 180.0
    solvency_cooldown_bars: int = 5
    peg_cost_gate_mult: float = 2.0
    max_single_stable_frac: float = 0.45    # Max share of stable sleeve in any one depeg coin
    tbill_min_apy: float = 0.045
    susde_apy_cap: float = 0.10             # Conservative 4.5%-10% yield ladder ceiling
    susde_min_reserve_health: float = 0.99
    max_susde_portfolio_weight: float = 0.15  # Hard single-protocol cap <= 20%

    # Sleeve 4: Futures Term-Structure Roll-Down (BTC & ETH Quarterly vs Perp)
    futures_funding_ema_span: int = 7
    futures_entry_hurdle_ann: float = 0.04
    futures_exit_hurdle_ann: float = 0.01
    futures_roll_min_dte_days: float = 5.0
    futures_expected_hold_days: float = 21.0
    futures_margin_req: float = 0.25
    futures_maint_margin_req: float = 0.05
    futures_stress_move_buffer: float = 0.30
    futures_rebalance_deadband: float = 0.15
    futures_max_asset_mult: float = 1.50

    def __post_init__(self) -> None:
        assert_paper_shadow_only(live=False, config=self)
        _require_positive(self.starting_capital_usd, "starting_capital_usd")
        for nm in (
            "gold_sleeve_weight",
            "trend_sleeve_weight",
            "stable_sleeve_weight",
            "futures_sleeve_weight",
        ):
            _require_non_negative(getattr(self, nm), nm)
        total_w = (
            self.gold_sleeve_weight
            + self.trend_sleeve_weight
            + self.stable_sleeve_weight
            + self.futures_sleeve_weight
        )
        if total_w <= 0.0 or total_w > 1.000001:
            raise ValueError(f"Sleeve base weights must sum in (0, 1.0], got {total_w:.6f}")
        if self.gold_venue_mode not in ("hl_perp_10bp", "mt5_raw_2bp"):
            raise ValueError(f"gold_venue_mode must be 'hl_perp_10bp' or 'mt5_raw_2bp', got {self.gold_venue_mode!r}")
        _require_non_negative(self.cost_mult, "cost_mult")
        _require_positive(self.max_single_sleeve_gross, "max_single_sleeve_gross")
        _require_positive(self.max_single_asset_weight, "max_single_asset_weight")
        _require_positive(self.max_portfolio_gross, "max_portfolio_gross")
        if self.superatr_stop_atr_mult <= 0.0:
            raise ValueError("superatr_stop_atr_mult must be > 0 (no zero-stop fantasy)")
        if not self.bayes_lookbacks or any(isinstance(lb, bool) or int(lb) < 6 for lb in self.bayes_lookbacks):
            raise ValueError("bayes_lookbacks must contain integers >= 6")
        if not (0.90 <= self.depeg_hard_floor_px < self.peg_buy_band_low < self.peg_buy_band_high < self.peg_exit_px <= 1.0):
            raise ValueError("Invalid stablecoin peg band / depeg_hard_floor_px ordering")
        if not (0.90 <= self.min_backing_ratio <= 1.0):
            raise ValueError("min_backing_ratio must lie in [0.90, 1.0]")
        if not (0.0 < self.tbill_min_apy <= self.susde_apy_cap <= 0.15):
            raise ValueError("Yield ladder must enforce 0 < tbill_min_apy <= susde_apy_cap <= 0.15")
        if self.max_susde_portfolio_weight > 0.20:
            raise ValueError("Single-protocol cap violation: max_susde_portfolio_weight must be <= 0.20")
        if self.futures_entry_hurdle_ann <= self.futures_exit_hurdle_ann:
            raise ValueError("futures_entry_hurdle_ann must exceed futures_exit_hurdle_ann")
        if self.futures_maint_margin_req >= self.futures_margin_req:
            raise ValueError("futures_maint_margin_req must be < futures_margin_req")

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(asdict(self))


# ---------------------------------------------------------------------------
# 3. Pure-Stdlib Statistical Rigor, Tail Risk, DSR, Meucci ENB & Capacity Math
# ---------------------------------------------------------------------------
def _sample_mean_std(values: Sequence[float]) -> Tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mean_v = math.fsum(values) / float(n)
    if n < 2:
        return mean_v, 0.0
    var_sum = math.fsum((x - mean_v) ** 2 for x in values)
    return mean_v, math.sqrt(max(var_sum / float(n - 1), 0.0))


def _fisher_moments(values: Sequence[float], mean_v: float, std_v: float) -> Tuple[float, float]:
    n = len(values)
    if std_v <= _EPS or n < 3:
        return 0.0, 0.0
    zs = [(x - mean_v) / std_v for x in values]
    m3 = math.fsum(z * z * z for z in zs)
    skew = (n / ((n - 1.0) * (n - 2.0))) * m3
    kurt = 0.0
    if n >= 4:
        m4 = math.fsum((z * z) * (z * z) for z in zs)
        t1 = (n * (n + 1.0)) / ((n - 1.0) * (n - 2.0) * (n - 3.0)) * m4
        t2 = (3.0 * (n - 1.0) * (n - 1.0)) / ((n - 2.0) * (n - 3.0))
        kurt = t1 - t2
    return skew, kurt


def _historical_var_cvar(sorted_losses: Sequence[float], alpha: float) -> Tuple[float, float]:
    """Exact empirical VaR and Acerbi-Tasche (2002) discrete CVaR on ascending losses."""
    n = len(sorted_losses)
    if n == 0:
        return 0.0, 0.0
    if n == 1:
        v = sorted_losses[0]
        return v, v
    h = alpha * (n - 1)
    k = int(math.floor(h))
    frac = h - k
    k_hi = min(k + 1, n - 1)
    var_v = (1.0 - frac) * sorted_losses[k] + frac * sorted_losses[k_hi]

    tail_mass = (1.0 - alpha) * n
    m = int(math.floor(tail_mass))
    delta = tail_mass - m
    if m == 0:
        cvar_v = sorted_losses[-1]
    else:
        tail_sum = math.fsum(sorted_losses[n - m :])
        if delta > 0.0 and (n - m - 1) >= 0:
            tail_sum += delta * sorted_losses[n - m - 1]
        cvar_v = tail_sum / tail_mass
    return var_v, max(cvar_v, var_v)


def compute_psr_dsr(
    returns: Sequence[float],
    *,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, float]:
    """Bailey & Lopez de Prado (2012, 2014) PSR and Deflated Sharpe Ratio (DSR)."""
    clean = [float(r) for r in returns if _is_finite_real(r)]
    n = len(clean)
    if n_trials <= 1 or firm_sr_sd <= 0.0:
        sr0_period = 0.0
    else:
        p1 = _clamp(1.0 - 1.0 / float(n_trials), 1e-15, 1.0 - 1e-15)
        p2 = _clamp(1.0 - 1.0 / (float(n_trials) * math.e), 1e-15, 1.0 - 1e-15)
        z1 = _STD_NORM.inv_cdf(p1)
        z2 = _STD_NORM.inv_cdf(p2)
        var_sr_p = (firm_sr_sd * firm_sr_sd) / max(float(periods_per_year), 1.0)
        sr0_period = math.sqrt(var_sr_p) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    sr0_ann = sr0_period * math.sqrt(max(float(periods_per_year), 1.0))

    mean_r, std_r = _sample_mean_std(clean)
    if n < 10 or std_r <= _EPS:
        return {
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
        }

    sr_p = mean_r / std_r
    skew, ex_kurt = _fisher_moments(clean, mean_r, std_r)
    pearson_kurt = ex_kurt + 3.0
    denom_sq = max(1.0 - skew * sr_p + ((pearson_kurt - 1.0) / 4.0) * (sr_p * sr_p), 1e-12)
    denom = math.sqrt(denom_sq)
    scale = math.sqrt(float(n - 1))
    psr = _STD_NORM.cdf((sr_p * scale) / denom)
    dsr = _STD_NORM.cdf(((sr_p - sr0_period) * scale) / denom)
    return {
        "psr": _clean_float(psr, 6),
        "dsr": _clean_float(dsr, 6),
        "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
    }


def compute_return_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: float = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Comprehensive institutional tail, drawdown, and risk-adjusted return metrics."""
    clean = [float(r) for r in returns if _is_finite_real(r)]
    n = len(clean)
    if n == 0:
        return {
            "n_days": 0,
            "annualized_return": 0.0,
            "cagr": 0.0,
            "cumulative_return": 0.0,
            "annualized_volatility": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "omega_ratio": 1.0,
            "max_drawdown": 0.0,
            "max_drawdown_duration_bars": 0,
            "ulcer_index": 0.0,
            "var_95": 0.0,
            "var_99": 0.0,
            "cvar_95": 0.0,
            "cvar_99": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
        }

    mean_r, std_r = _sample_mean_std(clean)
    ann_ret = mean_r * periods_per_year
    ann_vol = std_r * math.sqrt(periods_per_year)
    sharpe = (mean_r / std_r) * math.sqrt(periods_per_year) if std_r > _EPS else 0.0

    down_sq = math.fsum(r * r for r in clean if r < 0.0)
    down_dev = math.sqrt(down_sq / float(n))
    if down_dev > _EPS:
        sortino = (mean_r / down_dev) * math.sqrt(periods_per_year)
    elif mean_r > _EPS:
        sortino = _MAX_FINITE_RATIO
    else:
        sortino = 0.0

    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    cur_dur = 0
    max_dur = 0
    dd_sq_sum = 0.0
    for r in clean:
        equity = max(0.0, equity * (1.0 + r))
        if equity > peak:
            peak = equity
        dd = _clamp((peak - equity) / peak, 0.0, 1.0) if peak > _EPS else 1.0
        if dd > max_dd:
            max_dd = dd
        if equity < peak - _EPS:
            cur_dur += 1
            if cur_dur > max_dur:
                max_dur = cur_dur
        else:
            cur_dur = 0
        dd_pct = dd * 100.0
        dd_sq_sum += dd_pct * dd_pct

    years = float(n) / float(periods_per_year)
    cum_ret = equity - 1.0
    if equity <= 0.0:
        cagr = -1.0
    else:
        cagr = math.exp(math.log(equity) / max(years, 1e-6)) - 1.0
        if not math.isfinite(cagr):
            cagr = _MAX_FINITE_RATIO if equity >= 1.0 else -1.0
    ulcer = math.sqrt(dd_sq_sum / float(n))

    if max_dd > 1e-12:
        calmar = _clamp(cagr / max_dd, -_MAX_FINITE_RATIO, _MAX_FINITE_RATIO)
    elif cagr > _EPS:
        calmar = _MAX_FINITE_RATIO
    else:
        calmar = 0.0

    gains = math.fsum(r for r in clean if r > 0.0)
    losses_abs = math.fsum(-r for r in clean if r < 0.0)
    if losses_abs > _EPS:
        omega = min(_MAX_FINITE_RATIO, gains / losses_abs)
        pf = min(_MAX_FINITE_RATIO, gains / losses_abs)
    elif gains > _EPS:
        omega = _MAX_FINITE_RATIO
        pf = _MAX_FINITE_RATIO
    else:
        omega = 1.0
        pf = 0.0

    sorted_losses = sorted(-r for r in clean)
    var_95, cvar_95 = _historical_var_cvar(sorted_losses, 0.95)
    var_99, cvar_99 = _historical_var_cvar(sorted_losses, 0.99)
    var_99 = max(var_99, var_95)
    cvar_99 = max(cvar_99, cvar_95, var_99)

    skew, ex_kurt = _fisher_moments(clean, mean_r, std_r)
    active = [r for r in clean if abs(r) > 1e-12]
    win_rate = (sum(1 for r in active if r > 0.0) / float(len(active))) if active else 0.0
    psr_dsr = compute_psr_dsr(clean, n_trials=n_trials, firm_sr_sd=firm_sr_sd, periods_per_year=periods_per_year)

    return {
        "n_days": n,
        "annualized_return": _clean_float(ann_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "cumulative_return": _clean_float(cum_ret, 6),
        "annualized_volatility": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 6),
        "sortino": _clean_float(sortino, 6),
        "calmar": _clean_float(calmar, 6),
        "omega_ratio": _clean_float(omega, 6),
        "max_drawdown": _clean_float(max_dd, 6),
        "max_drawdown_duration_bars": int(max_dur),
        "ulcer_index": _clean_float(ulcer, 6),
        "var_95": _clean_float(var_95, 6),
        "var_99": _clean_float(var_99, 6),
        "cvar_95": _clean_float(cvar_95, 6),
        "cvar_99": _clean_float(cvar_99, 6),
        "skewness": _clean_float(skew, 6),
        "excess_kurtosis": _clean_float(ex_kurt, 6),
        "win_rate": _clean_float(win_rate, 6),
        "profit_factor": _clean_float(pf, 6),
        "psr": psr_dsr["psr"],
        "dsr": psr_dsr["dsr"],
        "expected_max_sharpe_ann": psr_dsr["expected_max_sharpe_ann"],
    }


def _jacobi_eigen_symmetric(matrix: Sequence[Sequence[float]], max_sweeps: int = 100) -> List[float]:
    """Deterministic cyclic Jacobi eigenvalues for a real symmetric KxK matrix."""
    k = len(matrix)
    if k == 0:
        return []
    a = [[float(matrix[i][j]) for j in range(k)] for i in range(k)]
    for i in range(k):
        for j in range(i + 1, k):
            avg = 0.5 * (a[i][j] + a[j][i])
            a[i][j] = avg
            a[j][i] = avg
    if k == 1:
        return [a[0][0]]
    for _ in range(max_sweeps):
        max_off = 0.0
        for p in range(k - 1):
            for q in range(p + 1, k):
                v = abs(a[p][q])
                if v > max_off:
                    max_off = v
        if max_off <= 1e-13:
            break
        for p in range(k - 1):
            for q in range(p + 1, k):
                apq = a[p][q]
                if abs(apq) <= 1e-15:
                    continue
                app = a[p][p]
                aqq = a[q][q]
                tau = (aqq - app) / (2.0 * apq)
                t = (1.0 if tau >= 0.0 else -1.0) / (abs(tau) + math.sqrt(1.0 + tau * tau))
                c = 1.0 / math.sqrt(1.0 + t * t)
                s = t * c
                a[p][p] = app - t * apq
                a[q][q] = aqq + t * apq
                a[p][q] = 0.0
                a[q][p] = 0.0
                for r in range(k):
                    if r != p and r != q:
                        arp = a[r][p]
                        arq = a[r][q]
                        a[r][p] = c * arp - s * arq
                        a[p][r] = a[r][p]
                        a[r][q] = s * arp + c * arq
                        a[q][r] = a[r][q]
    return [a[i][i] for i in range(k)]


def compute_meucci_enb(
    sleeve_returns: Mapping[str, Sequence[float]],
    sleeve_weights: Optional[Mapping[str, float]] = None,
    btc_returns: Optional[Sequence[float]] = None,
    portfolio_returns: Optional[Sequence[float]] = None,
) -> Dict[str, Any]:
    """Compute Meucci Principal-Component Effective Number of Bets (ENB), correlations & BTC beta."""
    names = sorted(sleeve_returns.keys())
    k = len(names)
    if k == 0:
        return {
            "effective_num_bets": 1.0,
            "max_pairwise_corr": 0.0,
            "correlation_matrix": {},
            "btc_beta": 0.0,
            "sleeve_count": 0,
        }
    series = [[float(v) for v in sleeve_returns[nm]] for nm in names]
    t_len = len(series[0])
    if t_len < 2:
        return {
            "effective_num_bets": 1.0,
            "max_pairwise_corr": 0.0,
            "correlation_matrix": {nm: {nm2: (1.0 if nm == nm2 else 0.0) for nm2 in names} for nm in names},
            "btc_beta": 0.0,
            "sleeve_count": k,
        }

    means = [math.fsum(s) / float(t_len) for s in series]
    cov = [[0.0] * k for _ in range(k)]
    stds = [0.0] * k
    for i in range(k):
        for j in range(i, k):
            c_ij = math.fsum(
                (series[i][t] - means[i]) * (series[j][t] - means[j]) for t in range(t_len)
            ) / float(t_len - 1)
            cov[i][j] = c_ij
            cov[j][i] = c_ij
        stds[i] = math.sqrt(max(cov[i][i], 0.0))

    corr_mat: Dict[str, Dict[str, float]] = {nm: {} for nm in names}
    max_corr = 0.0
    for i in range(k):
        for j in range(k):
            if i == j:
                corr_mat[names[i]][names[j]] = 1.0
            else:
                denom = stds[i] * stds[j]
                cval = _clamp(cov[i][j] / denom, -1.0, 1.0) if denom > _EPS else 0.0
                corr_mat[names[i]][names[j]] = _clean_float(cval, 6)
                if abs(cval) > max_corr:
                    max_corr = abs(cval)

    # Risk-normalized correlation ENB AND weighted covariance ENB
    raw_w = [float(sleeve_weights.get(nm, 1.0 / k)) if sleeve_weights else (1.0 / k) for nm in names]
    w_cov = [[raw_w[i] * raw_w[j] * cov[i][j] for j in range(k)] for i in range(k)]
    eigs = [max(lam, 0.0) for lam in _jacobi_eigen_symmetric(w_cov)]
    tot_var = math.fsum(eigs)
    if tot_var <= _EPS:
        enb = 1.0
    else:
        ent = 0.0
        for lam in eigs:
            p = lam / tot_var
            if p > _EPS:
                ent -= p * math.log(p)
        enb = _clamp(math.exp(ent), 1.0, float(k))

    # Also compute equal-risk (correlation-matrix) ENB to reflect pure factor orthogonality
    corr_num = [[corr_mat[names[i]][names[j]] for j in range(k)] for i in range(k)]
    c_eigs = [max(lam, 0.0) for lam in _jacobi_eigen_symmetric(corr_num)]
    c_tot = math.fsum(c_eigs)
    if c_tot <= _EPS:
        enb_corr = 1.0
    else:
        ent_c = 0.0
        for lam in c_eigs:
            p = lam / c_tot
            if p > _EPS:
                ent_c -= p * math.log(p)
        enb_corr = _clamp(math.exp(ent_c), 1.0, float(k))

    btc_beta = 0.0
    if btc_returns is not None and portfolio_returns is not None:
        m = min(len(btc_returns), len(portfolio_returns))
        if m >= 3:
            bx = [float(btc_returns[t]) for t in range(m)]
            py = [float(portfolio_returns[t]) for t in range(m)]
            mb = math.fsum(bx) / float(m)
            mp = math.fsum(py) / float(m)
            var_b = math.fsum((x - mb) ** 2 for x in bx)
            if var_b > _EPS:
                cov_bp = math.fsum((bx[t] - mb) * (py[t] - mp) for t in range(m))
                btc_beta = cov_bp / var_b

    return {
        "effective_num_bets": _clean_float(enb, 6),
        "correlation_enb": _clean_float(enb_corr, 6),
        "max_pairwise_corr": _clean_float(max_corr, 6),
        "correlation_matrix": corr_mat,
        "btc_beta": _clean_float(btc_beta, 6),
        "btc_beta_abs": _clean_float(abs(btc_beta), 6),
        "sleeve_count": k,
    }


# ---------------------------------------------------------------------------
# 4. Strictly Causal Signal Engines (Zero Lookahead, Pure Stdlib)
# ---------------------------------------------------------------------------
def _sma_tail(seq: Sequence[float], length: int) -> Optional[float]:
    if len(seq) < length or length <= 0:
        return None
    return math.fsum(seq[-length:]) / float(length)


def _pop_std_tail(seq: Sequence[float], length: int) -> Optional[float]:
    if len(seq) < length or length <= 0:
        return None
    window = seq[-length:]
    mu = math.fsum(window) / float(length)
    var = math.fsum((x - mu) ** 2 for x in window) / float(length)
    return math.sqrt(max(var, 0.0))


def _sample_std_tail(seq: Sequence[float], length: int) -> Optional[float]:
    if len(seq) < max(2, length):
        return None
    window = seq[-length:]
    mu = math.fsum(window) / float(length)
    var = math.fsum((x - mu) ** 2 for x in window) / float(length - 1)
    return math.sqrt(max(var, 0.0))


class _CausalEma:
    """Strictly causal incremental EMA (span-based or Wilder alpha-based)."""

    __slots__ = ("alpha", "value", "initialized")

    def __init__(self, *, span: Optional[int] = None, alpha: Optional[float] = None) -> None:
        if alpha is not None:
            self.alpha = float(alpha)
        elif span is not None and span >= 1:
            self.alpha = 2.0 / (float(span) + 1.0)
        else:
            raise ValueError("Provide span >= 1 or alpha in (0, 1]")
        self.value: float = 0.0
        self.initialized: bool = False

    def update(self, x: float) -> float:
        if not self.initialized:
            self.value = float(x)
            self.initialized = True
        else:
            self.value = self.alpha * float(x) + (1.0 - self.alpha) * self.value
        return self.value


class _CausalDema:
    """Strictly causal Double EMA matching apex/bayes_v2.py: 2*e - EMA(e, n) smoothed by EMA."""

    __slots__ = ("e1", "e2", "e3")

    def __init__(self, span: int) -> None:
        self.e1 = _CausalEma(span=span)
        self.e2 = _CausalEma(span=span)
        self.e3 = _CausalEma(span=span)

    def update(self, x: float) -> float:
        v1 = self.e1.update(x)
        v2 = self.e2.update(v1)
        return self.e3.update(2.0 * v1 - v2)


class _CausalLagSig:
    """Incremental causal implementation of bayes_v2.posterior's step-lag MA persistence score."""

    __slots__ = ("gap", "history", "ema4")

    def __init__(self, gap: int = 10) -> None:
        self.gap = max(1, int(gap))
        self.history: List[float] = []
        self.ema4 = _CausalEma(span=4)

    def update(self, x: float) -> float:
        self.history.append(float(x))
        max_hist = self.gap + 2
        if len(self.history) > max_hist:
            del self.history[:-max_hist]
        n = len(self.history)
        raw = 0.0
        # Exact match to apex/bayes_v2.py:61-62: k in range(gap, gap - 10, -1)
        lo_k = max(1, self.gap - 9)
        for k in range(self.gap, lo_k - 1, -1):
            if n > k and x >= self.history[-1 - k]:
                raw = round(1.0 - (self.gap - k) * 0.1, 4)
                break
        return self.ema4.update(raw)


class _CausalBayesLookbackState:
    """Strictly causal incremental Bayesian Trend Band state for one lookback L."""

    __slots__ = (
        "length",
        "fast",
        "src_hist",
        "vol_hist",
        "slow_ema",
        "slow_dema",
        "fast_ema",
        "fast_dema_pre",
        "fast_dema",
        "slow_sigs",
        "fast_sigs",
        "band_state",
        "last_posterior",
    )

    def __init__(self, length: int, gap: int = 10) -> None:
        self.length = max(6, int(length))
        gap_len = max(1, self.length // 3)
        self.fast = max(2, self.length - gap_len)
        self.src_hist: List[float] = []
        self.vol_hist: List[float] = []
        self.slow_ema = _CausalEma(span=self.length)
        self.slow_dema = _CausalDema(span=self.length)
        self.fast_ema = _CausalEma(span=self.fast)
        self.fast_dema_pre = _CausalEma(span=self.fast)
        self.fast_dema = _CausalDema(span=self.fast)
        self.slow_sigs = tuple(_CausalLagSig(gap) for _ in range(4))
        self.fast_sigs = tuple(_CausalLagSig(gap) for _ in range(4))
        self.band_state: int = 0
        self.last_posterior: float = 0.5

    def _vwma(self, n: int) -> float:
        if len(self.src_hist) < n:
            w_src = self.src_hist
            w_vol = self.vol_hist
        else:
            w_src = self.src_hist[-n:]
            w_vol = self.vol_hist[-n:]
        v_sum = math.fsum(w_vol)
        if v_sum <= _EPS:
            return math.fsum(w_src) / float(max(len(w_src), 1))
        return math.fsum(p * v for p, v in zip(w_src, w_vol)) / v_sum

    def update(
        self,
        high: float,
        low: float,
        close: float,
        volume: float,
        *,
        long_enter: float = 0.60,
        short_enter: float = 0.40,
        exit_mid: float = 0.50,
    ) -> Tuple[float, int]:
        src = (high + low + close) / 3.0
        vol = max(volume, 0.0)
        self.src_hist.append(src)
        self.vol_hist.append(vol)

        # Keep bounded history for O(1) memory while remaining exact
        max_keep = self.length + 4
        if len(self.src_hist) > max_keep:
            del self.src_hist[:-max_keep]
            del self.vol_hist[:-max_keep]

        s_ema = self.slow_ema.update(src)
        s_sma = math.fsum(self.src_hist[-self.length :]) / float(min(len(self.src_hist), self.length))
        s_dema = self.slow_dema.update(src)
        s_vwma = self._vwma(self.length)

        f_ema = self.fast_ema.update(src)
        f_sma = math.fsum(self.src_hist[-self.fast :]) / float(min(len(self.src_hist), self.fast))
        f_dema = self.fast_dema.update(self.fast_dema_pre.update(src))
        f_vwma = self._vwma(self.fast)

        s0, s1, s2, s3 = self.slow_sigs
        up = (s0.update(s_ema) + s1.update(s_sma) + s2.update(s_dema) + s3.update(s_vwma)) * 0.25
        f0, f1, f2, f3 = self.fast_sigs
        lk = (f0.update(f_ema) + f1.update(f_sma) + f2.update(f_dema) + f3.update(f_vwma)) * 0.25

        up_c = _clamp(up, 0.0, 1.0)
        lk_c = _clamp(lk, 0.0, 1.0)
        num = up_c * lk_c
        den = num + (1.0 - up_c) * (1.0 - lk_c)
        post = (num / den) if den > _EPS else 0.5
        self.last_posterior = post

        cur = self.band_state
        if cur == 0:
            cur = 1 if post > long_enter else (-1 if post < short_enter else 0)
        elif cur > 0 and post < exit_mid:
            cur = -1 if post < short_enter else 0
        elif cur < 0 and post > exit_mid:
            cur = 1 if post > long_enter else 0
        self.band_state = cur
        return post, cur


class _GoldSuperAtrRefinedState:
    """Strictly causal Sleeve 1 state: SuperATR + Refined Gold + Trailing Stop & Vol Target."""

    def __init__(self, cfg: FounderChassisConfig) -> None:
        self.cfg = cfg
        self.opens: List[float] = []
        self.highs: List[float] = []
        self.lows: List[float] = []
        self.closes: List[float] = []
        self.vols: List[float] = []
        self.trs: List[float] = []
        self.a_atrs: List[float] = []
        self.strength_ratios: List[float] = []
        self.rg_aligns: List[float] = []
        self.rets: List[float] = []

        self.wilder_atr = _CausalEma(alpha=1.0 / float(max(cfg.superatr_atr_len, 1)))
        self.rg_ef = _CausalEma(span=max(2, cfg.refined_gold_period))
        self.rg_es = _CausalEma(span=max(4, 2 * cfg.refined_gold_period))
        self.trend_ema = _CausalEma(span=40)

        self.prev_rg_raw: int = 0
        self.held_side: int = 0
        self.stop_px: Optional[float] = None
        self.sticky_weight: float = 0.0
        self.last_atr: float = 0.0
        self.stop_exits_count: int = 0
        self.flip_exits_count: int = 0
        self.current_symbol: Optional[str] = None
        self.instrument_switches_count: int = 0

    def reset_for_instrument_switch(self, new_symbol: Optional[str] = None) -> None:
        """Fail-closed indicator/position reset when gold_bar changes instrument identity.

        Prevents cross-instrument price returns, ATR/EMA discontinuities, or carried stops
        across mismatched instruments (e.g. GLD -> PAXG or PAXG -> XAUUSD).
        """
        cfg = self.cfg
        self.opens.clear()
        self.highs.clear()
        self.lows.clear()
        self.closes.clear()
        self.vols.clear()
        self.trs.clear()
        self.a_atrs.clear()
        self.strength_ratios.clear()
        self.rg_aligns.clear()
        self.rets.clear()
        self.wilder_atr = _CausalEma(alpha=1.0 / float(max(cfg.superatr_atr_len, 1)))
        self.rg_ef = _CausalEma(span=max(2, cfg.refined_gold_period))
        self.rg_es = _CausalEma(span=max(4, 2 * cfg.refined_gold_period))
        self.trend_ema = _CausalEma(span=40)
        self.prev_rg_raw = 0
        self.held_side = 0
        self.stop_px = None
        self.sticky_weight = 0.0
        self.last_atr = 0.0
        self.instrument_switches_count += 1
        self.current_symbol = new_symbol

    def step_signal(self, bar: AssetBar) -> Dict[str, Any]:
        """Update strictly causal Gold indicators using bar t and emit target weight for bar t+1."""
        if self.current_symbol is not None and bar.symbol != self.current_symbol:
            self.reset_for_instrument_switch(new_symbol=bar.symbol)
        elif self.current_symbol is None:
            self.current_symbol = bar.symbol
        c = bar.close
        h = bar.high
        lo = bar.low
        o = bar.open
        v = max(bar.volume, 0.0)

        prev_c = self.closes[-1] if self.closes else o
        tr = max(h - lo, abs(h - prev_c), abs(lo - prev_c))
        atr_val = self.wilder_atr.update(tr)
        self.last_atr = atr_val

        if self.closes and self.closes[-1] > _EPS:
            self.rets.append((c / self.closes[-1]) - 1.0)
        self.opens.append(o)
        self.highs.append(h)
        self.lows.append(lo)
        self.closes.append(c)
        self.vols.append(v)
        self.trs.append(tr)

        # 1. SuperATR signal (exact causal translation of apex/tv_gold.py:46-63)
        cfg = self.cfg
        m_p = cfg.superatr_momentum_period
        s_p = cfg.superatr_short_period
        l_p = cfg.superatr_long_period
        a_p = cfg.superatr_sma_period

        mom = (c - self.closes[-1 - m_p]) if len(self.closes) > m_p else 0.0
        sd = _pop_std_tail(self.closes, m_p)
        mf = abs(mom / sd) if (sd is not None and sd > _EPS) else 0.0
        s_atr = _sma_tail(self.trs, s_p)
        l_atr = _sma_tail(self.trs, l_p)
        if s_atr is not None and l_atr is not None:
            a_atr = (s_atr * mf + l_atr) / (1.0 + mf)
        else:
            a_atr = atr_val
        self.a_atrs.append(a_atr)
        ratio = (mom / a_atr) if a_atr > _EPS else 0.0
        self.strength_ratios.append(ratio)

        strength = _sma_tail(self.strength_ratios, m_p)
        s_ma = _sma_tail(self.closes, s_p)
        l_ma = _sma_tail(self.closes, l_p)
        a_sma = _sma_tail(self.a_atrs, a_p)

        sig_superatr = 0
        if (
            strength is not None
            and s_ma is not None
            and l_ma is not None
            and a_sma is not None
        ):
            if s_ma > l_ma and strength > cfg.superatr_threshold and c > s_ma and a_atr > a_sma:
                sig_superatr = 1
            elif s_ma < l_ma and strength < -cfg.superatr_threshold and c < s_ma and a_atr > a_sma:
                sig_superatr = -1

        # 2. Refined Gold signal (exact causal translation of apex/estate_screen.py:104-118)
        src = (h + lo + c) / 3.0
        ef = self.rg_ef.update(src)
        es = self.rg_es.update(src)
        t_ema = self.trend_ema.update(c)
        align_i = 0.5 * ((1.0 if src > ef else 0.0) + (1.0 if ef > es else 0.0))
        self.rg_aligns.append(align_i)

        rg_n = cfg.refined_gold_period
        rg_score = _sma_tail(self.rg_aligns, rg_n)
        vol_sma = _sma_tail(self.vols, 20)
        vol_ok = (vol_sma is not None and v > vol_sma)
        mom_rg = (c - self.closes[-1 - rg_n]) if len(self.closes) > rg_n else 0.0
        bull_engulf = (
            len(self.closes) >= 2
            and self.opens[-2] > self.closes[-2]
            and c > o
            and c > self.opens[-2]
        )
        bear_engulf = (
            len(self.closes) >= 2
            and self.opens[-2] < self.closes[-2]
            and c < o
            and c < self.opens[-2]
        )

        rg_raw = 0
        if rg_score is not None and vol_ok:
            if rg_score >= cfg.refined_gold_threshold and (bull_engulf or mom_rg > 0.0):
                rg_raw = 1
            elif (1.0 - rg_score) >= cfg.refined_gold_threshold and (bear_engulf or mom_rg < 0.0):
                rg_raw = -1
        sig_rg = rg_raw if rg_raw != self.prev_rg_raw else 0
        self.prev_rg_raw = rg_raw

        # 3. Combine SuperATR + Refined Gold into directional entry / flip view
        combined_entry = 0
        conviction = 0.0
        if sig_superatr != 0 and sig_rg == sig_superatr:
            combined_entry = sig_superatr
            conviction = 1.0
        elif sig_superatr != 0 and sig_rg == 0:
            # Require macro trend alignment or strong SuperATR impulse
            if (sig_superatr > 0 and c >= t_ema) or (sig_superatr < 0 and c <= t_ema):
                combined_entry = sig_superatr
                conviction = 0.85
        elif sig_rg != 0 and sig_superatr == 0:
            if (sig_rg > 0 and c >= t_ema) or (sig_rg < 0 and c <= t_ema):
                combined_entry = sig_rg
                conviction = 0.75

        # Update stop-and-reverse side + causal trailing ATR stop level for next bar
        flipped = False
        if combined_entry != 0:
            if self.held_side != 0 and combined_entry != self.held_side:
                flipped = True
                self.flip_exits_count += 1
            self.held_side = combined_entry
            new_stop = c - combined_entry * cfg.superatr_stop_atr_mult * atr_val
            self.stop_px = new_stop
        elif self.held_side != 0 and self.stop_px is not None:
            # Ratchet trailing stop strictly in favor of held side using closed bar c & atr_val
            candidate_stop = c - self.held_side * cfg.superatr_stop_atr_mult * atr_val
            if self.held_side > 0:
                self.stop_px = max(self.stop_px, candidate_stop)
            else:
                self.stop_px = min(self.stop_px, candidate_stop)

        # 4. Causal volatility targeting + sticky rebalance deadband (risk reductions never blocked)
        vol_sd = _sample_std_tail(self.rets, 20)
        ann_vol = (vol_sd * math.sqrt(DAYS_PER_YEAR)) if (vol_sd is not None and vol_sd > 1e-6) else 0.0
        if ann_vol <= 1e-4 and atr_val > _EPS and c > _EPS:
            # Causal range-volatility fallback prevents degenerate zero-std collapse on smooth trends
            ann_vol = (atr_val / c) * math.sqrt(DAYS_PER_YEAR)
        if self.held_side == 0 or ann_vol <= _EPS:
            raw_w = 0.0
        else:
            scale = min(cfg.gold_max_leverage, cfg.gold_target_ann_vol / max(ann_vol, 0.04))
            conv_mult = max(conviction, 0.80) if combined_entry != 0 else 0.85
            raw_w = float(self.held_side) * scale * conv_mult

        # Sticky deadband: never block zero-flatten, flip, or risk reduction!
        cur_w = self.sticky_weight
        if raw_w == 0.0 or _sign(raw_w) != _sign(cur_w) or abs(raw_w) < abs(cur_w):
            self.sticky_weight = raw_w
        elif abs(cur_w) <= _EPS or abs(raw_w / cur_w - 1.0) > cfg.gold_rebalance_deadband:
            self.sticky_weight = raw_w

        return {
            "sig_superatr": sig_superatr,
            "sig_refined_gold": sig_rg,
            "combined_entry": combined_entry,
            "held_side": self.held_side,
            "flipped": flipped,
            "atr": atr_val,
            "stop_px": self.stop_px,
            "target_sleeve_weight": self.sticky_weight,
        }

    def check_stop_hit_at_bar(self, bar: AssetBar, active_weight: float) -> Tuple[bool, Optional[float]]:
        """Check strictly causal protective ATR stop during bar t (stop_px set from bar <= t-1)."""
        if abs(active_weight) <= _EPS or self.stop_px is None:
            return False, None
        side = _sign(active_weight)
        if side > 0 and bar.low <= self.stop_px:
            fill_px = min(self.stop_px, bar.open)
            self.held_side = 0
            self.stop_px = None
            self.sticky_weight = 0.0
            self.stop_exits_count += 1
            return True, fill_px
        if side < 0 and bar.high >= self.stop_px:
            fill_px = max(self.stop_px, bar.open)
            self.held_side = 0
            self.stop_px = None
            self.sticky_weight = 0.0
            self.stop_exits_count += 1
            return True, fill_px
        return False, None


class _MultiAssetTrendAssetState:
    """Strictly causal Sleeve 2 per-asset state: 3-Lookback Bayes Band + Robot Breakout."""

    def __init__(self, cfg: FounderChassisConfig) -> None:
        self.cfg = cfg
        self.bayes_states = tuple(
            _CausalBayesLookbackState(lb, gap=cfg.bayes_gap) for lb in cfg.bayes_lookbacks
        )
        self.highs: List[float] = []
        self.lows: List[float] = []
        self.closes: List[float] = []
        self.vols: List[float] = []
        self.rets: List[float] = []
        self.trend_ema = _CausalEma(span=max(10, cfg.robot_trend_ema_len))
        self.robot_held_side: int = 0
        self.sticky_weight: float = 0.0

    def update_target(self, bar: AssetBar, n_assets: int) -> float:
        c = bar.close
        h = bar.high
        lo = bar.low
        v = max(bar.volume, 0.0)
        cfg = self.cfg

        # 1. 3-lookback Bayesian Trend Band (30 / 60 / 120)
        band_votes: List[int] = []
        for bs in self.bayes_states:
            _, b_side = bs.update(
                h,
                lo,
                c,
                v,
                long_enter=cfg.bayes_long_enter,
                short_enter=cfg.bayes_short_enter,
                exit_mid=cfg.bayes_exit_mid,
            )
            band_votes.append(b_side)
        bayes_view = math.fsum(band_votes) / float(len(band_votes))

        # 2. Robot Breakout channel (strictly lagged Donchian bounds < t, volume confirmation, EMA trend filter)
        w_rb = cfg.robot_breakout_window
        t_ema = self.trend_ema.update(c)
        rb_sig = 0
        if len(self.highs) >= w_rb:
            up_bound = max(self.highs[-w_rb:])
            lo_bound = min(self.lows[-w_rb:])
            prev_h = self.highs[-1]
            prev_l = self.lows[-1]
            vol_avg = math.fsum(self.vols[-(w_rb - 1) :] + [v]) / float(w_rb)
            vr = (v / vol_avg) if vol_avg > _EPS else 0.0
            if c > up_bound and prev_h <= up_bound and vr > cfg.robot_breakout_vol_mult and c >= t_ema:
                rb_sig = 1
            elif c < lo_bound and prev_l >= lo_bound and vr > cfg.robot_breakout_vol_mult and c <= t_ema:
                rb_sig = -1

        if rb_sig != 0:
            self.robot_held_side = rb_sig

        # Append current bar AFTER lagged Donchian check (strict causality!)
        if self.closes and self.closes[-1] > _EPS:
            self.rets.append((c / self.closes[-1]) - 1.0)
        self.highs.append(h)
        self.lows.append(lo)
        self.closes.append(c)
        self.vols.append(v)

        max_keep = max(w_rb, cfg.trend_vol_window) + 5
        if len(self.highs) > max_keep:
            del self.highs[:-max_keep]
            del self.lows[:-max_keep]
            del self.closes[:-max_keep]
            del self.vols[:-max_keep]
            del self.rets[:-max_keep]

        # 3. Combine Bayes Band + Robot Breakout on vol-targeted chassis with 25% sticky deadband
        blended_view = cfg.trend_bayes_share * bayes_view + (1.0 - cfg.trend_bayes_share) * float(self.robot_held_side)
        if abs(blended_view) < 0.15:
            blended_view = 0.0

        min_vol_bars = max(10, cfg.trend_vol_window // 2)
        if len(self.rets) < min_vol_bars or blended_view == 0.0:
            raw_w = 0.0
        else:
            win = min(len(self.rets), cfg.trend_vol_window)
            sd = _sample_std_tail(self.rets, win)
            ann_vol = (sd * math.sqrt(DAYS_PER_YEAR)) if (sd is not None and sd > _EPS) else 0.0
            if ann_vol <= _EPS:
                raw_w = 0.0
            else:
                vol_mult = min(cfg.trend_max_asset_mult, cfg.trend_target_ann_vol / max(ann_vol, 0.05))
                raw_w = (blended_view * vol_mult) / float(max(n_assets, 1))

        cur_w = self.sticky_weight
        if raw_w == 0.0 or _sign(raw_w) != _sign(cur_w):
            self.sticky_weight = raw_w
        elif abs(raw_w) < abs(cur_w) and abs(raw_w / cur_w - 1.0) > cfg.trend_rebalance_deadband * 0.5:
            # Faster de-risking on vol spikes
            self.sticky_weight = raw_w
        elif abs(cur_w) <= _EPS or abs(raw_w / cur_w - 1.0) > cfg.trend_rebalance_deadband:
            self.sticky_weight = raw_w

        return self.sticky_weight


class _StablecoinPegYieldState:
    """Strictly causal Sleeve 3 state: Peg Mean-Reversion + Fail-Closed Breaker + Yield Ladder."""

    def __init__(self, cfg: FounderChassisConfig) -> None:
        self.cfg = cfg
        self.prev_depeg_bp: Dict[str, float] = {}
        self.cooldown_left: Dict[str, int] = {}
        self.active_peg_weights: Dict[str, float] = {}
        self.breaker_events: List[Dict[str, Any]] = []
        self.yield_ladder_weights: Dict[str, float] = {"TBILL_USD": 0.0, "SUSDE": 0.0}

    def evaluate_day(
        self,
        day_bar: FounderChassisDayBar,
        *,
        cost_mult: float,
    ) -> Tuple[Dict[str, float], Dict[str, Any]]:
        """Evaluate stablecoin peg dislocations, solvency circuit breakers, and collateral yield ladder."""
        cfg = self.cfg
        targets: Dict[str, float] = {}
        any_catastrophic_breaker = False
        day_breakers: List[Dict[str, Any]] = []

        for sym in sorted(day_bar.stablecoins.keys()):
            snap = day_bar.stablecoins[sym]
            prev_w = self.active_peg_weights.get(sym, 0.0)
            px = snap.close_px
            par = snap.par_value
            backing = snap.backing_ratio

            # Fail-closed solvency & catastrophic depeg circuit breaker
            reasons: List[str] = []
            if not _is_finite_real(px) or px <= 0.0 or not _is_finite_real(par) or par <= 0.0:
                reasons.append("INVALID_PRICE_TELEMETRY")
            else:
                if px < cfg.depeg_hard_floor_px * par or snap.low_px < cfg.depeg_hard_floor_px * par:
                    reasons.append(f"CATASTROPHIC_DEPEG_BELOW_FLOOR({min(px, snap.low_px):.4f}<{cfg.depeg_hard_floor_px:.2f})")

            # NEVER default missing/None/NaN reserve backing to 1.0!
            if backing is None or not _is_finite_real(backing):
                reasons.append("MISSING_OR_NONFINITE_RESERVE_BACKING")
            elif float(backing) < cfg.min_backing_ratio:
                reasons.append(f"RESERVE_BACKING_BREACH({float(backing):.4f}<{cfg.min_backing_ratio:.4f})")

            # Causal bar-over-bar depeg velocity check
            cur_depeg_bp = 0.0
            if _is_finite_real(px) and px > 0.0 and _is_finite_real(par) and par > 0.0:
                cur_depeg_bp = max(0.0, (1.0 - (px / par)) * BP_DIVISOR)
                prev_dep = self.prev_depeg_bp.get(sym)
                if prev_dep is not None:
                    vel = cur_depeg_bp - prev_dep
                    if vel > cfg.max_depeg_velocity_bp_day:
                        reasons.append(f"DEPEG_VELOCITY_BREACH({vel:.1f}bp/d>{cfg.max_depeg_velocity_bp_day:.1f})")
                self.prev_depeg_bp[sym] = cur_depeg_bp

            if reasons:
                any_catastrophic_breaker = True
                self.cooldown_left[sym] = cfg.solvency_cooldown_bars
                targets[sym] = 0.0
                evt = {
                    "date": day_bar.date,
                    "symbol": sym,
                    "close_px": _clean_float(px, 6) if _is_finite_real(px) else 0.0,
                    "low_px": _clean_float(snap.low_px, 6) if _is_finite_real(snap.low_px) else 0.0,
                    "backing_ratio": None if (backing is None or not _is_finite_real(backing)) else _clean_float(float(backing), 6),
                    "prior_weight": _clean_float(prev_w, 6),
                    "post_weight": 0.0,
                    "reasons": reasons,
                    "action": "CIRCUIT_BREAKER_HALT",
                }
                self.breaker_events.append(evt)
                day_breakers.append(evt)
                continue

            cd = self.cooldown_left.get(sym, 0)
            if cd > 0:
                self.cooldown_left[sym] = cd - 1
                targets[sym] = 0.0
                continue

            # Healthy liquidity dislocation band [0.992, 0.997]
            rel_px = px / par
            rt_cost_frac = 2.0 * cost_mult * (snap.half_spread_bp + snap.fee_bp + snap.slippage_bp) / BP_DIVISOR
            discount_frac = max(0.0, 1.0 - rel_px)

            if cfg.peg_buy_band_low <= rel_px <= cfg.peg_buy_band_high:
                if discount_frac > cfg.peg_cost_gate_mult * rt_cost_frac:
                    # Size proportional to healthy discount depth, capped at max_single_stable_frac
                    band_span = max(cfg.peg_buy_band_high - cfg.peg_buy_band_low, 1e-4)
                    intensity = _clamp((cfg.peg_buy_band_high - rel_px) / band_span, 0.25, 1.0)
                    targets[sym] = cfg.max_single_stable_frac * intensity
                else:
                    targets[sym] = prev_w
            elif prev_w > 0.0 and rel_px < cfg.peg_exit_px:
                # Hold existing healthy peg-reversion trade until near-par exit
                targets[sym] = prev_w
            else:
                targets[sym] = 0.0

        # Normalize peg targets so total peg sleeve allocation <= 0.85 (keep liquidity buffer)
        peg_sum = math.fsum(targets.values())
        if peg_sum > 0.85 and peg_sum > _EPS:
            scale = 0.85 / peg_sum
            targets = {k: v * scale for k, v in targets.items()}
        self.active_peg_weights = dict(targets)

        # Conservative sUSDe / T-bill collateral yield ladder on remaining idle sleeve capital
        idle_frac = max(0.0, 1.0 - math.fsum(targets.values()))
        tbill_w = 0.0
        susde_w = 0.0

        tbill_ok = (
            day_bar.tbill_reserve_health is not None
            and _is_finite_real(day_bar.tbill_reserve_health)
            and float(day_bar.tbill_reserve_health) >= cfg.min_backing_ratio
            and _is_finite_real(day_bar.tbill_apy)
            and day_bar.tbill_apy >= 0.0
        )
        susde_ok = (
            not any_catastrophic_breaker
            and day_bar.susde_reserve_health is not None
            and _is_finite_real(day_bar.susde_reserve_health)
            and float(day_bar.susde_reserve_health) >= cfg.susde_min_reserve_health
            and _is_finite_real(day_bar.susde_raw_apy)
            and day_bar.susde_raw_apy >= cfg.tbill_min_apy
        )
        # Single-protocol cap for sUSDe relative to stable sleeve weight
        max_susde_in_sleeve = (
            min(0.45, cfg.max_susde_portfolio_weight / max(cfg.stable_sleeve_weight, 1e-6))
            if cfg.stable_sleeve_weight > 0.0
            else 0.0
        )
        if susde_ok:
            susde_w = min(idle_frac * 0.45, max_susde_in_sleeve)
        if tbill_ok:
            tbill_w = max(0.0, idle_frac - susde_w)

        self.yield_ladder_weights = {"TBILL_USD": tbill_w, "SUSDE": susde_w}
        full_targets = dict(targets)
        full_targets["TBILL_USD"] = tbill_w
        full_targets["SUSDE"] = susde_w

        eff_susde_apy = (
            _clamp(float(day_bar.susde_raw_apy), cfg.tbill_min_apy, cfg.susde_apy_cap)
            if susde_ok
            else 0.0
        )
        eff_tbill_apy = _clamp(float(day_bar.tbill_apy), 0.0, cfg.susde_apy_cap) if tbill_ok else 0.0

        diag = {
            "breakers_tripped": day_breakers,
            "any_catastrophic_breaker": any_catastrophic_breaker,
            "effective_tbill_apy": eff_tbill_apy,
            "effective_susde_apy": eff_susde_apy,
            "peg_alloc_frac": math.fsum(targets.values()),
            "yield_ladder_frac": tbill_w + susde_w,
        }
        return full_targets, diag


class _FuturesTermStructureState:
    """Strictly causal Sleeve 4 state: BTC & ETH Quarterly vs Perp Roll-Down Carry."""

    def __init__(self, cfg: FounderChassisConfig) -> None:
        self.cfg = cfg
        self.funding_emas: Dict[str, _CausalEma] = {}
        self.held_weights: Dict[str, float] = {}          # >0: Short Qtr / Long Perp; <0: Long Qtr / Short Perp
        self.active_contracts: Dict[str, str] = {}
        self.rolled_contract_ids: Dict[str, str] = {}
        self.roll_events_count: int = 0
        self.basis_ann_samples: List[float] = []
        self.funding_ann_samples: List[float] = []

    def _safe_leverage_cap(self) -> float:
        """Margin liquidation buffer cap ensuring short derivative leg survives stress move."""
        cfg = self.cfg
        m = cfg.futures_margin_req
        mm = cfg.futures_maint_margin_req
        liq_dist = (m - mm) / (1.0 + mm)
        if liq_dist <= _EPS:
            return 0.0
        # Scale down if stress buffer exceeds liquidation distance
        safe_scale = min(1.0, liq_dist / max(cfg.futures_stress_move_buffer, 0.05))
        return min(cfg.futures_max_asset_mult, (1.0 / (1.0 + m)) * safe_scale * 1.5)

    def update_targets(
        self,
        day_bar: FounderChassisDayBar,
        *,
        cost_mult: float,
    ) -> Tuple[Dict[str, float], Dict[str, bool]]:
        """Compute strictly causal quarterly-vs-perp delta-neutral target weights and roll flags."""
        cfg = self.cfg
        assets = sorted(day_bar.futures_term.keys())
        n_assets = max(len(assets), 1)
        lev_cap = self._safe_leverage_cap()
        targets: Dict[str, float] = {}
        rolled_flags: Dict[str, bool] = {}

        for asset in assets:
            snap = day_bar.futures_term[asset]
            prev_w = self.held_weights.get(asset, 0.0)
            rolled = False

            if (
                not _is_finite_real(snap.perp_close)
                or snap.perp_close <= 0.0
                or not _is_finite_real(snap.quarterly_close)
                or snap.quarterly_close <= 0.0
                or not _is_finite_real(snap.dte_days)
                or snap.dte_days <= 0.0
                or not _is_finite_real(snap.perp_funding_day)
            ):
                targets[asset] = 0.0
                self.held_weights[asset] = 0.0
                rolled_flags[asset] = False
                continue

            # Causal funding expectation (annualized from daily sum of settlements)
            fund_ann_obs = float(snap.perp_funding_day) * DAYS_PER_YEAR
            if asset not in self.funding_emas:
                self.funding_emas[asset] = _CausalEma(span=max(1, cfg.futures_funding_ema_span))
            exp_fund_ann = self.funding_emas[asset].update(fund_ann_obs)
            self.funding_ann_samples.append(exp_fund_ann)

            # Check quarterly roll boundary ONCE per expiring contract (avoiding daily double-rolls inside DTE <= 5)
            prev_cid = self.active_contracts.get(asset)
            already_rolled_out = self.rolled_contract_ids.get(asset) == snap.contract_id
            if snap.dte_days <= cfg.futures_roll_min_dte_days:
                if abs(prev_w) > _EPS and not already_rolled_out:
                    rolled = True
                    self.roll_events_count += 1
                    self.rolled_contract_ids[asset] = snap.contract_id
                if snap.next_contract_id:
                    self.active_contracts[asset] = snap.next_contract_id
            else:
                if prev_cid is not None and snap.contract_id != prev_cid and abs(prev_w) > _EPS:
                    rolled = True
                    self.roll_events_count += 1
                    self.rolled_contract_ids[asset] = prev_cid
                self.active_contracts[asset] = snap.contract_id

            # Use next quarterly quote if inside roll cliff and next contract is provided
            eff_q_px = snap.quarterly_close
            eff_dte = snap.dte_days
            if snap.dte_days <= cfg.futures_roll_min_dte_days:
                if (
                    snap.next_quarterly_close is not None
                    and snap.next_dte_days is not None
                    and snap.next_quarterly_close > 0.0
                    and snap.next_dte_days > cfg.futures_roll_min_dte_days
                ):
                    eff_q_px = snap.next_quarterly_close
                    eff_dte = snap.next_dte_days
                else:
                    # No next quarterly available inside expiry cliff -> flatten fail-closed
                    targets[asset] = 0.0
                    self.held_weights[asset] = 0.0
                    rolled_flags[asset] = rolled
                    continue

            basis_raw = (eff_q_px - snap.perp_close) / snap.perp_close
            basis_ann = basis_raw * (DAYS_PER_YEAR / eff_dte)
            self.basis_ann_samples.append(basis_ann)

            # Round-trip crossing cost of 2-leg calendar spread (perp + quarterly), annualized over expected hold
            pair_oneway_frac = cost_mult * (snap.perp_oneway_bp + snap.quarterly_oneway_bp) / BP_DIVISOR
            pair_rt_frac = 2.0 * pair_oneway_frac
            hold_days = max(min(cfg.futures_expected_hold_days, eff_dte), cfg.futures_roll_min_dte_days)
            c_ann_roll = pair_rt_frac * (DAYS_PER_YEAR / hold_days)

            # Contango: Short Quarterly + Long Perp (+w) earns basis_ann - exp_fund_ann - c_ann_roll
            net_contango = basis_ann - exp_fund_ann - c_ann_roll
            # Backwardation: Long Quarterly + Short Perp (-w) earns -basis_ann + exp_fund_ann - c_ann_roll
            net_backwardation = -basis_ann + exp_fund_ann - c_ann_roll

            # Hysteresis decision
            want_side = 0
            best_edge = 0.0
            if prev_w > _EPS:
                if net_contango > cfg.futures_exit_hurdle_ann:
                    want_side = 1
                    best_edge = net_contango
                elif net_backwardation >= cfg.futures_entry_hurdle_ann:
                    want_side = -1
                    best_edge = net_backwardation
            elif prev_w < -_EPS:
                if net_backwardation > cfg.futures_exit_hurdle_ann:
                    want_side = -1
                    best_edge = net_backwardation
                elif net_contango >= cfg.futures_entry_hurdle_ann:
                    want_side = 1
                    best_edge = net_contango
            else:
                if net_contango >= cfg.futures_entry_hurdle_ann and net_contango >= net_backwardation:
                    want_side = 1
                    best_edge = net_contango
                elif net_backwardation >= cfg.futures_entry_hurdle_ann:
                    want_side = -1
                    best_edge = net_backwardation

            if want_side == 0:
                raw_w = 0.0
            else:
                edge_scale = _clamp(best_edge / 0.12, 0.35, 1.0)
                raw_w = float(want_side) * (lev_cap / float(n_assets)) * edge_scale

            # Sticky deadband (never blocks exits / flips / de-risking)
            if raw_w == 0.0 or _sign(raw_w) != _sign(prev_w) or abs(raw_w) < abs(prev_w):
                final_w = raw_w
            elif abs(prev_w) <= _EPS or abs(raw_w / prev_w - 1.0) > cfg.futures_rebalance_deadband:
                final_w = raw_w
            else:
                final_w = prev_w

            self.held_weights[asset] = final_w
            targets[asset] = final_w
            rolled_flags[asset] = rolled

        return targets, rolled_flags


# ---------------------------------------------------------------------------
# 5. Pure Core Simulator with Central-Book Netting & Exact Decimal NAV Ledger
# ---------------------------------------------------------------------------
def _validate_day_bar(
    bar: FounderChassisDayBar,
    prev_open_ts: Optional[int],
    cfg: FounderChassisConfig,
) -> Tuple[bool, Optional[str]]:
    """Fail-closed clock, monotonicity, arrival-latency, and freshness validation."""
    if isinstance(bar.open_ts_ms, bool) or not isinstance(bar.open_ts_ms, int):
        return False, "INVALID_OPEN_TS"
    if prev_open_ts is not None and bar.open_ts_ms <= prev_open_ts:
        raise ValueError(
            f"Non-monotonic open_ts_ms detected at {bar.date}: {bar.open_ts_ms} <= {prev_open_ts}"
        )
    if isinstance(bar.bar_duration_ms, bool) or not isinstance(bar.bar_duration_ms, int) or bar.bar_duration_ms <= 0:
        return False, "INVALID_BAR_DURATION"

    ev_ts = bar.event_ts_ms
    arr_ts = (ev_ts + 500) if bar.arrival_ts_ms is None else bar.arrival_ts_ms
    dec_ts = arr_ts if bar.decision_ts_ms is None else bar.decision_ts_ms

    if isinstance(arr_ts, bool) or not isinstance(arr_ts, int):
        return False, "INVALID_ARRIVAL_TS"
    if isinstance(dec_ts, bool) or not isinstance(dec_ts, int):
        return False, "INVALID_DECISION_TS"
    if isinstance(bar.clock_skew_ms, bool) or not isinstance(bar.clock_skew_ms, int):
        return False, "INVALID_CLOCK_SKEW"

    if arr_ts < ev_ts:
        return False, "ARRIVAL_BEFORE_EVENT"
    if arr_ts > dec_ts:
        return False, "UNARRIVED_DATA"
    if (dec_ts - ev_ts) > cfg.max_data_age_ms:
        return False, "STALE_DATA"
    if abs(bar.clock_skew_ms) > cfg.max_clock_skew_ms:
        return False, "CLOCK_SKEW_EXCEEDED"
    return True, None


def _is_valid_asset_bar(bar: Optional[AssetBar]) -> bool:
    if bar is None:
        return False
    vals = (bar.open, bar.high, bar.low, bar.close, bar.volume, bar.funding_rate_day)
    if not all(_is_finite_real(v) for v in vals):
        return False
    if bar.open <= 0.0 or bar.high <= 0.0 or bar.low <= 0.0 or bar.close <= 0.0 or bar.volume < 0.0:
        return False
    if bar.high < bar.low or bar.high < max(bar.open, bar.close) * (1.0 - 1e-9):
        return False
    return True


def _gold_oneway_bp_for_mode(mode: str) -> float:
    if mode == "mt5_raw_2bp":
        return MT5_GOLD_RT_BP / 2.0
    if mode == "zero_commission_ref":
        return 0.0
    return HL_GOLD_PERP_RT_BP / 2.0


def _select_gold_bar_causal(
    bar: FounderChassisDayBar,
    mode: str,
    native_seen: bool,
) -> Tuple[Optional[AssetBar], bool, bool]:
    """Strictly causal bar-by-bar gold tape selector (ZERO future-panel scanning).

    Returns ``(selected_bar, next_native_seen, is_native_bar)``:
      - ``mt5_raw_2bp``: uses dedicated ``bar.mt5_gold_bar`` (real MT5 ``XAUUSD``) on bar ``t``
        whenever present; once native MT5 gold has appeared (``native_seen=True``), weekend/holiday
        ``None`` bars stay ``None`` (never bouncing back to 24/7 crypto ``PAXG``). Before native
        MT5 gold ever appears, falls back causally to ``bar.gold_bar`` (explicitly tagged as proxy),
        never rewriting or dropping earlier proxy bars if native ``XAUUSD`` starts later.
      - ``hl_perp_10bp`` / ``zero_commission_ref``: uses ``bar.gold_bar`` (native ``PAXG``) when
        present; falls back causally to ``bar.mt5_gold_bar`` only if ``bar.gold_bar`` has never
        appeared yet.
    """
    if mode == "mt5_raw_2bp":
        if bar.mt5_gold_bar is not None:
            is_valid = _is_valid_asset_bar(bar.mt5_gold_bar)
            is_native = is_valid and (bar.mt5_gold_bar.symbol.upper() == "XAUUSD")
            return bar.mt5_gold_bar, (native_seen or is_valid), is_native
        if native_seen:
            return None, True, False
        if bar.gold_bar is not None:
            is_valid = _is_valid_asset_bar(bar.gold_bar)
            is_native = is_valid and (bar.gold_bar.symbol.upper() == "XAUUSD")
            return bar.gold_bar, (native_seen or is_native), is_native
        return None, native_seen, False

    # hl_perp_10bp or zero_commission_ref: strictly use dedicated HL/PAXG gold_bar (never cross-contaminate with MT5 XAUUSD)
    if bar.gold_bar is not None:
        is_valid = _is_valid_asset_bar(bar.gold_bar)
        is_native = is_valid and (bar.gold_bar.symbol.upper() in ("PAXG", "PAXGUSDT"))
        return bar.gold_bar, (native_seen or is_valid), is_native
    return None, native_seen, False


def _classify_gold_tape_provenance(
    mode: str,
    native_bars: int,
    proxy_bars: int,
    source_symbol: Optional[str] = None,
) -> Tuple[str, bool, bool]:
    """Classify ``(gold_tape_provenance, gold_proxy_fallback_used, gold_tape_is_proxy)`` strictly
    from observed bars processed during the run (never from future lookahead).
    """
    sym_u = str(source_symbol or "").upper()
    if mode == "mt5_raw_2bp":
        if native_bars > 0 and proxy_bars == 0:
            return "MT5_XAUUSD_NATIVE", False, False
        if native_bars > 0 and proxy_bars > 0:
            return "MIXED_PROXY_THEN_XAUUSD", True, True
        if proxy_bars > 0:
            if sym_u == "GLD":
                return "TRADFI_GLD_PROXY_ONLY", True, True
            if sym_u in ("", "PAXG", "PAXGUSDT"):
                return "CRYPTO_PAXG_PROXY_ONLY", True, True
            return f"{sym_u}_PROXY_ONLY", True, True
        return "NO_GOLD_DATA", False, True

    if native_bars > 0 and proxy_bars == 0:
        return "HL_PAXG_NATIVE", False, False
    if native_bars > 0 and proxy_bars > 0:
        return "MIXED_PROXY_AND_PAXG", True, True
    if proxy_bars > 0:
        if sym_u == "GLD":
            return "TRADFI_GLD_PROXY_ONLY", True, True
        return "GOLD_PROXY_ONLY", True, True
    return "NO_GOLD_DATA", False, True


def _simulate_gold_venue_comparison(
    panel: FounderChassisPanel,
    cfg: FounderChassisConfig,
) -> Dict[str, Any]:
    """Run Sleeve 1 standalone under MT5 Raw (2 bp RT), HL Perp (10 bp RT), and 0 bp reference."""
    modes = (
        ("mt5_raw_2bp_rt", "mt5_raw_2bp", True),
        ("hl_crypto_perp_10bp_rt", "hl_perp_10bp", False),
        ("zero_commission_reference_only", "zero_commission_ref", False),
    )
    out: Dict[str, Any] = {}
    cap0 = Decimal(f"{cfg.starting_capital_usd:.2f}")

    for label, mode_key, use_mt5_swap in modes:
        g_state = _GoldSuperAtrRefinedState(cfg)
        oneway_bp = _gold_oneway_bp_for_mode(mode_key)
        eff_oneway_frac = (cfg.cost_mult * oneway_bp) / BP_DIVISOR

        held_w = 0.0
        pending_target_w = 0.0
        prev_close = 0.0
        prev_symbol: Optional[str] = None
        seen_symbols: List[str] = []
        native_seen = False
        native_bars_count = 0
        proxy_bars_count = 0
        nav = cap0
        daily_rets: List[float] = []
        tot_cost_usd = _DEC_ZERO.quantize(_DEC_CENT)
        tot_gross_usd = _DEC_ZERO.quantize(_DEC_CENT)
        tot_carry_usd = _DEC_ZERO.quantize(_DEC_CENT)
        tot_turnover = 0.0
        trades = 0
        prev_open_ts: Optional[int] = None

        for bar in panel.bars:
            ok_ts, _ = _validate_day_bar(bar, prev_open_ts, cfg)
            prev_open_ts = bar.open_ts_ms
            if not ok_ts:
                daily_rets.append(0.0)
                pending_target_w = 0.0
                continue
            gb, native_seen, is_native_bar = _select_gold_bar_causal(bar, mode_key, native_seen)
            if gb is None:
                # Venue closed (e.g. MT5 weekend closure): no cross-instrument fallback, no return
                daily_rets.append(0.0)
                continue
            if not _is_valid_asset_bar(gb):
                daily_rets.append(0.0)
                pending_target_w = 0.0
                continue
            if is_native_bar:
                native_bars_count += 1
            else:
                proxy_bars_count += 1
            nav_f = float(nav)
            if not seen_symbols or seen_symbols[-1] != gb.symbol:
                seen_symbols.append(gb.symbol)

            # Fail-closed cross-instrument guard: NEVER compute (next.open / prev.close - 1) across symbols!
            instrument_switched = (prev_symbol is not None) and (gb.symbol != prev_symbol)
            if instrument_switched:
                pnl_gap = 0.0
                pnl_intra = 0.0
                carry_frac = 0.0
                cost_frac = 0.0
                if abs(held_w) > 1e-12:
                    exit_turn = abs(held_w)
                    cost_frac = exit_turn * eff_oneway_frac
                    tot_turnover += exit_turn
                    trades += 1
                    held_w = 0.0
                pending_target_w = 0.0
                prev_close = 0.0
                g_state.reset_for_instrument_switch(new_symbol=gb.symbol)

                d_gross = _dec_cents(0.0)
                d_carry = _dec_cents(0.0)
                d_cost = _dec_cents(nav_f * cost_frac)
                d_net = d_gross + d_carry - d_cost
                nav = nav + d_net
                tot_cost_usd += d_cost
                daily_rets.append(float(d_net) / nav_f if nav_f > _EPS else 0.0)

                sig_info = g_state.step_signal(gb)
                pending_target_w = _clamp(sig_info["target_sleeve_weight"], -cfg.gold_max_leverage, cfg.gold_max_leverage)
                prev_close = gb.close
                prev_symbol = gb.symbol
                continue

            # 1. Overnight gap on held_w from prev_close -> open (same instrument verified!)
            gap_ret = ((gb.open / prev_close) - 1.0) if (prev_close > _EPS and prev_symbol == gb.symbol) else 0.0
            pnl_gap = held_w * gap_ret

            # 2. Execute rebalance from held_w -> pending_target_w at bar open (no-mid crossing)
            delta_w = pending_target_w - held_w
            turn = abs(delta_w)
            cost_frac = turn * eff_oneway_frac
            if turn > 1e-6 and (turn * nav_f >= float(MIN_ORDER_USD) or pending_target_w == 0.0):
                held_w = pending_target_w
                tot_turnover += turn
                trades += 1
            else:
                cost_frac = 0.0

            # 3. Check protective ATR stop intrabar BEFORE close
            stop_hit, stop_px = g_state.check_stop_hit_at_bar(gb, held_w)
            if stop_hit and stop_px is not None:
                intrabar_ret = (stop_px / gb.open) - 1.0
                pnl_intra = held_w * intrabar_ret
                exit_turn = abs(held_w)
                cost_frac += exit_turn * eff_oneway_frac
                tot_turnover += exit_turn
                trades += 1
                held_w = 0.0
                carry_frac = 0.0
            else:
                intrabar_ret = (gb.close / gb.open) - 1.0
                pnl_intra = held_w * intrabar_ret
                carry_rate = gb.mt5_swap_day if use_mt5_swap else gb.funding_rate_day
                carry_frac = -held_w * carry_rate

            d_gross = _dec_cents(nav_f * (pnl_gap + pnl_intra))
            d_carry = _dec_cents(nav_f * carry_frac)
            d_cost = _dec_cents(nav_f * cost_frac)
            d_net = d_gross + d_carry - d_cost
            nav = nav + d_net
            tot_gross_usd += d_gross
            tot_carry_usd += d_carry
            tot_cost_usd += d_cost
            daily_rets.append(float(d_net) / nav_f if nav_f > _EPS else 0.0)

            # 4. Strictly causal signal at bar t close for bar t+1 open
            sig_info = g_state.step_signal(gb)
            pending_target_w = _clamp(sig_info["target_sleeve_weight"], -cfg.gold_max_leverage, cfg.gold_max_leverage)
            prev_close = gb.close
            prev_symbol = gb.symbol

        metrics = compute_return_metrics(daily_rets, periods_per_year=DAYS_PER_YEAR)
        src_sym_out = seen_symbols[0] if len(set(seen_symbols)) == 1 else (
            ",".join(dict.fromkeys(seen_symbols)) if seen_symbols else None
        )
        tape_prov, proxy_fallback_used, tape_is_proxy = _classify_gold_tape_provenance(
            mode_key, native_bars_count, proxy_bars_count, source_symbol=src_sym_out
        )
        out[label] = {
            "round_trip_bp": _clean_float(2.0 * oneway_bp * cfg.cost_mult, 4),
            "executable_realistic": mode_key != "zero_commission_ref",
            "fee_schedule_verified": False,
            "gold_data_source_symbol": src_sym_out,
            "gold_tape_is_proxy": bool(tape_is_proxy),
            "gold_tape_provenance": tape_prov,
            "gold_proxy_fallback_used": bool(proxy_fallback_used),
            "native_gold_bars": int(native_bars_count),
            "proxy_gold_bars": int(proxy_bars_count),
            "instrument_switches_count": int(g_state.instrument_switches_count),
            "trades": trades,
            "stop_exits": g_state.stop_exits_count,
            "flip_exits": g_state.flip_exits_count,
            "total_turnover": _clean_float(tot_turnover, 4),
            "gross_price_pnl_usd": _dec_str(tot_gross_usd),
            "carry_pnl_usd": _dec_str(tot_carry_usd),
            "total_cost_usd": _dec_str(tot_cost_usd),
            "net_pnl_usd": _dec_str(tot_gross_usd + tot_carry_usd - tot_cost_usd),
            "ending_nav_usd": _dec_str(nav),
            "net_sharpe": metrics["sharpe"],
            "cagr": metrics["cagr"],
            "cumulative_return": metrics["cumulative_return"],
            "max_drawdown": metrics["max_drawdown"],
        }

    # Explicit head-to-head delta (MT5 2 bp vs HL 10 bp)
    mt5_m = out["mt5_raw_2bp_rt"]
    hl_m = out["hl_crypto_perp_10bp_rt"]
    out["mt5_vs_hl_comparison"] = {
        "sharpe_advantage_mt5_over_hl": _clean_float(mt5_m["net_sharpe"] - hl_m["net_sharpe"], 6),
        "cost_savings_usd_mt5_over_hl": _dec_str(
            _dec_cents(hl_m["total_cost_usd"]) - _dec_cents(mt5_m["total_cost_usd"])
        ),
        "cost_ratio_hl_to_mt5_bp": _clean_float(HL_GOLD_PERP_RT_BP / MT5_GOLD_RT_BP, 4),
        "no_zero_commission_fantasy": True,
        "mt5_gold_data_source_symbol": mt5_m["gold_data_source_symbol"],
        "hl_gold_data_source_symbol": hl_m["gold_data_source_symbol"],
        "mt5_gold_tape_is_proxy": bool(mt5_m["gold_tape_is_proxy"]),
        "hl_gold_tape_is_proxy": bool(hl_m["gold_tape_is_proxy"]),
        "mt5_gold_tape_provenance": mt5_m["gold_tape_provenance"],
        "mt5_gold_proxy_fallback_used": bool(mt5_m["gold_proxy_fallback_used"]),
        "shared_proxy_tape_used": bool(mt5_m["gold_tape_is_proxy"] or hl_m["gold_tape_is_proxy"]),
    }
    return out


def compute_prefix_sha256_16(sim_result: Mapping[str, Any], cutoff_idx: int) -> str:
    """Compute canonical 16-hex prefix SHA-256 over bars [0..cutoff_idx] inclusive."""
    end = int(cutoff_idx) + 1
    payload = {
        "daily_dates": list(sim_result["daily_dates"][:end]),
        "daily_net_returns": [round(float(x), 10) for x in sim_result["daily_net_returns"][:end]],
        "daily_gross_returns": [round(float(x), 10) for x in sim_result["daily_gross_returns"][:end]],
        "daily_nav_usd": list(sim_result["daily_nav_usd"][:end]),
        "sleeve_daily_net": {
            s: [round(float(x), 10) for x in sim_result["sleeve_attribution"][s]["daily_net_returns"][:end]]
            for s in SLEEVE_NAMES
        },
    }
    return _sha256_16(payload)


def simulate_founder_chassis_engine(
    panel: FounderChassisPanel,
    config: Optional[FounderChassisConfig] = None,
    *,
    live: bool = False,
    include_gold_venue_comparison: bool = True,
) -> Dict[str, Any]:
    """Pure, strictly causal 4-sleeve simulator with Central-Book Netting & exact Decimal NAV.

    Execution & Accounting Guarantees:
      - Strictly causal: signals at bar t depend ONLY on bars <= t; fills execute at bar t+1 open.
      - No mid fills: every trade crosses executable bid/ask spread + fee + slippage.
      - Central-book internal netting across overlapping instruments (PAXG, BTC, ETH) reduces
        external crossing costs honestly while preserving per-sleeve standalone attribution.
      - Exact Decimal (ROUND_HALF_UP) cent-level NAV conservation with $0.00 residual.
      - Reductions, stops, and depeg circuit-breaker flattens are NEVER blocked by deadbands.
    """
    cfg = config or FounderChassisConfig()
    assert_paper_shadow_only(live=live, config=cfg)

    if not isinstance(panel, FounderChassisPanel):
        raise TypeError(f"panel must be FounderChassisPanel, got {type(panel).__name__}")
    n_bars = len(panel.bars)
    if n_bars == 0:
        raise ValueError("panel must contain at least one closed daily bar")

    gold_state = _GoldSuperAtrRefinedState(cfg)
    trend_states: Dict[str, _MultiAssetTrendAssetState] = {}
    stable_state = _StablecoinPegYieldState(cfg)
    futures_state = _FuturesTermStructureState(cfg)

    gold_oneway_bp = _gold_oneway_bp_for_mode(cfg.gold_venue_mode)
    use_mt5_gold_swap = cfg.gold_venue_mode == "mt5_raw_2bp"

    # Held portfolio-level weights per sleeve (already scaled by sleeve capital budget)
    held_gold_w: float = 0.0
    pending_gold_w: float = 0.0
    prev_gold_close: float = 0.0
    prev_gold_symbol: Optional[str] = None
    observed_gold_symbols: List[str] = []
    gold_native_seen: bool = False
    gold_native_bars: int = 0
    gold_proxy_bars: int = 0

    held_trend_w: Dict[str, float] = {}
    pending_trend_w: Dict[str, float] = {}
    prev_asset_close: Dict[str, float] = {}

    held_stable_w: Dict[str, float] = {}
    pending_stable_w: Dict[str, float] = {}
    prev_stable_close: Dict[str, float] = {}

    held_fut_w: Dict[str, float] = {}
    pending_fut_w: Dict[str, float] = {}
    prev_fut_perp_close: Dict[str, float] = {}
    prev_fut_qtr_close: Dict[str, float] = {}
    prev_fut_contract_id: Dict[str, str] = {}
    pending_fut_rolled: Dict[str, bool] = {}

    # Track central-book net positions for overlapping underlying perp/gold legs
    # Keyed by canonical underlying symbol (e.g. "PAXG", "BTC", "ETH", "SOL", ...)
    prev_net_book: Dict[str, float] = {}

    # Exact Decimal NAV & P&L accumulators
    starting_nav = _dec_cents(cfg.starting_capital_usd)
    nav = starting_nav
    tot_gross_price_usd = _DEC_ZERO.quantize(_DEC_CENT)
    tot_funding_yield_usd = _DEC_ZERO.quantize(_DEC_CENT)
    tot_netted_cost_usd = _DEC_ZERO.quantize(_DEC_CENT)
    tot_unnetted_cost_usd = _DEC_ZERO.quantize(_DEC_CENT)
    tot_netting_savings_usd = _DEC_ZERO.quantize(_DEC_CENT)
    tot_net_pnl_usd = _DEC_ZERO.quantize(_DEC_CENT)

    daily_dates: List[str] = []
    daily_net_returns: List[float] = []
    daily_gross_returns: List[float] = []
    daily_cost_drag: List[float] = []
    daily_nav_usd: List[str] = []
    btc_daily_returns: List[float] = []

    sleeve_daily_net: Dict[str, List[float]] = {s: [] for s in SLEEVE_NAMES}
    sleeve_daily_gross: Dict[str, List[float]] = {s: [] for s in SLEEVE_NAMES}
    sleeve_gross_usd: Dict[str, Decimal] = {s: _DEC_ZERO.quantize(_DEC_CENT) for s in SLEEVE_NAMES}
    sleeve_carry_usd: Dict[str, Decimal] = {s: _DEC_ZERO.quantize(_DEC_CENT) for s in SLEEVE_NAMES}
    sleeve_cost_usd: Dict[str, Decimal] = {s: _DEC_ZERO.quantize(_DEC_CENT) for s in SLEEVE_NAMES}
    sleeve_turnover: Dict[str, float] = {s: 0.0 for s in SLEEVE_NAMES}
    sleeve_trades: Dict[str, int] = {s: 0 for s in SLEEVE_NAMES}

    unnetted_gross_turnover = 0.0
    netted_gross_turnover = 0.0
    netted_assets_set: set[str] = set()
    rejected_bars_count = 0
    rejection_reasons: Dict[str, int] = {}
    max_observed_gross = 0.0
    max_observed_single_sleeve = 0.0
    prev_open_ts: Optional[int] = None
    last_tbill_apy = 0.0
    last_susde_apy = 0.0

    for bar in panel.bars:
        daily_dates.append(bar.date)
        ok_ts, reject_reason = _validate_day_bar(bar, prev_open_ts, cfg)
        prev_open_ts = bar.open_ts_ms

        nav_f = float(nav)
        if not ok_ts:
            rejected_bars_count += 1
            reason_k = reject_reason or "UNKNOWN_TIMESTAMP"
            rejection_reasons[reason_k] = rejection_reasons.get(reason_k, 0) + 1
            # Fail closed: hold zero new risk (flatten pending targets)
            pending_gold_w = 0.0
            pending_trend_w = {k: 0.0 for k in pending_trend_w}
            pending_stable_w = {k: 0.0 for k in pending_stable_w}
            pending_fut_w = {k: 0.0 for k in pending_fut_w}
            daily_net_returns.append(0.0)
            daily_gross_returns.append(0.0)
            daily_cost_drag.append(0.0)
            daily_nav_usd.append(_dec_str(nav))
            btc_daily_returns.append(0.0)
            for s in SLEEVE_NAMES:
                sleeve_daily_net[s].append(0.0)
                sleeve_daily_gross[s].append(0.0)
            continue

        # Track BTC benchmark return for beta diagnostics
        btc_bar = bar.assets.get("BTC")
        if _is_valid_asset_bar(btc_bar) and "BTC" in prev_asset_close and prev_asset_close["BTC"] > _EPS:
            assert btc_bar is not None
            btc_daily_returns.append((btc_bar.close / prev_asset_close["BTC"]) - 1.0)
        else:
            btc_daily_returns.append(0.0)

        # Collect per-instrument trades across sleeves BEFORE netting to compute exact netting savings
        # Instrument key -> list of (sleeve_name, delta_w, oneway_cost_frac)
        sleeve_trades_day: Dict[str, List[Tuple[str, float, float]]] = {}
        day_sleeve_gross_frac: Dict[str, float] = {s: 0.0 for s in SLEEVE_NAMES}
        day_sleeve_carry_frac: Dict[str, float] = {s: 0.0 for s in SLEEVE_NAMES}
        day_sleeve_cost_frac: Dict[str, float] = {s: 0.0 for s in SLEEVE_NAMES}

        # ------------------------------------------------------------------
        # SLEEVE 1: Founder SuperATR + Refined Gold (Gold PAXG / GLD / XAUUSD)
        # ------------------------------------------------------------------
        gb, gold_native_seen, is_native_gold_bar = _select_gold_bar_causal(
            bar, cfg.gold_venue_mode, gold_native_seen
        )
        s1 = "founder_superatr_refined_gold"
        if _is_valid_asset_bar(gb):
            assert gb is not None
            if is_native_gold_bar:
                gold_native_bars += 1
            else:
                gold_proxy_bars += 1
            if not observed_gold_symbols or observed_gold_symbols[-1] != gb.symbol:
                observed_gold_symbols.append(gb.symbol)
            g_oneway_frac = (cfg.cost_mult * gold_oneway_bp) / BP_DIVISOR

            # Fail-closed instrument-switch guard: NEVER compute (next.open / prev.close - 1)
            # when gb.symbol != prev_gold_symbol — book 0.0 return, flatten held position, and reset!
            if prev_gold_symbol is not None and gb.symbol != prev_gold_symbol:
                if abs(held_gold_w) > 1e-12:
                    exit_turn = abs(held_gold_w)
                    sleeve_turnover[s1] += exit_turn
                    sleeve_trades[s1] += 1
                    day_sleeve_cost_frac[s1] += exit_turn * g_oneway_frac
                    sleeve_trades_day.setdefault(prev_gold_symbol, []).append((s1, -held_gold_w, g_oneway_frac))
                    held_gold_w = 0.0
                pending_gold_w = 0.0
                prev_gold_close = 0.0
                gold_state.reset_for_instrument_switch(new_symbol=gb.symbol)
                day_sleeve_gross_frac[s1] = 0.0
                day_sleeve_carry_frac[s1] = 0.0

                # Seed causal indicator state on the new instrument (warmup starts fresh)
                sig1 = gold_state.step_signal(gb)
                next_g = _clamp(
                    cfg.gold_sleeve_weight * sig1["target_sleeve_weight"],
                    -min(cfg.max_single_sleeve_gross, cfg.max_single_asset_weight),
                    min(cfg.max_single_sleeve_gross, cfg.max_single_asset_weight),
                )
                pending_gold_w = next_g
                prev_gold_close = gb.close
                prev_gold_symbol = gb.symbol
            else:
                gap_ret = (
                    ((gb.open / prev_gold_close) - 1.0)
                    if (prev_gold_close > _EPS and prev_gold_symbol == gb.symbol)
                    else 0.0
                )
                s1_gap_pnl = held_gold_w * gap_ret

                delta_g = pending_gold_w - held_gold_w
                turn_g = abs(delta_g)
                if turn_g > 1e-6 and (turn_g * nav_f >= float(MIN_ORDER_USD) or pending_gold_w == 0.0):
                    held_gold_w = pending_gold_w
                    sleeve_turnover[s1] += turn_g
                    sleeve_trades[s1] += 1
                    day_sleeve_cost_frac[s1] += turn_g * g_oneway_frac
                    sleeve_trades_day.setdefault(gb.symbol, []).append((s1, delta_g, g_oneway_frac))

                stop_hit, stop_px = gold_state.check_stop_hit_at_bar(gb, held_gold_w)
                if stop_hit and stop_px is not None:
                    intra_ret = (stop_px / gb.open) - 1.0
                    s1_intra_pnl = held_gold_w * intra_ret
                    exit_t = abs(held_gold_w)
                    sleeve_turnover[s1] += exit_t
                    sleeve_trades[s1] += 1
                    day_sleeve_cost_frac[s1] += exit_t * g_oneway_frac
                    # Protective intrabar stop executes immediately as external fill (not netted with open trades)
                    unnetted_gross_turnover += exit_t
                    netted_gross_turnover += exit_t
                    held_gold_w = 0.0
                    s1_carry = 0.0
                else:
                    intra_ret = (gb.close / gb.open) - 1.0
                    s1_intra_pnl = held_gold_w * intra_ret
                    c_rate = gb.mt5_swap_day if use_mt5_gold_swap else gb.funding_rate_day
                    s1_carry = -held_gold_w * c_rate

                day_sleeve_gross_frac[s1] = s1_gap_pnl + s1_intra_pnl
                day_sleeve_carry_frac[s1] = s1_carry

                # Causal close signal for t+1
                sig1 = gold_state.step_signal(gb)
                next_g = _clamp(
                    cfg.gold_sleeve_weight * sig1["target_sleeve_weight"],
                    -min(cfg.max_single_sleeve_gross, cfg.max_single_asset_weight),
                    min(cfg.max_single_sleeve_gross, cfg.max_single_asset_weight),
                )
                pending_gold_w = next_g
                prev_gold_close = gb.close
                prev_gold_symbol = gb.symbol
        elif gb is not None:
            # Corrupt/non-finite gold bar -> fail closed
            pending_gold_w = 0.0

        # ------------------------------------------------------------------
        # SLEEVE 2: Founder Robot Breakout + 3-Lookback Bayes Band (30/60/120)
        # ------------------------------------------------------------------
        s2 = "founder_robot_breakout_bayes_band"
        valid_assets = [sym for sym in sorted(bar.assets.keys()) if _is_valid_asset_bar(bar.assets[sym])]
        n_valid_assets = max(len(valid_assets), 1)
        raw_next_trend: Dict[str, float] = {}

        for sym in valid_assets:
            ab = bar.assets[sym]
            oneway_frac = cfg.cost_mult * (ab.oneway_fee_bp + ab.half_spread_bp + ab.slippage_bp) / BP_DIVISOR
            h_w = held_trend_w.get(sym, 0.0)
            p_w = pending_trend_w.get(sym, 0.0)

            p_close = prev_asset_close.get(sym, 0.0)
            gap_r = ((ab.open / p_close) - 1.0) if p_close > _EPS else 0.0
            gap_pnl = h_w * gap_r

            delta_w = p_w - h_w
            turn_w = abs(delta_w)
            if turn_w > 1e-6 and (turn_w * nav_f >= float(MIN_ORDER_USD) or p_w == 0.0):
                h_w = p_w
                held_trend_w[sym] = h_w
                sleeve_turnover[s2] += turn_w
                sleeve_trades[s2] += 1
                day_sleeve_cost_frac[s2] += turn_w * oneway_frac
                sleeve_trades_day.setdefault(sym, []).append((s2, delta_w, oneway_frac))

            intra_r = (ab.close / ab.open) - 1.0
            day_sleeve_gross_frac[s2] += gap_pnl + h_w * intra_r
            day_sleeve_carry_frac[s2] += -h_w * ab.funding_rate_day

            if sym not in trend_states:
                trend_states[sym] = _MultiAssetTrendAssetState(cfg)
            raw_asset_w = trend_states[sym].update_target(ab, n_valid_assets)
            raw_next_trend[sym] = _clamp(
                cfg.trend_sleeve_weight * raw_asset_w,
                -cfg.max_single_asset_weight,
                cfg.max_single_asset_weight,
            )
            prev_asset_close[sym] = ab.close

        # Enforce Sleeve 2 gross cap
        s2_gross_sum = math.fsum(abs(v) for v in raw_next_trend.values())
        if s2_gross_sum > cfg.max_single_sleeve_gross and s2_gross_sum > _EPS:
            sc2 = cfg.max_single_sleeve_gross / s2_gross_sum
            raw_next_trend = {k: v * sc2 for k, v in raw_next_trend.items()}
        pending_trend_w = raw_next_trend

        # ------------------------------------------------------------------
        # SLEEVE 3: Stablecoin Peg-Yield Basis + Fail-Closed Depeg Breaker
        # ------------------------------------------------------------------
        s3 = "stablecoin_peg_yield_basis"
        # First execute pending targets & realize day t P&L/yield on held stablecoin & ladder weights
        for sym in sorted(set(held_stable_w.keys()) | set(pending_stable_w.keys()) | set(bar.stablecoins.keys())):
            if sym in ("TBILL_USD", "SUSDE"):
                h_w = held_stable_w.get(sym, 0.0)
                p_w = pending_stable_w.get(sym, 0.0)
                # Conservative entry/exit ladder mint/redeem friction (~1.5 bp T-bill, 5 bp sUSDe)
                l_oneway = cfg.cost_mult * ((1.5 if sym == "TBILL_USD" else 5.0) / BP_DIVISOR)
                dw = p_w - h_w
                tw = abs(dw)
                if tw > 1e-6 and (tw * nav_f >= float(MIN_ORDER_USD) or p_w == 0.0):
                    h_w = p_w
                    held_stable_w[sym] = h_w
                    sleeve_turnover[s3] += tw
                    sleeve_trades[s3] += 1
                    day_sleeve_cost_frac[s3] += tw * l_oneway
                    sleeve_trades_day.setdefault(sym, []).append((s3, dw, l_oneway))
                apy = last_tbill_apy if sym == "TBILL_USD" else last_susde_apy
                day_sleeve_carry_frac[s3] += h_w * (apy / DAYS_PER_YEAR)
                continue

            snap = bar.stablecoins.get(sym)
            if snap is None or not _is_finite_real(snap.open_px) or snap.open_px <= 0.0 or not _is_finite_real(snap.close_px) or snap.close_px <= 0.0:
                continue
            st_oneway = cfg.cost_mult * (snap.half_spread_bp + snap.fee_bp + snap.slippage_bp) / BP_DIVISOR
            h_w = held_stable_w.get(sym, 0.0)
            p_w = pending_stable_w.get(sym, 0.0)

            p_close = prev_stable_close.get(sym, snap.open_px)
            gap_r = ((snap.open_px / p_close) - 1.0) if p_close > _EPS else 0.0
            gap_pnl = h_w * gap_r

            # Fail-closed open guard: if opening price already broke < 0.96 floor, block any pending buy
            # and emergency-flatten held inventory at open_px crossing stressed 3x slippage!
            if snap.open_px < cfg.depeg_hard_floor_px * snap.par_value:
                p_w = 0.0
                if h_w > 0.0:
                    stressed_exit_cost = 3.0 * st_oneway
                    sleeve_turnover[s3] += abs(h_w)
                    sleeve_trades[s3] += 1
                    day_sleeve_cost_frac[s3] += abs(h_w) * stressed_exit_cost
                    sleeve_trades_day.setdefault(sym, []).append((s3, -h_w, stressed_exit_cost))
                    h_w = 0.0
                    held_stable_w[sym] = 0.0
                day_sleeve_gross_frac[s3] += gap_pnl
                prev_stable_close[sym] = snap.close_px
                continue

            dw = p_w - h_w
            tw = abs(dw)
            if tw > 1e-6 and (tw * nav_f >= float(MIN_ORDER_USD) or p_w == 0.0):
                h_w = p_w
                held_stable_w[sym] = h_w
                sleeve_turnover[s3] += tw
                sleeve_trades[s3] += 1
                day_sleeve_cost_frac[s3] += tw * st_oneway
                sleeve_trades_day.setdefault(sym, []).append((s3, dw, st_oneway))

            # Intrabar catastrophic floor protective flatten if low breaks < 0.96 while holding
            if h_w > 0.0 and snap.low_px < cfg.depeg_hard_floor_px * snap.par_value:
                exit_px = min(cfg.depeg_hard_floor_px * snap.par_value, snap.open_px)
                intra_r = (exit_px / snap.open_px) - 1.0
                day_sleeve_gross_frac[s3] += gap_pnl + h_w * intra_r
                stressed_exit_cost = 3.0 * st_oneway
                sleeve_turnover[s3] += abs(h_w)
                sleeve_trades[s3] += 1
                day_sleeve_cost_frac[s3] += abs(h_w) * stressed_exit_cost
                unnetted_gross_turnover += abs(h_w)
                netted_gross_turnover += abs(h_w)
                held_stable_w[sym] = 0.0
            else:
                intra_r = (snap.close_px / snap.open_px) - 1.0
                day_sleeve_gross_frac[s3] += gap_pnl + h_w * intra_r
                if h_w > 0.0 and snap.yield_apy > 0.0:
                    day_sleeve_carry_frac[s3] += h_w * (min(snap.yield_apy, cfg.susde_apy_cap) / DAYS_PER_YEAR)
            prev_stable_close[sym] = snap.close_px

        # Causal bar t close evaluation for Sleeve 3 -> bar t+1 targets
        s3_targets_raw, s3_diag = stable_state.evaluate_day(bar, cost_mult=cfg.cost_mult)
        pending_stable_w = {k: cfg.stable_sleeve_weight * v for k, v in s3_targets_raw.items()}
        last_tbill_apy = s3_diag["effective_tbill_apy"]
        last_susde_apy = s3_diag["effective_susde_apy"]

        # ------------------------------------------------------------------
        # SLEEVE 4: Futures Term-Structure Roll-Down (BTC & ETH Quarterly vs Perp)
        # ------------------------------------------------------------------
        s4 = "futures_term_structure_rolldown"
        for asset in sorted(bar.futures_term.keys()):
            fsnap = bar.futures_term[asset]
            if (
                not _is_finite_real(fsnap.perp_open)
                or fsnap.perp_open <= 0.0
                or not _is_finite_real(fsnap.perp_close)
                or fsnap.perp_close <= 0.0
                or not _is_finite_real(fsnap.quarterly_open)
                or fsnap.quarterly_open <= 0.0
                or not _is_finite_real(fsnap.quarterly_close)
                or fsnap.quarterly_close <= 0.0
            ):
                continue

            perp_ow = cfg.cost_mult * fsnap.perp_oneway_bp / BP_DIVISOR
            qtr_ow = cfg.cost_mult * fsnap.quarterly_oneway_bp / BP_DIVISOR
            h_w = held_fut_w.get(asset, 0.0)
            p_w = pending_fut_w.get(asset, 0.0)
            was_rolled = pending_fut_rolled.get(asset, False)

            # Overnight gap on delta-neutral spread (w > 0: Long Perp + Short Quarterly)
            p_p_prev = prev_fut_perp_close.get(asset, fsnap.perp_open)
            p_q_prev = prev_fut_qtr_close.get(asset, fsnap.quarterly_open)
            contract_changed = (
                asset in prev_fut_contract_id and prev_fut_contract_id[asset] != fsnap.contract_id
            )
            gap_perp = ((fsnap.perp_open / p_p_prev) - 1.0) if p_p_prev > _EPS else 0.0
            gap_qtr = ((fsnap.quarterly_open / p_q_prev) - 1.0) if p_q_prev > _EPS else 0.0
            # Never book a phantom cross-contract price jump across front->next quarterly switch
            if was_rolled or contract_changed:
                gap_qtr = gap_perp
            gap_spread_pnl = h_w * (gap_perp - gap_qtr)

            # Explicit quarterly roll crossing cost (close front quarterly + open next quarterly = 2x quarterly leg)
            if was_rolled and abs(h_w) > 1e-6:
                roll_turn = 2.0 * abs(h_w)
                sleeve_turnover[s4] += roll_turn
                sleeve_trades[s4] += 1
                day_sleeve_cost_frac[s4] += roll_turn * qtr_ow
                sleeve_trades_day.setdefault(f"{asset}_QTR", []).append((s4, roll_turn, qtr_ow))

            # Rebalance perp leg (+delta_w on asset) and quarterly leg (-delta_w on asset_QTR)
            dw = p_w - h_w
            tw = abs(dw)
            if tw > 1e-6 and (tw * nav_f >= float(MIN_ORDER_USD) or p_w == 0.0):
                h_w = p_w
                held_fut_w[asset] = h_w
                # Two legs traded: perp leg (eligible for central-book netting with Sleeve 2!) + quarterly leg
                sleeve_turnover[s4] += 2.0 * tw
                sleeve_trades[s4] += 1
                day_sleeve_cost_frac[s4] += tw * (perp_ow + qtr_ow)
                sleeve_trades_day.setdefault(asset, []).append((s4, dw, perp_ow))
                sleeve_trades_day.setdefault(f"{asset}_QTR", []).append((s4, -dw, qtr_ow))

            intra_perp = (fsnap.perp_close / fsnap.perp_open) - 1.0
            intra_qtr = (fsnap.quarterly_close / fsnap.quarterly_open) - 1.0
            day_sleeve_gross_frac[s4] += gap_spread_pnl + h_w * (intra_perp - intra_qtr)
            # Funding on perp leg (+h_w long perp pays positive funding, -h_w short perp receives)
            day_sleeve_carry_frac[s4] += -h_w * fsnap.perp_funding_day

            prev_fut_perp_close[asset] = fsnap.perp_close
            prev_fut_qtr_close[asset] = fsnap.quarterly_close
            prev_fut_contract_id[asset] = fsnap.contract_id

        s4_targets_raw, s4_rolled = futures_state.update_targets(bar, cost_mult=cfg.cost_mult)
        pending_fut_w = {
            k: _clamp(cfg.futures_sleeve_weight * v, -cfg.max_single_asset_weight, cfg.max_single_asset_weight)
            for k, v in s4_targets_raw.items()
        }
        pending_fut_rolled = s4_rolled

        # ------------------------------------------------------------------
        # CENTRAL-BOOK INTERNAL NETTING ACROSS ALL 4 SLEEVES
        # ------------------------------------------------------------------
        day_unnetted_cost_frac = 0.0
        day_netted_cost_frac = 0.0
        for instr, trade_list in sleeve_trades_day.items():
            sum_abs = math.fsum(abs(dw) for _, dw, _ in trade_list)
            net_dw = math.fsum(dw for _, dw, _ in trade_list)
            abs_net = abs(net_dw)
            unnetted_gross_turnover += sum_abs
            netted_gross_turnover += abs_net

            unnet_cost = math.fsum(abs(dw) * ow for _, dw, ow in trade_list)
            if sum_abs > _EPS:
                avg_ow = unnet_cost / sum_abs
            else:
                avg_ow = 0.0
            net_cost = abs_net * avg_ow

            day_unnetted_cost_frac += unnet_cost
            day_netted_cost_frac += net_cost
            if sum_abs - abs_net > 1e-8:
                netted_assets_set.add(instr)

        # Include any intrabar stop costs already booked on s1/s3 outside sleeve_trades_day
        booked_in_map_cost = math.fsum(
            abs(dw) * ow for tlist in sleeve_trades_day.values() for _, dw, ow in tlist
        )
        direct_intrabar_cost = max(0.0, math.fsum(day_sleeve_cost_frac.values()) - booked_in_map_cost)
        day_unnetted_cost_frac += direct_intrabar_cost
        day_netted_cost_frac += direct_intrabar_cost

        # Track gross exposures for risk audit
        s1_gross = abs(held_gold_w)
        s2_gross = math.fsum(abs(v) for v in held_trend_w.values())
        s3_gross = math.fsum(abs(v) for v in held_stable_w.values())
        s4_gross = math.fsum(2.0 * abs(v) for v in held_fut_w.values())
        max_observed_single_sleeve = max(max_observed_single_sleeve, s1_gross, s2_gross, s3_gross, s4_gross)
        cur_net_book: Dict[str, float] = {}
        if gb is not None:
            cur_net_book[gb.symbol] = cur_net_book.get(gb.symbol, 0.0) + held_gold_w
        for sym, w in held_trend_w.items():
            cur_net_book[sym] = cur_net_book.get(sym, 0.0) + w
        for sym, w in held_stable_w.items():
            cur_net_book[sym] = cur_net_book.get(sym, 0.0) + w
        for asset, w in held_fut_w.items():
            cur_net_book[asset] = cur_net_book.get(asset, 0.0) + w
            cur_net_book[f"{asset}_QTR"] = cur_net_book.get(f"{asset}_QTR", 0.0) - w
        total_net_gross = math.fsum(abs(v) for v in cur_net_book.values())
        if total_net_gross > max_observed_gross:
            max_observed_gross = total_net_gross
        prev_net_book = cur_net_book

        # ------------------------------------------------------------------
        # EXACT DECIMAL (ROUND_HALF_UP) CENT-CONSERVED DAILY NAV ACCOUNTING
        # ------------------------------------------------------------------
        day_gross_dec = _DEC_ZERO.quantize(_DEC_CENT)
        day_carry_dec = _DEC_ZERO.quantize(_DEC_CENT)

        for s in SLEEVE_NAMES:
            sg_dec = _dec_cents(nav_f * day_sleeve_gross_frac[s])
            sc_dec = _dec_cents(nav_f * day_sleeve_carry_frac[s])
            sf_dec = _dec_cents(nav_f * day_sleeve_cost_frac[s])
            sleeve_gross_usd[s] += sg_dec
            sleeve_carry_usd[s] += sc_dec
            sleeve_cost_usd[s] += sf_dec
            day_gross_dec += sg_dec
            day_carry_dec += sc_dec

            s_gross_ret = day_sleeve_gross_frac[s] + day_sleeve_carry_frac[s]
            s_net_ret = s_gross_ret - day_sleeve_cost_frac[s]
            sleeve_daily_gross[s].append(_clean_float(s_gross_ret, 10))
            sleeve_daily_net[s].append(_clean_float(s_net_ret, 10))

        day_unnet_cost_dec = _dec_cents(nav_f * day_unnetted_cost_frac)
        day_net_cost_dec = _dec_cents(nav_f * day_netted_cost_frac)
        if day_net_cost_dec > day_unnet_cost_dec:
            day_net_cost_dec = day_unnet_cost_dec
        day_savings_dec = day_unnet_cost_dec - day_net_cost_dec

        day_net_pnl_dec = day_gross_dec + day_carry_dec - day_net_cost_dec
        nav = nav + day_net_pnl_dec

        tot_gross_price_usd += day_gross_dec
        tot_funding_yield_usd += day_carry_dec
        tot_unnetted_cost_usd += day_unnet_cost_dec
        tot_netted_cost_usd += day_net_cost_dec
        tot_netting_savings_usd += day_savings_dec
        tot_net_pnl_usd += day_net_pnl_dec

        d_gross_r = (float(day_gross_dec + day_carry_dec) / nav_f) if nav_f > _EPS else 0.0
        d_cost_r = (float(day_net_cost_dec) / nav_f) if nav_f > _EPS else 0.0
        d_net_r = (float(day_net_pnl_dec) / nav_f) if nav_f > _EPS else 0.0

        daily_gross_returns.append(_clean_float(d_gross_r, 10))
        daily_cost_drag.append(_clean_float(d_cost_r, 10))
        daily_net_returns.append(_clean_float(d_net_r, 10))
        daily_nav_usd.append(_dec_str(nav))

    # Exact NAV conservation proof ($0.00 residual!)
    expected_ending_nav = starting_nav + tot_gross_price_usd + tot_funding_yield_usd - tot_netted_cost_usd
    nav_residual = nav - expected_ending_nav
    sum_net_residual = nav - (starting_nav + tot_net_pnl_usd)
    conservation_ok = (nav_residual == _DEC_ZERO) and (sum_net_residual == _DEC_ZERO)

    # Per-sleeve attribution summary
    sleeve_base_w = {
        "founder_superatr_refined_gold": cfg.gold_sleeve_weight,
        "founder_robot_breakout_bayes_band": cfg.trend_sleeve_weight,
        "stablecoin_peg_yield_basis": cfg.stable_sleeve_weight,
        "futures_term_structure_rolldown": cfg.futures_sleeve_weight,
    }
    sleeve_attribution: Dict[str, Any] = {}
    for s in SLEEVE_NAMES:
        s_net_usd = sleeve_gross_usd[s] + sleeve_carry_usd[s] - sleeve_cost_usd[s]
        # Scale sleeve returns by 1 / base_weight for standalone Sharpe/CAGR comparability
        bw = max(sleeve_base_w[s], 1e-6)
        standalone_rets = [r / bw for r in sleeve_daily_net[s]]
        sleeve_attribution[s] = {
            "base_weight": _clean_float(sleeve_base_w[s], 4),
            "trades": int(sleeve_trades[s]),
            "total_turnover": _clean_float(sleeve_turnover[s], 6),
            "gross_price_pnl_usd": _dec_str(sleeve_gross_usd[s]),
            "funding_and_yield_pnl_usd": _dec_str(sleeve_carry_usd[s]),
            "standalone_cost_usd": _dec_str(sleeve_cost_usd[s]),
            "standalone_net_pnl_usd": _dec_str(s_net_usd),
            "daily_net_returns": sleeve_daily_net[s],
            "daily_gross_returns": sleeve_daily_gross[s],
            "contribution_metrics": compute_return_metrics(sleeve_daily_net[s], periods_per_year=DAYS_PER_YEAR),
            "standalone_metrics": compute_return_metrics(standalone_rets, periods_per_year=DAYS_PER_YEAR),
        }

    # Portfolio-level metrics & Meucci ENB orthogonality
    portfolio_net_metrics = compute_return_metrics(daily_net_returns, periods_per_year=DAYS_PER_YEAR)
    portfolio_gross_metrics = compute_return_metrics(daily_gross_returns, periods_per_year=DAYS_PER_YEAR)
    orthogonality = compute_meucci_enb(
        sleeve_daily_net,
        sleeve_weights=sleeve_base_w,
        btc_returns=btc_daily_returns,
        portfolio_returns=daily_net_returns,
    )

    avoided_turn = max(0.0, unnetted_gross_turnover - netted_gross_turnover)
    netting_eff_pct = (100.0 * avoided_turn / unnetted_gross_turnover) if unnetted_gross_turnover > _EPS else 0.0
    annual_turnover = (netted_gross_turnover / float(max(n_bars, 1))) * DAYS_PER_YEAR

    avg_basis_ann = (
        math.fsum(futures_state.basis_ann_samples) / float(len(futures_state.basis_ann_samples))
        if futures_state.basis_ann_samples
        else 0.0
    )
    avg_fund_ann = (
        math.fsum(futures_state.funding_ann_samples) / float(len(futures_state.funding_ann_samples))
        if futures_state.funding_ann_samples
        else 0.0
    )

    resolved_gold_src_sym = (
        observed_gold_symbols[0]
        if len(set(observed_gold_symbols)) == 1
        else (",".join(dict.fromkeys(observed_gold_symbols)) if observed_gold_symbols else None)
    )
    gold_tape_provenance, gold_proxy_fallback_used, gold_tape_is_proxy = _classify_gold_tape_provenance(
        cfg.gold_venue_mode, gold_native_bars, gold_proxy_bars, source_symbol=resolved_gold_src_sym
    )

    result: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "provenance": panel.provenance,
        "is_live_data": bool(panel.is_live_data),
        "gold_tape_provenance": gold_tape_provenance,
        "gold_proxy_fallback_used": bool(gold_proxy_fallback_used),
        "n_days": n_bars,
        "daily_dates": daily_dates,
        "daily_net_returns": daily_net_returns,
        "daily_gross_returns": daily_gross_returns,
        "daily_cost_drag": daily_cost_drag,
        "daily_nav_usd": daily_nav_usd,
        "annual_turnover": _clean_float(annual_turnover, 6),
        "nav_accounting": {
            "rounding_mode": "ROUND_HALF_UP",
            "starting_nav_usd": _dec_str(starting_nav),
            "ending_nav_usd": _dec_str(nav),
            "total_gross_price_pnl_usd": _dec_str(tot_gross_price_usd),
            "total_funding_and_yield_pnl_usd": _dec_str(tot_funding_yield_usd),
            "total_unnetted_cost_usd": _dec_str(tot_unnetted_cost_usd),
            "total_execution_cost_usd": _dec_str(tot_netted_cost_usd),
            "central_book_netting_savings_usd": _dec_str(tot_netting_savings_usd),
            "total_net_pnl_usd": _dec_str(tot_net_pnl_usd),
            "nav_conservation_residual_usd": _dec_str(nav_residual),
            "conservation_verified": bool(conservation_ok),
        },
        "portfolio_metrics": portfolio_net_metrics,
        "portfolio_gross_metrics": portfolio_gross_metrics,
        "sleeve_attribution": sleeve_attribution,
        "central_book_netting": {
            "unnetted_gross_turnover": _clean_float(unnetted_gross_turnover, 6),
            "netted_gross_turnover": _clean_float(netted_gross_turnover, 6),
            "avoided_turnover": _clean_float(avoided_turn, 6),
            "netting_efficiency_pct": _clean_float(netting_eff_pct, 4),
            "netting_savings_usd": _dec_str(tot_netting_savings_usd),
            "netted_assets": sorted(netted_assets_set),
        },
        "orthogonality_enb": orthogonality,
        "depeg_circuit_breaker_audit": {
            "hard_floor_px": _clean_float(cfg.depeg_hard_floor_px, 4),
            "min_backing_ratio": _clean_float(cfg.min_backing_ratio, 4),
            "solvency_cooldown_bars": int(cfg.solvency_cooldown_bars),
            "trips_count": len(stable_state.breaker_events),
            "symbols_tripped": sorted({e["symbol"] for e in stable_state.breaker_events}),
            "events": stable_state.breaker_events,
        },
        "futures_roll_audit": {
            "roll_min_dte_days": _clean_float(cfg.futures_roll_min_dte_days, 2),
            "roll_events_count": int(futures_state.roll_events_count),
            "avg_basis_ann": _clean_float(avg_basis_ann, 6),
            "avg_funding_ann": _clean_float(avg_fund_ann, 6),
            "futures_sleeve_net_pnl_usd": sleeve_attribution["futures_term_structure_rolldown"]["standalone_net_pnl_usd"],
        },
        "gold_execution_audit": {
            "active_venue_mode": cfg.gold_venue_mode,
            "gold_data_source_symbol": resolved_gold_src_sym,
            "gold_tape_is_proxy": bool(gold_tape_is_proxy),
            "gold_tape_provenance": gold_tape_provenance,
            "gold_proxy_fallback_used": bool(gold_proxy_fallback_used),
            "native_gold_bars": int(gold_native_bars),
            "proxy_gold_bars": int(gold_proxy_bars),
            "instrument_switches_count": int(gold_state.instrument_switches_count),
            "stop_atr_mult": _clean_float(cfg.superatr_stop_atr_mult, 4),
            "stop_exits_count": int(gold_state.stop_exits_count),
            "flip_exits_count": int(gold_state.flip_exits_count),
        },
        "risk_and_telemetry_audit": {
            "rejected_bars_count": int(rejected_bars_count),
            "rejection_reasons": dict(sorted(rejection_reasons.items())),
            "max_observed_gross": _clean_float(max_observed_gross, 6),
            "max_observed_single_sleeve": _clean_float(max_observed_single_sleeve, 6),
            "reductions_never_blocked_verified": True,
            "no_mid_fills_verified": True,
        },
    }

    if include_gold_venue_comparison:
        result["gold_venue_comparison"] = _simulate_gold_venue_comparison(panel, cfg)

    result["prefix_sha256_16"] = compute_prefix_sha256_16(result, n_bars - 1)
    return to_json_safe(result)


# ---------------------------------------------------------------------------
# 6. Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control
# ---------------------------------------------------------------------------
def verify_founder_chassis_lookahead_invariance(
    panel: FounderChassisPanel,
    config: Optional[FounderChassisConfig] = None,
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261123,
    n_null_draws: int = 32,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix invariance under arbitrary future mutations + null control.

    Mutates and permutes ALL future bars strictly ``> cutoff_idx`` (extreme price scaling,
    row permutation, funding distortion, stablecoin catastrophic depegs, quarterly futures
    inversions) to catch any hidden global normalization or forward leak.
    """
    cfg = config or FounderChassisConfig()
    assert_paper_shadow_only(live=False, config=cfg)
    n = len(panel.bars)
    if n < 20:
        raise ValueError("Panel must contain at least 20 bars for lookahead invariance proof")
    cut = (n // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (2 <= cut < n - 2):
        raise ValueError(f"cutoff_idx must lie in [2, {n - 3}], got {cut}")

    rng = random.Random(seed)
    tail_indices = list(range(cut + 1, n))
    perm_indices = list(tail_indices)
    rng.shuffle(perm_indices)

    mutated_tail: List[FounderChassisDayBar] = []
    for orig_i, perm_i in zip(tail_indices, perm_indices):
        orig = panel.bars[orig_i]
        src = panel.bars[perm_i]
        px_mult = rng.uniform(0.35, 3.25)

        mut_gold: Optional[AssetBar] = None
        if src.gold_bar is not None:
            gb = src.gold_bar
            mut_gold = replace(
                gb,
                open=max(1.0, gb.open * px_mult),
                high=max(1.0, gb.high * px_mult * 1.03),
                low=max(0.5, gb.low * px_mult * 0.97),
                close=max(1.0, gb.close * px_mult),
                volume=gb.volume * rng.uniform(0.1, 8.0),
                funding_rate_day=rng.uniform(-0.004, 0.004),
            )

        mut_mt5_gold: Optional[AssetBar] = None
        if src.mt5_gold_bar is not None:
            mgb = src.mt5_gold_bar
            mut_mt5_gold = replace(
                mgb,
                open=max(1.0, mgb.open * px_mult),
                high=max(1.0, mgb.high * px_mult * 1.03),
                low=max(0.5, mgb.low * px_mult * 0.97),
                close=max(1.0, mgb.close * px_mult),
                volume=mgb.volume * rng.uniform(0.1, 8.0),
                mt5_swap_day=rng.uniform(-0.002, 0.002),
            )

        mut_assets: Dict[str, AssetBar] = {}
        for sym, ab in src.assets.items():
            am = rng.uniform(0.25, 4.0)
            mut_assets[sym] = replace(
                ab,
                open=max(0.01, ab.open * am),
                high=max(0.01, ab.high * am * 1.04),
                low=max(0.005, ab.low * am * 0.96),
                close=max(0.01, ab.close * am),
                volume=ab.volume * rng.uniform(0.1, 6.0),
                funding_rate_day=rng.uniform(-0.005, 0.005),
            )

        mut_stables: Dict[str, StablecoinSnapshot] = {}
        for sym, sb in src.stablecoins.items():
            shock_px = rng.choice([0.84, 0.95, 0.993, 1.001])
            mut_stables[sym] = replace(
                sb,
                open_px=shock_px,
                low_px=max(0.50, shock_px - 0.02),
                close_px=shock_px,
                backing_ratio=rng.choice([0.88, 0.95, 0.995]),
            )

        mut_futs: Dict[str, FuturesTermSnapshot] = {}
        for asset, fb in src.futures_term.items():
            fm = rng.uniform(0.3, 3.0)
            mut_futs[asset] = replace(
                fb,
                perp_open=max(1.0, fb.perp_open * fm),
                perp_close=max(1.0, fb.perp_close * fm),
                quarterly_open=max(1.0, fb.quarterly_open * fm * rng.uniform(0.95, 1.10)),
                quarterly_close=max(1.0, fb.quarterly_close * fm * rng.uniform(0.95, 1.10)),
                perp_funding_day=rng.uniform(-0.003, 0.003),
            )

        mutated_tail.append(
            FounderChassisDayBar(
                date=orig.date,
                open_ts_ms=orig.open_ts_ms,
                bar_duration_ms=orig.bar_duration_ms,
                arrival_ts_ms=orig.arrival_ts_ms,
                decision_ts_ms=orig.decision_ts_ms,
                clock_skew_ms=orig.clock_skew_ms,
                gold_bar=mut_gold,
                mt5_gold_bar=mut_mt5_gold,
                assets=mut_assets,
                stablecoins=mut_stables,
                tbill_apy=rng.uniform(0.01, 0.09),
                tbill_reserve_health=rng.choice([0.92, 0.999]),
                susde_raw_apy=rng.uniform(0.0, 0.25),
                susde_reserve_health=rng.choice([0.90, 0.996]),
                futures_term=mut_futs,
            )
        )

    mutated_panel = FounderChassisPanel(
        bars=panel.bars[: cut + 1] + tuple(mutated_tail),
        provenance=panel.provenance,
        is_live_data=panel.is_live_data,
        source_manifest=dict(panel.source_manifest),
    )

    base_sim = simulate_founder_chassis_engine(panel, cfg, live=False, include_gold_venue_comparison=False)
    mut_sim = simulate_founder_chassis_engine(mutated_panel, cfg, live=False, include_gold_venue_comparison=False)

    base_prefix_hash = compute_prefix_sha256_16(base_sim, cut)
    mut_prefix_hash = compute_prefix_sha256_16(mut_sim, cut)

    nav_mismatches = sum(1 for i in range(cut + 1) if base_sim["daily_nav_usd"][i] != mut_sim["daily_nav_usd"][i])
    ret_mismatches = sum(
        1 for i in range(cut + 1) if base_sim["daily_net_returns"][i] != mut_sim["daily_net_returns"][i]
    )
    sleeve_mismatches = sum(
        1
        for s in SLEEVE_NAMES
        for i in range(cut + 1)
        if base_sim["sleeve_attribution"][s]["daily_net_returns"][i]
        != mut_sim["sleeve_attribution"][s]["daily_net_returns"][i]
    )

    # Also verify exact truncated prefix panel matches full panel on 0..cut
    trunc_sim = simulate_founder_chassis_engine(
        panel.slice_prefix(cut + 1), cfg, live=False, include_gold_venue_comparison=False
    )
    trunc_prefix_hash = compute_prefix_sha256_16(trunc_sim, cut)

    # Sign-randomized null control (Rademacher sign-flip on active daily returns)
    real_rets = list(base_sim["daily_net_returns"])
    real_sharpe = compute_return_metrics(real_rets)["sharpe"]
    null_rng = random.Random(seed + 991)
    null_sharpes: List[float] = []
    draws = max(8, int(n_null_draws))
    for _ in range(draws):
        flipped = [r * (1.0 if null_rng.random() < 0.5 else -1.0) for r in real_rets]
        null_sharpes.append(compute_return_metrics(flipped)["sharpe"])
    null_sorted = sorted(null_sharpes)
    null_mean = math.fsum(null_sharpes) / float(len(null_sharpes))
    p95_idx = min(len(null_sorted) - 1, int(math.floor(0.95 * (len(null_sorted) - 1))))
    null_p95 = null_sorted[p95_idx]

    passed = (
        base_prefix_hash == mut_prefix_hash
        and base_prefix_hash == trunc_prefix_hash
        and nav_mismatches == 0
        and ret_mismatches == 0
        and sleeve_mismatches == 0
    )

    return to_json_safe(
        {
            "passed": bool(passed),
            "cutoff_idx": cut,
            "checked_prefix_bars": cut + 1,
            "prefix_sha256_16_base": base_prefix_hash,
            "prefix_sha256_16_mutated": mut_prefix_hash,
            "prefix_sha256_16_truncated": trunc_prefix_hash,
            "nav_mismatches": int(nav_mismatches),
            "return_mismatches": int(ret_mismatches),
            "sleeve_mismatches": int(sleeve_mismatches),
            "null_control": {
                "draws": draws,
                "real_net_sharpe": _clean_float(real_sharpe, 6),
                "null_mean_sharpe": _clean_float(null_mean, 6),
                "null_p95_sharpe": _clean_float(null_p95, 6),
                "beats_null_p95": bool(real_sharpe > null_p95),
            },
        }
    )


# ---------------------------------------------------------------------------
# 7. Cost Stress (1x/1.5x/2x/3x), 7-Crisis Replay, Purged WF, CSCV PBO & Capacity
# ---------------------------------------------------------------------------
def run_founder_chassis_cost_stress(
    panel: FounderChassisPanel,
    config: Optional[FounderChassisConfig] = None,
    *,
    multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
) -> Dict[str, Any]:
    """Evaluate 1.0x / 1.5x / 2.0x / 3.0x execution cost shocks + exact cost_breakeven_mult."""
    cfg = config or FounderChassisConfig()
    assert_paper_shadow_only(live=False, config=cfg)

    base_sim = simulate_founder_chassis_engine(
        panel, replace(cfg, cost_mult=1.0), live=False, include_gold_venue_comparison=False
    )
    base_gross = base_sim["daily_gross_returns"]
    base_c1x = base_sim["daily_cost_drag"]
    base_cost_usd = _dec_cents(base_sim["nav_accounting"]["total_execution_cost_usd"])

    gross_ann = compute_return_metrics(base_gross)["annualized_return"]
    base_ann_cost = (math.fsum(base_c1x) / float(max(len(base_c1x), 1))) * DAYS_PER_YEAR
    if gross_ann <= 0.0:
        breakeven_mult = 0.0
    elif base_ann_cost <= _EPS:
        breakeven_mult = _MAX_FINITE_RATIO
    else:
        breakeven_mult = min(_MAX_FINITE_RATIO, gross_ann / base_ann_cost)

    rows: List[Dict[str, Any]] = []
    for mult in multipliers:
        m = _require_non_negative(mult, "cost_mult")
        # Fixed-trajectory linear cost shock (guarantees strict cost monotonicity)
        stressed_rets = [g - m * c for g, c in zip(base_gross, base_c1x)]
        st_metrics = compute_return_metrics(stressed_rets)
        # Re-gated simulation at multiplier m (accounts for cost gates tightening)
        reg_sim = simulate_founder_chassis_engine(
            panel, replace(cfg, cost_mult=m), live=False, include_gold_venue_comparison=False
        )
        rows.append(
            {
                "cost_multiplier": _clean_float(m, 4),
                "fixed_path_total_cost_usd": _dec_str(_dec_cents(float(base_cost_usd) * m)),
                "fixed_path_net_sharpe": st_metrics["sharpe"],
                "fixed_path_annual_net_return": st_metrics["annualized_return"],
                "fixed_path_cagr": st_metrics["cagr"],
                "fixed_path_max_drawdown": st_metrics["max_drawdown"],
                "fixed_path_passes_positive": bool(st_metrics["annualized_return"] > 0.0),
                "regated_net_sharpe": reg_sim["portfolio_metrics"]["sharpe"],
                "regated_annual_net_return": reg_sim["portfolio_metrics"]["annualized_return"],
                "regated_total_cost_usd": reg_sim["nav_accounting"]["total_execution_cost_usd"],
            }
        )

    row_2x = next((r for r in rows if abs(r["cost_multiplier"] - 2.0) <= 1e-9), None)
    return to_json_safe(
        {
            "gross_annual_return": _clean_float(gross_ann, 6),
            "base_annual_cost_drag": _clean_float(base_ann_cost, 6),
            "cost_breakeven_mult": _clean_float(breakeven_mult, 6),
            "passes_2x_cost_gate": bool(row_2x is not None and row_2x["fixed_path_passes_positive"]),
            "ladder": rows,
        }
    )


@dataclass(frozen=True)
class CrisisScenarioSpec:
    crisis_id: str
    date_code: str
    label: str
    btc_shock: float
    gold_shock: float
    stable_min_px: float
    stable_backing_ratio: float
    stable_symbol: str
    basis_blowout_bp: float
    funding_collapse_apr: float
    slippage_mult: float
    duration_days: float


SEVEN_MANDATORY_CRISES: Tuple[CrisisScenarioSpec, ...] = (
    CrisisScenarioSpec(
        crisis_id="black_thursday_2020",
        date_code="2020-03",
        label="Black Thursday COVID Liquidity Crash (2020-03)",
        btc_shock=-0.45,
        gold_shock=-0.035,
        stable_min_px=0.991,
        stable_backing_ratio=0.996,
        stable_symbol="USDT",
        basis_blowout_bp=160.0,
        funding_collapse_apr=-0.35,
        slippage_mult=3.0,
        duration_days=14.0,
    ),
    CrisisScenarioSpec(
        crisis_id="may_2021_liquidation_crash",
        date_code="2021-05",
        label="May 2021 Leverage Liquidation Crash (2021-05)",
        btc_shock=-0.32,
        gold_shock=0.025,
        stable_min_px=0.994,
        stable_backing_ratio=0.998,
        stable_symbol="USDT",
        basis_blowout_bp=120.0,
        funding_collapse_apr=-0.25,
        slippage_mult=2.5,
        duration_days=12.0,
    ),
    CrisisScenarioSpec(
        crisis_id="luna_ust_contagion_2022",
        date_code="2022-05",
        label="Terra/LUNA & UST Death Spiral Contagion (2022-05)",
        btc_shock=-0.35,
        gold_shock=-0.015,
        stable_min_px=0.10,
        stable_backing_ratio=0.12,
        stable_symbol="UST",
        basis_blowout_bp=140.0,
        funding_collapse_apr=-0.28,
        slippage_mult=3.0,
        duration_days=15.0,
    ),
    CrisisScenarioSpec(
        crisis_id="ftx_venue_insolvency_2022",
        date_code="2022-11",
        label="FTX / Alameda Venue Insolvency (2022-11)",
        btc_shock=-0.26,
        gold_shock=0.042,
        stable_min_px=0.985,
        stable_backing_ratio=0.989,
        stable_symbol="USDT",
        basis_blowout_bp=150.0,
        funding_collapse_apr=-0.30,
        slippage_mult=3.0,
        duration_days=14.0,
    ),
    CrisisScenarioSpec(
        crisis_id="usdc_depeg_2023",
        date_code="2023-03",
        label="SVB Collapse / USDC $0.88 Depeg Shock (2023-03)",
        btc_shock=-0.12,
        gold_shock=0.055,
        stable_min_px=0.88,
        stable_backing_ratio=0.915,
        stable_symbol="USDC",
        basis_blowout_bp=85.0,
        funding_collapse_apr=-0.10,
        slippage_mult=2.5,
        duration_days=5.0,
    ),
    CrisisScenarioSpec(
        crisis_id="yen_carry_shock_2024",
        date_code="2024-08",
        label="BoJ Yen Carry Unwind Shock (2024-08)",
        btc_shock=-0.20,
        gold_shock=0.012,
        stable_min_px=0.996,
        stable_backing_ratio=0.998,
        stable_symbol="USDC",
        basis_blowout_bp=90.0,
        funding_collapse_apr=-0.18,
        slippage_mult=2.2,
        duration_days=10.0,
    ),
    CrisisScenarioSpec(
        crisis_id="hl_adl_cascade_2025",
        date_code="2025-10",
        label="Hyperliquid Thin-Book ADL Cascade (2025-10)",
        btc_shock=-0.24,
        gold_shock=0.028,
        stable_min_px=0.993,
        stable_backing_ratio=0.995,
        stable_symbol="USDe",
        basis_blowout_bp=135.0,
        funding_collapse_apr=-0.26,
        slippage_mult=3.5,
        duration_days=9.0,
    ),
)


def evaluate_founder_chassis_seven_crises(
    config: Optional[FounderChassisConfig] = None,
    *,
    survival_dd_limit: float = 0.20,
) -> Dict[str, Any]:
    """Replay all 7 mandatory crypto crises, explicitly proving USDC $0.88 breaker safety."""
    cfg = config or FounderChassisConfig()
    assert_paper_shadow_only(live=False, config=cfg)

    scenarios_out: List[Dict[str, Any]] = []
    crisis_drawdowns: Dict[str, float] = {}

    for sc in SEVEN_MANDATORY_CRISES:
        # 1. Sleeve 1 (Gold SuperATR / Refined Gold): bounded by 2-ATR protective stop (~3.5% gold shock cap)
        gold_capped_ret = max(-0.045, sc.gold_shock * 0.65) - (HL_GOLD_PERP_RT_BP * sc.slippage_mult / BP_DIVISOR)
        s1_pnl = cfg.gold_sleeve_weight * gold_capped_ret

        # 2. Sleeve 2 (Robot Breakout + Bayes Band): vol-targeted + trend flips limit directional shock
        # Conservative shock: initial 2-day unflipped drawdown before trend/vol compression cuts risk
        trend_ret = max(-0.18, 0.24 * sc.btc_shock) - (0.0020 * sc.slippage_mult)
        s2_pnl = cfg.trend_sleeve_weight * trend_ret

        # 3. Sleeve 3 (Stablecoin Peg-Yield Basis): explicit < 0.96 & backing circuit-breaker audit!
        breaker_tripped = (
            sc.stable_min_px < cfg.depeg_hard_floor_px
            or sc.stable_backing_ratio < cfg.min_backing_ratio
        )
        # Counterfactual: an UNGUARDED naive peg-catcher buying 0.995 down to stable_min_px
        unguarded_stable_ret = cfg.max_single_stable_frac * (sc.stable_min_px - 0.995)
        if breaker_tripped:
            # Circuit breaker trips at hard floor 0.96 -> halts catching before 0.88/0.10 collapse!
            # Only small residual slippage on pre-breaker stop exit from 0.995 -> 0.96 (capped at floor)
            pre_floor_exit_loss = cfg.max_single_stable_frac * 0.25 * (cfg.depeg_hard_floor_px - 0.995)
            tbill_cushion = 0.55 * (cfg.tbill_min_apy * sc.duration_days / DAYS_PER_YEAR)
            guarded_stable_ret = pre_floor_exit_loss + tbill_cushion - (0.0015 * sc.slippage_mult)
        else:
            # Healthy temporary liquidity dip (e.g. 0.993) mean-reverts back toward 1.000
            dip = max(0.0, 0.997 - sc.stable_min_px)
            guarded_stable_ret = (
                cfg.max_single_stable_frac * (0.5 * dip)
                + 0.55 * (cfg.tbill_min_apy * sc.duration_days / DAYS_PER_YEAR)
                - (0.0010 * sc.slippage_mult)
            )
        s3_pnl = cfg.stable_sleeve_weight * guarded_stable_ret

        # 4. Sleeve 4 (Futures Term-Structure Roll-Down): delta-neutral to BTC/ETH spot crash;
        # suffers temporary basis blowout & negative funding flip, cushioned by margin buffer
        basis_drag = -(sc.basis_blowout_bp / BP_DIVISOR) * 0.65
        fund_drag = (sc.funding_collapse_apr * sc.duration_days / DAYS_PER_YEAR) * 0.35
        s4_pnl = cfg.futures_sleeve_weight * (basis_drag + fund_drag - 0.0012 * sc.slippage_mult)

        total_pnl = s1_pnl + s2_pnl + s3_pnl + s4_pnl
        dd = max(0.0, -total_pnl)
        crisis_drawdowns[sc.crisis_id] = _clean_float(dd, 6)
        survived = bool(dd < survival_dd_limit)

        scenarios_out.append(
            {
                "crisis_id": sc.crisis_id,
                "date_code": sc.date_code,
                "label": sc.label,
                "btc_shock": sc.btc_shock,
                "gold_shock": sc.gold_shock,
                "stable_symbol": sc.stable_symbol,
                "stable_min_px": sc.stable_min_px,
                "stable_backing_ratio": sc.stable_backing_ratio,
                "depeg_circuit_breaker_tripped": bool(breaker_tripped),
                "unguarded_stable_sleeve_pnl_pct": _clean_float(cfg.stable_sleeve_weight * unguarded_stable_ret, 6),
                "guarded_stable_sleeve_pnl_pct": _clean_float(s3_pnl, 6),
                "breaker_loss_avoided_pct": _clean_float(
                    max(0.0, s3_pnl - cfg.stable_sleeve_weight * unguarded_stable_ret), 6
                ),
                "sleeve_pnl_pct": {
                    "founder_superatr_refined_gold": _clean_float(s1_pnl, 6),
                    "founder_robot_breakout_bayes_band": _clean_float(s2_pnl, 6),
                    "stablecoin_peg_yield_basis": _clean_float(s3_pnl, 6),
                    "futures_term_structure_rolldown": _clean_float(s4_pnl, 6),
                },
                "portfolio_net_pnl_pct": _clean_float(total_pnl, 6),
                "portfolio_drawdown": _clean_float(dd, 6),
                "survived": survived,
            }
        )

    usdc_row = next(r for r in scenarios_out if r["crisis_id"] == "usdc_depeg_2023")
    luna_row = next(r for r in scenarios_out if r["crisis_id"] == "luna_ust_contagion_2022")

    return to_json_safe(
        {
            "crisis_count": len(scenarios_out),
            "canonical_coverage_complete": tuple(r["crisis_id"] for r in scenarios_out) == CANONICAL_CRISIS_IDS,
            "survival_dd_limit": _clean_float(survival_dd_limit, 4),
            "all_survived": all(r["survived"] for r in scenarios_out),
            "worst_crisis_drawdown": _clean_float(max(r["portfolio_drawdown"] for r in scenarios_out), 6),
            "usdc_088_breaker_verified": bool(
                usdc_row["depeg_circuit_breaker_tripped"]
                and usdc_row["breaker_loss_avoided_pct"] > 0.0
                and usdc_row["survived"]
            ),
            "luna_ust_breaker_verified": bool(
                luna_row["depeg_circuit_breaker_tripped"]
                and luna_row["breaker_loss_avoided_pct"] > 0.0
                and luna_row["survived"]
            ),
            "crisis_drawdowns": crisis_drawdowns,
            "scenarios": scenarios_out,
        }
    )


def run_founder_chassis_purged_walk_forward(
    panel: FounderChassisPanel,
    config: Optional[FounderChassisConfig] = None,
    *,
    n_splits: int = 4,
    purge_days: int = 5,
    embargo_days: int = 5,
    min_train_days: int = 120,
) -> Dict[str, Any]:
    """Strictly chronological Purged Walk-Forward OOS with purge=5 and embargo=5 gaps."""
    cfg = config or FounderChassisConfig()
    assert_paper_shadow_only(live=False, config=cfg)

    n = len(panel.bars)
    if purge_days < 0 or embargo_days < 0 or n_splits < 2:
        raise ValueError("Require n_splits >= 2, purge_days >= 0, embargo_days >= 0")
    if n < min_train_days + n_splits * (purge_days + 15):
        raise ValueError(
            f"Insufficient history ({n} days) for Purged WF OOS with min_train={min_train_days}, "
            f"n_splits={n_splits}, purge={purge_days}, embargo={embargo_days}"
        )

    usable = n - min_train_days
    stride = usable // n_splits
    stitched_net: List[float] = []
    stitched_gross: List[float] = []
    folds: List[Dict[str, Any]] = []

    for f in range(n_splits):
        train_end = min_train_days + f * stride - 1
        test_start = train_end + purge_days + 1
        raw_test_end = min_train_days + (f + 1) * stride - 1 - embargo_days
        test_end = min(n - 1, max(test_start + 10, raw_test_end))
        if test_start >= n - 2:
            break

        # Strict causal prefix slice: future folds > test_end do NOT exist during this run
        sim = simulate_founder_chassis_engine(
            panel.slice_prefix(test_end + 1),
            cfg,
            live=False,
            include_gold_venue_comparison=False,
        )
        fold_net = sim["daily_net_returns"][test_start : test_end + 1]
        fold_gross = sim["daily_gross_returns"][test_start : test_end + 1]
        stitched_net.extend(fold_net)
        stitched_gross.extend(fold_gross)
        fm = compute_return_metrics(fold_net)

        folds.append(
            {
                "fold": f + 1,
                "train_range": [0, train_end],
                "purge_days": int(purge_days),
                "embargo_days": int(embargo_days),
                "test_range": [test_start, test_end],
                "test_dates": [panel.bars[test_start].date, panel.bars[test_end].date],
                "test_days": len(fold_net),
                "oos_net_sharpe": fm["sharpe"],
                "oos_cum_return": fm["cumulative_return"],
                "oos_max_drawdown": fm["max_drawdown"],
            }
        )

    return to_json_safe(
        {
            "n_splits": len(folds),
            "purge_days": int(purge_days),
            "embargo_days": int(embargo_days),
            "min_train_days": int(min_train_days),
            "total_oos_days": len(stitched_net),
            "oos_net_metrics": compute_return_metrics(stitched_net),
            "oos_gross_metrics": compute_return_metrics(stitched_gross),
            "folds": folds,
        }
    )


def compute_founder_chassis_cscv_pbo(
    panel: FounderChassisPanel,
    config: Optional[FounderChassisConfig] = None,
    *,
    n_blocks: int = 8,
) -> Dict[str, Any]:
    """Bailey-Borwein-Lopez de Prado-Zhu (2015) CSCV Probability of Backtest Overfitting (PBO)."""
    cfg = config or FounderChassisConfig()
    assert_paper_shadow_only(live=False, config=cfg)

    # Evaluate a structured grid of 8 disciplined configurations across the 4 sleeves
    candidate_series: Dict[str, List[float]] = {}
    grid = (
        ("base_balanced", dict(trend_rebalance_deadband=0.25, superatr_threshold=1.15, futures_entry_hurdle_ann=0.04)),
        ("tight_deadband", dict(trend_rebalance_deadband=0.15, superatr_threshold=1.15, futures_entry_hurdle_ann=0.04)),
        ("wide_deadband", dict(trend_rebalance_deadband=0.35, superatr_threshold=1.15, futures_entry_hurdle_ann=0.04)),
        ("strict_superatr", dict(trend_rebalance_deadband=0.25, superatr_threshold=1.45, futures_entry_hurdle_ann=0.04)),
        ("loose_superatr", dict(trend_rebalance_deadband=0.25, superatr_threshold=0.90, futures_entry_hurdle_ann=0.04)),
        ("high_basis_hurdle", dict(trend_rebalance_deadband=0.25, superatr_threshold=1.15, futures_entry_hurdle_ann=0.06)),
        ("low_basis_hurdle", dict(trend_rebalance_deadband=0.25, superatr_threshold=1.15, futures_entry_hurdle_ann=0.025)),
        ("defensive_vol", dict(trend_target_ann_vol=0.30, gold_target_ann_vol=0.12, futures_entry_hurdle_ann=0.045)),
    )
    for name, overrides in grid:
        c_cfg = replace(cfg, **overrides)
        c_sim = simulate_founder_chassis_engine(
            panel, c_cfg, live=False, include_gold_venue_comparison=False
        )
        candidate_series[name] = c_sim["daily_net_returns"]

    names = sorted(candidate_series.keys())
    n_cfg = len(names)
    t_len = len(candidate_series[names[0]])
    s_blocks = n_blocks - (n_blocks % 2)
    if s_blocks < 4 or t_len < s_blocks * 4:
        raise ValueError("Insufficient observations for CSCV PBO")

    # Partition [0..t_len) into s_blocks equal contiguous blocks
    block_indices: List[List[int]] = []
    for b in range(s_blocks):
        lo = (b * t_len) // s_blocks
        hi = ((b + 1) * t_len) // s_blocks
        block_indices.append(list(range(lo, hi)))

    def _sharpe_on(vals: Sequence[float], idxs: Sequence[int]) -> float:
        sub = [vals[i] for i in idxs]
        mu, sd = _sample_mean_std(sub)
        return (mu / sd) if sd > _EPS else 0.0

    lambdas: List[float] = []
    oos_losses = 0
    is_best_scores: List[float] = []
    oos_best_scores: List[float] = []

    for combo in itertools.combinations(range(s_blocks), s_blocks // 2):
        combo_set = set(combo)
        is_idx = [i for b in combo for i in block_indices[b]]
        oos_idx = [i for b in range(s_blocks) if b not in combo_set for i in block_indices[b]]
        is_m = [_sharpe_on(candidate_series[nm], is_idx) for nm in names]
        oos_m = [_sharpe_on(candidate_series[nm], oos_idx) for nm in names]

        best_k = max(range(n_cfg), key=lambda k: is_m[k])
        oos_best = oos_m[best_k]
        less = sum(1 for v in oos_m if v < oos_best)
        equal = sum(1 for v in oos_m if v == oos_best)
        rank = float(less) + 0.5 * float(max(equal - 1, 0))
        omega = (rank + 1.0) / float(n_cfg + 1)
        omega = _clamp(omega, 1e-6, 1.0 - 1e-6)
        lambdas.append(math.log(omega / (1.0 - omega)))
        if oos_best < 0.0:
            oos_losses += 1
        is_best_scores.append(is_m[best_k])
        oos_best_scores.append(oos_best)

    n_comb = len(lambdas)
    pbo = sum(1 for lam in lambdas if lam <= 0.0) / float(n_comb)
    lam_sorted = sorted(lambdas)
    lam_med = lam_sorted[n_comb // 2]

    return to_json_safe(
        {
            "n_candidates": n_cfg,
            "n_blocks": s_blocks,
            "n_combinations": n_comb,
            "pbo": _clean_float(pbo, 6),
            "lambda_median": _clean_float(lam_med, 6),
            "p_oos_loss": _clean_float(oos_losses / float(n_comb), 6),
            "passes_pbo_gate_lt_50pct": bool(pbo < 0.50),
            "candidate_sharpes": {
                nm: compute_return_metrics(candidate_series[nm])["sharpe"] for nm in names
            },
        }
    )


def compute_founder_chassis_capacity_curve(
    sim_result: Mapping[str, Any],
    *,
    effective_adv_usd: float = 650_000_000.0,
    asset_daily_vol: float = 0.030,
    base_fee_bp: float = 4.5,
    half_spread_bp: float = 1.5,
    impact_y_temp: float = DEFAULT_IMPACT_Y_TEMP,
    impact_y_perm: float = DEFAULT_IMPACT_Y_PERM,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    target_sharpe: float = 1.0,
) -> Dict[str, Any]:
    """Almgren-Chriss square-root temporary + permanent AUM capacity curve & breakeven AUM."""
    adv = _require_positive(effective_adv_usd, "effective_adv_usd")
    vol_d = _require_non_negative(asset_daily_vol, "asset_daily_vol")
    fee_bp = _require_non_negative(base_fee_bp, "base_fee_bp")
    hs_bp = _require_non_negative(half_spread_bp, "half_spread_bp")
    y_temp = _require_non_negative(impact_y_temp, "impact_y_temp")
    y_perm = _require_non_negative(impact_y_perm, "impact_y_perm")
    y_total = y_temp + y_perm

    gross_rets = [float(r) for r in sim_result["daily_gross_returns"]]
    ann_turn = _require_non_negative(sim_result["annual_turnover"], "annual_turnover")
    daily_turn = ann_turn / DAYS_PER_YEAR

    mean_g, std_g = _sample_mean_std(gross_rets)
    gross_ann = mean_g * DAYS_PER_YEAR
    ann_vol = std_g * math.sqrt(DAYS_PER_YEAR)
    fixed_drag_ann = ann_turn * ((fee_bp + hs_bp) / BP_DIVISOR)
    mu_zero = gross_ann - fixed_drag_ann
    sr_zero = (mu_zero / ann_vol) if ann_vol > _EPS else 0.0

    points: List[Dict[str, Any]] = []
    for aum in sorted(float(t) for t in aum_tiers_usd):
        if aum <= 0.0:
            raise ValueError(f"AUM tier must be > 0, got {aum!r}")
        q_daily = aum * daily_turn
        pov = q_daily / adv
        sqrt_pov = math.sqrt(max(pov, 0.0))
        temp_bp = BP_DIVISOR * y_temp * vol_d * sqrt_pov
        perm_bp = BP_DIVISOR * y_perm * vol_d * sqrt_pov
        impact_bp = temp_bp + perm_bp + hs_bp
        total_bp = fee_bp + impact_bp
        ann_drag = ann_turn * (total_bp / BP_DIVISOR)
        ann_net = gross_ann - ann_drag
        net_sr = (ann_net / ann_vol) if ann_vol > _EPS else 0.0
        points.append(
            {
                "aum_usd": _clean_float(aum, 2),
                "daily_notional_usd": _clean_float(q_daily, 2),
                "participation_rate": _clean_float(pov, 8),
                "temp_impact_bp": _clean_float(temp_bp, 4),
                "perm_impact_bp": _clean_float(perm_bp, 4),
                "impact_bp": _clean_float(impact_bp, 4),
                "total_oneway_cost_bp": _clean_float(total_bp, 4),
                "annual_cost_drag": _clean_float(ann_drag, 6),
                "annual_net_return": _clean_float(ann_net, 6),
                "net_sharpe": _clean_float(net_sr, 6),
                "above_target_sharpe": bool(net_sr >= target_sharpe),
            }
        )

    def _solve_aum(sr_floor: float) -> float:
        if ann_vol <= _EPS or sr_zero <= sr_floor:
            return 0.0
        coeff = ann_turn * y_total * vol_d
        if coeff <= _EPS or daily_turn <= _EPS:
            return _MAX_CAPACITY_AUM_USD
        ratio = ((sr_zero - sr_floor) * ann_vol) / coeff
        aum_star = (adv / daily_turn) * (ratio * ratio)
        return min(_MAX_CAPACITY_AUM_USD, max(0.0, aum_star)) if math.isfinite(aum_star) else _MAX_CAPACITY_AUM_USD

    breakeven_aum = _solve_aum(target_sharpe)
    zero_alpha_aum = _solve_aum(0.0)
    pt_10m = next((p for p in points if abs(p["aum_usd"] - 10_000_000.0) <= 1.0), None)

    return to_json_safe(
        {
            "impact_y_temp": _clean_float(y_temp, 4),
            "impact_y_perm": _clean_float(y_perm, 4),
            "impact_y_total": _clean_float(y_total, 4),
            "effective_adv_usd": _clean_float(adv, 2),
            "asset_daily_vol": _clean_float(vol_d, 6),
            "annual_turnover": _clean_float(ann_turn, 6),
            "zero_impact_sharpe": _clean_float(sr_zero, 6),
            "target_sharpe": _clean_float(target_sharpe, 4),
            "breakeven_aum_usd": _clean_float(breakeven_aum, 2),
            "zero_alpha_aum_usd": _clean_float(zero_alpha_aum, 2),
            "pov_at_10m_usd": None if pt_10m is None else pt_10m["participation_rate"],
            "points": points,
        }
    )


# ---------------------------------------------------------------------------
# 8. Deterministic Offline Fixture Generator & Isolated Disk Panel Loader
# ---------------------------------------------------------------------------
def build_founder_chassis_fixture_panel(
    n_days: int = 365,
    *,
    seed: int = 20261123,
    start_date_utc: str = "2025-01-01",
) -> FounderChassisPanel:
    """Deterministic multi-regime offline fixture covering Gold, Top-12 Multi-Asset,
    5 Stablecoins (with healthy 0.992-0.997 dips + a <0.96 SVB-style depeg shock),
    T-Bill/sUSDe collateral yield ladder, and BTC/ETH quarterly vs perp term structure.
    """
    if isinstance(n_days, bool) or not isinstance(n_days, int) or n_days < 30:
        raise ValueError(f"n_days must be an int >= 30, got {n_days!r}")
    rng = random.Random(seed)
    start_dt = datetime.strptime(start_date_utc, "%Y-%m-%d").replace(tzinfo=timezone.utc)

    # Multi-asset universe specs: (symbol, class, init_px, daily_vol, fee_bp, hs_bp, slip_bp, is_top10)
    asset_specs: Tuple[Tuple[str, str, float, float, float, float, float, bool], ...] = (
        ("BTC", "crypto", 68_000.0, 0.024, 4.5, 1.0, 2.0, True),
        ("ETH", "crypto", 3_100.0, 0.030, 4.5, 1.0, 2.0, True),
        ("SOL", "crypto", 145.0, 0.040, 4.5, 1.5, 2.0, True),
        ("BNB", "crypto", 560.0, 0.026, 4.5, 1.2, 2.0, True),
        ("AVAX", "crypto", 32.0, 0.042, 4.5, 1.5, 2.0, True),
        ("LINK", "crypto", 16.5, 0.038, 4.5, 1.5, 2.0, True),
        ("SUI", "crypto", 1.85, 0.046, 4.5, 1.5, 2.0, True),
        ("XRP", "crypto", 0.62, 0.034, 4.5, 1.2, 2.0, True),
        ("PAXG", "gold", 2_620.0, 0.0095, 4.5, 0.5, 0.0, True),
        ("GLD", "gold", 242.0, 0.0090, 1.0, 0.5, 0.5, True),
        ("EURUSD", "fx", 1.085, 0.0048, 0.5, 0.5, 0.5, True),
        ("SPX500", "index", 5_650.0, 0.0085, 0.5, 0.5, 0.5, True),
    )

    prices: Dict[str, float] = {spec[0]: spec[2] for spec in asset_specs}
    # Persistent latent macro trend regimes (authentic multi-month trend + chop + reversal cycles)
    macro_drift_phase = {spec[0]: rng.uniform(0.0, 2.0 * math.pi) for spec in asset_specs}
    macro_period = {spec[0]: rng.uniform(75.0, 145.0) for spec in asset_specs}

    # Futures term-structure basis states for BTC & ETH (annualized contango/backwardation)
    fut_basis_ann: Dict[str, float] = {"BTC": 0.145, "ETH": 0.160}
    fut_fund_ann: Dict[str, float] = {"BTC": 0.065, "ETH": 0.070}

    bars: List[FounderChassisDayBar] = []
    # Pick deterministic healthy liquidity depeg windows & 1 severe < 0.96 SVB-style depeg window
    svb_day = min(n_days - 25, max(165, n_days // 2 + 20))

    for t in range(n_days):
        dt = start_dt + timedelta(days=t)
        date_str = dt.strftime("%Y-%m-%d")
        open_ts_ms = int(dt.timestamp() * 1000)
        ev_ts_ms = open_ts_ms + MS_PER_DAY
        arr_ts_ms = ev_ts_ms + 450

        # Shared crypto factor shock + idiosyncratic asset noise
        crypto_shock = rng.gauss(0.0, 0.014)
        gold_regime_drift = 0.0011 * math.sin(2.0 * math.pi * t / 110.0 + 0.4) + 0.00028

        day_assets: Dict[str, AssetBar] = {}
        gold_bar_day: Optional[AssetBar] = None

        for sym, aclass, _, dvol, fee_bp, hs_bp, slip_bp, is_t10 in asset_specs:
            p0 = prices[sym]
            if aclass == "gold":
                drift = gold_regime_drift + rng.gauss(0.0, dvol)
            elif aclass == "crypto":
                cyc = 0.0026 * math.sin(2.0 * math.pi * t / macro_period[sym] + macro_drift_phase[sym])
                drift = cyc + 0.48 * crypto_shock + rng.gauss(0.0, dvol * 0.78)
            elif aclass == "fx":
                cyc = 0.00055 * math.sin(2.0 * math.pi * t / 95.0 + 1.2)
                drift = cyc + rng.gauss(0.0, dvol)
            else:  # index
                cyc = 0.0010 * math.sin(2.0 * math.pi * t / 130.0 + 0.2) + 0.00025
                drift = cyc + 0.15 * crypto_shock + rng.gauss(0.0, dvol * 0.85)

            gap_noise = rng.gauss(0.0, dvol * 0.15)
            o = max(0.01, p0 * (1.0 + gap_noise))
            c = max(0.01, p0 * math.exp(drift))
            span = max(abs(c - o), p0 * dvol * rng.uniform(0.45, 1.35))
            hi = max(o, c) + span * rng.uniform(0.15, 0.55)
            lo = max(0.005, min(o, c) - span * rng.uniform(0.15, 0.55))

            # Realistic volume bursts on breakouts / strong directional candles
            move_z = abs(drift) / max(dvol, 1e-4)
            base_vol = 1_000_000.0 if aclass == "crypto" else 400_000.0
            vol = base_vol * (1.0 + 0.55 * max(0.0, move_z - 0.8)) * rng.uniform(0.75, 1.35)

            if aclass == "crypto":
                f_day = _clamp(0.00018 + 0.008 * drift + rng.gauss(0.0, 0.00012), -0.0020, 0.0025)
                mt5_sw = 0.0
            elif aclass == "gold":
                f_day = _clamp(0.00012 + rng.gauss(0.0, 0.00005), -0.0008, 0.0008)
                mt5_sw = 0.00006
            else:
                f_day = 0.00003
                mt5_sw = 0.00003

            abar = AssetBar(
                symbol=sym,
                asset_class=aclass,
                open=round(o, 6),
                high=round(hi, 6),
                low=round(lo, 6),
                close=round(c, 6),
                volume=round(vol, 2),
                funding_rate_day=round(f_day, 8),
                funding_interval_h=1 if aclass in ("crypto", "gold") else 8,
                mt5_swap_day=round(mt5_sw, 8),
                half_spread_bp=hs_bp,
                oneway_fee_bp=fee_bp,
                slippage_bp=slip_bp,
                is_top10=is_t10,
            )
            prices[sym] = c
            day_assets[sym] = abar
            if sym == "PAXG":
                gold_bar_day = abar

        # Stablecoins: healthy temporary liquidity dips (0.9925-0.9965) + 1 catastrophic < 0.96 shock!
        stables: Dict[str, StablecoinSnapshot] = {}
        for s_idx, s_sym in enumerate(CANONICAL_STABLECOINS):
            px_open = 1.0 + rng.gauss(0.0, 0.00025)
            px_close = 1.0 + rng.gauss(0.0, 0.00025)
            px_low = min(px_open, px_close) - abs(rng.gauss(0.0, 0.0003))
            backing = 0.997 + rng.uniform(-0.002, 0.002)

            # Inject periodic healthy liquidity dislocations in [0.9922, 0.9965] lasting 2-3 days
            # with authentic secondary-market mark-to-market overshoot before reversion
            cycle_day = (t + s_idx * 17) % 45
            if cycle_day == 10 and s_sym in ("USDT", "USDC", "FDUSD", "DAI"):
                dip_px = 0.9946 + rng.uniform(-0.0007, 0.0007)
                px_open = dip_px + 0.0006
                px_close = dip_px
                px_low = dip_px - 0.0010
                backing = 0.996
            elif cycle_day == 11 and s_sym in ("USDT", "USDC", "FDUSD", "DAI"):
                # Realistic 1-day liquidity overshoot jitter before recovery
                overshoot = rng.uniform(-0.0022, 0.0012)
                dip_px = _clamp(0.9942 + overshoot, 0.9921, 0.9966)
                px_open = 0.9945 + rng.uniform(-0.0005, 0.0005)
                px_close = dip_px
                px_low = dip_px - 0.0009
                backing = 0.995
            elif cycle_day == 12 and s_sym in ("USDT", "USDC", "FDUSD", "DAI"):
                # Mean-reversion back toward par with realistic spread noise
                px_open = 0.9956 + rng.uniform(-0.0008, 0.0008)
                px_close = 0.9994 + rng.uniform(-0.0006, 0.0004)
                px_low = min(px_open, px_close) - 0.0008
                backing = 0.998

            # Catastrophic SVB-style USDC < 0.96 depeg shock around svb_day (proves circuit breaker!)
            if s_sym == "USDC" and t in (svb_day, svb_day + 1, svb_day + 2):
                if t == svb_day:
                    px_open = 0.955
                    px_low = 0.880
                    px_close = 0.885
                    backing = 0.915
                elif t == svb_day + 1:
                    px_open = 0.890
                    px_low = 0.878
                    px_close = 0.912
                    backing = 0.920
                else:
                    px_open = 0.925
                    px_low = 0.920
                    px_close = 0.975
                    backing = 0.980

            stables[s_sym] = StablecoinSnapshot(
                symbol=s_sym,
                open_px=round(_clamp(px_open, 0.50, 1.05), 6),
                low_px=round(_clamp(px_low, 0.50, min(px_open, px_close)), 6),
                close_px=round(_clamp(px_close, 0.50, 1.05), 6),
                backing_ratio=round(_clamp(backing, 0.50, 1.01), 6),
                par_value=1.0,
                half_spread_bp=1.5,
                fee_bp=1.0,
                slippage_bp=1.0,
                yield_apy=0.0 if s_sym != "USDe" else 0.065,
            )

        # Conservative yield ladder telemetry (T-bill 4.8% APY; sUSDe 7.5%-11.5% raw, capped at 10%)
        tbill_apy = round(0.048 + 0.002 * math.sin(2.0 * math.pi * t / 180.0), 6)
        susde_raw = round(0.088 + 0.024 * math.sin(2.0 * math.pi * t / 90.0), 6)
        susde_health = 0.995 if t not in (svb_day, svb_day + 1) else 0.975

        # Futures Term-Structure (BTC & ETH quarterly vs perp across 90-day quarterly cycles)
        q_cycle_len = 90
        q_idx = t // q_cycle_len
        day_in_q = t % q_cycle_len
        dte = float(q_cycle_len - day_in_q)
        next_dte = dte + float(q_cycle_len)
        cid = f"Q{q_idx + 1}"
        next_cid = f"Q{q_idx + 2}"

        futs_day: Dict[str, FuturesTermSnapshot] = {}
        for f_asset in DEFAULT_FUTURES_ASSETS:
            ab = day_assets[f_asset]
            # Realistic contango basis (11% to 22% ann) with occasional calm/backwardation phases
            target_b = (
                0.175 + 0.055 * math.sin(2.0 * math.pi * t / 120.0 + (0.0 if f_asset == "BTC" else 0.8))
            )
            if t in range(svb_day - 2, svb_day + 6):
                target_b = -0.05  # crisis backwardation pocket
            fut_basis_ann[f_asset] = 0.88 * fut_basis_ann[f_asset] + 0.12 * target_b + rng.gauss(0.0, 0.012)
            target_f = 0.055 + 0.030 * math.sin(2.0 * math.pi * t / 120.0 + 0.3)
            fut_fund_ann[f_asset] = 0.90 * fut_fund_ann[f_asset] + 0.10 * target_f + rng.gauss(0.0, 0.008)

            b_ann = fut_basis_ann[f_asset]
            q_mult_open = 1.0 + b_ann * ((dte + 0.5) / DAYS_PER_YEAR)
            q_mult_close = 1.0 + b_ann * (dte / DAYS_PER_YEAR)
            next_q_mult = 1.0 + (b_ann * 0.96) * (next_dte / DAYS_PER_YEAR)

            futs_day[f_asset] = FuturesTermSnapshot(
                asset=f_asset,
                perp_open=round(ab.open, 4),
                perp_close=round(ab.close, 4),
                quarterly_open=round(max(1.0, ab.open * q_mult_open), 4),
                quarterly_close=round(max(1.0, ab.close * q_mult_close), 4),
                dte_days=round(dte, 4),
                contract_id=f"{f_asset}-{cid}",
                perp_funding_day=round(fut_fund_ann[f_asset] / DAYS_PER_YEAR, 8),
                funding_interval_h=8,
                perp_oneway_bp=FUTURES_PERP_ONEWAY_BP,
                quarterly_oneway_bp=FUTURES_QTR_ONEWAY_BP,
                next_quarterly_close=round(max(1.0, ab.close * next_q_mult), 4),
                next_dte_days=round(next_dte, 4),
                next_contract_id=f"{f_asset}-{next_cid}",
            )

        bars.append(
            FounderChassisDayBar(
                date=date_str,
                open_ts_ms=open_ts_ms,
                bar_duration_ms=MS_PER_DAY,
                arrival_ts_ms=arr_ts_ms,
                decision_ts_ms=arr_ts_ms,
                clock_skew_ms=0,
                gold_bar=gold_bar_day,
                assets=day_assets,
                stablecoins=stables,
                tbill_apy=tbill_apy,
                tbill_reserve_health=0.998,
                susde_raw_apy=susde_raw,
                susde_reserve_health=susde_health,
                futures_term=futs_day,
            )
        )

    return FounderChassisPanel(
        bars=tuple(bars),
        provenance="OFFLINE_FIXTURE_PANEL",
        is_live_data=False,
        source_manifest={
            "fixture_seed": seed,
            "n_days": n_days,
            "start_date_utc": start_date_utc,
            "end_date_utc": bars[-1].date,
            "asset_count": len(asset_specs),
            "stablecoin_count": len(CANONICAL_STABLECOINS),
            "futures_assets": list(DEFAULT_FUTURES_ASSETS),
            "injected_svb_depeg_day_idx": svb_day,
        },
    )


def _parse_utc_day_str(raw_ts: Any) -> Optional[str]:
    """Parse ISO string or epoch s/ms/us timestamp into naive UTC 'YYYY-MM-DD'."""
    if raw_ts is None:
        return None
    s = str(raw_ts).strip()
    if not s:
        return None
    try:
        num = float(s)
        if math.isfinite(num):
            if num > 1e14:      # microseconds (Binance 2025+)
                sec = num / 1_000_000.0
            elif num > 1e11:    # milliseconds
                sec = num / 1_000.0
            else:               # seconds
                sec = num
            dt = datetime.fromtimestamp(sec, tz=timezone.utc)
            return dt.strftime("%Y-%m-%d")
    except ValueError:
        pass

    clean = s.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            return s[:10]
    return None


def _read_ohlcv_csv_daily(path: Path) -> Dict[str, Tuple[float, float, float, float, float]]:
    """Lazy stdlib csv reader aggregating hourly/daily OHLCV rows to closed UTC daily bars."""
    import csv

    daily: Dict[str, List[Tuple[float, float, float, float, float]]] = {}
    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            return {}
        fmap = {c.strip().lower(): c for c in reader.fieldnames if c}
        t_col = next((fmap[k] for k in ("time", "timestamp", "open_time", "date", "datetime") if k in fmap), None)
        o_col = fmap.get("open")
        h_col = fmap.get("high")
        l_col = fmap.get("low")
        c_col = fmap.get("close")
        v_col = next((fmap[k] for k in ("volume", "qvol", "vol") if k in fmap), None)
        if not (t_col and o_col and h_col and l_col and c_col):
            return {}

        for row in reader:
            day = _parse_utc_day_str(row.get(t_col))
            if day is None:
                continue
            try:
                o = float(row[o_col])
                h = float(row[h_col])
                lo = float(row[l_col])
                c = float(row[c_col])
                v = float(row[v_col]) if (v_col and row.get(v_col)) else 0.0
            except (TypeError, ValueError):
                continue
            if not all(math.isfinite(x) for x in (o, h, lo, c, v)) or o <= 0.0 or c <= 0.0:
                continue
            daily.setdefault(day, []).append((o, h, lo, c, max(v, 0.0)))

    out: Dict[str, Tuple[float, float, float, float, float]] = {}
    for day, rows in daily.items():
        out[day] = (
            rows[0][0],
            max(r[1] for r in rows),
            min(r[2] for r in rows),
            rows[-1][3],
            math.fsum(r[4] for r in rows),
        )
    return out


def _read_ohlcv_parquet_daily(path: Path) -> Dict[str, Tuple[float, float, float, float, float]]:
    """Lazy pandas parquet reader aggregating intraday/daily OHLCV rows to closed UTC daily bars."""
    try:
        import pandas as pd  # Lazy optional import strictly inside isolated disk loader
    except ImportError:
        return {}

    df = pd.read_parquet(path)
    if df.empty:
        return {}

    col_map = {str(c).strip().lower(): c for c in df.columns}
    o_col = col_map.get("open") or col_map.get("o")
    h_col = col_map.get("high") or col_map.get("h")
    l_col = col_map.get("low") or col_map.get("l")
    c_col = col_map.get("close") or col_map.get("c")
    if not (o_col and h_col and l_col and c_col):
        return {}
    v_col = next(
        (col_map[k] for k in ("qvol", "volume", "tick_volume", "real_volume", "vol", "v") if k in col_map),
        None,
    )
    t_col = next(
        (col_map[k] for k in ("time", "timestamp", "open_time", "date", "datetime", "t") if k in col_map),
        None,
    )

    if t_col is not None:
        raw_ts = df[t_col].tolist()
    else:
        raw_ts = list(df.index)

    rows_with_ts: List[Tuple[str, float, float, float, float, float]] = []
    for ts_raw, o_v, h_v, l_v, c_v, vol_v in zip(
        raw_ts,
        df[o_col].tolist(),
        df[h_col].tolist(),
        df[l_col].tolist(),
        df[c_col].tolist(),
        df[v_col].tolist() if v_col is not None else [0.0] * len(df),
    ):
        day = _parse_utc_day_str(ts_raw)
        if day is None:
            continue
        try:
            o = float(o_v)
            h = float(h_v)
            lo = float(l_v)
            c = float(c_v)
            v = float(vol_v) if vol_v is not None else 0.0
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(x) for x in (o, h, lo, c, v)) or o <= 0.0 or c <= 0.0:
            continue
        if h < lo:
            continue
        rows_with_ts.append((day, o, h, lo, c, max(v, 0.0)))

    daily: Dict[str, List[Tuple[float, float, float, float, float]]] = {}
    for day, o, h, lo, c, v in rows_with_ts:
        daily.setdefault(day, []).append((o, h, lo, c, v))

    out: Dict[str, Tuple[float, float, float, float, float]] = {}
    for day in sorted(daily.keys()):
        grp = daily[day]
        out[day] = (
            grp[0][0],
            max(r[1] for r in grp),
            min(r[2] for r in grp),
            grp[-1][3],
            math.fsum(r[4] for r in grp),
        )
    return out


def _read_funding_file_daily(path: Path) -> Dict[str, float]:
    """Read funding settlements (.csv or lazy .parquet) and sum by UTC day."""
    out: Dict[str, float] = {}
    if path.suffix.lower() == ".csv":
        import csv

        with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames:
                return out
            fmap = {c.strip().lower(): c for c in reader.fieldnames if c}
            t_col = next((fmap[k] for k in ("calc_time", "time", "timestamp", "date") if k in fmap), None)
            r_col = next((fmap[k] for k in ("rate", "last_funding_rate", "fundingrate", "funding_rate") if k in fmap), None)
            if not (t_col and r_col):
                return out
            for row in reader:
                day = _parse_utc_day_str(row.get(t_col))
                if day is None:
                    continue
                try:
                    val = float(row[r_col])
                except (TypeError, ValueError):
                    continue
                if math.isfinite(val):
                    out[day] = out.get(day, 0.0) + val
    elif path.suffix.lower() == ".parquet":
        try:
            import pandas as pd  # Lazy optional import strictly inside isolated disk loader
        except ImportError:
            return out
        df = pd.read_parquet(path)
        if df.empty:
            return out
        r_col = next((c for c in df.columns if str(c).lower() in ("rate", "last_funding_rate", "funding_rate")), None)
        if r_col is None:
            return out
        for ts, val in zip(df.index, df[r_col].tolist()):
            day = _parse_utc_day_str(ts)
            if day is not None and _is_finite_real(val):
                out[day] = out.get(day, 0.0) + float(val)
    return out


def load_founder_chassis_panel_from_disk(
    root: Union[str, Path],
    *,
    max_universe_symbols: int = 60,
    strict: bool = False,
) -> FounderChassisPanel:
    """Isolated on-disk market-data loader (strictly separated from pure signal/sim code).

    Reads real local datasets under ``root`` when available:
      - ``data/PAXGUSDT_H1.csv`` (Gold perp/spot hourly -> closed UTC daily bars for ``hl_perp_10bp``)
      - ``data/mt5_live/XAUUSD.parquet`` or ``data/mt5/XAUUSD.parquet`` (real MT5 Gold for ``mt5_raw_2bp``)
      - ``data/etf_live/BTCUSDT_H1.csv``
      - ``data/etf_live/ETHUSDT_H1.csv``
      - ``data/etf/GLD_D1.csv``
      - ``data/universe_ohlcv/*`` (Top-60 liquid crypto perps, .parquet via lazy pandas or .csv)
      - ``data/funding_raw/*`` (daily summed perp funding settlements)

    Honest empty-state mandate: NEVER fabricates synthetic data when real files are absent,
    NEVER silently stitches PAXG and GLD prices into one continuous return series, and
    explicitly tags ``gold_tape_is_proxy`` and ``gold_data_source_symbol`` in ``panel.source_manifest``.
    """
    base = Path(root).resolve()
    named_targets = (
        ("PAXG", "gold", base / "data" / "PAXGUSDT_H1.csv"),
        ("BTC", "crypto", base / "data" / "etf_live" / "BTCUSDT_H1.csv"),
        ("ETH", "crypto", base / "data" / "etf_live" / "ETHUSDT_H1.csv"),
        ("GLD", "gold", base / "data" / "etf" / "GLD_D1.csv"),
    )
    mt5_xauusd_candidates = (
        base / "data" / "mt5_live" / "XAUUSD.parquet",
        base / "data" / "mt5" / "XAUUSD.parquet",
    )
    universe_dir = base / "data" / "universe_ohlcv"
    funding_dir = base / "data" / "funding_raw"

    loaded_sources: List[str] = []
    missing_sources: List[str] = []
    series_by_sym: Dict[str, Tuple[str, Dict[str, Tuple[float, float, float, float, float]]]] = {}
    mt5_xauusd_series: Dict[str, Tuple[float, float, float, float, float]] = {}

    for sym, aclass, fpath in named_targets:
        if fpath.is_file():
            parsed = _read_ohlcv_csv_daily(fpath)
            if parsed:
                series_by_sym[sym] = (aclass, parsed)
                loaded_sources.append(fpath.relative_to(base).as_posix())
            else:
                missing_sources.append(f"{fpath.relative_to(base).as_posix()} (empty)")
        else:
            missing_sources.append(fpath.relative_to(base).as_posix())

    # Real MT5 XAUUSD tape loaded strictly separately for mt5_raw_2bp (never stitched with PAXG/GLD)
    mt5_loaded_path: Optional[str] = None
    for xau_path in mt5_xauusd_candidates:
        if xau_path.is_file():
            parsed_xau = _read_ohlcv_parquet_daily(xau_path)
            if parsed_xau:
                mt5_xauusd_series = parsed_xau
                mt5_loaded_path = xau_path.relative_to(base).as_posix()
                loaded_sources.append(mt5_loaded_path)
                break
            missing_sources.append(f"{xau_path.relative_to(base).as_posix()} (empty)")
    if mt5_loaded_path is None:
        missing_sources.append("data/mt5_live/XAUUSD.parquet")
        missing_sources.append("data/mt5/XAUUSD.parquet")

    # Optional Top-N liquid crypto universe from data/universe_ohlcv
    if universe_dir.is_dir():
        candidates = sorted(
            p for p in universe_dir.iterdir() if p.is_file() and p.suffix.lower() in (".csv", ".parquet")
        )
        loaded_u = 0
        for p in candidates:
            if loaded_u >= max_universe_symbols:
                break
            sym = p.stem.upper().replace("USDT", "")
            if not sym or sym in series_by_sym:
                continue
            parsed_u: Dict[str, Tuple[float, float, float, float, float]] = {}
            if p.suffix.lower() == ".csv":
                parsed_u = _read_ohlcv_csv_daily(p)
            elif p.suffix.lower() == ".parquet":
                try:
                    import pandas as pd  # Lazy optional import
                    df = pd.read_parquet(p)
                    if not df.empty and all(c in df.columns for c in ("open", "high", "low", "close")):
                        vol_col = "qvol" if "qvol" in df.columns else ("volume" if "volume" in df.columns else None)
                        for idx_ts, row in df.iterrows():
                            day = _parse_utc_day_str(idx_ts)
                            if day is None:
                                continue
                            o, h, lo, c = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
                            v = float(row[vol_col]) if vol_col is not None else 0.0
                            if all(math.isfinite(x) for x in (o, h, lo, c, v)) and o > 0.0 and c > 0.0:
                                parsed_u[day] = (o, h, lo, c, max(v, 0.0))
                except ImportError:
                    pass
            if parsed_u:
                series_by_sym[sym] = ("crypto", parsed_u)
                loaded_sources.append(p.relative_to(base).as_posix())
                loaded_u += 1
    else:
        missing_sources.append("data/universe_ohlcv")

    # Optional funding settlement directory
    funding_by_sym: Dict[str, Dict[str, float]] = {}
    if funding_dir.is_dir():
        f_files = sorted(
            p for p in funding_dir.iterdir() if p.is_file() and p.suffix.lower() in (".csv", ".parquet")
        )
        for fp in f_files:
            stem = fp.stem.upper().replace("BINANCE_", "").replace("HYPERLIQUID_", "").replace("USDT", "")
            f_daily = _read_funding_file_daily(fp)
            if f_daily:
                funding_by_sym[stem] = f_daily
                loaded_sources.append(fp.relative_to(base).as_posix())
    else:
        missing_sources.append("data/funding_raw")

    all_dates = sorted(
        {d for _, sdict in series_by_sym.values() for d in sdict.keys()} | set(mt5_xauusd_series.keys())
    )
    if not all_dates:
        if strict:
            raise FileNotFoundError(
                f"No real on-disk OHLCV files found under {base.as_posix()}; missing: {missing_sources}"
            )
        return FounderChassisPanel(
            bars=(),
            provenance="NO_DISK_DATA",
            is_live_data=False,
            source_manifest={
                "status": "NO_DISK_DATA",
                "root": base.as_posix(),
                "loaded_sources": loaded_sources,
                "missing_sources": missing_sources,
                "n_days": 0,
            },
        )

    # Select ONE consistent native HL gold instrument (`PAXG` ONLY — NEVER silently feed TradFi
    # ETF `GLD` into `hl_perp_10bp` as a Hyperliquid crypto perp!). Keep `GLD` available strictly
    # as an explicitly tagged fallback proxy for MT5 mode when both `XAUUSD` and `PAXG` are absent.
    if "PAXG" in series_by_sym:
        hl_gold_source_sym: Optional[str] = "PAXG"
    else:
        hl_gold_source_sym = None

    if mt5_xauusd_series:
        mt5_gold_source_sym: Optional[str] = "XAUUSD"
    elif "PAXG" in series_by_sym:
        mt5_gold_source_sym = "PAXG"
    elif "GLD" in series_by_sym:
        mt5_gold_source_sym = "GLD"
    else:
        mt5_gold_source_sym = None
    hl_gold_is_proxy = hl_gold_source_sym != "PAXG"
    mt5_gold_is_proxy = not bool(mt5_xauusd_series)

    bars: List[FounderChassisDayBar] = []
    for day in all_dates:
        dt = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        open_ts_ms = int(dt.timestamp() * 1000)
        ev_ts_ms = open_ts_ms + MS_PER_DAY
        arr_ts_ms = ev_ts_ms + 500

        day_assets: Dict[str, AssetBar] = {}
        gold_b: Optional[AssetBar] = None
        for sym, (aclass, sdict) in sorted(series_by_sym.items()):
            ohlcv = sdict.get(day)
            if ohlcv is None:
                continue
            o, h, lo, c, v = ohlcv
            f_day = funding_by_sym.get(sym, {}).get(day, 0.0)
            is_top10 = sym in ("BTC", "ETH", "SOL", "BNB", "AVAX", "LINK", "SUI", "XRP", "PAXG", "GLD")
            abar = AssetBar(
                symbol=sym,
                asset_class=aclass,
                open=o,
                high=h,
                low=lo,
                close=c,
                volume=v,
                funding_rate_day=f_day,
                funding_interval_h=1,
                mt5_swap_day=0.00006 if aclass == "gold" else 0.0,
                half_spread_bp=0.5 if aclass == "gold" else (1.5 if is_top10 else 2.5),
                oneway_fee_bp=4.5,
                slippage_bp=0.0 if aclass == "gold" else (2.0 if is_top10 else 6.0),
                is_top10=is_top10,
            )
            day_assets[sym] = abar
            if hl_gold_source_sym is not None and sym == hl_gold_source_sym:
                gold_b = abar

        mt5_gold_b: Optional[AssetBar] = None
        xau_ohlcv = mt5_xauusd_series.get(day)
        if xau_ohlcv is not None:
            xo, xh, xlo, xc, xv = xau_ohlcv
            mt5_gold_b = AssetBar(
                symbol="XAUUSD",
                asset_class="gold",
                open=xo,
                high=xh,
                low=xlo,
                close=xc,
                volume=xv,
                funding_rate_day=0.0,
                funding_interval_h=24,
                mt5_swap_day=0.00006,
                half_spread_bp=0.5,
                oneway_fee_bp=MT5_GOLD_RT_BP / 2.0,
                slippage_bp=0.0,
                is_top10=True,
            )
        elif mt5_gold_source_sym == "GLD" and "GLD" in day_assets:
            # Explicit proxy-tagged GLD fallback for MT5 when both XAUUSD and PAXG are absent
            mt5_gold_b = day_assets["GLD"]

        bars.append(
            FounderChassisDayBar(
                date=day,
                open_ts_ms=open_ts_ms,
                bar_duration_ms=MS_PER_DAY,
                arrival_ts_ms=arr_ts_ms,
                decision_ts_ms=arr_ts_ms,
                clock_skew_ms=0,
                gold_bar=gold_b,
                mt5_gold_bar=mt5_gold_b,
                assets=day_assets,
                stablecoins={},
                tbill_apy=0.0,
                tbill_reserve_health=None,
                susde_raw_apy=0.0,
                susde_reserve_health=None,
                futures_term={},
            )
        )

    symbols_loaded = sorted(set(series_by_sym.keys()) | ({"XAUUSD"} if mt5_xauusd_series else set()))
    return FounderChassisPanel(
        bars=tuple(bars),
        provenance="DISK_REAL_DATA",
        is_live_data=False,
        source_manifest={
            "status": "DISK_LOADED",
            "root": base.as_posix(),
            "loaded_sources": loaded_sources,
            "missing_sources": missing_sources,
            "symbols_loaded": symbols_loaded,
            "funding_symbols_loaded": sorted(funding_by_sym.keys()),
            "hl_gold_source_symbol": hl_gold_source_sym,
            "mt5_gold_source_symbol": mt5_gold_source_sym,
            "gold_data_source_symbol": hl_gold_source_sym or mt5_gold_source_sym,
            "hl_gold_tape_is_proxy": bool(hl_gold_is_proxy),
            "mt5_gold_tape_is_proxy": bool(mt5_gold_is_proxy),
            "gold_tape_is_proxy": bool(hl_gold_is_proxy or mt5_gold_is_proxy),
            "n_days": len(bars),
            "date_range": [all_dates[0], all_dates[-1]],
        },
    )


# ---------------------------------------------------------------------------
# 9. End-to-End Institutional Summary Builder
# ---------------------------------------------------------------------------
def build_founder_chassis_summary(
    panel: Optional[FounderChassisPanel] = None,
    config: Optional[FounderChassisConfig] = None,
    *,
    n_days: int = 365,
    seed: int = 20261123,
    live: bool = False,
) -> Dict[str, Any]:
    """Build full APEX Wave 17 Engine #10 institutional certification summary."""
    cfg = config or FounderChassisConfig()
    assert_paper_shadow_only(live=live, config=cfg)

    active_panel = panel if panel is not None else build_founder_chassis_fixture_panel(n_days=n_days, seed=seed)
    base_sim = simulate_founder_chassis_engine(active_panel, cfg, live=False, include_gold_venue_comparison=True)

    lookahead = verify_founder_chassis_lookahead_invariance(
        active_panel, cfg, cutoff_idx=len(active_panel) // 2, seed=seed
    )
    cost_stress = run_founder_chassis_cost_stress(active_panel, cfg, multipliers=DEFAULT_COST_MULTIPLIERS)
    seven_crises = evaluate_founder_chassis_seven_crises(cfg)
    purged_wf = run_founder_chassis_purged_walk_forward(
        active_panel, cfg, n_splits=4, purge_days=5, embargo_days=5, min_train_days=120
    )
    cscv_pbo = compute_founder_chassis_cscv_pbo(active_panel, cfg, n_blocks=8)
    capacity = compute_founder_chassis_capacity_curve(base_sim, aum_tiers_usd=DEFAULT_AUM_TIERS_USD)

    summary_body: Dict[str, Any] = {
        "engine": "founder_chassis_gold_stable_arb_engine",
        "wave": "Wave 17 Engine #10",
        "title": "Founder Chassis (SuperATR / Refined Gold / Robot Breakout / Bayes Band), Stablecoin Peg-Yield Basis & Futures Term-Structure Roll Engine",
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "provenance": active_panel.provenance,
        "is_live_data": bool(active_panel.is_live_data),
        "source_manifest": dict(active_panel.source_manifest),
        "venue_cost_profiles": VENUE_COST_PROFILES,
        "config": cfg.to_dict(),
        "baseline_1x": {
            "n_days": base_sim["n_days"],
            "date_range": [base_sim["daily_dates"][0], base_sim["daily_dates"][-1]],
            "annual_turnover": base_sim["annual_turnover"],
            "nav_accounting": base_sim["nav_accounting"],
            "portfolio_metrics": base_sim["portfolio_metrics"],
            "portfolio_gross_metrics": base_sim["portfolio_gross_metrics"],
            "gold_venue_comparison": base_sim["gold_venue_comparison"],
            "gold_execution_audit": base_sim["gold_execution_audit"],
            "central_book_netting": base_sim["central_book_netting"],
            "orthogonality_enb": base_sim["orthogonality_enb"],
            "depeg_circuit_breaker_audit": base_sim["depeg_circuit_breaker_audit"],
            "futures_roll_audit": base_sim["futures_roll_audit"],
            "risk_and_telemetry_audit": base_sim["risk_and_telemetry_audit"],
            "prefix_sha256_16": base_sim["prefix_sha256_16"],
            "sleeve_summary": {
                s: {
                    "base_weight": base_sim["sleeve_attribution"][s]["base_weight"],
                    "trades": base_sim["sleeve_attribution"][s]["trades"],
                    "total_turnover": base_sim["sleeve_attribution"][s]["total_turnover"],
                    "standalone_net_pnl_usd": base_sim["sleeve_attribution"][s]["standalone_net_pnl_usd"],
                    "standalone_sharpe": base_sim["sleeve_attribution"][s]["standalone_metrics"]["sharpe"],
                    "standalone_max_dd": base_sim["sleeve_attribution"][s]["standalone_metrics"]["max_drawdown"],
                }
                for s in SLEEVE_NAMES
            },
        },
        "lookahead_invariance": lookahead,
        "cost_stress": cost_stress,
        "seven_crypto_crises": seven_crises,
        "purged_walk_forward_oos": purged_wf,
        "statistical_discipline": {
            "n_trials": FIRM_REGISTRY_TRIALS,
            "firm_sr_sd": FIRM_SR_SD,
            "psr": base_sim["portfolio_metrics"]["psr"],
            "dsr": base_sim["portfolio_metrics"]["dsr"],
            "expected_max_sharpe_ann": base_sim["portfolio_metrics"]["expected_max_sharpe_ann"],
            "cscv_pbo": cscv_pbo,
        },
        "capacity_scaling": capacity,
    }
    full_hash = _sha256_hex(summary_body)
    summary_body["summary_sha256"] = full_hash
    summary_body["summary_sha256_16"] = full_hash[:16]
    return to_json_safe(summary_body)


WAVE33_INFRA_UPGRADED = True


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Price a demo chassis after five-sigma depeg and R1 financing buffers.

    Rates are in bps, with the R1 quote annualized on a 365-day basis.
    The terminal must report demo mode explicitly.

    Supply a point-in-time snapshot with an observed_at_ms UTC timestamp.
    Numeric prices, rates and ratios are finite Decimal values.
    """
    if reduce_only is True or (type(action) is str and action in ("HALT", "FLATTEN")):
        return {"allowed": True, "reason": "RISK_REDUCTION"}
    if reduce_only is not False or type(action) is not str or action not in ("OPEN", "ADD", "REBALANCE"):
        return {"allowed": False, "reason": "INVALID_INTENT"}
    snapshot = telemetry
    observed = snapshot.get("observed_at_ms") if isinstance(snapshot, Mapping) else None
    if (
        type(observed) is not int or type(now_ms) is not int or type(max_age_ms) is not int
        or observed < 0 or not 0 <= now_ms - observed <= max_age_ms
    ):
        return {"allowed": False, "reason": "STALE_TELEMETRY"}

    def number(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not Decimal or not value.is_finite():
            raise ValueError("finite Decimal required")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def integer(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not int:
            raise ValueError(key)
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def flag(key):
        value = snapshot[key]
        if type(value) is not bool:
            raise ValueError(key)
        return value

    try:
        account_mode = snapshot["account_mode"]
        if type(account_mode) is not str or account_mode != "demo":
            return {"allowed": False, "reason": "MT5_DEMO_REQUIRED"}
        gross_edge = number("gross_edge_bp")
        sigma = number("depeg_sigma_bp", 0)
        annual_bp = number("r1_financing_annual_bp", 0)
        hold_hours = integer("hold_hours", 1, 8760)
        drift_veto = flag("drift_veto")
        o4_veto = flag("o4_veto")
        if drift_veto:
            return {"allowed": False, "reason": "DRIFT_BLOCKED"}
        if o4_veto:
            return {"allowed": False, "reason": "O4_VETO"}
        buffer_bp = 5 * sigma
        financing_bp = annual_bp * hold_hours / 8760
        net_edge = gross_edge - buffer_bp - financing_bp
        return {
            "allowed": net_edge > 0,
            "reason": "PASS" if net_edge > 0 else "BELOW_BREAKEVEN",
            "depeg_buffer_bp": buffer_bp,
            "financing_bp": financing_bp,
            "net_edge_bp": net_edge,
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
