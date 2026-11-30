"""APEX Wave 15 System Engine #1 — Cross-Venue Automated Margin, Collateral &
Liquidation-Avoidance Auto-Rebalancer.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §4, §6)
================================================================================

1. Economic Problem: The Hidden Cross-Venue Arbitrage Liquidation Blowup
   Multi-venue delta-neutral arbitrage books (e.g., Long BTC-PERP on Venue A /
   Short BTC-PERP on Venue B across Hyperliquid, Binance, OKX, Bybit, Deribit)
   cannot cross-margin collateral between independent exchanges
   (`docs/GROUND_TRUTH.md` §1, §4; `AGENTS.md` §2).

   During a rapid +-20% to -45% price impulse, even when combined book delta is
   $0.00 and combined mark-to-market PnL is $0.00, the winning venue accumulates
   idle excess equity while the losing venue bleeds equity toward its
   Maintenance Margin (`MM_v`) and suffers forced liquidation + bankruptcy
   insurance-fund penalties + naked directional exposure on the surviving leg.

   During systemic stress (e.g., FTX 2022-11 withdrawal freeze, SVB/USDC
   2023-03 bridge pause, May 2021 / Mar 2020 L1/CEX congestion, Oct 2025
   thin-book ADL cascades), cross-venue withdrawal and bridge latency `L_{u->v}`
   spikes or freezes entirely, causing collateral transfers to arrive AFTER the
   losing leg has already been liquidated.

2. Exact Arithmetic, Units, Sign Conventions & Clock Domains
   - Monetary arithmetic: 100% exact `decimal.Decimal` with `ROUND_HALF_UP` to
     `$0.01` (`_CENT = Decimal("0.01")`) for all USD equity, margin, notional,
     transfer outflow, bridge/gas fee, net inflow, and execution-cost amounts.
     Zero binary floating-point accumulation in monetary conservation checks.
   - Sign conventions (`docs/GROUND_TRUTH.md` §1.1):
       * Signed position notional `N_v > 0` = Long, `N_v < 0` = Short.
       * Positive funding rate `r_v > 0` means longs pay shorts:
           funding_pnl_v = -N_v * r_v
         Annualization across venue clocks `h_v in {1, 4, 8}` (365-day year):
           A_fund(r_v, h_v) = r_v * (24 / h_v) * 365
       * Positive loss `L_t = -r_t`.
   - Clock domains (naive/UTC epoch milliseconds, `GROUND_TRUTH.md` §0.2, §2):
       * `event_ts_ms`: exchange mark/margin snapshot timestamp.
       * `arrival_ts_ms`: local receipt timestamp (`arrival_ts_ms >= event_ts_ms`).
       * `decision_ts_ms`: causal decision evaluation clock.
       * Fail-closed arrival & staleness gates:
           - `arrival_ts_ms < event_ts_ms` (clock inversion) -> `VENUE_TELEMETRY_STALE`
           - `arrival_ts_ms > decision_ts_ms` (future data)  -> `VENUE_TELEMETRY_STALE`
           - `decision_ts_ms - event_ts_ms > max_staleness_ms` (default 30,000 ms,
             matching `MAX_BBO_AGE_MS` in `GROUND_TRUTH.md` §6.1) -> `VENUE_TELEMETRY_STALE`
     Any venue failing telemetry validation (NaN, +-Inf, bool-as-number,
     negative equity, negative margin, stale/future timestamp) is flagged
     `VENUE_TELEMETRY_STALE` with `emergency_reduce_only = True`,
     `free_withdrawable_usd = 0.00`, `ttl_seconds = 0.00`, and NEVER selected
     as a collateral donor.

3. Venue Margin Health Ratio, Free Withdrawable Margin & Time-to-Liquidation
   For each venue `v` with nominal equity `E_raw_v >= 0`, collateral depeg
   haircut `d_coll_v in [0, 1)`, effective equity:
       E_v = quantize_usd(E_raw_v * (1 - d_coll_v))
   Maintenance Margin `MM_v >= 0`, Initial Margin `IM_v >= MM_v`, gross notional
   `G_v = |N_v|` (or explicit `gross_notional_usd >= |N_v|`), and directional
   risk notional `N_risk_v = max(|N_v|, 0.25 * G_v)`:

   - Margin Health Ratio (equity cushion above maintenance margin):
       h_v = (E_v - MM_v) / E_v        if E_v > 0
       h_v = 0                         if E_v <= 0
     Notice: `h_v = 1.0` when `MM_v = 0`; `h_v = 0.25` at `critical_buffer_pct`;
     `h_v <= 0.0` at or past forced liquidation (`E_v <= MM_v`).

   - Adverse fractional price move to liquidation (accounting conservatively
     for adverse MM growth on losing short legs):
       d_liq_v = max(0, (E_v - MM_v) / (N_risk_v + MM_v))

   - Strictly Causal Intraday Hourly Volatility (`sigma_v`, per sqrt(hour)):
     Updated recursively from closed bars `0..t` only (zero future peek):
       sigma_{t,hr}^2 = lambda * sigma_{t-1,hr}^2 + (1 - lambda) * (r_t^2 / dt_hr)
     floored at `min_sigma_hourly` (default `0.0025` = 0.25%/hr).

   - Time-to-Liquidation (`TTL_v`, in seconds) under a `z_tail`-sigma diffusive
     adverse impulse (`z_tail = 2.5` default):
       z_tail * sigma_v * sqrt(TTL_v / 3600) = d_liq_v
       ==>  TTL_v = min(MAX_TTL_SECONDS, 3600 * (d_liq_v / (z_tail * sigma_v))^2)
     If `N_risk_v == 0` and `MM_v == 0` (and valid telemetry, `E_v > 0`):
     `TTL_v = MAX_TTL_SECONDS` (finite 1-year cap so JSON stays strictly finite).

   - Venue Concentration Share:
       share_v = E_v / sum_{k in healthy} E_k
     Hard per-venue concentration cap: `share_v <= max_venue_concentration_pct`
     (default `0.35` = 35%).

   - Donor Free Withdrawable Margin (strictly protecting the donor venue):
       E_retain_v = max(MM_v / (1 - h_donor_floor),
                        IM_v / max_donor_im_util,
                        min_venue_reserve_usd)
       FreeWithdrawable_v = 0   if withdrawals_paused or not telemetry_valid
                                   or h_v <= h_donor_floor
                            else max(0, min(E_v - E_retain_v,
                                            E_v - IM_v,
                                            reported_withdrawable_v))

   - Recipient Margin Deficit (to restore `h_target`, default `0.55`):
       E_target_v = max(MM_v / (1 - h_target), IM_v / target_im_util)
       Deficit_v  = max(0, E_target_v - E_v)

4. Route Latency, Transfer Cost & Two-Mode Fail-Closed Protection
   For directed transfer route `r: u -> v`:
       L_{u->v} = (withdrawal_delay_s + bridge_settlement_s + deposit_credit_s)
                  * congestion_multiplier
       bps_fee(X) = quantize_usd(X * bridge_fee_bps / 10000)
       fee(X)     = bps_fee(X) + quantize_usd(gas_usd)
       inflow(X)  = X - fee(X)

   Exact cent-level USD conservation holds algebraically for every transfer and
   for portfolio totals:
       sum(outflows) == sum(inflows) + sum(fees)

   Mode 1 — `PLANNED_REBALANCE_TRANSFER` (Advisory-Only, NEVER Executes):
     Eligible when recipient `v` has `h_v in [critical_buffer_pct, warning_buffer_pct)`
     (or `IM_v / E_v > target_im_util`), `telemetry_valid = True`,
     `deposits_paused = False`, and there exists a donor `u` + route `r` with:
       - `u.telemetry_valid = True` and `u.withdrawals_paused = False`
       - `u.free_withdrawable_usd > 0`
       - `r.paused = False` and `r.congestion_multiplier <= max_congestion_multiplier`
       - `L_{u->v} < 0.35 * TTL_v` (`ttl_safety_fraction = 0.35`)
       - Post-transfer recipient equity obeys `share'_v <= 0.35` (`max_venue_concentration_pct`)
     Because `donors` (`h_u > 0.60`) and `recipients` (`h_v < 0.45`) are strictly
     disjoint, the transfer graph is bipartite and mathematically guaranteed
     cycle-free. Every transfer instruction is unconditionally tagged
     `approval_required = True`, `advisory_only = True`, `executed = False`.

   Mode 2 — `EMERGENCY_CROSS_VENUE_DELEVERAGE` (Paired Reduce-Only):
     Triggered immediately whenever ANY of the following hold for venue `v`:
       (a) `h_v < critical_buffer_pct` (`< 25%`), OR
       (b) `VENUE_TELEMETRY_STALE` (NaN/Inf/negative equity/stale/future ts), OR
       (c) `L_{u->v} >= 0.35 * TTL_v` across all eligible routes, OR
       (d) All donors have `withdrawals_paused = True` or zero withdrawable excess, OR
       (e) Bridges are paused/congested, `deposits_paused = True`, or concentration
           cap prevents covering the deficit.

     No-Mid-Fill Execution Realism (`GROUND_TRUTH.md` §6.2):
       One-way emergency close cost fraction on venue `v`:
         c_v = (half_spread_bp_v + taker_fee_bp_v + slippage_bp_v * slippage_mult) / 10000
       Exact closed-form reduction fraction `alpha* in (0, 1]` restoring
       `h'_v >= h_target` AFTER paying crisis execution cost `c_v * alpha * |N_v|`:
         alpha*_MM = (MM_v - (1 - h_target) * E_v)
                     / (MM_v - (1 - h_target) * c_v * |N_v|)
       (analogously checked for `IM_v` target utilization, clamped to `[0, 1]`,
       and set to `1.0` when `VENUE_TELEMETRY_STALE`, `E_v <= 0`, or denom <= 0).

     Delta-Neutrality Preservation:
       Distressed cuts are aggregated by direction (`long_cut`, `short_cut`),
       and the net directional imbalance is paired with proportional
       `reduce_only = True` reductions across open opposing (winning) venues
       so `net_delta_after == net_delta_before` to exact `$0.00` whenever
       opposing venue capacity is open.

5. Absolute Execution Safety Boundary
   - Pure Python standard library ONLY (`dataclasses`, `decimal`, `hashlib`,
     `json`, `math`, `re`, `typing`). Zero third-party imports, zero network I/O,
     zero disk I/O, zero wall-clock calls, zero signing or secret reads.
   - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `LIVE_ORDER_CAPABLE = False`,
     `FEE_SCHEDULE_VERIFIED = False`, `AUTO_TRANSFER_EXECUTED = False`.
   - Passing `live=True` to any entrypoint raises `PermissionError` immediately.
   - All returned dictionaries serialize strictly under RFC-8259
     (`json.dumps(..., allow_nan=False)`).
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
import hashlib
import json
import math
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union


# ---------------------------------------------------------------------------
# 0. Constitutional Safety & Policy Constants
# ---------------------------------------------------------------------------

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
fee_schedule_verified: bool = False
ADVISORY_ONLY: bool = True
AUTO_TRANSFER_EXECUTED: bool = False
PROVENANCE_TIER: str = "OFFLINE_CERTIFICATION_PREVIEW"
ENGINE_SCHEMA_VERSION: str = "APEX_WAVE15_CROSS_VENUE_MARGIN_REBALANCER_V1"

MODE_HEALTHY: str = "HEALTHY"
MODE_PLANNED_REBALANCE_TRANSFER: str = "PLANNED_REBALANCE_TRANSFER"
MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE: str = "EMERGENCY_CROSS_VENUE_DELEVERAGE"

FLAG_VENUE_TELEMETRY_STALE: str = "VENUE_TELEMETRY_STALE"
FLAG_VENUE_NEGATIVE_EQUITY: str = "VENUE_NEGATIVE_EQUITY"
FLAG_VENUE_NON_FINITE: str = "VENUE_TELEMETRY_NON_FINITE"
FLAG_VENUE_FUTURE_TIMESTAMP: str = "VENUE_FUTURE_TIMESTAMP_LOOKAHEAD"
FLAG_VENUE_CRITICAL_BUFFER: str = "VENUE_CRITICAL_BUFFER_BREACH"
FLAG_VENUE_WARNING_BUFFER: str = "VENUE_WARNING_BUFFER_BREACH"
FLAG_VENUE_CONCENTRATION_BREACH: str = "VENUE_CONCENTRATION_CAP_BREACH"
FLAG_WITHDRAWALS_PAUSED: str = "VENUE_WITHDRAWALS_PAUSED"
FLAG_DEPOSITS_PAUSED: str = "VENUE_DEPOSITS_PAUSED"
FLAG_TRADING_HALTED: str = "VENUE_TRADING_HALTED"
FLAG_COLLATERAL_DEPEG: str = "VENUE_COLLATERAL_DEPEG_ACTIVE"
FLAG_UNRESOLVED_INSTRUMENT: str = "VENUE_UNRESOLVED_INSTRUMENT"

_CENT: Decimal = Decimal("0.01")
_RATIO_QUANT: Decimal = Decimal("0.000001")
_BP_DIVISOR: Decimal = Decimal("10000")
_ZERO: Decimal = Decimal("0.00")
_ONE: Decimal = Decimal("1")
_DAYS_PER_YEAR: Decimal = Decimal("365")
_HOURS_PER_DAY: Decimal = Decimal("24")
_SECONDS_PER_HOUR: Decimal = Decimal("3600")
MAX_TTL_SECONDS: Decimal = Decimal("31536000.00")  # 365 days finite JSON cap

DEFAULT_CRITICAL_BUFFER_PCT: Decimal = Decimal("0.25")
DEFAULT_WARNING_BUFFER_PCT: Decimal = Decimal("0.45")
DEFAULT_TARGET_BUFFER_PCT: Decimal = Decimal("0.55")
DEFAULT_DONOR_FLOOR_BUFFER_PCT: Decimal = Decimal("0.60")
DEFAULT_MAX_VENUE_CONCENTRATION_PCT: Decimal = Decimal("0.35")
DEFAULT_TTL_SAFETY_FRACTION: Decimal = Decimal("0.35")
DEFAULT_MAX_STALENESS_MS: int = 30_000  # GROUND_TRUTH.md §6.1 MAX_BBO_AGE_MS
DEFAULT_MAX_CONGESTION_MULTIPLIER: Decimal = Decimal("4.00")
DEFAULT_TAIL_SIGMA_Z: Decimal = Decimal("2.50")
DEFAULT_MIN_SIGMA_HOURLY: Decimal = Decimal("0.0025")
DEFAULT_TARGET_IM_UTIL: Decimal = Decimal("0.75")
DEFAULT_MAX_DONOR_IM_UTIL: Decimal = Decimal("0.70")
DEFAULT_MIN_VENUE_RESERVE_USD: Decimal = Decimal("500.00")
DEFAULT_MIN_ORDER_USD: Decimal = Decimal("10.00")  # GROUND_TRUTH.md §1.1
DEFAULT_MIN_TRANSFER_USD: Decimal = Decimal("100.00")
DEFAULT_EWMA_LAMBDA: Decimal = Decimal("0.85")
DEFAULT_MAJOR_MMR: Decimal = Decimal("0.05")
DEFAULT_MAJOR_IMR: Decimal = Decimal("0.10")
DEFAULT_LIQ_PENALTY_NOTIONAL_FRAC: Decimal = Decimal("0.025")

VALID_FUNDING_INTERVALS_H: Tuple[int, ...] = (1, 4, 8)
VERIFIED_IN_FLIGHT_STATUSES = frozenset({"CONFIRMED_IN_FLIGHT", "SETTLING"})
_KNOWN_QUOTE_SUFFIXES: Tuple[str, ...] = ("USDT", "USDC", "BUSD", "USD", "PERP", "SWAP")
UNRESOLVED_INSTRUMENT_SENTINELS = frozenset({
    "",
    "UNKNOWN",
    "N/A",
    "NA",
    "NONE",
    "NULL",
    "UNRESOLVED",
})

# Base-tier unverified venue execution metadata (docs/GROUND_TRUTH.md §1.1-1.2, apex/venue_profiles.py)
VENUE_EXECUTION_PROFILES: Dict[str, Dict[str, Any]] = {
    "hyperliquid": {
        "venue": "hyperliquid",
        "label": "Hyperliquid",
        "taker_bp": Decimal("4.5"),
        "maker_bp": Decimal("1.5"),
        "slippage_bp": Decimal("2.0"),
        "half_spread_bp": Decimal("1.5"),
        "funding_interval_h": 1,
        "margin_currency": "USDC",
        "order_path": "paper_shadow_only",
        "live_order_capable": False,
        "fee_schedule_verified": False,
    },
    "binance": {
        "venue": "binance",
        "label": "Binance USD-M",
        "taker_bp": Decimal("5.0"),
        "maker_bp": Decimal("2.0"),
        "slippage_bp": Decimal("2.0"),
        "half_spread_bp": Decimal("1.0"),
        "funding_interval_h": 8,
        "margin_currency": "USDT",
        "order_path": "none",
        "live_order_capable": False,
        "fee_schedule_verified": False,
    },
    "okx": {
        "venue": "okx",
        "label": "OKX",
        "taker_bp": Decimal("5.0"),
        "maker_bp": Decimal("2.0"),
        "slippage_bp": Decimal("2.0"),
        "half_spread_bp": Decimal("1.5"),
        "funding_interval_h": 8,
        "margin_currency": "USDT",
        "order_path": "none",
        "live_order_capable": False,
        "fee_schedule_verified": False,
    },
    "bybit": {
        "venue": "bybit",
        "label": "Bybit",
        "taker_bp": Decimal("5.5"),
        "maker_bp": Decimal("2.0"),
        "slippage_bp": Decimal("2.0"),
        "half_spread_bp": Decimal("1.5"),
        "funding_interval_h": 8,
        "margin_currency": "USDT",
        "order_path": "none",
        "live_order_capable": False,
        "fee_schedule_verified": False,
    },
    "deribit": {
        "venue": "deribit",
        "label": "Deribit",
        "taker_bp": Decimal("5.0"),
        "maker_bp": Decimal("0.0"),
        "slippage_bp": Decimal("2.5"),
        "half_spread_bp": Decimal("2.0"),
        "funding_interval_h": 8,
        "margin_currency": "USDC",
        "order_path": "none",
        "live_order_capable": False,
        "fee_schedule_verified": False,
    },
    "intafaced": {
        "venue": "intafaced",
        "label": "Intafaced",
        "taker_bp": Decimal("4.5"),
        "maker_bp": Decimal("1.5"),
        "slippage_bp": Decimal("2.5"),
        "half_spread_bp": Decimal("2.0"),
        "funding_interval_h": 1,
        "margin_currency": "USDC",
        "order_path": "none",
        "live_order_capable": False,
        "fee_schedule_verified": False,
    },
}

MANDATORY_CRISIS_IDS: Tuple[str, ...] = (
    "black_thursday_2020",
    "may_2021_liquidation_crash",
    "luna_ust_contagion_2022",
    "ftx_venue_insolvency_2022",
    "usdc_depeg_2023",
    "yen_carry_shock_2024",
    "hl_adl_cascade_2025",
)


# ---------------------------------------------------------------------------
# 1. Zero-Trust Secret Guard, Execution Lock & Exact Decimal/JSON Helpers
# ---------------------------------------------------------------------------

_FORBIDDEN_EXACT_TOKENS = frozenset({
    "secret",
    "seed",
    "mnemonic",
    "passphrase",
    "keystore",
    "xprv",
    "wif",
    "nsec",
})

_FORBIDDEN_COMPACT_SUBSTRINGS: Tuple[str, ...] = (
    "privatekey",
    "privkey",
    "signingkey",
    "secretkey",
    "apisecret",
    "secret",
    "mnemonic",
    "passphrase",
    "seedphrase",
    "recoveryphrase",
    "walletseed",
    "masterseed",
    "hdseed",
    "masterkey",
    "rawkey",
    "keystore",
    "xprv",
)


def _is_forbidden_secret_key(key: Any) -> bool:
    """Return True if a mapping/field key name looks like a secret, key, seed, or mnemonic."""
    raw = str(key).strip()
    if not raw:
        return False
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw)
    normalized = re.sub(r"[^a-z0-9]+", "_", camel_split.lower()).strip("_")
    if not normalized:
        return False
    tokens = set(normalized.split("_"))
    if tokens & _FORBIDDEN_EXACT_TOKENS:
        return True
    compact = normalized.replace("_", "")
    return any(sub in compact for sub in _FORBIDDEN_COMPACT_SUBSTRINGS)


def assert_no_secrets(payload: Any, *, _path: str = "$") -> None:
    """Recursively reject any payload containing secret/key/seed/mnemonic keys.

    Raises ValueError naming ONLY the offending field path (never echoing values).
    """
    active_ids: Set[int] = set()

    def _walk(obj: Any, path: str) -> None:
        if obj is None or isinstance(obj, (str, bytes, bytearray, int, float, bool, Decimal)):
            return
        obj_id = id(obj)
        if obj_id in active_ids:
            return
        active_ids.add(obj_id)
        try:
            if isinstance(obj, Mapping):
                for k, v in obj.items():
                    key_str = str(k)
                    child_path = f"{path}.{key_str}"
                    if _is_forbidden_secret_key(key_str):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in margin rebalancer payload at {child_path}"
                        )
                    _walk(v, child_path)
            elif is_dataclass(obj) and not isinstance(obj, type):
                for f in fields(obj):
                    child_path = f"{path}.{f.name}"
                    if _is_forbidden_secret_key(f.name):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in margin rebalancer payload at {child_path}"
                        )
                    _walk(getattr(obj, f.name), child_path)
            elif isinstance(obj, (list, tuple, set, frozenset)):
                for idx, item in enumerate(obj):
                    _walk(item, f"{path}[{idx}]")
        finally:
            active_ids.discard(obj_id)

    _walk(payload, _path)


def assert_paper_shadow_only(*, live: bool = False) -> None:
    """Fail-closed constitutional lock: raises PermissionError on any live=True request."""
    if not isinstance(live, bool):
        raise PermissionError(
            f"Fail-closed PAPER_SHADOW_ONLY lock: live parameter must be False bool, got {live!r}"
        )
    if live:
        raise PermissionError(
            "Cross-Venue Margin Rebalancer is strictly PAPER_SHADOW_ONLY "
            "(LIVE_ORDER_CAPABLE=False, AUTO_TRANSFER_EXECUTED=False). "
            "Live execution and autonomous fund transfers are constitutionally prohibited."
        )


def _parse_decimal_strict(value: Any) -> Optional[Decimal]:
    """Parse int, float, Decimal, or numeric string to finite Decimal; return None if invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            d = Decimal(s)
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    return None


def _require_decimal(value: Any, name: str) -> Decimal:
    d = _parse_decimal_strict(value)
    if d is None:
        raise ValueError(f"{name} must be a finite real number, got {value!r}")
    return _normalize_zero_dec(d)


def _require_int_ts(value: Any) -> Optional[int]:
    """Parse non-negative integer epoch ms timestamp; reject bool/float-with-fraction/NaN."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0.0 or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, Decimal):
        if not value.is_finite() or value < 0 or value != value.to_integral_value():
            return None
        return int(value)
    return None


def _normalize_zero_dec(d: Decimal) -> Decimal:
    return Decimal("0") if d == 0 else d


def quantize_usd(value: Union[Decimal, int, float, str]) -> Decimal:
    """Exact USD quantization to $0.01 using ROUND_HALF_UP (normalizing -0.00 -> 0.00)."""
    d = value if isinstance(value, Decimal) else _require_decimal(value, "usd_amount")
    if not d.is_finite():
        raise ValueError(f"Non-finite USD Decimal: {d!r}")
    q = d.quantize(_CENT, rounding=ROUND_HALF_UP)
    return _ZERO if q == 0 else q


def quantize_ratio(value: Union[Decimal, int, float, str]) -> Decimal:
    """Quantize ratio/percentage to 6 decimal places using ROUND_HALF_UP."""
    d = value if isinstance(value, Decimal) else _require_decimal(value, "ratio")
    if not d.is_finite():
        raise ValueError(f"Non-finite ratio Decimal: {d!r}")
    q = d.quantize(_RATIO_QUANT, rounding=ROUND_HALF_UP)
    return Decimal("0.000000") if q == 0 else q


def _dec_to_float(d: Decimal) -> float:
    if not d.is_finite():
        raise ValueError(f"Non-finite Decimal encountered during JSON export: {d!r}")
    v = float(d)
    if not math.isfinite(v):
        raise ValueError(f"Decimal overflowed finite float during JSON export: {d!r}")
    return 0.0 if v == 0.0 else v


def _usd_str(d: Decimal) -> str:
    return f"{quantize_usd(d):.2f}"


def _sanitize_json(obj: Any) -> Any:
    """Convert nested structures to strict RFC-8259 JSON primitives, rejecting NaN/Inf."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        return _dec_to_float(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float encountered during JSON sanitization: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _sanitize_json(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    raise TypeError(f"Unsupported type for strict RFC-8259 JSON: {type(obj).__name__}")


def dumps_strict_json(obj: Any) -> str:
    """Serialize strictly under RFC-8259 (`allow_nan=False`, deterministic sorted keys)."""
    return json.dumps(_sanitize_json(obj), allow_nan=False, sort_keys=True, separators=(",", ":"))


def _sha256_hex(payload: Any) -> str:
    return hashlib.sha256(dumps_strict_json(payload).encode("utf-8")).hexdigest()


def _deterministic_cloid(seed_payload: Any) -> str:
    """Deterministic 34-char Hyperliquid-compatible client order ID (`0x` + 32 lowercase hex)."""
    return "0x" + _sha256_hex(seed_payload)[:32]


def _normalize_venue(venue: Any) -> str:
    if not isinstance(venue, str) or not venue.strip():
        raise ValueError(f"venue must be a non-empty string, got {venue!r}")
    return venue.strip().lower()


def _is_canonical_matchable_instrument(instrument: Any) -> bool:
    """Return True iff `instrument` is a recognized, non-sentinel canonical asset identifier.

    Placeholders (`"", "UNKNOWN", "N/A", "NA", "NONE", "NULL", "UNRESOLVED"`) are
    strictly non-matchable and MUST NEVER pair as counter-legs.
    """
    if not isinstance(instrument, str):
        return False
    norm = instrument.strip().upper()
    if not norm or norm in UNRESOLVED_INSTRUMENT_SENTINELS:
        return False
    return any(ch.isalnum() for ch in norm)


def _canonical_instrument(symbol: Any) -> str:
    """Normalize venue-specific contract symbols (e.g. 'BTC-PERP', 'BTCUSDT', 'BTC/USDT:USDT') to base asset.

    Returns `"UNKNOWN"` for empty, non-string, punctuation-only, or placeholder sentinel values
    (`"", "UNKNOWN", "N/A", "NONE", "NULL", "UNRESOLVED"`). `"UNKNOWN"` is strictly non-matchable.
    """
    if not isinstance(symbol, str):
        return "UNKNOWN"
    raw = symbol.strip().upper()
    if not raw or raw in UNRESOLVED_INSTRUMENT_SENTINELS:
        return "UNKNOWN"
    s = raw
    if ":" in s:
        left, right = s.split(":", 1)
        if "/" not in left and "-" not in left and "_" not in left and len(left) <= 5 and right:
            s = right
        else:
            s = left
    if s.startswith("N/A") and (len(s) == 3 or not s[3].isalnum()):
        return "UNKNOWN"
    for delim in ("/", "-", "_"):
        if delim in s:
            s = s.split(delim, 1)[0]
    s = s.strip()
    if not s or s in UNRESOLVED_INSTRUMENT_SENTINELS:
        return "UNKNOWN"
    for suf in _KNOWN_QUOTE_SUFFIXES:
        if s.endswith(suf) and len(s) > len(suf):
            s = s[: -len(suf)]
            break
    s = s.strip()
    if not s or s in UNRESOLVED_INSTRUMENT_SENTINELS or not any(ch.isalnum() for ch in s):
        return "UNKNOWN"
    return s


def _venue_profile(venue: str) -> Dict[str, Any]:
    v = _normalize_venue(venue)
    if v in VENUE_EXECUTION_PROFILES:
        return VENUE_EXECUTION_PROFILES[v]
    return {
        "venue": v,
        "label": v.upper(),
        "taker_bp": Decimal("5.5"),
        "maker_bp": Decimal("2.0"),
        "slippage_bp": Decimal("6.0"),  # Conservative non-top-10 fallback (GROUND_TRUTH §1.1)
        "half_spread_bp": Decimal("2.5"),
        "funding_interval_h": 8,
        "margin_currency": "USDC",
        "order_path": "none",
        "live_order_capable": False,
        "fee_schedule_verified": False,
    }


def annualize_funding_rate_dec(rate_per_interval: Decimal, interval_h: int) -> Decimal:
    """Normalize per-settlement funding rate to simple 365-day annualized rate on venue clock."""
    if int(interval_h) not in VALID_FUNDING_INTERVALS_H:
        raise ValueError(f"interval_h must be in {VALID_FUNDING_INTERVALS_H}, got {interval_h!r}")
    return quantize_ratio(
        rate_per_interval * (_HOURS_PER_DAY / Decimal(int(interval_h))) * _DAYS_PER_YEAR
    )


# ---------------------------------------------------------------------------
# 2. Configuration & Domain Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RebalancerConfig:
    """Validated fail-closed policy parameters for the Cross-Venue Margin Rebalancer."""

    critical_buffer_pct: Decimal = DEFAULT_CRITICAL_BUFFER_PCT
    warning_buffer_pct: Decimal = DEFAULT_WARNING_BUFFER_PCT
    target_buffer_pct: Decimal = DEFAULT_TARGET_BUFFER_PCT
    donor_floor_buffer_pct: Decimal = DEFAULT_DONOR_FLOOR_BUFFER_PCT
    max_venue_concentration_pct: Decimal = DEFAULT_MAX_VENUE_CONCENTRATION_PCT
    ttl_safety_fraction: Decimal = DEFAULT_TTL_SAFETY_FRACTION
    max_staleness_ms: int = DEFAULT_MAX_STALENESS_MS
    max_congestion_multiplier: Decimal = DEFAULT_MAX_CONGESTION_MULTIPLIER
    tail_sigma_z: Decimal = DEFAULT_TAIL_SIGMA_Z
    min_sigma_hourly: Decimal = DEFAULT_MIN_SIGMA_HOURLY
    target_im_util: Decimal = DEFAULT_TARGET_IM_UTIL
    max_donor_im_util: Decimal = DEFAULT_MAX_DONOR_IM_UTIL
    min_venue_reserve_usd: Decimal = DEFAULT_MIN_VENUE_RESERVE_USD
    min_order_usd: Decimal = DEFAULT_MIN_ORDER_USD
    min_transfer_usd: Decimal = DEFAULT_MIN_TRANSFER_USD

    def __post_init__(self) -> None:
        crit = _require_decimal(self.critical_buffer_pct, "critical_buffer_pct")
        warn = _require_decimal(self.warning_buffer_pct, "warning_buffer_pct")
        targ = _require_decimal(self.target_buffer_pct, "target_buffer_pct")
        dfloor = _require_decimal(self.donor_floor_buffer_pct, "donor_floor_buffer_pct")
        conc = _require_decimal(self.max_venue_concentration_pct, "max_venue_concentration_pct")
        ttl_f = _require_decimal(self.ttl_safety_fraction, "ttl_safety_fraction")
        cong = _require_decimal(self.max_congestion_multiplier, "max_congestion_multiplier")
        z_tail = _require_decimal(self.tail_sigma_z, "tail_sigma_z")
        min_sig = _require_decimal(self.min_sigma_hourly, "min_sigma_hourly")
        t_im = _require_decimal(self.target_im_util, "target_im_util")
        d_im = _require_decimal(self.max_donor_im_util, "max_donor_im_util")
        min_res = quantize_usd(_require_decimal(self.min_venue_reserve_usd, "min_venue_reserve_usd"))
        min_ord = quantize_usd(_require_decimal(self.min_order_usd, "min_order_usd"))
        min_tx = quantize_usd(_require_decimal(self.min_transfer_usd, "min_transfer_usd"))

        stale_ms = _require_int_ts(self.max_staleness_ms)
        if stale_ms is None:
            raise ValueError(f"max_staleness_ms must be a non-negative int, got {self.max_staleness_ms!r}")

        if not (Decimal("0") < crit < warn <= targ <= dfloor < Decimal("1")):
            raise ValueError(
                "Require 0 < critical_buffer_pct < warning_buffer_pct <= "
                f"target_buffer_pct <= donor_floor_buffer_pct < 1; got "
                f"({crit}, {warn}, {targ}, {dfloor})"
            )
        if not (Decimal("0") < conc <= Decimal("1")):
            raise ValueError(f"max_venue_concentration_pct must be in (0, 1], got {conc}")
        if not (Decimal("0") < ttl_f < Decimal("1")):
            raise ValueError(f"ttl_safety_fraction must be in (0, 1), got {ttl_f}")
        if cong < Decimal("1"):
            raise ValueError(f"max_congestion_multiplier must be >= 1, got {cong}")
        if z_tail <= Decimal("0") or min_sig <= Decimal("0"):
            raise ValueError("tail_sigma_z and min_sigma_hourly must be > 0")
        if not (Decimal("0") < d_im <= t_im <= Decimal("0.95")):
            raise ValueError(f"Require 0 < max_donor_im_util <= target_im_util <= 0.95, got ({d_im}, {t_im})")
        if min_res < _ZERO or min_ord < _ZERO or min_tx < _ZERO:
            raise ValueError("min_venue_reserve_usd, min_order_usd, min_transfer_usd must be >= 0")

        object.__setattr__(self, "critical_buffer_pct", crit)
        object.__setattr__(self, "warning_buffer_pct", warn)
        object.__setattr__(self, "target_buffer_pct", targ)
        object.__setattr__(self, "donor_floor_buffer_pct", dfloor)
        object.__setattr__(self, "max_venue_concentration_pct", conc)
        object.__setattr__(self, "ttl_safety_fraction", ttl_f)
        object.__setattr__(self, "max_staleness_ms", stale_ms)
        object.__setattr__(self, "max_congestion_multiplier", cong)
        object.__setattr__(self, "tail_sigma_z", z_tail)
        object.__setattr__(self, "min_sigma_hourly", min_sig)
        object.__setattr__(self, "target_im_util", t_im)
        object.__setattr__(self, "max_donor_im_util", d_im)
        object.__setattr__(self, "min_venue_reserve_usd", min_res)
        object.__setattr__(self, "min_order_usd", min_ord)
        object.__setattr__(self, "min_transfer_usd", min_tx)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "critical_buffer_pct": _dec_to_float(self.critical_buffer_pct),
            "warning_buffer_pct": _dec_to_float(self.warning_buffer_pct),
            "target_buffer_pct": _dec_to_float(self.target_buffer_pct),
            "donor_floor_buffer_pct": _dec_to_float(self.donor_floor_buffer_pct),
            "max_venue_concentration_pct": _dec_to_float(self.max_venue_concentration_pct),
            "ttl_safety_fraction": _dec_to_float(self.ttl_safety_fraction),
            "max_staleness_ms": int(self.max_staleness_ms),
            "max_congestion_multiplier": _dec_to_float(self.max_congestion_multiplier),
            "tail_sigma_z": _dec_to_float(self.tail_sigma_z),
            "min_sigma_hourly": _dec_to_float(self.min_sigma_hourly),
            "target_im_util": _dec_to_float(self.target_im_util),
            "max_donor_im_util": _dec_to_float(self.max_donor_im_util),
            "min_venue_reserve_usd": _dec_to_float(self.min_venue_reserve_usd),
            "min_order_usd": _dec_to_float(self.min_order_usd),
            "min_transfer_usd": _dec_to_float(self.min_transfer_usd),
        }


@dataclass(frozen=True)
class VenueMarginSnapshot:
    """Point-in-time venue collateral, margin, position, and telemetry snapshot.

    Raw numeric/timestamp fields are intentionally accepted as `Any` so
    `assess_cross_venue_margin_health` can detect NaN/Inf/negative equity/stale
    timestamps and emit a deterministic fail-closed `VENUE_TELEMETRY_STALE`
    assessment rather than silently defaulting or crashing mid-cycle.
    """

    venue: str
    equity_usd: Any
    maintenance_margin_usd: Any
    initial_margin_usd: Any = None
    net_notional_usd: Any = Decimal("0.00")
    gross_notional_usd: Any = None
    symbol: str = "BTC-PERP"
    intraday_vol_hourly: Any = Decimal("0.015")
    event_ts_ms: Any = 0
    arrival_ts_ms: Any = None
    withdrawals_paused: bool = False
    deposits_paused: bool = False
    trading_halted: bool = False
    collateral_asset: str = "USDC"
    collateral_depeg_pct: Any = Decimal("0.00")
    reported_withdrawable_usd: Any = None
    taker_fee_bp: Any = None
    half_spread_bp: Any = None
    slippage_bp: Any = None
    slippage_mult: Any = Decimal("1.0")
    funding_rate_per_interval: Any = Decimal("0.0")
    funding_interval_h: Optional[int] = None
    available_depth_usd: Any = None


@dataclass(frozen=True)
class VerifiedInFlightTransfer:
    """Verified in-flight transfer record required before crediting pending inflows.

    Bare unverified pending USD amounts without a valid `transfer_id`, verified
    `status in {"CONFIRMED_IN_FLIGHT", "SETTLING"}`, finite non-negative `eta_s`,
    and `eta_s < 0.35 * ttl_s` are ignored fail-closed (`0.00` credit).
    """

    transfer_id: str
    dest_venue: str
    amount_usd: Any
    status: str
    eta_s: Any
    source_venue: Optional[str] = None
    asset: str = "USDC"


@dataclass(frozen=True)
class TransferRoute:
    """Directed cross-venue collateral transfer route (advisory cost & latency model)."""

    rail_id: str
    source_venue: str
    dest_venue: str
    asset: str = "USDC"
    withdrawal_delay_s: Any = Decimal("180.00")
    bridge_settlement_s: Any = Decimal("120.00")
    deposit_credit_s: Any = Decimal("60.00")
    congestion_multiplier: Any = Decimal("1.00")
    bridge_fee_bps: Any = Decimal("1.00")
    gas_usd: Any = Decimal("1.50")
    paused: bool = False
    max_transfer_usd: Any = None
    min_transfer_usd: Any = Decimal("100.00")
    fee_schedule_verified: bool = False

    def effective_latency_s(self) -> Optional[Decimal]:
        """Compute total transit latency L_{u->v} in seconds; None if any field is invalid."""
        wd = _parse_decimal_strict(self.withdrawal_delay_s)
        bs = _parse_decimal_strict(self.bridge_settlement_s)
        dc = _parse_decimal_strict(self.deposit_credit_s)
        cm = _parse_decimal_strict(self.congestion_multiplier)
        if wd is None or bs is None or dc is None or cm is None:
            return None
        if wd < 0 or bs < 0 or dc < 0 or cm <= 0:
            return None
        return quantize_usd((wd + bs + dc) * cm)


@dataclass(frozen=True)
class VenueHealthAssessment:
    """Exact-Decimal per-venue margin health, withdrawable excess, and TTL assessment."""

    venue: str
    symbol: str
    telemetry_valid: bool
    emergency_reduce_only: bool
    flags: Tuple[str, ...]
    nominal_equity_usd: Decimal
    effective_equity_usd: Decimal
    initial_margin_usd: Decimal
    maintenance_margin_usd: Decimal
    margin_cushion_usd: Decimal
    margin_health_ratio: Decimal
    im_utilization: Decimal
    mm_utilization: Decimal
    net_notional_usd: Decimal
    gross_notional_usd: Decimal
    notional_known: bool
    adverse_liq_move_pct: Decimal
    intraday_vol_hourly: Decimal
    ttl_seconds: Decimal
    safe_transfer_latency_budget_s: Decimal
    concentration_share: Decimal
    free_withdrawable_usd: Decimal
    deficit_to_target_usd: Decimal
    withdrawals_paused: bool
    deposits_paused: bool
    trading_halted: bool
    collateral_asset: str
    collateral_depeg_pct: Decimal
    one_way_exec_cost_bp: Decimal
    annualized_funding_rate: Decimal
    event_ts_ms: Optional[int]
    arrival_ts_ms: Optional[int]
    staleness_ms: Optional[int]
    fee_schedule_verified: bool = False
    instrument: str = ""
    available_depth_usd: Optional[Decimal] = None

    def __post_init__(self) -> None:
        if not self.instrument:
            object.__setattr__(self, "instrument", _canonical_instrument(self.symbol))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "venue": self.venue,
            "symbol": self.symbol,
            "instrument": self.instrument,
            "telemetry_valid": self.telemetry_valid,
            "emergency_reduce_only": self.emergency_reduce_only,
            "flags": list(self.flags),
            "nominal_equity_usd": _dec_to_float(self.nominal_equity_usd),
            "nominal_equity_usd_exact": _usd_str(self.nominal_equity_usd),
            "effective_equity_usd": _dec_to_float(self.effective_equity_usd),
            "effective_equity_usd_exact": _usd_str(self.effective_equity_usd),
            "initial_margin_usd": _dec_to_float(self.initial_margin_usd),
            "initial_margin_usd_exact": _usd_str(self.initial_margin_usd),
            "maintenance_margin_usd": _dec_to_float(self.maintenance_margin_usd),
            "maintenance_margin_usd_exact": _usd_str(self.maintenance_margin_usd),
            "margin_cushion_usd": _dec_to_float(self.margin_cushion_usd),
            "margin_cushion_usd_exact": _usd_str(self.margin_cushion_usd),
            "margin_health_ratio": _dec_to_float(self.margin_health_ratio),
            "im_utilization": _dec_to_float(self.im_utilization),
            "mm_utilization": _dec_to_float(self.mm_utilization),
            "net_notional_usd": _dec_to_float(self.net_notional_usd),
            "net_notional_usd_exact": _usd_str(self.net_notional_usd),
            "gross_notional_usd": _dec_to_float(self.gross_notional_usd),
            "gross_notional_usd_exact": _usd_str(self.gross_notional_usd),
            "notional_known": self.notional_known,
            "adverse_liq_move_pct": _dec_to_float(self.adverse_liq_move_pct),
            "intraday_vol_hourly": _dec_to_float(self.intraday_vol_hourly),
            "ttl_seconds": _dec_to_float(self.ttl_seconds),
            "safe_transfer_latency_budget_s": _dec_to_float(self.safe_transfer_latency_budget_s),
            "concentration_share": _dec_to_float(self.concentration_share),
            "free_withdrawable_usd": _dec_to_float(self.free_withdrawable_usd),
            "free_withdrawable_usd_exact": _usd_str(self.free_withdrawable_usd),
            "deficit_to_target_usd": _dec_to_float(self.deficit_to_target_usd),
            "deficit_to_target_usd_exact": _usd_str(self.deficit_to_target_usd),
            "withdrawals_paused": self.withdrawals_paused,
            "deposits_paused": self.deposits_paused,
            "trading_halted": self.trading_halted,
            "collateral_asset": self.collateral_asset,
            "collateral_depeg_pct": _dec_to_float(self.collateral_depeg_pct),
            "one_way_exec_cost_bp": _dec_to_float(self.one_way_exec_cost_bp),
            "annualized_funding_rate": _dec_to_float(self.annualized_funding_rate),
            "event_ts_ms": self.event_ts_ms,
            "arrival_ts_ms": self.arrival_ts_ms,
            "staleness_ms": self.staleness_ms,
            "available_depth_usd": (
                None if self.available_depth_usd is None else _dec_to_float(self.available_depth_usd)
            ),
            "fee_schedule_verified": False,
        }


@dataclass(frozen=True)
class TransferInstruction:
    """Strictly advisory cross-venue collateral transfer instruction (approval_required=True)."""

    instruction_id: str
    rail_id: str
    source_venue: str
    dest_venue: str
    asset: str
    outflow_usd: Decimal
    fee_usd: Decimal
    bps_fee_usd: Decimal
    gas_usd: Decimal
    inflow_usd: Decimal
    effective_latency_s: Decimal
    dest_ttl_seconds: Decimal
    latency_to_ttl_ratio: Decimal
    approval_required: bool = True
    requires_explicit_owner_approval: bool = True
    advisory_only: bool = True
    executed: bool = False
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = False
    fee_schedule_verified: bool = False

    def __post_init__(self) -> None:
        if self.approval_required is not True or self.requires_explicit_owner_approval is not True:
            raise ValueError("TransferInstruction invariant violation: approval_required must be True")
        if self.advisory_only is not True or self.executed is not False:
            raise ValueError("TransferInstruction invariant violation: advisory_only=True, executed=False required")
        if self.execution_mode != EXECUTION_MODE or self.live_order_capable is not False:
            raise ValueError("TransferInstruction invariant violation: PAPER_SHADOW_ONLY required")
        if self.outflow_usd != self.inflow_usd + self.fee_usd:
            raise ValueError(
                f"TransferInstruction conservation violation: "
                f"outflow {self.outflow_usd} != inflow {self.inflow_usd} + fee {self.fee_usd}"
            )
        if self.inflow_usd <= _ZERO or self.outflow_usd <= _ZERO or self.fee_usd < _ZERO:
            raise ValueError("TransferInstruction amounts must be strictly positive with fee >= 0")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "instruction_id": self.instruction_id,
            "rail_id": self.rail_id,
            "source_venue": self.source_venue,
            "dest_venue": self.dest_venue,
            "asset": self.asset,
            "outflow_usd": _dec_to_float(self.outflow_usd),
            "outflow_usd_exact": _usd_str(self.outflow_usd),
            "fee_usd": _dec_to_float(self.fee_usd),
            "fee_usd_exact": _usd_str(self.fee_usd),
            "bps_fee_usd": _dec_to_float(self.bps_fee_usd),
            "bps_fee_usd_exact": _usd_str(self.bps_fee_usd),
            "gas_usd": _dec_to_float(self.gas_usd),
            "gas_usd_exact": _usd_str(self.gas_usd),
            "inflow_usd": _dec_to_float(self.inflow_usd),
            "inflow_usd_exact": _usd_str(self.inflow_usd),
            "effective_latency_s": _dec_to_float(self.effective_latency_s),
            "dest_ttl_seconds": _dec_to_float(self.dest_ttl_seconds),
            "latency_to_ttl_ratio": _dec_to_float(self.latency_to_ttl_ratio),
            "approval_required": True,
            "requires_explicit_owner_approval": True,
            "advisory_only": True,
            "executed": False,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": False,
            "fee_schedule_verified": False,
        }


@dataclass(frozen=True)
class DeleverageOrder:
    """Paired emergency reduce-only leg reduction instruction (no mid fills)."""

    cloid: str
    venue: str
    symbol: str
    role: str  # "DISTRESSED_LEG" or "PAIRED_HEDGE_COUNTER_LEG"
    side: str  # "SELL" (reduces long) or "BUY" (reduces short) or "FLATTEN_ALL"
    reduce_fraction: Decimal
    notional_reduction_usd: Decimal
    signed_delta_change_usd: Decimal
    estimated_exec_cost_bp: Decimal
    estimated_exec_cost_usd: Decimal
    reason: str
    flatten_all_positions: bool = False
    reduce_only: bool = True
    unblockable_risk_reduction: bool = True
    advisory_only: bool = True
    executed: bool = False
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = False
    fee_schedule_verified: bool = False
    instrument: str = ""
    execution_status: str = "READY"
    executable_now: bool = True

    def __post_init__(self) -> None:
        if not self.instrument:
            object.__setattr__(self, "instrument", _canonical_instrument(self.symbol))
        if self.reduce_only is not True or self.unblockable_risk_reduction is not True:
            raise ValueError("DeleverageOrder invariant violation: reduce_only must be True")
        if self.execution_mode != EXECUTION_MODE or self.live_order_capable is not False:
            raise ValueError("DeleverageOrder invariant violation: PAPER_SHADOW_ONLY required")
        if self.executed is not False or self.advisory_only is not True:
            raise ValueError("DeleverageOrder invariant violation: executed=False, advisory_only=True required")
        if self.notional_reduction_usd < _ZERO or self.estimated_exec_cost_usd < _ZERO:
            raise ValueError("DeleverageOrder notional and cost must be >= 0")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cloid": self.cloid,
            "venue": self.venue,
            "symbol": self.symbol,
            "instrument": self.instrument,
            "role": self.role,
            "side": self.side,
            "reduce_fraction": _dec_to_float(self.reduce_fraction),
            "notional_reduction_usd": _dec_to_float(self.notional_reduction_usd),
            "notional_reduction_usd_exact": _usd_str(self.notional_reduction_usd),
            "signed_delta_change_usd": _dec_to_float(self.signed_delta_change_usd),
            "signed_delta_change_usd_exact": _usd_str(self.signed_delta_change_usd),
            "estimated_exec_cost_bp": _dec_to_float(self.estimated_exec_cost_bp),
            "estimated_exec_cost_usd": _dec_to_float(self.estimated_exec_cost_usd),
            "estimated_exec_cost_usd_exact": _usd_str(self.estimated_exec_cost_usd),
            "reason": self.reason,
            "execution_status": self.execution_status,
            "executable_now": bool(self.executable_now),
            "flatten_all_positions": self.flatten_all_positions,
            "reduce_only": True,
            "unblockable_risk_reduction": True,
            "advisory_only": True,
            "executed": False,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": False,
            "fee_schedule_verified": False,
        }


@dataclass(frozen=True)
class CrisisBar:
    """Single causal historical crisis replay bar (open-labelled naive UTC ms)."""

    bar_index: int
    bar_open_ms: int
    bar_close_ms: int
    event_ts_ms: int
    arrival_ts_ms: int
    btc_price: Decimal
    funding_rate_hourly: Decimal = Decimal("0.0000125")
    slippage_mult: Decimal = Decimal("1.0")
    congestion_mult: Decimal = Decimal("1.0")
    withdrawals_paused_venues: Tuple[str, ...] = ()
    deposits_paused_venues: Tuple[str, ...] = ()
    trading_halted_venues: Tuple[str, ...] = ()
    bridges_paused: bool = False
    collateral_depeg_by_venue: Mapping[str, Decimal] = field(default_factory=dict)
    adl_haircut_by_venue: Mapping[str, Decimal] = field(default_factory=dict)
    prior_vol_hourly: Decimal = Decimal("0.015")
    available_depth_usd_by_venue: Mapping[str, Decimal] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 3. Default Cross-Venue Transfer Routes (Unverified Base Schedules)
# ---------------------------------------------------------------------------


def default_transfer_routes(venues: Optional[Sequence[str]] = None) -> List[TransferRoute]:
    """Return canonical directed cross-venue stablecoin transfer rails (unverified fees)."""
    v_list = (
        tuple(_normalize_venue(v) for v in venues)
        if venues is not None
        else ("hyperliquid", "binance", "okx", "bybit", "deribit")
    )
    # Conservative venue withdrawal + deposit SLA assumptions (seconds), unverified
    wd_delay = {
        "hyperliquid": Decimal("180.00"),
        "binance": Decimal("240.00"),
        "okx": Decimal("240.00"),
        "bybit": Decimal("240.00"),
        "deribit": Decimal("300.00"),
        "intafaced": Decimal("180.00"),
    }
    dep_credit = {
        "hyperliquid": Decimal("60.00"),
        "binance": Decimal("90.00"),
        "okx": Decimal("90.00"),
        "bybit": Decimal("90.00"),
        "deribit": Decimal("120.00"),
        "intafaced": Decimal("60.00"),
    }
    routes: List[TransferRoute] = []
    for src in v_list:
        for dst in v_list:
            if src == dst:
                continue
            # Arbitrum fast USDC/USDT rail (lower gas, faster finality)
            routes.append(
                TransferRoute(
                    rail_id=f"arb_fast_{src}_to_{dst}",
                    source_venue=src,
                    dest_venue=dst,
                    asset="USDC",
                    withdrawal_delay_s=wd_delay.get(src, Decimal("300.00")),
                    bridge_settlement_s=Decimal("90.00"),
                    deposit_credit_s=dep_credit.get(dst, Decimal("90.00")),
                    congestion_multiplier=Decimal("1.00"),
                    bridge_fee_bps=Decimal("1.00"),
                    gas_usd=Decimal("1.50"),
                    paused=False,
                    max_transfer_usd=Decimal("500000.00"),
                    min_transfer_usd=Decimal("100.00"),
                    fee_schedule_verified=False,
                )
            )
            # Ethereum L1 / CCTP backup rail (higher gas & latency, higher capacity)
            routes.append(
                TransferRoute(
                    rail_id=f"cctp_l1_{src}_to_{dst}",
                    source_venue=src,
                    dest_venue=dst,
                    asset="USDC",
                    withdrawal_delay_s=wd_delay.get(src, Decimal("300.00")),
                    bridge_settlement_s=Decimal("900.00"),
                    deposit_credit_s=dep_credit.get(dst, Decimal("120.00")),
                    congestion_multiplier=Decimal("1.00"),
                    bridge_fee_bps=Decimal("0.50"),
                    gas_usd=Decimal("8.50"),
                    paused=False,
                    max_transfer_usd=Decimal("2000000.00"),
                    min_transfer_usd=Decimal("250.00"),
                    fee_schedule_verified=False,
                )
            )
    return routes


# ---------------------------------------------------------------------------
# 4. Core Pure Function #1: Cross-Venue Margin Health Assessment
# ---------------------------------------------------------------------------


def _coerce_venue_snapshot(raw: Union[VenueMarginSnapshot, Mapping[str, Any]]) -> VenueMarginSnapshot:
    if isinstance(raw, VenueMarginSnapshot):
        return raw
    if isinstance(raw, Mapping):
        if "venue" not in raw:
            raise ValueError("Venue mapping missing required 'venue' key")
        raw_sym = raw.get("symbol", "BTC-PERP")
        sym_str = "" if raw_sym is None else str(raw_sym)
        return VenueMarginSnapshot(
            venue=raw["venue"],
            equity_usd=raw.get("equity_usd"),
            maintenance_margin_usd=raw.get("maintenance_margin_usd"),
            initial_margin_usd=raw.get("initial_margin_usd"),
            net_notional_usd=raw.get("net_notional_usd", Decimal("0.00")),
            gross_notional_usd=raw.get("gross_notional_usd"),
            symbol=sym_str,
            intraday_vol_hourly=raw.get("intraday_vol_hourly", Decimal("0.015")),
            event_ts_ms=raw.get("event_ts_ms", 0),
            arrival_ts_ms=raw.get("arrival_ts_ms"),
            withdrawals_paused=bool(raw.get("withdrawals_paused", False)),
            deposits_paused=bool(raw.get("deposits_paused", False)),
            trading_halted=bool(raw.get("trading_halted", False)),
            collateral_asset=str(raw.get("collateral_asset", "USDC")),
            collateral_depeg_pct=raw.get("collateral_depeg_pct", Decimal("0.00")),
            reported_withdrawable_usd=raw.get("reported_withdrawable_usd"),
            taker_fee_bp=raw.get("taker_fee_bp"),
            half_spread_bp=raw.get("half_spread_bp"),
            slippage_bp=raw.get("slippage_bp"),
            slippage_mult=raw.get("slippage_mult", Decimal("1.0")),
            funding_rate_per_interval=raw.get("funding_rate_per_interval", Decimal("0.0")),
            funding_interval_h=raw.get("funding_interval_h"),
            available_depth_usd=raw.get("available_depth_usd"),
        )
    raise TypeError(f"Expected VenueMarginSnapshot or Mapping, got {type(raw).__name__}")


def _coerce_transfer_route(raw: Union[TransferRoute, Mapping[str, Any]]) -> TransferRoute:
    if isinstance(raw, TransferRoute):
        return raw
    if isinstance(raw, Mapping):
        return TransferRoute(
            rail_id=str(raw["rail_id"]),
            source_venue=str(raw["source_venue"]),
            dest_venue=str(raw["dest_venue"]),
            asset=str(raw.get("asset", "USDC")),
            withdrawal_delay_s=raw.get("withdrawal_delay_s", Decimal("180.00")),
            bridge_settlement_s=raw.get("bridge_settlement_s", Decimal("120.00")),
            deposit_credit_s=raw.get("deposit_credit_s", Decimal("60.00")),
            congestion_multiplier=raw.get("congestion_multiplier", Decimal("1.00")),
            bridge_fee_bps=raw.get("bridge_fee_bps", Decimal("1.00")),
            gas_usd=raw.get("gas_usd", Decimal("1.50")),
            paused=bool(raw.get("paused", False)),
            max_transfer_usd=raw.get("max_transfer_usd"),
            min_transfer_usd=raw.get("min_transfer_usd", Decimal("100.00")),
            fee_schedule_verified=bool(raw.get("fee_schedule_verified", False)),
        )
    raise TypeError(f"Expected TransferRoute or Mapping, got {type(raw).__name__}")


def _assess_venues_internal(
    venues: Sequence[Union[VenueMarginSnapshot, Mapping[str, Any]]],
    *,
    decision_ts_ms: Optional[int] = None,
    config: Optional[RebalancerConfig] = None,
) -> Tuple[List[VenueHealthAssessment], int, Decimal, List[str]]:
    """Internal exact-Decimal venue health engine returning typed assessments."""
    assert_no_secrets(venues, _path="$.venues")
    cfg = config if config is not None else RebalancerConfig()
    if not venues:
        raise ValueError("venues must be a non-empty sequence of VenueMarginSnapshot objects")

    snapshots = [_coerce_venue_snapshot(v) for v in venues]
    seen: Set[str] = set()
    for snap in snapshots:
        vname = _normalize_venue(snap.venue)
        if vname in seen:
            raise ValueError(f"Duplicate venue in margin assessment: {vname!r}")
        seen.add(vname)

    # Resolve decision_ts_ms deterministically (zero wall-clock reads).
    if decision_ts_ms is not None:
        resolved_decision_ts = _require_int_ts(decision_ts_ms)
        if resolved_decision_ts is None:
            raise ValueError(f"decision_ts_ms must be a non-negative int, got {decision_ts_ms!r}")
    else:
        valid_ts: List[int] = []
        for snap in snapshots:
            ev = _require_int_ts(snap.event_ts_ms)
            arr = _require_int_ts(snap.arrival_ts_ms) if snap.arrival_ts_ms is not None else ev
            if arr is not None:
                valid_ts.append(arr)
            elif ev is not None:
                valid_ts.append(ev)
        resolved_decision_ts = max(valid_ts) if valid_ts else 0

    # Pass 1: validate telemetry and compute exact per-venue metrics (pre-concentration share).
    prelim: List[Dict[str, Any]] = []
    total_healthy_equity = _ZERO

    for snap in snapshots:
        vname = _normalize_venue(snap.venue)
        prof = _venue_profile(vname)
        flags: List[str] = []
        telemetry_valid = True

        # Parse core numeric fields fail-closed.
        eq_dec = _parse_decimal_strict(snap.equity_usd)
        mm_dec = _parse_decimal_strict(snap.maintenance_margin_usd)
        im_dec = (
            _parse_decimal_strict(snap.initial_margin_usd)
            if snap.initial_margin_usd is not None
            else (mm_dec * Decimal("2") if mm_dec is not None else None)
        )
        net_not_dec = _parse_decimal_strict(snap.net_notional_usd)
        gross_not_dec = (
            _parse_decimal_strict(snap.gross_notional_usd)
            if snap.gross_notional_usd is not None
            else (abs(net_not_dec) if net_not_dec is not None else None)
        )
        vol_dec = _parse_decimal_strict(snap.intraday_vol_hourly)
        depeg_dec = _parse_decimal_strict(snap.collateral_depeg_pct)
        rep_wd_dec = (
            _parse_decimal_strict(snap.reported_withdrawable_usd)
            if snap.reported_withdrawable_usd is not None
            else None
        )
        slip_mult_dec = _parse_decimal_strict(snap.slippage_mult)
        taker_bp_dec = (
            _parse_decimal_strict(snap.taker_fee_bp)
            if snap.taker_fee_bp is not None
            else prof["taker_bp"]
        )
        half_spread_bp_dec = (
            _parse_decimal_strict(snap.half_spread_bp)
            if snap.half_spread_bp is not None
            else prof["half_spread_bp"]
        )
        slip_bp_dec = (
            _parse_decimal_strict(snap.slippage_bp)
            if snap.slippage_bp is not None
            else prof["slippage_bp"]
        )
        fund_dec = _parse_decimal_strict(snap.funding_rate_per_interval)
        fund_iv = snap.funding_interval_h if snap.funding_interval_h is not None else int(prof["funding_interval_h"])
        avail_depth_dec = (
            _parse_decimal_strict(snap.available_depth_usd)
            if snap.available_depth_usd is not None
            else None
        )

        # Timestamp & causal arrival checks.
        ev_ts = _require_int_ts(snap.event_ts_ms)
        arr_ts = _require_int_ts(snap.arrival_ts_ms) if snap.arrival_ts_ms is not None else ev_ts
        staleness_ms: Optional[int] = None

        if ev_ts is None or arr_ts is None:
            telemetry_valid = False
            flags.append(FLAG_VENUE_TELEMETRY_STALE)
        else:
            if arr_ts < ev_ts or arr_ts > resolved_decision_ts or ev_ts > resolved_decision_ts:
                telemetry_valid = False
                flags.append(FLAG_VENUE_FUTURE_TIMESTAMP)
                flags.append(FLAG_VENUE_TELEMETRY_STALE)
            staleness_ms = resolved_decision_ts - ev_ts
            if staleness_ms > cfg.max_staleness_ms:
                telemetry_valid = False
                if FLAG_VENUE_TELEMETRY_STALE not in flags:
                    flags.append(FLAG_VENUE_TELEMETRY_STALE)

        # Numeric finiteness & domain checks.
        if eq_dec is None or mm_dec is None or im_dec is None or vol_dec is None or depeg_dec is None:
            telemetry_valid = False
            flags.append(FLAG_VENUE_NON_FINITE)
            if FLAG_VENUE_TELEMETRY_STALE not in flags:
                flags.append(FLAG_VENUE_TELEMETRY_STALE)

        if (
            snap.reported_withdrawable_usd is not None
            and (rep_wd_dec is None or rep_wd_dec < _ZERO)
        ):
            telemetry_valid = False
            flags.append(FLAG_VENUE_NON_FINITE)
            if FLAG_VENUE_TELEMETRY_STALE not in flags:
                flags.append(FLAG_VENUE_TELEMETRY_STALE)

        if (
            snap.available_depth_usd is not None
            and (avail_depth_dec is None or avail_depth_dec < _ZERO)
        ):
            telemetry_valid = False
            flags.append(FLAG_VENUE_NON_FINITE)
            if FLAG_VENUE_TELEMETRY_STALE not in flags:
                flags.append(FLAG_VENUE_TELEMETRY_STALE)

        if (
            taker_bp_dec is None
            or half_spread_bp_dec is None
            or slip_bp_dec is None
            or slip_mult_dec is None
            or taker_bp_dec < _ZERO
            or half_spread_bp_dec < _ZERO
            or slip_bp_dec < _ZERO
            or slip_mult_dec <= _ZERO
            or fund_dec is None
            or int(fund_iv) not in VALID_FUNDING_INTERVALS_H
        ):
            telemetry_valid = False
            flags.append(FLAG_VENUE_NON_FINITE)
            if FLAG_VENUE_TELEMETRY_STALE not in flags:
                flags.append(FLAG_VENUE_TELEMETRY_STALE)

        notional_known = (
            net_not_dec is not None
            and gross_not_dec is not None
            and gross_not_dec >= _ZERO
            and gross_not_dec >= abs(net_not_dec) - _CENT
        )
        if not notional_known:
            telemetry_valid = False
            flags.append(FLAG_VENUE_NON_FINITE)
            if FLAG_VENUE_TELEMETRY_STALE not in flags:
                flags.append(FLAG_VENUE_TELEMETRY_STALE)

        if eq_dec is not None and eq_dec < _ZERO:
            telemetry_valid = False
            flags.append(FLAG_VENUE_NEGATIVE_EQUITY)
            if FLAG_VENUE_TELEMETRY_STALE not in flags:
                flags.append(FLAG_VENUE_TELEMETRY_STALE)

        if (
            (mm_dec is not None and mm_dec < _ZERO)
            or (im_dec is not None and im_dec < _ZERO)
            or (vol_dec is not None and vol_dec < _ZERO)
            or (depeg_dec is not None and (depeg_dec < _ZERO or depeg_dec >= _ONE))
        ):
            telemetry_valid = False
            flags.append(FLAG_VENUE_NON_FINITE)
            if FLAG_VENUE_TELEMETRY_STALE not in flags:
                flags.append(FLAG_VENUE_TELEMETRY_STALE)

        if snap.withdrawals_paused:
            flags.append(FLAG_WITHDRAWALS_PAUSED)
        if snap.deposits_paused:
            flags.append(FLAG_DEPOSITS_PAUSED)
        if snap.trading_halted:
            flags.append(FLAG_TRADING_HALTED)

        # Conservative execution cost bp (no mid fills: half_spread + taker + slippage * mult).
        eff_taker_bp = taker_bp_dec if (taker_bp_dec is not None and taker_bp_dec >= _ZERO) else prof["taker_bp"]
        eff_hs_bp = half_spread_bp_dec if (half_spread_bp_dec is not None and half_spread_bp_dec >= _ZERO) else prof["half_spread_bp"]
        eff_slip_bp = slip_bp_dec if (slip_bp_dec is not None and slip_bp_dec >= _ZERO) else prof["slippage_bp"]
        eff_slip_mult = slip_mult_dec if (slip_mult_dec is not None and slip_mult_dec > _ZERO) else _ONE
        one_way_cost_bp = quantize_ratio(eff_hs_bp + eff_taker_bp + eff_slip_bp * eff_slip_mult)

        ann_funding = (
            annualize_funding_rate_dec(fund_dec, int(fund_iv))
            if (fund_dec is not None and int(fund_iv) in VALID_FUNDING_INTERVALS_H)
            else Decimal("0.000000")
        )

        clean_net_not = quantize_usd(net_not_dec) if notional_known and net_not_dec is not None else _ZERO
        clean_gross_not = (
            quantize_usd(max(abs(clean_net_not), gross_not_dec))
            if notional_known and gross_not_dec is not None
            else _ZERO
        )

        clean_avail_depth = (
            quantize_usd(avail_depth_dec)
            if (avail_depth_dec is not None and avail_depth_dec >= _ZERO)
            else None
        )
        raw_sym_str = "" if snap.symbol is None else str(snap.symbol).strip()
        clean_sym = raw_sym_str if raw_sym_str else "UNKNOWN"
        clean_inst = _canonical_instrument(raw_sym_str)
        if not _is_canonical_matchable_instrument(clean_inst):
            flags.append(FLAG_UNRESOLVED_INSTRUMENT)

        if not telemetry_valid:
            # Fail-closed zeroed healthy metrics + mandatory emergency reduce-only flag.
            prelim.append({
                "venue": vname,
                "symbol": clean_sym,
                "instrument": clean_inst,
                "telemetry_valid": False,
                "emergency_reduce_only": True,
                "flags": tuple(dict.fromkeys(flags)),
                "nominal_equity_usd": _ZERO,
                "effective_equity_usd": _ZERO,
                "initial_margin_usd": quantize_usd(mm_dec) if (mm_dec is not None and mm_dec >= _ZERO) else _ZERO,
                "maintenance_margin_usd": quantize_usd(mm_dec) if (mm_dec is not None and mm_dec >= _ZERO) else _ZERO,
                "margin_cushion_usd": _ZERO,
                "margin_health_ratio": Decimal("0.000000"),
                "im_utilization": Decimal("1.000000"),
                "mm_utilization": Decimal("1.000000"),
                "net_notional_usd": clean_net_not,
                "gross_notional_usd": clean_gross_not,
                "notional_known": notional_known,
                "adverse_liq_move_pct": Decimal("0.000000"),
                "intraday_vol_hourly": quantize_ratio(max(cfg.min_sigma_hourly, vol_dec)) if (vol_dec is not None and vol_dec >= _ZERO) else quantize_ratio(cfg.min_sigma_hourly),
                "ttl_seconds": _ZERO,
                "safe_transfer_latency_budget_s": _ZERO,
                "free_withdrawable_usd": _ZERO,
                "deficit_to_target_usd": _ZERO,
                "withdrawals_paused": bool(snap.withdrawals_paused),
                "deposits_paused": bool(snap.deposits_paused),
                "trading_halted": bool(snap.trading_halted),
                "collateral_asset": str(snap.collateral_asset).strip().upper() or str(prof["margin_currency"]),
                "collateral_depeg_pct": quantize_ratio(depeg_dec) if (depeg_dec is not None and _ZERO <= depeg_dec < _ONE) else Decimal("0.000000"),
                "one_way_exec_cost_bp": one_way_cost_bp,
                "annualized_funding_rate": ann_funding,
                "event_ts_ms": ev_ts,
                "arrival_ts_ms": arr_ts,
                "staleness_ms": staleness_ms,
                "available_depth_usd": clean_avail_depth,
            })
            continue

        assert eq_dec is not None and mm_dec is not None and im_dec is not None
        assert vol_dec is not None and depeg_dec is not None

        nom_eq = quantize_usd(eq_dec)
        eff_eq = quantize_usd(nom_eq * (_ONE - depeg_dec))
        mm_usd = quantize_usd(mm_dec)
        im_usd = quantize_usd(max(im_dec, mm_usd))
        cushion_usd = quantize_usd(eff_eq - mm_usd)

        if depeg_dec > _ZERO:
            flags.append(FLAG_COLLATERAL_DEPEG)

        if eff_eq > _ZERO:
            health_ratio = quantize_ratio((eff_eq - mm_usd) / eff_eq)
            mm_util = quantize_ratio(mm_usd / eff_eq)
            im_util = quantize_ratio(im_usd / eff_eq)
        else:
            health_ratio = Decimal("0.000000")
            mm_util = Decimal("1.000000") if mm_usd > _ZERO else Decimal("0.000000")
            im_util = Decimal("1.000000") if im_usd > _ZERO else Decimal("0.000000")

        # Directional risk notional: full net directional notional, floored at 25% of gross.
        risk_notional = max(abs(clean_net_not), quantize_usd(clean_gross_not * Decimal("0.25")))
        sigma_eff = max(cfg.min_sigma_hourly, vol_dec)

        if eff_eq <= mm_usd and (mm_usd > _ZERO or risk_notional > _ZERO):
            adverse_move = Decimal("0.000000")
            ttl_s = _ZERO
        elif risk_notional == _ZERO and mm_usd == _ZERO and eff_eq > _ZERO:
            adverse_move = Decimal("1.000000")
            ttl_s = MAX_TTL_SECONDS
        else:
            denom = risk_notional + mm_usd
            raw_d_liq = (eff_eq - mm_usd) / denom if denom > _ZERO else _ZERO
            adverse_move = quantize_ratio(max(_ZERO, raw_d_liq))
            z_sig = cfg.tail_sigma_z * sigma_eff
            ratio_move = adverse_move / z_sig
            raw_ttl = _SECONDS_PER_HOUR * ratio_move * ratio_move
            ttl_s = quantize_usd(min(MAX_TTL_SECONDS, max(_ZERO, raw_ttl)))

        safe_lat_budget = quantize_usd(ttl_s * cfg.ttl_safety_fraction)

        # Evaluate buffer breach flags.
        emergency_reduce_only = False
        if (mm_usd > _ZERO or risk_notional > _ZERO) and (eff_eq <= _ZERO or health_ratio < cfg.critical_buffer_pct):
            flags.append(FLAG_VENUE_CRITICAL_BUFFER)
            emergency_reduce_only = True
        elif (mm_usd > _ZERO or risk_notional > _ZERO) and (
            health_ratio < cfg.warning_buffer_pct or im_util > cfg.target_im_util
        ):
            flags.append(FLAG_VENUE_WARNING_BUFFER)

        # Target equity needed for a warning/distressed venue to reach target_buffer_pct.
        req_eq_mm_target = (
            mm_usd / (_ONE - cfg.target_buffer_pct) if mm_usd > _ZERO else _ZERO
        )
        req_eq_im_target = im_usd / cfg.target_im_util if im_usd > _ZERO else _ZERO
        target_eq = quantize_usd(max(req_eq_mm_target, req_eq_im_target))
        if (mm_usd > _ZERO or risk_notional > _ZERO) and (
            health_ratio < cfg.warning_buffer_pct or im_util > cfg.target_im_util
        ):
            deficit_usd = quantize_usd(max(_ZERO, target_eq - eff_eq))
        else:
            deficit_usd = _ZERO

        # Donor free withdrawable excess (strictly zero if withdrawals paused or below donor floor).
        if snap.withdrawals_paused or health_ratio <= cfg.donor_floor_buffer_pct or deficit_usd > _ZERO:
            free_wd = _ZERO
        else:
            req_eq_mm_donor = (
                mm_usd / (_ONE - cfg.donor_floor_buffer_pct) if mm_usd > _ZERO else _ZERO
            )
            req_eq_im_donor = im_usd / cfg.max_donor_im_util if im_usd > _ZERO else _ZERO
            reserve_floor = min(eff_eq, cfg.min_venue_reserve_usd)
            retain_eq = quantize_usd(max(req_eq_mm_donor, req_eq_im_donor, im_usd, reserve_floor))
            # Verify post-withdrawal health strictly >= donor_floor_buffer_pct (cent-safe).
            while retain_eq < eff_eq and mm_usd > _ZERO:
                if (retain_eq - mm_usd) / retain_eq >= cfg.donor_floor_buffer_pct and (
                    im_usd / retain_eq <= cfg.max_donor_im_util
                ):
                    break
                retain_eq = quantize_usd(retain_eq + _CENT)
            raw_free = max(_ZERO, min(eff_eq - retain_eq, eff_eq - im_usd))
            if rep_wd_dec is not None:
                raw_free = min(raw_free, quantize_usd(rep_wd_dec))
            free_wd = quantize_usd(max(_ZERO, raw_free))

        total_healthy_equity = quantize_usd(total_healthy_equity + max(_ZERO, eff_eq))
        prelim.append({
            "venue": vname,
            "symbol": clean_sym,
            "instrument": clean_inst,
            "telemetry_valid": True,
            "emergency_reduce_only": emergency_reduce_only,
            "flags": tuple(dict.fromkeys(flags)),
            "nominal_equity_usd": nom_eq,
            "effective_equity_usd": eff_eq,
            "initial_margin_usd": im_usd,
            "maintenance_margin_usd": mm_usd,
            "margin_cushion_usd": cushion_usd,
            "margin_health_ratio": health_ratio,
            "im_utilization": im_util,
            "mm_utilization": mm_util,
            "net_notional_usd": clean_net_not,
            "gross_notional_usd": clean_gross_not,
            "notional_known": True,
            "adverse_liq_move_pct": adverse_move,
            "intraday_vol_hourly": quantize_ratio(sigma_eff),
            "ttl_seconds": ttl_s,
            "safe_transfer_latency_budget_s": safe_lat_budget,
            "free_withdrawable_usd": free_wd,
            "deficit_to_target_usd": deficit_usd,
            "withdrawals_paused": bool(snap.withdrawals_paused),
            "deposits_paused": bool(snap.deposits_paused),
            "trading_halted": bool(snap.trading_halted),
            "collateral_asset": str(snap.collateral_asset).strip().upper() or str(prof["margin_currency"]),
            "collateral_depeg_pct": quantize_ratio(depeg_dec),
            "one_way_exec_cost_bp": one_way_cost_bp,
            "annualized_funding_rate": ann_funding,
            "event_ts_ms": ev_ts,
            "arrival_ts_ms": arr_ts,
            "staleness_ms": staleness_ms,
            "available_depth_usd": clean_avail_depth,
        })

    # Pass 2: compute concentration share and attach concentration breach flags.
    assessments: List[VenueHealthAssessment] = []
    portfolio_flags: List[str] = []

    for item in prelim:
        if item["telemetry_valid"] and total_healthy_equity > _ZERO:
            share = quantize_ratio(item["effective_equity_usd"] / total_healthy_equity)
        else:
            share = Decimal("0.000000")
        v_flags = list(item["flags"])
        if item["telemetry_valid"] and share > cfg.max_venue_concentration_pct:
            v_flags.append(FLAG_VENUE_CONCENTRATION_BREACH)
        dedup_flags = tuple(dict.fromkeys(v_flags))
        for fl in dedup_flags:
            if fl not in portfolio_flags:
                portfolio_flags.append(fl)

        assessments.append(
            VenueHealthAssessment(
                venue=item["venue"],
                symbol=item["symbol"],
                telemetry_valid=item["telemetry_valid"],
                emergency_reduce_only=item["emergency_reduce_only"],
                flags=dedup_flags,
                nominal_equity_usd=item["nominal_equity_usd"],
                effective_equity_usd=item["effective_equity_usd"],
                initial_margin_usd=item["initial_margin_usd"],
                maintenance_margin_usd=item["maintenance_margin_usd"],
                margin_cushion_usd=item["margin_cushion_usd"],
                margin_health_ratio=item["margin_health_ratio"],
                im_utilization=item["im_utilization"],
                mm_utilization=item["mm_utilization"],
                net_notional_usd=item["net_notional_usd"],
                gross_notional_usd=item["gross_notional_usd"],
                notional_known=item["notional_known"],
                adverse_liq_move_pct=item["adverse_liq_move_pct"],
                intraday_vol_hourly=item["intraday_vol_hourly"],
                ttl_seconds=item["ttl_seconds"],
                safe_transfer_latency_budget_s=item["safe_transfer_latency_budget_s"],
                concentration_share=share,
                free_withdrawable_usd=item["free_withdrawable_usd"],
                deficit_to_target_usd=item["deficit_to_target_usd"],
                withdrawals_paused=item["withdrawals_paused"],
                deposits_paused=item["deposits_paused"],
                trading_halted=item["trading_halted"],
                collateral_asset=item["collateral_asset"],
                collateral_depeg_pct=item["collateral_depeg_pct"],
                one_way_exec_cost_bp=item["one_way_exec_cost_bp"],
                annualized_funding_rate=item["annualized_funding_rate"],
                event_ts_ms=item["event_ts_ms"],
                arrival_ts_ms=item["arrival_ts_ms"],
                staleness_ms=item["staleness_ms"],
                fee_schedule_verified=False,
                instrument=item["instrument"],
                available_depth_usd=item["available_depth_usd"],
            )
        )

    return assessments, resolved_decision_ts, total_healthy_equity, portfolio_flags


def assess_cross_venue_margin_health(
    venues: Sequence[Union[VenueMarginSnapshot, Mapping[str, Any]]],
    *,
    decision_ts_ms: Optional[int] = None,
    config: Optional[RebalancerConfig] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Assess exact-Decimal margin health, free withdrawable excess, concentration share,
    and causal Time-to-Liquidation across all trading venues.

    Fail-closed on NaN, +-Inf, negative equity, clock inversion, future arrival,
    or stale timestamps -> attaches `VENUE_TELEMETRY_STALE` and sets
    `emergency_reduce_only = True` with zero withdrawable excess.
    """
    assert_paper_shadow_only(live=live)
    cfg = config if config is not None else RebalancerConfig()
    assessments, resolved_ts, total_eq, portfolio_flags = _assess_venues_internal(
        venues, decision_ts_ms=decision_ts_ms, config=cfg
    )

    total_im = quantize_usd(sum((a.initial_margin_usd for a in assessments if a.telemetry_valid), _ZERO))
    total_mm = quantize_usd(sum((a.maintenance_margin_usd for a in assessments if a.telemetry_valid), _ZERO))
    total_free = quantize_usd(sum((a.free_withdrawable_usd for a in assessments), _ZERO))
    total_deficit = quantize_usd(sum((a.deficit_to_target_usd for a in assessments), _ZERO))
    net_delta = quantize_usd(sum((a.net_notional_usd for a in assessments if a.notional_known), _ZERO))
    gross_notional = quantize_usd(sum((a.gross_notional_usd for a in assessments if a.notional_known), _ZERO))

    stale_venues = [a.venue for a in assessments if not a.telemetry_valid]
    critical_venues = [a.venue for a in assessments if FLAG_VENUE_CRITICAL_BUFFER in a.flags]
    warning_venues = [a.venue for a in assessments if FLAG_VENUE_WARNING_BUFFER in a.flags]
    concentration_breaches = [a.venue for a in assessments if FLAG_VENUE_CONCENTRATION_BREACH in a.flags]
    any_emergency = any(a.emergency_reduce_only for a in assessments)
    min_health = min((a.margin_health_ratio for a in assessments), default=Decimal("0.000000"))
    min_ttl = min((a.ttl_seconds for a in assessments), default=_ZERO)

    return _sanitize_json({
        "schema_version": ENGINE_SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "advisory_only": True,
        "auto_transfer_executed": False,
        "decision_ts_ms": resolved_ts,
        "venue_count": len(assessments),
        "portfolio_equity_usd": _dec_to_float(total_eq),
        "portfolio_equity_usd_exact": _usd_str(total_eq),
        "total_initial_margin_usd": _dec_to_float(total_im),
        "total_initial_margin_usd_exact": _usd_str(total_im),
        "total_maintenance_margin_usd": _dec_to_float(total_mm),
        "total_maintenance_margin_usd_exact": _usd_str(total_mm),
        "total_free_withdrawable_usd": _dec_to_float(total_free),
        "total_free_withdrawable_usd_exact": _usd_str(total_free),
        "total_deficit_to_target_usd": _dec_to_float(total_deficit),
        "total_deficit_to_target_usd_exact": _usd_str(total_deficit),
        "portfolio_net_delta_usd": _dec_to_float(net_delta),
        "portfolio_net_delta_usd_exact": _usd_str(net_delta),
        "portfolio_gross_notional_usd": _dec_to_float(gross_notional),
        "portfolio_gross_notional_usd_exact": _usd_str(gross_notional),
        "min_margin_health_ratio": _dec_to_float(min_health),
        "min_ttl_seconds": _dec_to_float(min_ttl),
        "emergency_reduce_only": any_emergency,
        "has_stale_or_corrupt_telemetry": len(stale_venues) > 0,
        "stale_venues": stale_venues,
        "critical_venues": critical_venues,
        "warning_venues": warning_venues,
        "concentration_breach_venues": concentration_breaches,
        "triggered_flags": portfolio_flags,
        "venues": [a.to_dict() for a in assessments],
        "venues_by_id": {a.venue: a.to_dict() for a in assessments},
    })


# ---------------------------------------------------------------------------
# 5. Core Pure Function #2: Deterministic Two-Mode Rebalance & Deleverage Planner
# ---------------------------------------------------------------------------


def _compute_transfer_fee_and_inflow(
    outflow_usd: Decimal,
    bridge_fee_bps: Decimal,
    gas_usd: Decimal,
) -> Tuple[Decimal, Decimal, Decimal]:
    """Exact Decimal ROUND_HALF_UP fee and net inflow preserving outflow == inflow + fee."""
    x = quantize_usd(outflow_usd)
    bps_fee = quantize_usd(x * bridge_fee_bps / _BP_DIVISOR)
    gas = quantize_usd(gas_usd)
    total_fee = quantize_usd(bps_fee + gas)
    inflow = quantize_usd(x - total_fee)
    return bps_fee, total_fee, inflow


def _is_cycle_free(transfers: Sequence[TransferInstruction]) -> bool:
    """Verify directed transfer graph is strictly acyclic via Kahn topological sort."""
    adj: Dict[str, Set[str]] = {}
    indeg: Dict[str, int] = {}
    for tx in transfers:
        src, dst = tx.source_venue, tx.dest_venue
        if src == dst:
            return False
        adj.setdefault(src, set())
        adj.setdefault(dst, set())
        indeg.setdefault(src, 0)
        indeg.setdefault(dst, 0)
        if dst not in adj[src]:
            adj[src].add(dst)
            indeg[dst] += 1
    queue = sorted(v for v, deg in indeg.items() if deg == 0)
    visited = 0
    while queue:
        u = queue.pop(0)
        visited += 1
        for w in sorted(adj.get(u, ())):
            indeg[w] -= 1
            if indeg[w] == 0:
                queue.append(w)
    return visited == len(indeg)


def _compute_emergency_reduce_fraction(
    a: VenueHealthAssessment,
    *,
    projected_equity_usd: Decimal,
    cfg: RebalancerConfig,
) -> Decimal:
    """Closed-form reduce-only fraction alpha* in (0, 1] restoring h' >= h_target
    AFTER paying no-mid-fill crisis execution costs (spread + taker + stress slippage).
    """
    if not a.telemetry_valid:
        return Decimal("1.000000")
    if projected_equity_usd <= _ZERO:
        return Decimal("1.000000")
    abs_notional = abs(a.net_notional_usd) if abs(a.net_notional_usd) > _ZERO else a.gross_notional_usd
    if abs_notional <= _ZERO:
        return Decimal("0.000000")

    c_rate = a.one_way_exec_cost_bp / _BP_DIVISOR
    mm = a.maintenance_margin_usd
    im = a.initial_margin_usd
    one_minus_ht = _ONE - cfg.target_buffer_pct

    alpha_req = Decimal("0")

    # 1. Maintenance-margin health restoration:
    #    (1 - alpha) * MM <= (1 - h_target) * (E - c * alpha * |N|)
    if mm > _ZERO:
        num_mm = mm - one_minus_ht * projected_equity_usd
        if num_mm > _ZERO:
            den_mm = mm - one_minus_ht * c_rate * abs_notional
            if den_mm <= _ZERO:
                return Decimal("1.000000")
            alpha_mm = num_mm / den_mm
            if alpha_mm > alpha_req:
                alpha_req = alpha_mm

    # 2. Initial-margin utilization restoration:
    #    (1 - alpha) * IM <= target_im_util * (E - c * alpha * |N|)
    if im > _ZERO:
        num_im = im - cfg.target_im_util * projected_equity_usd
        if num_im > _ZERO:
            den_im = im - cfg.target_im_util * c_rate * abs_notional
            if den_im <= _ZERO:
                return Decimal("1.000000")
            alpha_im = num_im / den_im
            if alpha_im > alpha_req:
                alpha_req = alpha_im

    if alpha_req <= _ZERO:
        return Decimal("0.000000")
    if alpha_req >= _ONE:
        return Decimal("1.000000")

    # Round UP to 4 decimal places so post-deleverage health strictly clears h_target.
    alpha_ceil = alpha_req.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
    return min(Decimal("1.000000"), quantize_ratio(alpha_ceil))


def plan_margin_rebalance_causal(
    venues: Sequence[Union[VenueMarginSnapshot, Mapping[str, Any]]],
    routes: Optional[Sequence[Union[TransferRoute, Mapping[str, Any]]]] = None,
    *,
    decision_ts_ms: Optional[int] = None,
    pending_inflows_by_venue: Optional[Mapping[str, Any]] = None,
    verified_in_flight_transfers: Optional[Sequence[Union[VerifiedInFlightTransfer, Mapping[str, Any]]]] = None,
    config: Optional[RebalancerConfig] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Deterministic two-mode cross-venue margin rebalancer & emergency deleverage planner.

    Mode 1 (`PLANNED_REBALANCE_TRANSFER`):
      Minimum-cost, cycle-free, exact-Decimal USD-conserving advisory transfers
      (`approval_required = True`, NEVER executed) from healthy non-paused donors
      when `L_{u->v} < 0.35 * TTL_v` and post-transfer recipient share `<= 35%`.

    Mode 2 (`EMERGENCY_CROSS_VENUE_DELEVERAGE`):
      Immediate paired reduce-only cross-venue leg reductions matched strictly by
      canonical base instrument (`instrument == instrument`) whenever `L_{u->v} >= 0.35 * TTL_v`,
      all donors have paused withdrawals, bridges are paused/congested, `h_v < 25%`,
      or `VENUE_TELEMETRY_STALE`.

    Pending Transfer Verification Fail-Closed Gate:
      Bare unverified `pending_inflows_by_venue[venue] = <USD>` amounts WITHOUT a
      verified transfer record (`transfer_id`, `status in {"CONFIRMED_IN_FLIGHT", "SETTLING"}`,
      finite `eta_s >= 0`, and `eta_s < 0.35 * TTL_v`) are ignored (`0.00` credit) so
      emergency deleveraging NEVER gets suppressed by unverified pending balances.
    """
    assert_paper_shadow_only(live=live)
    if routes is not None:
        assert_no_secrets(routes, _path="$.routes")
    if pending_inflows_by_venue is not None:
        assert_no_secrets(pending_inflows_by_venue, _path="$.pending_inflows_by_venue")
    if verified_in_flight_transfers is not None:
        assert_no_secrets(verified_in_flight_transfers, _path="$.verified_in_flight_transfers")

    cfg = config if config is not None else RebalancerConfig()
    assessments, resolved_ts, total_healthy_eq, portfolio_flags = _assess_venues_internal(
        venues, decision_ts_ms=decision_ts_ms, config=cfg
    )
    by_venue: Dict[str, VenueHealthAssessment] = {a.venue: a for a in assessments}

    # Parse and strictly verify in-flight transfer records.
    # Bare scalar USD amounts without transfer_id + verified status + finite ETA are
    # ignored fail-closed (0.00 credit) so they NEVER suppress emergency reductions.
    verified_records_by_venue: Dict[str, List[Tuple[str, Decimal, Decimal, str]]] = {}
    ignored_unverified_pending: List[Dict[str, Any]] = []
    seen_transfer_ids: Set[str] = set()

    def _ingest_transfer_candidate(raw_item: Any, *, default_venue: Optional[str] = None) -> None:
        if isinstance(raw_item, VerifiedInFlightTransfer):
            tid_raw = raw_item.transfer_id
            dst_raw = raw_item.dest_venue
            amt_raw = raw_item.amount_usd
            st_raw = raw_item.status
            eta_raw = raw_item.eta_s
        elif isinstance(raw_item, Mapping):
            tid_raw = raw_item.get("transfer_id")
            dst_raw = raw_item.get("dest_venue", default_venue)
            amt_raw = raw_item.get("amount_usd", raw_item.get("inflow_usd"))
            st_raw = raw_item.get("status")
            eta_raw = raw_item.get("eta_s")
        else:
            # Bare scalar pending USD without transfer_id/status/eta -> FAIL-CLOSED IGNORE!
            ignored_unverified_pending.append({
                "dest_venue": default_venue,
                "transfer_id": None,
                "reason": "UNVERIFIED_BARE_PENDING_USD_IGNORED",
                "credited_usd": 0.0,
            })
            return

        try:
            dst_norm = _normalize_venue(dst_raw)
        except ValueError:
            ignored_unverified_pending.append({
                "dest_venue": default_venue,
                "transfer_id": str(tid_raw) if isinstance(tid_raw, str) else None,
                "reason": "INVALID_TRANSFER_DEST_VENUE",
                "credited_usd": 0.0,
            })
            return

        if not isinstance(tid_raw, str) or not tid_raw.strip():
            ignored_unverified_pending.append({
                "dest_venue": dst_norm,
                "transfer_id": None,
                "reason": "MISSING_TRANSFER_ID",
                "credited_usd": 0.0,
            })
            return
        tid = tid_raw.strip()
        if tid in seen_transfer_ids:
            ignored_unverified_pending.append({
                "dest_venue": dst_norm,
                "transfer_id": tid,
                "reason": "DUPLICATE_TRANSFER_ID",
                "credited_usd": 0.0,
            })
            return

        st_norm = st_raw.strip().upper() if isinstance(st_raw, str) else ""
        if st_norm not in VERIFIED_IN_FLIGHT_STATUSES:
            ignored_unverified_pending.append({
                "dest_venue": dst_norm,
                "transfer_id": tid,
                "status": st_norm or None,
                "reason": "UNVERIFIED_TRANSFER_STATUS",
                "credited_usd": 0.0,
            })
            return

        eta_dec = _parse_decimal_strict(eta_raw)
        if eta_dec is None or eta_dec < _ZERO:
            ignored_unverified_pending.append({
                "dest_venue": dst_norm,
                "transfer_id": tid,
                "status": st_norm,
                "reason": "INVALID_TRANSFER_ETA",
                "credited_usd": 0.0,
            })
            return

        amt_dec = _parse_decimal_strict(amt_raw)
        if amt_dec is None or amt_dec <= _ZERO:
            ignored_unverified_pending.append({
                "dest_venue": dst_norm,
                "transfer_id": tid,
                "status": st_norm,
                "reason": "INVALID_TRANSFER_AMOUNT",
                "credited_usd": 0.0,
            })
            return

        seen_transfer_ids.add(tid)
        verified_records_by_venue.setdefault(dst_norm, []).append(
            (tid, quantize_usd(amt_dec), quantize_usd(eta_dec), st_norm)
        )

    if verified_in_flight_transfers is not None:
        for item in verified_in_flight_transfers:
            _ingest_transfer_candidate(item)

    if pending_inflows_by_venue is not None:
        for vk, val in pending_inflows_by_venue.items():
            v_norm = _normalize_venue(vk)
            if isinstance(val, (VerifiedInFlightTransfer, Mapping)):
                _ingest_transfer_candidate(val, default_venue=v_norm)
            elif isinstance(val, (list, tuple)):
                for sub_item in val:
                    _ingest_transfer_candidate(sub_item, default_venue=v_norm)
            else:
                # Bare scalar pending USD without transfer_id, status, and finite ETA MUST be ignored!
                _ingest_transfer_candidate(val, default_venue=v_norm)

    route_list: List[TransferRoute] = (
        [_coerce_transfer_route(r) for r in routes]
        if routes is not None
        else default_transfer_routes([a.venue for a in assessments])
    )

    # Partition venues cleanly: donors vs planned-transfer candidates vs immediate emergency.
    donor_remaining: Dict[str, Decimal] = {}
    planned_recipients: List[VenueHealthAssessment] = []
    emergency_reasons: Dict[str, List[str]] = {}

    for a in assessments:
        if not a.telemetry_valid:
            emergency_reasons.setdefault(a.venue, []).append(FLAG_VENUE_TELEMETRY_STALE)
            continue
        if a.emergency_reduce_only:
            emergency_reasons.setdefault(a.venue, []).append(FLAG_VENUE_CRITICAL_BUFFER)
            continue
        if a.deficit_to_target_usd > _ZERO:
            if a.deposits_paused:
                emergency_reasons.setdefault(a.venue, []).append(FLAG_DEPOSITS_PAUSED)
            else:
                planned_recipients.append(a)
            continue
        if not a.withdrawals_paused and a.free_withdrawable_usd > _ZERO:
            donor_remaining[a.venue] = a.free_withdrawable_usd

    # Sort recipients deterministically: lowest health ratio, lowest TTL, then venue name.
    planned_recipients.sort(key=lambda x: (x.margin_health_ratio, x.ttl_seconds, x.venue))

    transfer_instructions: List[TransferInstruction] = []
    route_rejections: List[Dict[str, Any]] = []
    for ign in ignored_unverified_pending:
        route_rejections.append({
            "dest_venue": ign["dest_venue"],
            "source_venue": None,
            "rail_id": ign.get("transfer_id"),
            "reason": ign["reason"],
        })
    recipient_received: Dict[str, Decimal] = {a.venue: _ZERO for a in assessments}
    donor_sent: Dict[str, Decimal] = {a.venue: _ZERO for a in assessments}
    verified_credited_pending_by_venue: Dict[str, Decimal] = {a.venue: _ZERO for a in assessments}
    running_total_eq = total_healthy_eq
    used_route_budget: Dict[str, Decimal] = {}

    # ------------------------------------------------------------------
    # Phase A: Minimum-Cost Cycle-Free Planned Rebalance Transfers
    # ------------------------------------------------------------------
    for rec in planned_recipients:
        safe_ttl_budget = quantize_usd(rec.ttl_seconds * cfg.ttl_safety_fraction)
        already_in_flight = _ZERO
        for tid, amt_d, eta_d, st_norm in verified_records_by_venue.get(rec.venue, ()):
            if eta_d < safe_ttl_budget:
                already_in_flight = quantize_usd(already_in_flight + amt_d)
            else:
                ignored_unverified_pending.append({
                    "dest_venue": rec.venue,
                    "transfer_id": tid,
                    "status": st_norm,
                    "eta_s": _dec_to_float(eta_d),
                    "safe_ttl_budget_s": _dec_to_float(safe_ttl_budget),
                    "reason": "IN_FLIGHT_ETA_EXCEEDS_SAFE_TTL",
                    "credited_usd": 0.0,
                })
                route_rejections.append({
                    "dest_venue": rec.venue,
                    "source_venue": None,
                    "rail_id": tid,
                    "reason": "IN_FLIGHT_ETA_EXCEEDS_SAFE_TTL",
                    "effective_latency_s": _dec_to_float(eta_d),
                    "safe_ttl_budget_s": _dec_to_float(safe_ttl_budget),
                })

        verified_credited_pending_by_venue[rec.venue] = already_in_flight
        remaining_need = quantize_usd(max(_ZERO, rec.deficit_to_target_usd - already_in_flight))
        saw_any_route = False
        candidates: List[Tuple[Decimal, Decimal, Decimal, str, str, TransferRoute, Decimal, Decimal, Decimal, Optional[Decimal], Decimal]] = []

        if remaining_need > _ZERO:
            # Compute concentration headroom for recipient: post-transfer equity <= cap * total_post_eq.
            current_rec_eq = quantize_usd(rec.effective_equity_usd + recipient_received[rec.venue])
            max_allowed_rec_eq = quantize_usd(running_total_eq * cfg.max_venue_concentration_pct)
            conc_headroom = quantize_usd(max(_ZERO, max_allowed_rec_eq - current_rec_eq))
            if conc_headroom <= _ZERO:
                route_rejections.append({
                    "dest_venue": rec.venue,
                    "source_venue": None,
                    "rail_id": None,
                    "reason": "RECIPIENT_AT_CONCENTRATION_CAP",
                    "detail": (
                        f"{rec.venue} share {float(rec.concentration_share):.4f} already at/above "
                        f"cap {float(cfg.max_venue_concentration_pct):.4f}"
                    ),
                })
                emergency_reasons.setdefault(rec.venue, []).append("CONCENTRATION_CAP_BLOCKS_TRANSFER")
                continue

            target_inflow_cap = min(remaining_need, conc_headroom)

            # Evaluate all directed routes into `rec.venue`.
            for r in route_list:
                dst = _normalize_venue(r.dest_venue)
                if dst != rec.venue:
                    continue
                saw_any_route = True
                src = _normalize_venue(r.source_venue)
                if src == dst or src not in by_venue:
                    route_rejections.append({
                        "dest_venue": dst,
                        "source_venue": src,
                        "rail_id": r.rail_id,
                        "reason": "UNKNOWN_OR_SELF_SOURCE",
                    })
                    continue

                src_a = by_venue[src]
                if not src_a.telemetry_valid:
                    route_rejections.append({
                        "dest_venue": dst,
                        "source_venue": src,
                        "rail_id": r.rail_id,
                        "reason": "DONOR_TELEMETRY_STALE",
                    })
                    continue
                if src_a.withdrawals_paused:
                    route_rejections.append({
                        "dest_venue": dst,
                        "source_venue": src,
                        "rail_id": r.rail_id,
                        "reason": "DONOR_WITHDRAWALS_PAUSED",
                    })
                    continue
                if donor_remaining.get(src, _ZERO) <= _ZERO:
                    route_rejections.append({
                        "dest_venue": dst,
                        "source_venue": src,
                        "rail_id": r.rail_id,
                        "reason": "DONOR_NO_FREE_WITHDRAWABLE_EXCESS",
                    })
                    continue

                # Validate route numeric fields fail-closed.
                eff_lat = r.effective_latency_s()
                cong_mult = _parse_decimal_strict(r.congestion_multiplier)
                fee_bps = _parse_decimal_strict(r.bridge_fee_bps)
                gas_usd = _parse_decimal_strict(r.gas_usd)
                min_tx = _parse_decimal_strict(r.min_transfer_usd)
                max_tx = _parse_decimal_strict(r.max_transfer_usd) if r.max_transfer_usd is not None else None

                if (
                    eff_lat is None
                    or cong_mult is None
                    or fee_bps is None
                    or gas_usd is None
                    or min_tx is None
                    or fee_bps < _ZERO
                    or fee_bps >= _BP_DIVISOR
                    or gas_usd < _ZERO
                    or min_tx < _ZERO
                    or (r.max_transfer_usd is not None and (max_tx is None or max_tx <= _ZERO))
                ):
                    route_rejections.append({
                        "dest_venue": dst,
                        "source_venue": src,
                        "rail_id": r.rail_id,
                        "reason": "ROUTE_TELEMETRY_INVALID",
                    })
                    continue

                if r.paused:
                    route_rejections.append({
                        "dest_venue": dst,
                        "source_venue": src,
                        "rail_id": r.rail_id,
                        "reason": "BRIDGE_PAUSED",
                    })
                    continue

                if cong_mult > cfg.max_congestion_multiplier:
                    route_rejections.append({
                        "dest_venue": dst,
                        "source_venue": src,
                        "rail_id": r.rail_id,
                        "reason": "BRIDGE_CONGESTION_GUARD",
                        "congestion_multiplier": _dec_to_float(cong_mult),
                    })
                    continue

                # Mandatory latency vs TTL safety gate: L_{u->v} < 0.35 * TTL_v
                if eff_lat >= safe_ttl_budget:
                    route_rejections.append({
                        "dest_venue": dst,
                        "source_venue": src,
                        "rail_id": r.rail_id,
                        "reason": "LATENCY_EXCEEDS_SAFE_TTL",
                        "effective_latency_s": _dec_to_float(eff_lat),
                        "safe_ttl_budget_s": _dec_to_float(safe_ttl_budget),
                    })
                    continue

                # Estimate marginal unit cost per dollar delivered for minimum-cost ranking.
                probe_inflow = min(target_inflow_cap, donor_remaining[src])
                denom_rate = _ONE - (fee_bps / _BP_DIVISOR)
                probe_out = quantize_usd((probe_inflow + gas_usd) / denom_rate)
                probe_out = min(probe_out, donor_remaining[src])
                if max_tx is not None:
                    rem_route_cap = quantize_usd(max(_ZERO, max_tx - used_route_budget.get(r.rail_id, _ZERO)))
                    probe_out = min(probe_out, rem_route_cap)
                _, probe_fee, probe_net = _compute_transfer_fee_and_inflow(probe_out, fee_bps, gas_usd)
                eff_min_tx = max(cfg.min_transfer_usd, quantize_usd(min_tx))
                if probe_out < eff_min_tx or probe_net <= _ZERO:
                    route_rejections.append({
                        "dest_venue": dst,
                        "source_venue": src,
                        "rail_id": r.rail_id,
                        "reason": "BELOW_MIN_TRANSFER_OR_NON_POSITIVE_NET",
                    })
                    continue

                unit_cost = quantize_ratio(probe_fee / probe_net)
                donor_excess_conc = max(_ZERO, src_a.concentration_share - cfg.max_venue_concentration_pct)
                candidates.append((
                    unit_cost,
                    -donor_excess_conc,
                    eff_lat,
                    src,
                    r.rail_id,
                    r,
                    eff_lat,
                    fee_bps,
                    gas_usd,
                    max_tx,
                    eff_min_tx,
                ))

            # Sort by minimum unit transfer cost, then draining over-concentrated donors, then lowest latency.
            candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))

            for cand in candidates:
                if remaining_need <= _ZERO:
                    break
                _, _, _, src, rail_id, route_obj, eff_lat, fee_bps, gas_usd, max_tx, eff_min_tx = cand
                avail_donor = donor_remaining.get(src, _ZERO)
                if avail_donor < eff_min_tx:
                    continue

                # Recompute exact concentration headroom against live running_total_eq.
                cur_rec_eq = quantize_usd(rec.effective_equity_usd + recipient_received[rec.venue])
                max_cap_eq = quantize_usd(running_total_eq * cfg.max_venue_concentration_pct)
                cur_headroom = quantize_usd(max(_ZERO, max_cap_eq - cur_rec_eq))
                desired_inflow = min(remaining_need, cur_headroom)
                if desired_inflow <= _ZERO:
                    break

                denom_rate = _ONE - (fee_bps / _BP_DIVISOR)
                outflow = quantize_usd((desired_inflow + gas_usd) / denom_rate)
                outflow = min(outflow, avail_donor)
                if max_tx is not None:
                    rem_route_cap = quantize_usd(max(_ZERO, max_tx - used_route_budget.get(rail_id, _ZERO)))
                    outflow = min(outflow, rem_route_cap)
                if outflow < eff_min_tx:
                    continue

                bps_fee, total_fee, inflow = _compute_transfer_fee_and_inflow(outflow, fee_bps, gas_usd)

                # Enforce strict post-transfer concentration cap: (cur_rec_eq + inflow) <= cap * (running_total_eq - total_fee).
                while outflow >= eff_min_tx and inflow > _ZERO:
                    post_tot = quantize_usd(running_total_eq - total_fee)
                    post_cap = quantize_usd(post_tot * cfg.max_venue_concentration_pct)
                    if cur_rec_eq + inflow <= post_cap:
                        break
                    excess = quantize_usd((cur_rec_eq + inflow) - post_cap)
                    step = max(_CENT, excess)
                    outflow = quantize_usd(outflow - step)
                    if outflow < eff_min_tx:
                        break
                    bps_fee, total_fee, inflow = _compute_transfer_fee_and_inflow(outflow, fee_bps, gas_usd)

                if outflow < eff_min_tx or inflow <= _ZERO:
                    continue

                # Re-verify exact USD conservation before appending instruction.
                assert outflow == quantize_usd(inflow + total_fee)

                lat_ratio = (
                    quantize_ratio(eff_lat / rec.ttl_seconds)
                    if rec.ttl_seconds > _ZERO
                    else Decimal("1.000000")
                )
                inst_id = "tx-" + _sha256_hex({
                    "ts": resolved_ts,
                    "rail_id": rail_id,
                    "src": src,
                    "dst": rec.venue,
                    "outflow": _usd_str(outflow),
                    "seq": len(transfer_instructions),
                })[:20]

                transfer_instructions.append(
                    TransferInstruction(
                        instruction_id=inst_id,
                        rail_id=rail_id,
                        source_venue=src,
                        dest_venue=rec.venue,
                        asset=str(route_obj.asset).strip().upper() or "USDC",
                        outflow_usd=outflow,
                        fee_usd=total_fee,
                        bps_fee_usd=bps_fee,
                        gas_usd=quantize_usd(gas_usd),
                        inflow_usd=inflow,
                        effective_latency_s=eff_lat,
                        dest_ttl_seconds=rec.ttl_seconds,
                        latency_to_ttl_ratio=lat_ratio,
                        approval_required=True,
                        requires_explicit_owner_approval=True,
                        advisory_only=True,
                        executed=False,
                        execution_mode=EXECUTION_MODE,
                        live_order_capable=False,
                        fee_schedule_verified=False,
                    )
                )
                donor_remaining[src] = quantize_usd(avail_donor - outflow)
                donor_sent[src] = quantize_usd(donor_sent[src] + outflow)
                recipient_received[rec.venue] = quantize_usd(recipient_received[rec.venue] + inflow)
                used_route_budget[rail_id] = quantize_usd(used_route_budget.get(rail_id, _ZERO) + outflow)
                running_total_eq = quantize_usd(running_total_eq - total_fee)
                remaining_need = quantize_usd(max(_ZERO, remaining_need - inflow))

        # Check if planned transfers + VERIFIED fast-ETA in-flight inflows suffice to lift venue out of warning zone.
        proj_eq_after_tx = quantize_usd(
            rec.effective_equity_usd + recipient_received[rec.venue] + already_in_flight
        )
        proj_health = (
            quantize_ratio((proj_eq_after_tx - rec.maintenance_margin_usd) / proj_eq_after_tx)
            if proj_eq_after_tx > _ZERO
            else Decimal("0.000000")
        )
        proj_im_util = (
            quantize_ratio(rec.initial_margin_usd / proj_eq_after_tx)
            if proj_eq_after_tx > _ZERO
            else Decimal("1.000000")
        )
        if proj_health < cfg.warning_buffer_pct or proj_im_util > cfg.target_im_util:
            if not saw_any_route:
                emergency_reasons.setdefault(rec.venue, []).append("NO_TRANSFER_ROUTES_AVAILABLE")
            elif not candidates:
                emergency_reasons.setdefault(rec.venue, []).append(
                    "NO_SAFE_FAST_DONOR_ROUTE_AVAILABLE"
                )
            else:
                emergency_reasons.setdefault(rec.venue, []).append(
                    "INSUFFICIENT_TRANSFER_COVERAGE_FALLBACK"
                )

    # Verify strict cycle-free routing invariant.
    cycle_free = _is_cycle_free(transfer_instructions)
    if not cycle_free:
        raise RuntimeError("Internal invariant failure: cycle detected in planned transfers")

    # ------------------------------------------------------------------
    # Phase B: Emergency Cross-Venue Paired Reduce-Only Deleveraging
    #          (Matched strictly by recognized canonical instrument; NEVER pairs
    #           UNKNOWN / placeholder sentinels or fills halted venues!)
    # ------------------------------------------------------------------
    deleverage_orders: List[DeleverageOrder] = []
    distressed_cut_by_venue: Dict[str, Decimal] = {}
    distressed_long_cut_by_inst: Dict[str, Decimal] = {}
    distressed_short_cut_by_inst: Dict[str, Decimal] = {}
    unmatched_unresolved_exposure: List[Dict[str, Any]] = []
    unresolved_venues_recorded: Set[str] = set()

    for venue_id in sorted(emergency_reasons.keys()):
        a = by_venue[venue_id]
        inst = a.instrument or _canonical_instrument(a.symbol)
        inst_matchable = _is_canonical_matchable_instrument(inst)
        reasons_str = ",".join(dict.fromkeys(emergency_reasons[venue_id]))

        venue_halted = bool(a.trading_halted)
        zero_depth = (a.available_depth_usd is not None and a.available_depth_usd <= _ZERO)
        exec_blocked = venue_halted or zero_depth
        blocked_status = "PENDING_VENUE_TRADING_HALTED" if venue_halted else "REJECTED_ZERO_DEPTH"

        if not a.telemetry_valid and not a.notional_known:
            # Corrupt/unknown position size: emit full fail-closed reduce-only flatten.
            deleverage_orders.append(
                DeleverageOrder(
                    cloid=_deterministic_cloid({
                        "ts": resolved_ts,
                        "venue": venue_id,
                        "role": "DISTRESSED_LEG",
                        "reason": reasons_str,
                        "flatten_all": True,
                    }),
                    venue=venue_id,
                    symbol=a.symbol,
                    instrument=inst,
                    role="DISTRESSED_LEG",
                    side="FLATTEN_ALL",
                    reduce_fraction=Decimal("1.000000"),
                    notional_reduction_usd=_ZERO,
                    signed_delta_change_usd=_ZERO,
                    estimated_exec_cost_bp=a.one_way_exec_cost_bp,
                    estimated_exec_cost_usd=_ZERO,
                    reason=reasons_str,
                    flatten_all_positions=True,
                    execution_status=(blocked_status if exec_blocked else "READY"),
                    executable_now=(not exec_blocked),
                )
            )
            if not inst_matchable:
                unresolved_venues_recorded.add(venue_id)
                unmatched_unresolved_exposure.append({
                    "venue": venue_id,
                    "symbol": a.symbol,
                    "instrument": inst,
                    "role": "DISTRESSED_LEG",
                    "net_notional_before_usd": 0.0,
                    "net_notional_before_usd_exact": "0.00",
                    "distressed_cut_usd": 0.0,
                    "distressed_cut_usd_exact": "0.00",
                    "signed_delta_change_usd": 0.0,
                    "signed_delta_change_usd_exact": "0.00",
                    "reason": "UNRESOLVED_INSTRUMENT_CANNOT_PAIR_COUNTER_LEG",
                    "warning": (
                        f"Venue '{venue_id}' has unresolved instrument '{inst}' (raw symbol '{a.symbol}'): "
                        "distressed flatten emitted without synthetic counter-leg pairing."
                    ),
                })
            continue

        abs_not = abs(a.net_notional_usd)
        if abs_not <= _ZERO:
            continue

        # Notice: unarrived planned transfers are NOT credited to settled equity for
        # emergency deleverage sizing (fail-closed — exchange liquidates on settled equity!).
        alpha = _compute_emergency_reduce_fraction(
            a, projected_equity_usd=a.effective_equity_usd, cfg=cfg
        )
        if alpha <= _ZERO:
            continue

        raw_cut = quantize_usd(abs_not * alpha)
        if raw_cut < cfg.min_order_usd and abs_not > cfg.min_order_usd:
            raw_cut = cfg.min_order_usd
        desired_cut_usd = min(abs_not, raw_cut)

        if exec_blocked:
            # Halted or zero-depth venue CANNOT execute fills -> keep PENDING/REJECTED
            # with zero executable delta so offsetting legs NEVER unwind against unexecuted fills!
            side = "SELL" if a.net_notional_usd > _ZERO else "BUY"
            actual_frac = quantize_ratio(desired_cut_usd / abs_not)
            deleverage_orders.append(
                DeleverageOrder(
                    cloid=_deterministic_cloid({
                        "ts": resolved_ts,
                        "venue": venue_id,
                        "role": "DISTRESSED_LEG",
                        "side": side,
                        "cut_usd": _usd_str(desired_cut_usd),
                        "reason": reasons_str,
                        "status": blocked_status,
                    }),
                    venue=venue_id,
                    symbol=a.symbol,
                    instrument=inst,
                    role="DISTRESSED_LEG",
                    side=side,
                    reduce_fraction=actual_frac,
                    notional_reduction_usd=desired_cut_usd,
                    signed_delta_change_usd=_ZERO,
                    estimated_exec_cost_bp=a.one_way_exec_cost_bp,
                    estimated_exec_cost_usd=_ZERO,
                    reason=reasons_str,
                    flatten_all_positions=(desired_cut_usd >= abs_not),
                    execution_status=blocked_status,
                    executable_now=False,
                )
            )
            if not inst_matchable:
                unresolved_venues_recorded.add(venue_id)
                unmatched_unresolved_exposure.append({
                    "venue": venue_id,
                    "symbol": a.symbol,
                    "instrument": inst,
                    "role": "DISTRESSED_LEG",
                    "net_notional_before_usd": _dec_to_float(a.net_notional_usd),
                    "net_notional_before_usd_exact": _usd_str(a.net_notional_usd),
                    "distressed_cut_usd": 0.0,
                    "distressed_cut_usd_exact": "0.00",
                    "signed_delta_change_usd": 0.0,
                    "signed_delta_change_usd_exact": "0.00",
                    "reason": "UNRESOLVED_INSTRUMENT_CANNOT_PAIR_COUNTER_LEG",
                    "warning": (
                        f"Venue '{venue_id}' has unresolved instrument '{inst}' (raw symbol '{a.symbol}'): "
                        f"distressed order blocked ({blocked_status}) and excluded from counter-leg pairing."
                    ),
                })
            continue

        # Respect available executable depth if supplied
        cut_usd = desired_cut_usd
        order_status = "READY"
        if a.available_depth_usd is not None and a.available_depth_usd < cut_usd:
            cut_usd = quantize_usd(a.available_depth_usd)
            order_status = "PARTIAL_FILL_DEPTH_CAPPED"
        if cut_usd <= _ZERO:
            continue
        actual_frac = quantize_ratio(cut_usd / abs_not)

        # Direction: reducing a long (> 0) means SELL (delta change = -cut_usd);
        # reducing a short (< 0) means BUY (delta change = +cut_usd).
        if a.net_notional_usd > _ZERO:
            side = "SELL"
            delta_change = quantize_usd(-cut_usd)
            if inst_matchable:
                distressed_long_cut_by_inst[inst] = quantize_usd(
                    distressed_long_cut_by_inst.get(inst, _ZERO) + cut_usd
                )
        else:
            side = "BUY"
            delta_change = quantize_usd(cut_usd)
            if inst_matchable:
                distressed_short_cut_by_inst[inst] = quantize_usd(
                    distressed_short_cut_by_inst.get(inst, _ZERO) + cut_usd
                )

        if not inst_matchable:
            # H10 fail-closed: NEVER pair counter-legs on UNKNOWN / placeholder sentinels!
            # Reduce the distressed venue cleanly, leave exposure strictly unmatched, and record warning.
            unresolved_venues_recorded.add(venue_id)
            unmatched_unresolved_exposure.append({
                "venue": venue_id,
                "symbol": a.symbol,
                "instrument": inst,
                "role": "DISTRESSED_LEG",
                "net_notional_before_usd": _dec_to_float(a.net_notional_usd),
                "net_notional_before_usd_exact": _usd_str(a.net_notional_usd),
                "distressed_cut_usd": _dec_to_float(cut_usd),
                "distressed_cut_usd_exact": _usd_str(cut_usd),
                "signed_delta_change_usd": _dec_to_float(delta_change),
                "signed_delta_change_usd_exact": _usd_str(delta_change),
                "reason": "UNRESOLVED_INSTRUMENT_CANNOT_PAIR_COUNTER_LEG",
                "warning": (
                    f"Venue '{venue_id}' has unresolved instrument '{inst}' (raw symbol '{a.symbol}'): "
                    f"reduced distressed leg by ${_usd_str(cut_usd)} with ZERO synthetic counter-leg pairing."
                ),
            })

        exec_cost = quantize_usd(cut_usd * a.one_way_exec_cost_bp / _BP_DIVISOR)
        distressed_cut_by_venue[venue_id] = cut_usd
        deleverage_orders.append(
            DeleverageOrder(
                cloid=_deterministic_cloid({
                    "ts": resolved_ts,
                    "venue": venue_id,
                    "role": "DISTRESSED_LEG",
                    "side": side,
                    "cut_usd": _usd_str(cut_usd),
                    "reason": reasons_str,
                }),
                venue=venue_id,
                symbol=a.symbol,
                instrument=inst,
                role="DISTRESSED_LEG",
                side=side,
                reduce_fraction=actual_frac,
                notional_reduction_usd=cut_usd,
                signed_delta_change_usd=delta_change,
                estimated_exec_cost_bp=a.one_way_exec_cost_bp,
                estimated_exec_cost_usd=exec_cost,
                reason=reasons_str,
                flatten_all_positions=(cut_usd >= abs_not),
                execution_status=order_status,
                executable_now=True,
            )
        )

    # Also explicitly report any other venues carrying non-zero exposure under an unresolved instrument
    for a in sorted(assessments, key=lambda x: x.venue):
        if a.venue in unresolved_venues_recorded:
            continue
        a_inst = a.instrument or _canonical_instrument(a.symbol)
        if not _is_canonical_matchable_instrument(a_inst) and (not a.notional_known or abs(a.net_notional_usd) > _ZERO):
            unmatched_unresolved_exposure.append({
                "venue": a.venue,
                "symbol": a.symbol,
                "instrument": a_inst,
                "role": "UNRESOLVED_NON_MATCHABLE_VENUE",
                "net_notional_before_usd": _dec_to_float(a.net_notional_usd),
                "net_notional_before_usd_exact": _usd_str(a.net_notional_usd),
                "distressed_cut_usd": 0.0,
                "distressed_cut_usd_exact": "0.00",
                "signed_delta_change_usd": 0.0,
                "signed_delta_change_usd_exact": "0.00",
                "reason": "UNRESOLVED_INSTRUMENT_EXCLUDED_FROM_PAIRING",
                "warning": (
                    f"Venue '{a.venue}' has unresolved instrument '{a_inst}' (raw symbol '{a.symbol}'): "
                    "excluded from counter-leg delta matching."
                ),
            })

    # Paired Counter-Leg Reduction: strictly matched per recognized canonical instrument!
    # NEVER pairs unrelated assets (e.g. BTC long with ETH short) OR unknown/placeholder sentinels.
    distressed_instruments = sorted(
        inst_k
        for inst_k in (set(distressed_long_cut_by_inst.keys()) | set(distressed_short_cut_by_inst.keys()))
        if _is_canonical_matchable_instrument(inst_k)
    )
    for inst in distressed_instruments:
        net_inst_imbalance = quantize_usd(
            distressed_long_cut_by_inst.get(inst, _ZERO)
            - distressed_short_cut_by_inst.get(inst, _ZERO)
        )
        if net_inst_imbalance == _ZERO:
            continue
        need_short_cut = net_inst_imbalance > _ZERO
        target_counter_cut = abs(net_inst_imbalance)

        # Eligible opposing venues: SAME recognized canonical instrument, open (`not trading_halted`),
        # non-zero executable depth, known notional of opposite sign, with remaining un-cut notional > 0.
        opp_venues: List[Tuple[VenueHealthAssessment, Decimal]] = []
        total_opp_cap = _ZERO
        for a in sorted(assessments, key=lambda x: x.venue):
            a_inst = a.instrument or _canonical_instrument(a.symbol)
            if not _is_canonical_matchable_instrument(a_inst) or a_inst != inst:
                continue
            if a.trading_halted or not a.notional_known:
                continue
            if a.available_depth_usd is not None and a.available_depth_usd <= _ZERO:
                continue
            if need_short_cut and a.net_notional_usd >= _ZERO:
                continue
            if not need_short_cut and a.net_notional_usd <= _ZERO:
                continue
            already_cut = distressed_cut_by_venue.get(a.venue, _ZERO)
            rem_cap = quantize_usd(max(_ZERO, abs(a.net_notional_usd) - already_cut))
            if a.available_depth_usd is not None:
                rem_cap = min(rem_cap, quantize_usd(a.available_depth_usd))
            if rem_cap > _ZERO:
                opp_venues.append((a, rem_cap))
                total_opp_cap = quantize_usd(total_opp_cap + rem_cap)

        allocatable = min(target_counter_cut, total_opp_cap)
        if allocatable > _ZERO and opp_venues:
            # Proportional exact-Decimal allocation with cent-residual reconciliation on largest leg.
            raw_allocs: List[Tuple[VenueHealthAssessment, Decimal, Decimal]] = []
            allocated_sum = _ZERO
            for a, cap in opp_venues:
                share_amt = quantize_usd(allocatable * cap / total_opp_cap)
                share_amt = min(cap, share_amt)
                raw_allocs.append((a, cap, share_amt))
                allocated_sum = quantize_usd(allocated_sum + share_amt)

            residual = quantize_usd(allocatable - allocated_sum)
            if residual != _ZERO:
                idx_order = sorted(
                    range(len(raw_allocs)),
                    key=lambda idx: (-raw_allocs[idx][1], raw_allocs[idx][0].venue),
                )
                for idx in idx_order:
                    if residual == _ZERO:
                        break
                    a_i, cap_i, amt_i = raw_allocs[idx]
                    if residual > _ZERO:
                        room = quantize_usd(cap_i - amt_i)
                        add = min(room, residual)
                        if add > _ZERO:
                            raw_allocs[idx] = (a_i, cap_i, quantize_usd(amt_i + add))
                            residual = quantize_usd(residual - add)
                    else:
                        sub = min(amt_i, abs(residual))
                        if sub > _ZERO:
                            raw_allocs[idx] = (a_i, cap_i, quantize_usd(amt_i - sub))
                            residual = quantize_usd(residual + sub)

            for a_i, _, counter_cut in raw_allocs:
                if counter_cut <= _ZERO:
                    continue
                abs_not_i = abs(a_i.net_notional_usd)
                side_i = "BUY" if need_short_cut else "SELL"
                delta_chg_i = quantize_usd(counter_cut) if side_i == "BUY" else quantize_usd(-counter_cut)
                frac_i = quantize_ratio(counter_cut / abs_not_i)
                cost_i = quantize_usd(counter_cut * a_i.one_way_exec_cost_bp / _BP_DIVISOR)
                deleverage_orders.append(
                    DeleverageOrder(
                        cloid=_deterministic_cloid({
                            "ts": resolved_ts,
                            "venue": a_i.venue,
                            "instrument": inst,
                            "role": "PAIRED_HEDGE_COUNTER_LEG",
                            "side": side_i,
                            "cut_usd": _usd_str(counter_cut),
                        }),
                        venue=a_i.venue,
                        symbol=a_i.symbol,
                        instrument=inst,
                        role="PAIRED_HEDGE_COUNTER_LEG",
                        side=side_i,
                        reduce_fraction=frac_i,
                        notional_reduction_usd=counter_cut,
                        signed_delta_change_usd=delta_chg_i,
                        estimated_exec_cost_bp=a_i.one_way_exec_cost_bp,
                        estimated_exec_cost_usd=cost_i,
                        reason="DELTA_NEUTRAL_PAIRED_HEDGE_REDUCTION",
                        flatten_all_positions=(counter_cut >= abs_not_i),
                        execution_status="READY",
                        executable_now=True,
                    )
                )

    # ------------------------------------------------------------------
    # Phase C: Conservation, Per-Instrument Delta-Neutrality & Projections
    # ------------------------------------------------------------------
    total_outflows = quantize_usd(sum((t.outflow_usd for t in transfer_instructions), _ZERO))
    total_inflows = quantize_usd(sum((t.inflow_usd for t in transfer_instructions), _ZERO))
    total_fees = quantize_usd(sum((t.fee_usd for t in transfer_instructions), _ZERO))
    conservation_err = quantize_usd(total_outflows - (total_inflows + total_fees))
    conserved = conservation_err == _ZERO

    executable_delev_orders = [o for o in deleverage_orders if o.executable_now]
    total_delev_notional = quantize_usd(sum((o.notional_reduction_usd for o in executable_delev_orders), _ZERO))
    total_delev_exec_cost = quantize_usd(sum((o.estimated_exec_cost_usd for o in executable_delev_orders), _ZERO))

    net_delta_before = quantize_usd(sum((a.net_notional_usd for a in assessments if a.notional_known), _ZERO))
    total_delta_change = quantize_usd(sum((o.signed_delta_change_usd for o in executable_delev_orders), _ZERO))
    net_delta_after = quantize_usd(net_delta_before + total_delta_change)
    delta_drift = quantize_usd(net_delta_after - net_delta_before)

    # Exact per-instrument delta neutrality & unmatched residual audit!
    all_instruments = sorted({
        (a.instrument or _canonical_instrument(a.symbol))
        for a in assessments
        if a.notional_known
    })
    delta_by_instrument: Dict[str, Dict[str, Any]] = {}
    unmatched_residual_by_instrument: Dict[str, float] = {}
    unmatched_residual_by_instrument_exact: Dict[str, str] = {}
    all_instruments_delta_preserved = True

    for inst in all_instruments:
        is_resolved = _is_canonical_matchable_instrument(inst)
        before_i = quantize_usd(
            sum(
                (a.net_notional_usd for a in assessments if a.notional_known and (a.instrument or _canonical_instrument(a.symbol)) == inst),
                _ZERO,
            )
        )
        inst_exec_orders = [
            o for o in executable_delev_orders
            if (o.instrument or _canonical_instrument(o.symbol)) == inst
        ]
        chg_i = quantize_usd(sum((o.signed_delta_change_usd for o in inst_exec_orders), _ZERO))
        after_i = quantize_usd(before_i + chg_i)
        drift_i = quantize_usd(after_i - before_i)
        unresolved_cut_occurred = (not is_resolved) and bool(inst_exec_orders)
        inst_preserved = (drift_i == _ZERO) and (not unresolved_cut_occurred)
        if not inst_preserved:
            all_instruments_delta_preserved = False
            unmatched_residual_by_instrument[inst] = _dec_to_float(drift_i)
            unmatched_residual_by_instrument_exact[inst] = _usd_str(drift_i)
        delta_by_instrument[inst] = {
            "resolved_instrument": is_resolved,
            "net_delta_before_usd": _dec_to_float(before_i),
            "net_delta_before_usd_exact": _usd_str(before_i),
            "net_delta_after_usd": _dec_to_float(after_i),
            "net_delta_after_usd_exact": _usd_str(after_i),
            "delta_drift_usd": _dec_to_float(drift_i),
            "delta_drift_usd_exact": _usd_str(drift_i),
            "delta_preserved": inst_preserved,
        }

    # Per-venue post-plan projection (strictly applying ONLY executable orders!).
    delev_cut_total_by_venue: Dict[str, Decimal] = {}
    delev_cost_by_venue: Dict[str, Decimal] = {}
    delev_delta_by_venue: Dict[str, Decimal] = {}
    for o in executable_delev_orders:
        delev_cut_total_by_venue[o.venue] = quantize_usd(
            delev_cut_total_by_venue.get(o.venue, _ZERO) + o.notional_reduction_usd
        )
        delev_cost_by_venue[o.venue] = quantize_usd(
            delev_cost_by_venue.get(o.venue, _ZERO) + o.estimated_exec_cost_usd
        )
        delev_delta_by_venue[o.venue] = quantize_usd(
            delev_delta_by_venue.get(o.venue, _ZERO) + o.signed_delta_change_usd
        )

    post_projections: Dict[str, Dict[str, Any]] = {}
    post_total_eq = _ZERO
    for a in assessments:
        if not a.telemetry_valid:
            continue
        p_eq = quantize_usd(
            max(
                _ZERO,
                a.effective_equity_usd
                - donor_sent[a.venue]
                + recipient_received[a.venue]
                - delev_cost_by_venue.get(a.venue, _ZERO),
            )
        )
        post_total_eq = quantize_usd(post_total_eq + p_eq)

    for a in assessments:
        if not a.telemetry_valid:
            post_projections[a.venue] = {
                "venue": a.venue,
                "telemetry_valid": False,
                "projected_equity_usd": 0.0,
                "projected_margin_health_ratio": 0.0,
                "projected_concentration_share": 0.0,
                "projected_net_notional_usd": _dec_to_float(
                    quantize_usd(a.net_notional_usd + delev_delta_by_venue.get(a.venue, _ZERO))
                ),
            }
            continue
        p_eq = quantize_usd(
            max(
                _ZERO,
                a.effective_equity_usd
                - donor_sent[a.venue]
                + recipient_received[a.venue]
                - delev_cost_by_venue.get(a.venue, _ZERO),
            )
        )
        abs_not = abs(a.net_notional_usd)
        cut_v = delev_cut_total_by_venue.get(a.venue, _ZERO)
        keep_frac = (
            max(_ZERO, (abs_not - cut_v) / abs_not)
            if abs_not > _ZERO
            else _ONE
        )
        p_mm = quantize_usd(a.maintenance_margin_usd * keep_frac)
        p_health = quantize_ratio((p_eq - p_mm) / p_eq) if p_eq > _ZERO else Decimal("0.000000")
        p_share = quantize_ratio(p_eq / post_total_eq) if post_total_eq > _ZERO else Decimal("0.000000")
        p_not = quantize_usd(a.net_notional_usd + delev_delta_by_venue.get(a.venue, _ZERO))
        post_projections[a.venue] = {
            "venue": a.venue,
            "telemetry_valid": True,
            "projected_equity_usd": _dec_to_float(p_eq),
            "projected_equity_usd_exact": _usd_str(p_eq),
            "projected_maintenance_margin_usd": _dec_to_float(p_mm),
            "projected_margin_health_ratio": _dec_to_float(p_health),
            "projected_concentration_share": _dec_to_float(p_share),
            "projected_net_notional_usd": _dec_to_float(p_not),
            "projected_net_notional_usd_exact": _usd_str(p_not),
        }

    # Determine overall action mode (fail-closed escalation!).
    if deleverage_orders or emergency_reasons:
        action_mode = MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE
    elif transfer_instructions:
        action_mode = MODE_PLANNED_REBALANCE_TRANSFER
    else:
        action_mode = MODE_HEALTHY

    health_dict = assess_cross_venue_margin_health(
        venues, decision_ts_ms=resolved_ts, config=cfg, live=False
    )

    unresolved_instrument_warnings = [entry["warning"] for entry in unmatched_unresolved_exposure]

    plan_core: Dict[str, Any] = {
        "schema_version": ENGINE_SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "advisory_only": True,
        "auto_transfer_executed": False,
        "decision_ts_ms": resolved_ts,
        "action_mode": action_mode,
        "approval_required": True if transfer_instructions else False,
        "all_transfers_require_approval": all(t.approval_required for t in transfer_instructions),
        "all_deleverage_orders_reduce_only": all(o.reduce_only for o in deleverage_orders),
        "transfer_count": len(transfer_instructions),
        "deleverage_order_count": len(deleverage_orders),
        "transfer_instructions": [t.to_dict() for t in transfer_instructions],
        "deleverage_orders": [o.to_dict() for o in deleverage_orders],
        "route_rejections": route_rejections,
        "verified_pending_inflows_usd_by_venue": {
            v: _dec_to_float(amt) for v, amt in sorted(verified_credited_pending_by_venue.items()) if amt > _ZERO
        },
        "ignored_unverified_pending_inflows": ignored_unverified_pending,
        "emergency_triggers_by_venue": {k: list(dict.fromkeys(v)) for k, v in sorted(emergency_reasons.items())},
        "unmatched_residual_by_instrument": unmatched_residual_by_instrument,
        "unmatched_residual_by_instrument_exact": unmatched_residual_by_instrument_exact,
        "unmatched_unresolved_exposure": unmatched_unresolved_exposure,
        "unresolved_instrument_warnings": unresolved_instrument_warnings,
        "conservation": {
            "total_outflows_usd": _dec_to_float(total_outflows),
            "total_outflows_usd_exact": _usd_str(total_outflows),
            "total_inflows_usd": _dec_to_float(total_inflows),
            "total_inflows_usd_exact": _usd_str(total_inflows),
            "total_fees_usd": _dec_to_float(total_fees),
            "total_fees_usd_exact": _usd_str(total_fees),
            "conservation_error_usd": _dec_to_float(conservation_err),
            "conservation_error_usd_exact": _usd_str(conservation_err),
            "conserved": conserved,
            "cycle_free": cycle_free,
        },
        "deleverage_summary": {
            "total_notional_reduced_usd": _dec_to_float(total_delev_notional),
            "total_notional_reduced_usd_exact": _usd_str(total_delev_notional),
            "total_estimated_exec_cost_usd": _dec_to_float(total_delev_exec_cost),
            "total_estimated_exec_cost_usd_exact": _usd_str(total_delev_exec_cost),
            "no_mid_fills_verified": True,
        },
        "delta_neutrality": {
            "net_delta_before_usd": _dec_to_float(net_delta_before),
            "net_delta_before_usd_exact": _usd_str(net_delta_before),
            "net_delta_after_usd": _dec_to_float(net_delta_after),
            "net_delta_after_usd_exact": _usd_str(net_delta_after),
            "delta_drift_usd": _dec_to_float(delta_drift),
            "delta_drift_usd_exact": _usd_str(delta_drift),
            "delta_preserved": (delta_drift == _ZERO and all_instruments_delta_preserved),
            "unmatched_residual_by_instrument": unmatched_residual_by_instrument,
            "unmatched_residual_by_instrument_exact": unmatched_residual_by_instrument_exact,
            "unmatched_unresolved_exposure": unmatched_unresolved_exposure,
            "by_instrument": delta_by_instrument,
        },
        "post_plan_venue_projections": post_projections,
        "triggered_flags": portfolio_flags,
        "health_assessment": health_dict,
    }
    plan_core["plan_sha256"] = _sha256_hex(plan_core)
    return _sanitize_json(plan_core)


# ---------------------------------------------------------------------------
# 6. Historical 7-Crisis Replay Engine & Causal Lookahead Verification
# ---------------------------------------------------------------------------

CRISIS_METADATA: Dict[str, Dict[str, Any]] = {
    "black_thursday_2020": {
        "id": "black_thursday_2020",
        "period": "2020-03",
        "date": "2020-03-12",
        "name": "Black Thursday COVID Liquidity Crash (Mar 2020)",
        "headline_btc_shock_pct": -45.0,
        "slippage_mult": Decimal("10.0"),
        "peak_congestion_mult": Decimal("5.5"),
        "bar_duration_s": 1800,
        "special_stress": "severe_l1_congestion_and_45pct_cascade",
    },
    "may_2021_liquidation_crash": {
        "id": "may_2021_liquidation_crash",
        "period": "2021-05",
        "date": "2021-05-19",
        "name": "May 2021 Leverage Liquidation Crash",
        "headline_btc_shock_pct": -30.0,
        "slippage_mult": Decimal("7.0"),
        "peak_congestion_mult": Decimal("4.5"),
        "bar_duration_s": 1800,
        "special_stress": "cascading_liquidation_and_intraday_whipsaw",
    },
    "luna_ust_contagion_2022": {
        "id": "luna_ust_contagion_2022",
        "period": "2022-05",
        "date": "2022-05-09",
        "name": "Terra/LUNA-UST Collapse & 3AC Contagion (May 2022)",
        "headline_btc_shock_pct": -35.0,
        "slippage_mult": Decimal("8.5"),
        "peak_congestion_mult": Decimal("3.5"),
        "bar_duration_s": 1800,
        "special_stress": "multi_wave_contagion_planned_then_emergency",
    },
    "ftx_venue_insolvency_2022": {
        "id": "ftx_venue_insolvency_2022",
        "period": "2022-11",
        "date": "2022-11-08",
        "name": "FTX / Alameda Venue Insolvency & Withdrawal Freeze (Nov 2022)",
        "headline_btc_shock_pct": -25.0,
        "slippage_mult": Decimal("8.0"),
        "peak_congestion_mult": Decimal("5.0"),
        "bar_duration_s": 1800,
        "special_stress": "winning_donor_withdrawal_freeze",
    },
    "usdc_depeg_2023": {
        "id": "usdc_depeg_2023",
        "period": "2023-03",
        "date": "2023-03-11",
        "name": "SVB Failure, USDC Depeg & Bridge Pause (Mar 2023)",
        "headline_btc_shock_pct": -12.0,
        "slippage_mult": Decimal("5.0"),
        "peak_congestion_mult": Decimal("6.0"),
        "bar_duration_s": 1800,
        "special_stress": "usdc_13pct_collateral_depeg_bridge_pause_and_btfp_squeeze",
    },
    "yen_carry_shock_2024": {
        "id": "yen_carry_shock_2024",
        "period": "2024-08",
        "date": "2024-08-05",
        "name": "BoJ Yen Carry Trade Unwind Flash Crash (Aug 2024)",
        "headline_btc_shock_pct": -20.0,
        "slippage_mult": Decimal("6.0"),
        "peak_congestion_mult": Decimal("3.0"),
        "bar_duration_s": 1800,
        "special_stress": "rapid_asian_session_flash_plunge_ttl_breach",
    },
    "hl_adl_cascade_2025": {
        "id": "hl_adl_cascade_2025",
        "period": "2025-10",
        "date": "2025-10-10",
        "name": "Hyperliquid Thin-Book / HLP ADL Cascade (Oct 2025)",
        "headline_btc_shock_pct": -22.0,
        "slippage_mult": Decimal("12.0"),
        "peak_congestion_mult": Decimal("4.5"),
        "bar_duration_s": 1800,
        "special_stress": "extreme_12x_slippage_and_winning_leg_adl_haircut",
    },
}


def build_crisis_bars(scenario_id: str) -> List[CrisisBar]:
    """Build deterministic, historically parameterized 30-min bar sequences for all 7 crises."""
    if scenario_id not in CRISIS_METADATA:
        raise ValueError(
            f"Unknown crisis scenario_id {scenario_id!r}; expected one of {MANDATORY_CRISIS_IDS}"
        )

    # Deterministic normalized price multipliers P_t / P_0 (base P_0 = $50,000.00).
    # Every path starts calmly (bars 0..3) before the crisis impulse unfolds causally.
    paths: Dict[str, Tuple[int, Tuple[str, ...]]] = {
        "black_thursday_2020": (
            1_583_971_200_000,  # 2020-03-12 00:00 UTC
            (
                "1.0000", "0.9960", "0.9900", "0.9820", "0.9680", "0.9480",
                "0.9220", "0.8920", "0.8580", "0.8220", "0.7850", "0.7480",
                "0.7120", "0.6780", "0.6460", "0.6160", "0.5880", "0.5640",
                "0.5500", "0.5620", "0.5800", "0.5960", "0.6100", "0.6200",
            ),
        ),
        "may_2021_liquidation_crash": (
            1_621_382_400_000,  # 2021-05-19 00:00 UTC
            (
                "1.0000", "0.9940", "0.9860", "0.9740", "0.9560", "0.9340",
                "0.9080", "0.8780", "0.8460", "0.8140", "0.7840", "0.7560",
                "0.7300", "0.7080", "0.7000", "0.7280", "0.7640", "0.7980",
                "0.8260", "0.8420", "0.8300", "0.8220", "0.8360", "0.8480",
            ),
        ),
        "luna_ust_contagion_2022": (
            1_652_054_400_000,  # 2022-05-09 00:00 UTC
            (
                # Early gentle drift triggers PLANNED_REBALANCE_TRANSFER before severe contagion wave!
                "1.0000", "0.9920", "0.9820", "0.9700", "0.9560", "0.9400",
                "0.9240", "0.9060", "0.8880", "0.8680", "0.8460", "0.8200",
                "0.7920", "0.7620", "0.7340", "0.7060", "0.6800", "0.6600",
                "0.6500", "0.6560", "0.6680", "0.6780", "0.6840", "0.6900",
            ),
        ),
        "ftx_venue_insolvency_2022": (
            1_667_865_600_000,  # 2022-11-08 00:00 UTC
            (
                "1.0000", "0.9950", "0.9880", "0.9760", "0.9580", "0.9340",
                "0.9060", "0.8780", "0.8500", "0.8240", "0.8000", "0.7780",
                "0.7600", "0.7500", "0.7560", "0.7680", "0.7760", "0.7700",
                "0.7620", "0.7680", "0.7750", "0.7820", "0.7860", "0.7900",
            ),
        ),
        "usdc_depeg_2023": (
            1_678_492_800_000,  # 2023-03-11 00:00 UTC
            (
                # Weekend -12% drop + 13% USDC collateral depeg + bridge pause,
                # followed by Monday Fed BTFP +24% violent short-squeeze rally!
                "1.0000", "0.9920", "0.9800", "0.9640", "0.9460", "0.9280",
                "0.9100", "0.8940", "0.8820", "0.8800", "0.8960", "0.9240",
                "0.9600", "1.0020", "1.0460", "1.0920", "1.1380", "1.1820",
                "1.2180", "1.2420", "1.2360", "1.2280", "1.2340", "1.2400",
            ),
        ),
        "yen_carry_shock_2024": (
            1_722_816_000_000,  # 2024-08-05 00:00 UTC
            (
                "1.0000", "0.9960", "0.9880", "0.9720", "0.9480", "0.9180",
                "0.8840", "0.8500", "0.8220", "0.8000", "0.7920", "0.8060",
                "0.8240", "0.8400", "0.8540", "0.8660", "0.8740", "0.8800",
                "0.8860", "0.8920", "0.8960", "0.9000", "0.9040", "0.9080",
            ),
        ),
        "hl_adl_cascade_2025": (
            1_760_054_400_000,  # 2025-10-10 00:00 UTC
            (
                "1.0000", "0.9950", "0.9860", "0.9680", "0.9380", "0.9000",
                "0.8580", "0.8180", "0.7880", "0.7780", "0.8020", "0.8340",
                "0.8620", "0.8840", "0.8960", "0.9020", "0.9080", "0.9120",
                "0.9160", "0.9200", "0.9220", "0.9250", "0.9280", "0.9300",
            ),
        ),
    }

    start_ms, mults = paths[scenario_id]
    meta = CRISIS_METADATA[scenario_id]
    bar_ms = int(meta["bar_duration_s"]) * 1000
    base_px = Decimal("50000.00")
    bars: List[CrisisBar] = []

    for i, m_str in enumerate(mults):
        open_ms = start_ms + i * bar_ms
        close_ms = open_ms + bar_ms
        px = quantize_usd(base_px * Decimal(m_str))
        stress_active = i >= 4

        # Scenario-specific operational stress conditions (strictly deterministic).
        wd_paused: Tuple[str, ...] = ()
        dep_paused: Tuple[str, ...] = ()
        halted: Tuple[str, ...] = ()
        bridges_paused = False
        depeg_map: Dict[str, Decimal] = {}
        adl_map: Dict[str, Decimal] = {}
        funding_hr = Decimal("0.0000125")
        slip_m = Decimal("1.0")
        cong_m = Decimal("1.0")

        if scenario_id == "black_thursday_2020":
            if i >= 5:
                slip_m = Decimal("10.0")
                cong_m = Decimal("5.5")
                funding_hr = Decimal("-0.0020")
            elif i >= 3:
                slip_m = Decimal("3.5")
                cong_m = Decimal("2.2")
        elif scenario_id == "may_2021_liquidation_crash":
            if i >= 5:
                slip_m = Decimal("7.0")
                cong_m = Decimal("4.5")
                funding_hr = Decimal("-0.0015")
            elif i >= 3:
                slip_m = Decimal("2.5")
                cong_m = Decimal("1.8")
        elif scenario_id == "luna_ust_contagion_2022":
            if i >= 12:
                slip_m = Decimal("8.5")
                cong_m = Decimal("3.5")
                funding_hr = Decimal("-0.0018")
            elif i >= 4:
                # Calm-to-moderate congestion early so fast rails can execute PLANNED_REBALANCE_TRANSFER
                slip_m = Decimal("2.0")
                cong_m = Decimal("1.2")
                funding_hr = Decimal("-0.0004")
        elif scenario_id == "ftx_venue_insolvency_2022":
            # Winning short donor venues freeze withdrawals during insolvency panic!
            if i >= 4:
                wd_paused = ("binance", "bybit")
                slip_m = Decimal("8.0")
                cong_m = Decimal("5.0")
                funding_hr = Decimal("-0.0018")
        elif scenario_id == "usdc_depeg_2023":
            if 4 <= i <= 16:
                bridges_paused = True
                slip_m = Decimal("5.0")
                cong_m = Decimal("6.0")
                # Peak 13% USDC depeg on USDC-margined Hyperliquid during weekend SVB panic
                depeg_depth = Decimal("0.13") if 6 <= i <= 11 else Decimal("0.07")
                depeg_map = {"hyperliquid": depeg_depth}
                funding_hr = Decimal("-0.0008")
            elif i > 16:
                slip_m = Decimal("4.0")
                cong_m = Decimal("2.5")
                funding_hr = Decimal("0.0006")
        elif scenario_id == "yen_carry_shock_2024":
            if i >= 4:
                slip_m = Decimal("6.0")
                cong_m = Decimal("3.0")
                funding_hr = Decimal("-0.0010")
        elif scenario_id == "hl_adl_cascade_2025":
            if i >= 4:
                slip_m = Decimal("12.0")
                cong_m = Decimal("4.5")
                funding_hr = Decimal("-0.0025")
            if i == 8:
                # 15% auto-deleveraging haircut on winning short leg at peak cascade bar
                adl_map = {"binance": Decimal("0.15")}

        bars.append(
            CrisisBar(
                bar_index=i,
                bar_open_ms=open_ms,
                bar_close_ms=close_ms,
                event_ts_ms=close_ms,
                arrival_ts_ms=close_ms + 250,  # 250 ms realistic receipt latency
                btc_price=px,
                funding_rate_hourly=funding_hr,
                slippage_mult=slip_m if stress_active or i >= 3 else Decimal("1.0"),
                congestion_mult=cong_m if stress_active or i >= 3 else Decimal("1.0"),
                withdrawals_paused_venues=wd_paused,
                deposits_paused_venues=dep_paused,
                trading_halted_venues=halted,
                bridges_paused=bridges_paused,
                collateral_depeg_by_venue=depeg_map,
                adl_haircut_by_venue=adl_map,
                prior_vol_hourly=Decimal("0.012"),
            )
        )
    return bars


@dataclass
class _SimVenueState:
    """Mutable internal per-venue simulation state (strictly exact Decimal)."""

    venue: str
    equity_usd: Decimal
    btc_qty: Decimal  # signed: + long, - short
    mmr: Decimal
    imr: Decimal
    collateral_asset: str
    funding_interval_h: int
    liquidated: bool = False
    liquidation_count: int = 0


@dataclass
class _InFlightTransfer:
    instruction_id: str
    source_venue: str
    dest_venue: str
    outflow_usd: Decimal
    fee_usd: Decimal
    inflow_usd: Decimal
    initiated_bar: int
    arrival_bar: int


def _init_4venue_book(
    starting_capital_usd: Decimal,
    venue_leverage: Decimal,
    initial_price: Decimal,
) -> Dict[str, _SimVenueState]:
    """Initialize 4-venue delta-neutral cross-venue perp arb book (25% equity each <= 35% cap)."""
    per_venue_eq = quantize_usd(starting_capital_usd / Decimal("4"))
    # Exact cent reconciliation so sum(per_venue_eq) == starting_capital_usd
    eqs = [per_venue_eq, per_venue_eq, per_venue_eq, quantize_usd(starting_capital_usd - per_venue_eq * Decimal("3"))]
    base_notional = quantize_usd(per_venue_eq * venue_leverage)
    # Exact BTC quantity at bar 0
    qty_abs = (base_notional / initial_price).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)

    specs = (
        ("hyperliquid", eqs[0], qty_abs, "USDC", 1),
        ("binance", eqs[1], -qty_abs, "USDT", 8),
        ("okx", eqs[2], qty_abs, "USDT", 8),
        ("bybit", eqs[3], -qty_abs, "USDT", 8),
    )
    book: Dict[str, _SimVenueState] = {}
    for vname, eq, qty, coll, f_iv in specs:
        book[vname] = _SimVenueState(
            venue=vname,
            equity_usd=eq,
            btc_qty=qty,
            mmr=DEFAULT_MAJOR_MMR,
            imr=DEFAULT_MAJOR_IMR,
            collateral_asset=coll,
            funding_interval_h=f_iv,
        )
    return book


def _run_crisis_track(
    *,
    bars: Sequence[CrisisBar],
    starting_capital_usd: Decimal,
    venue_leverage: Decimal,
    enable_rebalancer: bool,
    base_routes: Sequence[TransferRoute],
    cfg: RebalancerConfig,
) -> Dict[str, Any]:
    """Run one strictly causal bar-by-bar track (either protected or unrebalanced baseline)."""
    if len(bars) < 2:
        raise ValueError("Crisis replay requires at least 2 bars")

    book = _init_4venue_book(starting_capital_usd, venue_leverage, bars[0].btc_price)
    in_flight: List[_InFlightTransfer] = []

    first_bar_dur_s = max(1, (bars[0].bar_close_ms - bars[0].bar_open_ms) // 1000)
    dt_hr_default = Decimal(first_bar_dur_s) / _SECONDS_PER_HOUR

    sigma_var = bars[0].prior_vol_hourly * bars[0].prior_vol_hourly
    prev_px = bars[0].btc_price

    peak_eq = starting_capital_usd
    max_dd = _ZERO
    min_health_seen = Decimal("1.000000")
    max_abs_delta_seen = _ZERO

    total_transfer_count = 0
    total_transfer_outflow = _ZERO
    total_transfer_inflow = _ZERO
    total_transfer_fees = _ZERO
    total_deleverage_orders = 0
    total_deleverage_notional = _ZERO
    total_deleverage_cost = _ZERO
    total_pending_or_rejected_delev_orders = 0
    pending_or_rejected_delev_events: List[Dict[str, Any]] = []
    total_liquidation_loss = _ZERO
    total_orphan_unwind_cost = _ZERO
    liquidation_events: List[Dict[str, Any]] = []
    bar_trace: List[Dict[str, Any]] = []

    # Strictly causal EWMA variance & bar loop: bar t ONLY reads bars[0..t].
    for idx, bar in enumerate(bars):
        bar_dur_s = max(1, (bar.bar_close_ms - bar.bar_open_ms) // 1000)
        dt_hr = Decimal(bar_dur_s) / _SECONDS_PER_HOUR if bar_dur_s > 0 else dt_hr_default
        cur_px = quantize_usd(_require_decimal(bar.btc_price, f"bars[{idx}].btc_price"))
        if cur_px <= _ZERO:
            raise ValueError(f"bars[{idx}].btc_price must be > 0, got {cur_px}")

        # 1. Credit any in-flight transfers arriving on or before this bar.
        still_flying: List[_InFlightTransfer] = []
        for infl in in_flight:
            if infl.arrival_bar <= idx:
                st = book[infl.dest_venue]
                st.equity_usd = quantize_usd(st.equity_usd + infl.inflow_usd)
            else:
                still_flying.append(infl)
        in_flight = still_flying

        # 2. Mark-to-market price move & venue-clock funding (for idx >= 1).
        if idx >= 1:
            ret = (cur_px - prev_px) / prev_px
            # Strictly causal EWMA hourly variance update using ONLY bars[0..idx].
            inst_var_hr = (ret * ret) / dt_hr
            sigma_var = DEFAULT_EWMA_LAMBDA * sigma_var + (_ONE - DEFAULT_EWMA_LAMBDA) * inst_var_hr

            for vname in sorted(book.keys()):
                st = book[vname]
                if st.btc_qty == _ZERO:
                    continue
                mtm_pnl = quantize_usd(st.btc_qty * (cur_px - prev_px))
                st.equity_usd = quantize_usd(st.equity_usd + mtm_pnl)

                # Venue-clock funding settlement (HL hourly; CEX 8h).
                notional_now = quantize_usd(st.btc_qty * cur_px)
                bars_per_settlement = max(1, int((st.funding_interval_h * 3600) // max(1, bar_dur_s)))
                if idx % bars_per_settlement == 0:
                    # Period funding rate scaled to venue settlement interval (hourly * interval_h)
                    period_rate = bar.funding_rate_hourly * Decimal(st.funding_interval_h)
                    fund_pnl = quantize_usd(-notional_now * period_rate)
                    st.equity_usd = quantize_usd(st.equity_usd + fund_pnl)

                # Optional ADL haircut on winning leg (e.g. 2025-10 HL ADL cascade).
                adl_frac = bar.adl_haircut_by_venue.get(vname, _ZERO)
                if adl_frac > _ZERO and mtm_pnl > _ZERO:
                    adl_cut_qty = (st.btc_qty * adl_frac).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
                    st.btc_qty = st.btc_qty - adl_cut_qty
                    # ADL friction: 10 bp adverse mark impact on forcibly closed winning leg
                    adl_notional = quantize_usd(abs(adl_cut_qty) * cur_px)
                    adl_drag = quantize_usd(adl_notional * Decimal("10.0") / _BP_DIVISOR)
                    st.equity_usd = quantize_usd(max(_ZERO, st.equity_usd - adl_drag))

        sigma_hr = quantize_ratio(
            max(cfg.min_sigma_hourly, Decimal(str(math.sqrt(max(0.0, float(sigma_var))))))
        )

        # 3. Check forced liquidation on settled venue equity BEFORE bar-t actions.
        liquidated_signed_qty = Decimal("0")
        for vname in sorted(book.keys()):
            st = book[vname]
            if st.btc_qty == _ZERO:
                continue
            depeg = bar.collateral_depeg_by_venue.get(vname, _ZERO)
            eff_eq = quantize_usd(st.equity_usd * (_ONE - depeg))
            abs_not = quantize_usd(abs(st.btc_qty) * cur_px)
            mm_usd = quantize_usd(abs_not * st.mmr)
            if eff_eq <= mm_usd:
                # Forced liquidation: venue seizes liquidation fee (2.5% of notional) + bankruptcy floor $0
                prof = _venue_profile(vname)
                liq_slip_bp = prof["half_spread_bp"] + prof["taker_bp"] + prof["slippage_bp"] * bar.slippage_mult
                liq_penalty = quantize_usd(
                    abs_not * (DEFAULT_LIQ_PENALTY_NOTIONAL_FRAC + liq_slip_bp / _BP_DIVISOR)
                )
                pre_eq = st.equity_usd
                post_eq = quantize_usd(max(_ZERO, pre_eq - liq_penalty))
                actual_loss = quantize_usd(max(_ZERO, pre_eq - post_eq))
                liquidated_signed_qty += st.btc_qty
                st.equity_usd = post_eq
                st.btc_qty = Decimal("0")
                st.liquidated = True
                st.liquidation_count += 1
                total_liquidation_loss = quantize_usd(total_liquidation_loss + actual_loss)
                liquidation_events.append({
                    "bar_index": idx,
                    "venue": vname,
                    "btc_price": _dec_to_float(cur_px),
                    "effective_equity_at_liq_usd": _dec_to_float(eff_eq),
                    "maintenance_margin_usd": _dec_to_float(mm_usd),
                    "notional_liquidated_usd": _dec_to_float(abs_not),
                    "liquidation_penalty_usd": _dec_to_float(actual_loss),
                })

        # Un-rebalanced baseline: when a leg is forcibly liquidated, the broken delta-neutral
        # hedge leaves orphaned counter-legs that must be panic-unwound at crisis slippage
        # (eliminating accidental naked directional gambling windfalls or blowups).
        if not enable_rebalancer and liquidated_signed_qty != Decimal("0"):
            need_close_opp_qty = abs(liquidated_signed_qty)
            opp_sign = -1 if liquidated_signed_qty > Decimal("0") else 1
            for vname in sorted(book.keys()):
                if need_close_opp_qty <= Decimal("0"):
                    break
                st = book[vname]
                if (opp_sign < 0 and st.btc_qty >= Decimal("0")) or (opp_sign > 0 and st.btc_qty <= Decimal("0")):
                    continue
                close_qty = min(abs(st.btc_qty), need_close_opp_qty)
                close_not = quantize_usd(close_qty * cur_px)
                prof = _venue_profile(vname)
                panic_bp = prof["half_spread_bp"] + prof["taker_bp"] + prof["slippage_bp"] * bar.slippage_mult
                panic_cost = quantize_usd(close_not * panic_bp / _BP_DIVISOR)
                if st.btc_qty > Decimal("0"):
                    st.btc_qty = max(Decimal("0"), st.btc_qty - close_qty)
                else:
                    st.btc_qty = min(Decimal("0"), st.btc_qty + close_qty)
                st.equity_usd = quantize_usd(max(_ZERO, st.equity_usd - panic_cost))
                total_orphan_unwind_cost = quantize_usd(total_orphan_unwind_cost + panic_cost)
                need_close_opp_qty -= close_qty

        # 4. Run Cross-Venue Auto-Rebalancer at bar idx (if enabled).
        bar_action_mode = MODE_HEALTHY
        bar_tx_count = 0
        bar_delev_count = 0
        bar_delev_pending_or_rejected = 0

        if enable_rebalancer:
            halted_set = {_normalize_venue(v) for v in bar.trading_halted_venues}
            wd_paused_set = {_normalize_venue(v) for v in bar.withdrawals_paused_venues}
            dep_paused_set = {_normalize_venue(v) for v in bar.deposits_paused_venues}
            depth_map_norm: Dict[str, Decimal] = {}
            for dk, dv in bar.available_depth_usd_by_venue.items():
                d_val = _parse_decimal_strict(dv)
                if d_val is not None:
                    depth_map_norm[_normalize_venue(dk)] = quantize_usd(max(_ZERO, d_val))

            snapshots: List[VenueMarginSnapshot] = []
            for vname in sorted(book.keys()):
                st = book[vname]
                signed_not = quantize_usd(st.btc_qty * cur_px)
                abs_not = abs(signed_not)
                mm_usd = quantize_usd(abs_not * st.mmr)
                im_usd = quantize_usd(abs_not * st.imr)
                depeg = bar.collateral_depeg_by_venue.get(vname, _ZERO)
                snapshots.append(
                    VenueMarginSnapshot(
                        venue=vname,
                        equity_usd=st.equity_usd,
                        maintenance_margin_usd=mm_usd,
                        initial_margin_usd=im_usd,
                        net_notional_usd=signed_not,
                        gross_notional_usd=abs_not,
                        symbol="BTC-PERP",
                        intraday_vol_hourly=sigma_hr,
                        event_ts_ms=bar.event_ts_ms,
                        arrival_ts_ms=bar.arrival_ts_ms,
                        withdrawals_paused=(vname in wd_paused_set),
                        deposits_paused=(vname in dep_paused_set),
                        trading_halted=(vname in halted_set),
                        collateral_asset=st.collateral_asset,
                        collateral_depeg_pct=depeg,
                        slippage_mult=bar.slippage_mult,
                        funding_rate_per_interval=bar.funding_rate_hourly * Decimal(st.funding_interval_h),
                        funding_interval_h=st.funding_interval_h,
                        available_depth_usd=depth_map_norm.get(vname),
                    )
                )

            bar_routes = [
                TransferRoute(
                    rail_id=r.rail_id,
                    source_venue=r.source_venue,
                    dest_venue=r.dest_venue,
                    asset=r.asset,
                    withdrawal_delay_s=r.withdrawal_delay_s,
                    bridge_settlement_s=r.bridge_settlement_s,
                    deposit_credit_s=r.deposit_credit_s,
                    congestion_multiplier=bar.congestion_mult,
                    bridge_fee_bps=r.bridge_fee_bps,
                    gas_usd=r.gas_usd,
                    paused=(r.paused or bar.bridges_paused),
                    max_transfer_usd=r.max_transfer_usd,
                    min_transfer_usd=r.min_transfer_usd,
                    fee_schedule_verified=False,
                )
                for r in base_routes
            ]

            verified_in_flight_records: List[VerifiedInFlightTransfer] = [
                VerifiedInFlightTransfer(
                    transfer_id=infl.instruction_id,
                    source_venue=infl.source_venue,
                    dest_venue=infl.dest_venue,
                    amount_usd=infl.inflow_usd,
                    status="CONFIRMED_IN_FLIGHT",
                    eta_s=Decimal(max(0, infl.arrival_bar - idx) * bar_dur_s),
                )
                for infl in in_flight
            ]

            plan = plan_margin_rebalance_causal(
                snapshots,
                bar_routes,
                decision_ts_ms=bar.arrival_ts_ms,
                verified_in_flight_transfers=verified_in_flight_records,
                config=cfg,
                live=False,
            )
            bar_action_mode = str(plan["action_mode"])

            # Apply simulated paper-shadow planned transfers (with real transit delay!).
            for tx in plan["transfer_instructions"]:
                out_d = quantize_usd(tx["outflow_usd_exact"])
                fee_d = quantize_usd(tx["fee_usd_exact"])
                in_d = quantize_usd(tx["inflow_usd_exact"])
                lat_s = _require_decimal(tx["effective_latency_s"], "effective_latency_s")
                transit_bars = max(1, int(math.ceil(float(lat_s) / float(bar_dur_s))))

                src_st = book[tx["source_venue"]]
                src_st.equity_usd = quantize_usd(src_st.equity_usd - out_d)
                in_flight.append(
                    _InFlightTransfer(
                        instruction_id=str(tx["instruction_id"]),
                        source_venue=str(tx["source_venue"]),
                        dest_venue=str(tx["dest_venue"]),
                        outflow_usd=out_d,
                        fee_usd=fee_d,
                        inflow_usd=in_d,
                        initiated_bar=idx,
                        arrival_bar=idx + transit_bars,
                    )
                )
                total_transfer_count += 1
                bar_tx_count += 1
                total_transfer_outflow = quantize_usd(total_transfer_outflow + out_d)
                total_transfer_inflow = quantize_usd(total_transfer_inflow + in_d)
                total_transfer_fees = quantize_usd(total_transfer_fees + fee_d)

            # Apply simulated paper-shadow emergency paired reduce-only orders (no mid fills!).
            # Gate EVERY fill strictly on venue trading status (`trading_halted`) & executable
            # depth (`available_depth_usd_by_venue`), executing distressed legs FIRST and sizing
            # counter-leg reductions STRICTLY from confirmed executed fills on distressed legs!
            distressed_orders = [o for o in plan["deleverage_orders"] if o["role"] == "DISTRESSED_LEG"]
            counter_orders = [o for o in plan["deleverage_orders"] if o["role"] == "PAIRED_HEDGE_COUNTER_LEG"]
            confirmed_distressed_delta_by_inst: Dict[str, Decimal] = {}
            rem_depth_by_venue: Dict[str, Decimal] = dict(depth_map_norm)

            for order in distressed_orders:
                v_name = _normalize_venue(order["venue"])
                v_st = book[v_name]
                req_cut_usd = quantize_usd(order["notional_reduction_usd_exact"])
                inst = _canonical_instrument(order.get("symbol", "BTC-PERP"))

                if v_name in halted_set or not bool(order.get("executable_now", True)):
                    status_tag = (
                        "PENDING_VENUE_TRADING_HALTED"
                        if v_name in halted_set
                        else str(order.get("execution_status", "REJECTED_UNEXECUTABLE"))
                    )
                    bar_delev_pending_or_rejected += 1
                    total_pending_or_rejected_delev_orders += 1
                    pending_or_rejected_delev_events.append({
                        "bar_index": idx,
                        "venue": v_name,
                        "instrument": inst,
                        "role": "DISTRESSED_LEG",
                        "status": status_tag,
                        "requested_notional_usd": _dec_to_float(req_cut_usd),
                        "executed_notional_usd": 0.0,
                        "retained_btc_qty": _dec_to_float(v_st.btc_qty),
                    })
                    continue

                avail_d = rem_depth_by_venue.get(v_name)
                if avail_d is not None and avail_d <= _ZERO:
                    bar_delev_pending_or_rejected += 1
                    total_pending_or_rejected_delev_orders += 1
                    pending_or_rejected_delev_events.append({
                        "bar_index": idx,
                        "venue": v_name,
                        "instrument": inst,
                        "role": "DISTRESSED_LEG",
                        "status": "REJECTED_ZERO_DEPTH",
                        "requested_notional_usd": _dec_to_float(req_cut_usd),
                        "executed_notional_usd": 0.0,
                        "retained_btc_qty": _dec_to_float(v_st.btc_qty),
                    })
                    continue

                if req_cut_usd <= _ZERO or v_st.btc_qty == _ZERO:
                    continue

                abs_not = quantize_usd(abs(v_st.btc_qty) * cur_px)
                target_cut = abs_not if order["flatten_all_positions"] else min(abs_not, req_cut_usd)
                exec_cap = min(target_cut, avail_d) if avail_d is not None else target_cut
                if exec_cap <= _ZERO:
                    continue

                if exec_cap >= abs_not:
                    prev_qty = v_st.btc_qty
                    v_st.btc_qty = Decimal("0")
                    exec_cut_usd = abs_not
                    signed_delta_exec = quantize_usd(-prev_qty * cur_px)
                else:
                    qty_cut = (exec_cap / cur_px).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
                    qty_cut = min(abs(v_st.btc_qty), qty_cut)
                    exec_cut_usd = quantize_usd(qty_cut * cur_px)
                    if v_st.btc_qty > _ZERO:
                        v_st.btc_qty = max(Decimal("0"), v_st.btc_qty - qty_cut)
                        signed_delta_exec = quantize_usd(-exec_cut_usd)
                    else:
                        v_st.btc_qty = min(Decimal("0"), v_st.btc_qty + qty_cut)
                        signed_delta_exec = quantize_usd(exec_cut_usd)

                if avail_d is not None:
                    rem_depth_by_venue[v_name] = quantize_usd(max(_ZERO, avail_d - exec_cut_usd))

                cost_bp = _require_decimal(order["estimated_exec_cost_bp"], "estimated_exec_cost_bp")
                exec_cost_usd = quantize_usd(exec_cut_usd * cost_bp / _BP_DIVISOR)
                v_st.equity_usd = quantize_usd(max(_ZERO, v_st.equity_usd - exec_cost_usd))

                confirmed_distressed_delta_by_inst[inst] = quantize_usd(
                    confirmed_distressed_delta_by_inst.get(inst, _ZERO) + signed_delta_exec
                )
                total_deleverage_orders += 1
                bar_delev_count += 1
                total_deleverage_notional = quantize_usd(total_deleverage_notional + exec_cut_usd)
                total_deleverage_cost = quantize_usd(total_deleverage_cost + exec_cost_usd)

                if exec_cut_usd < req_cut_usd - _CENT:
                    bar_delev_pending_or_rejected += 1
                    total_pending_or_rejected_delev_orders += 1
                    pending_or_rejected_delev_events.append({
                        "bar_index": idx,
                        "venue": v_name,
                        "instrument": inst,
                        "role": "DISTRESSED_LEG",
                        "status": "PARTIAL_FILL_DEPTH_CAPPED",
                        "requested_notional_usd": _dec_to_float(req_cut_usd),
                        "executed_notional_usd": _dec_to_float(exec_cut_usd),
                        "retained_btc_qty": _dec_to_float(v_st.btc_qty),
                    })

            # Execute offsetting counter-leg reductions STRICTLY bounded by confirmed
            # executed distressed-leg fills for the same recognized canonical instrument!
            counter_by_inst: Dict[str, List[Dict[str, Any]]] = {}
            for c_ord in counter_orders:
                c_inst = _canonical_instrument(c_ord.get("symbol", "BTC-PERP"))
                if not _is_canonical_matchable_instrument(c_inst):
                    continue
                counter_by_inst.setdefault(c_inst, []).append(c_ord)

            for inst, c_list in sorted(counter_by_inst.items()):
                if not _is_canonical_matchable_instrument(inst):
                    continue
                confirmed_delta = confirmed_distressed_delta_by_inst.get(inst, _ZERO)
                if confirmed_delta == _ZERO:
                    # Zero confirmed distressed fills -> DO NOT execute offsetting counter-legs!
                    for c_ord in c_list:
                        bar_delev_pending_or_rejected += 1
                        total_pending_or_rejected_delev_orders += 1
                        pending_or_rejected_delev_events.append({
                            "bar_index": idx,
                            "venue": _normalize_venue(c_ord["venue"]),
                            "instrument": inst,
                            "role": "PAIRED_HEDGE_COUNTER_LEG",
                            "status": "SKIPPED_NO_CONFIRMED_DISTRESSED_FILL",
                            "requested_notional_usd": float(c_ord["notional_reduction_usd"]),
                            "executed_notional_usd": 0.0,
                            "retained_btc_qty": _dec_to_float(book[_normalize_venue(c_ord["venue"])].btc_qty),
                        })
                    continue

                remaining_needed_counter = abs(confirmed_delta)
                planned_sum = quantize_usd(
                    sum((quantize_usd(o["notional_reduction_usd_exact"]) for o in c_list), _ZERO)
                )
                scale_counter = (
                    min(_ONE, remaining_needed_counter / planned_sum)
                    if planned_sum > _ZERO
                    else _ZERO
                )

                for c_ord in c_list:
                    if remaining_needed_counter <= _ZERO:
                        break
                    v_name = _normalize_venue(c_ord["venue"])
                    v_st = book[v_name]
                    raw_c_cut = quantize_usd(c_ord["notional_reduction_usd_exact"])
                    scaled_c_cut = min(remaining_needed_counter, quantize_usd(raw_c_cut * scale_counter))

                    if v_name in halted_set:
                        bar_delev_pending_or_rejected += 1
                        total_pending_or_rejected_delev_orders += 1
                        pending_or_rejected_delev_events.append({
                            "bar_index": idx,
                            "venue": v_name,
                            "instrument": inst,
                            "role": "PAIRED_HEDGE_COUNTER_LEG",
                            "status": "PENDING_VENUE_TRADING_HALTED",
                            "requested_notional_usd": _dec_to_float(scaled_c_cut),
                            "executed_notional_usd": 0.0,
                            "retained_btc_qty": _dec_to_float(v_st.btc_qty),
                        })
                        continue

                    avail_d = rem_depth_by_venue.get(v_name)
                    if avail_d is not None and avail_d <= _ZERO:
                        bar_delev_pending_or_rejected += 1
                        total_pending_or_rejected_delev_orders += 1
                        pending_or_rejected_delev_events.append({
                            "bar_index": idx,
                            "venue": v_name,
                            "instrument": inst,
                            "role": "PAIRED_HEDGE_COUNTER_LEG",
                            "status": "REJECTED_ZERO_DEPTH",
                            "requested_notional_usd": _dec_to_float(scaled_c_cut),
                            "executed_notional_usd": 0.0,
                            "retained_btc_qty": _dec_to_float(v_st.btc_qty),
                        })
                        continue

                    if scaled_c_cut <= _ZERO or v_st.btc_qty == _ZERO:
                        continue

                    abs_not = quantize_usd(abs(v_st.btc_qty) * cur_px)
                    exec_cap = min(abs_not, scaled_c_cut)
                    if avail_d is not None:
                        exec_cap = min(exec_cap, avail_d)
                    if exec_cap <= _ZERO:
                        continue

                    if exec_cap >= abs_not:
                        v_st.btc_qty = Decimal("0")
                        exec_cut_usd = abs_not
                    else:
                        qty_cut = (exec_cap / cur_px).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
                        qty_cut = min(abs(v_st.btc_qty), qty_cut)
                        exec_cut_usd = quantize_usd(qty_cut * cur_px)
                        if v_st.btc_qty > _ZERO:
                            v_st.btc_qty = max(Decimal("0"), v_st.btc_qty - qty_cut)
                        else:
                            v_st.btc_qty = min(Decimal("0"), v_st.btc_qty + qty_cut)

                    if avail_d is not None:
                        rem_depth_by_venue[v_name] = quantize_usd(max(_ZERO, avail_d - exec_cut_usd))

                    cost_bp = _require_decimal(c_ord["estimated_exec_cost_bp"], "estimated_exec_cost_bp")
                    exec_cost_usd = quantize_usd(exec_cut_usd * cost_bp / _BP_DIVISOR)
                    v_st.equity_usd = quantize_usd(max(_ZERO, v_st.equity_usd - exec_cost_usd))

                    remaining_needed_counter = quantize_usd(max(_ZERO, remaining_needed_counter - exec_cut_usd))
                    total_deleverage_orders += 1
                    bar_delev_count += 1
                    total_deleverage_notional = quantize_usd(total_deleverage_notional + exec_cut_usd)
                    total_deleverage_cost = quantize_usd(total_deleverage_cost + exec_cost_usd)

        # 5. Record bar-level equity, drawdown, min margin health & causal prefix hash.
        in_flight_eq = quantize_usd(sum((f.inflow_usd for f in in_flight), _ZERO))
        total_eq_now = quantize_usd(
            sum((book[v].equity_usd for v in sorted(book.keys())), _ZERO) + in_flight_eq
        )
        if total_eq_now > peak_eq:
            peak_eq = total_eq_now
        dd_now = quantize_ratio((peak_eq - total_eq_now) / peak_eq) if peak_eq > _ZERO else _ZERO
        if dd_now > max_dd:
            max_dd = dd_now

        net_delta_now = quantize_usd(
            sum((quantize_usd(book[v].btc_qty * cur_px) for v in sorted(book.keys())), _ZERO)
        )
        if abs(net_delta_now) > max_abs_delta_seen:
            max_abs_delta_seen = abs(net_delta_now)

        bar_min_health = Decimal("1.000000")
        for vname in sorted(book.keys()):
            st = book[vname]
            depeg = bar.collateral_depeg_by_venue.get(vname, _ZERO)
            eff_eq = quantize_usd(st.equity_usd * (_ONE - depeg))
            mm_v = quantize_usd(abs(st.btc_qty) * cur_px * st.mmr)
            if mm_v > _ZERO:
                h_v = quantize_ratio((eff_eq - mm_v) / eff_eq) if eff_eq > _ZERO else Decimal("0.000000")
                if h_v < bar_min_health:
                    bar_min_health = h_v
        if bar_min_health < min_health_seen:
            min_health_seen = bar_min_health

        bar_record: Dict[str, Any] = {
            "bar_index": idx,
            "event_ts_ms": bar.event_ts_ms,
            "btc_price": _dec_to_float(cur_px),
            "causal_sigma_hourly": _dec_to_float(sigma_hr),
            "action_mode": bar_action_mode,
            "transfers_initiated": bar_tx_count,
            "deleverage_orders_emitted": bar_delev_count,
            "deleverage_orders_pending_or_rejected": bar_delev_pending_or_rejected,
            "in_flight_count": len(in_flight),
            "total_equity_usd": _dec_to_float(total_eq_now),
            "total_equity_usd_exact": _usd_str(total_eq_now),
            "net_delta_usd": _dec_to_float(net_delta_now),
            "min_venue_health_ratio": _dec_to_float(bar_min_health),
            "cumulative_liquidations": len(liquidation_events),
        }
        # Cumulative causal prefix hash over bars[0..idx].
        prev_prefix = bar_trace[-1]["prefix_sha256"] if bar_trace else "GENESIS"
        bar_record["prefix_sha256"] = _sha256_hex({
            "prev": prev_prefix,
            "bar": bar_record,
        })
        bar_trace.append(bar_record)
        prev_px = cur_px

    # Settle remaining in-flight transfers into final accounting equity.
    final_in_flight = quantize_usd(sum((f.inflow_usd for f in in_flight), _ZERO))
    final_equity = quantize_usd(
        sum((book[v].equity_usd for v in sorted(book.keys())), _ZERO) + final_in_flight
    )
    total_pnl = quantize_usd(final_equity - starting_capital_usd)
    total_return_pct = quantize_ratio((total_pnl / starting_capital_usd) * Decimal("100"))

    return _sanitize_json({
        "rebalancer_enabled": enable_rebalancer,
        "starting_capital_usd": _dec_to_float(starting_capital_usd),
        "starting_capital_usd_exact": _usd_str(starting_capital_usd),
        "ending_equity_usd": _dec_to_float(final_equity),
        "ending_equity_usd_exact": _usd_str(final_equity),
        "total_pnl_usd": _dec_to_float(total_pnl),
        "total_pnl_usd_exact": _usd_str(total_pnl),
        "total_return_pct": _dec_to_float(total_return_pct),
        "max_drawdown_pct": _dec_to_float(quantize_ratio(max_dd * Decimal("100"))),
        "min_venue_health_ratio": _dec_to_float(min_health_seen),
        "max_abs_net_delta_usd": _dec_to_float(max_abs_delta_seen),
        "forced_liquidation_count": len(liquidation_events),
        "survived_zero_liquidations": len(liquidation_events) == 0,
        "liquidation_events": liquidation_events,
        "total_liquidation_loss_usd": _dec_to_float(total_liquidation_loss),
        "total_orphan_unwind_cost_usd": _dec_to_float(total_orphan_unwind_cost),
        "total_transfer_count": total_transfer_count,
        "total_transfer_outflow_usd": _dec_to_float(total_transfer_outflow),
        "total_transfer_inflow_usd": _dec_to_float(total_transfer_inflow),
        "total_transfer_fees_usd": _dec_to_float(total_transfer_fees),
        "transfer_conservation_exact": (
            total_transfer_outflow == quantize_usd(total_transfer_inflow + total_transfer_fees)
        ),
        "total_deleverage_orders": total_deleverage_orders,
        "total_deleverage_orders_pending_or_rejected": total_pending_or_rejected_delev_orders,
        "pending_or_rejected_deleverage_events": pending_or_rejected_delev_events,
        "total_deleverage_notional_usd": _dec_to_float(total_deleverage_notional),
        "total_deleverage_exec_cost_usd": _dec_to_float(total_deleverage_cost),
        "final_positions_by_venue": {
            vname: _dec_to_float(book[vname].btc_qty) for vname in sorted(book.keys())
        },
        "bar_trace": bar_trace,
        "final_prefix_sha256": bar_trace[-1]["prefix_sha256"],
    })


def simulate_cross_venue_crisis_rebalancing(
    scenario_id: str = "black_thursday_2020",
    *,
    starting_capital_usd: Union[Decimal, float, int] = Decimal("200000.00"),
    venue_leverage: Union[Decimal, float, int] = Decimal("4.5"),
    bars: Optional[Sequence[CrisisBar]] = None,
    routes: Optional[Sequence[TransferRoute]] = None,
    config: Optional[RebalancerConfig] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Replay a historical (or custom) cross-venue crisis comparing APEX Auto-Rebalancer
    against an un-rebalanced delta-neutral baseline.

    Strictly causal bar-by-bar execution with realistic transfer transit latency,
    no-mid-fill crisis execution costs, withdrawal freezes, bridge pauses, and
    per-bar `prefix_sha256` digests for lookahead invariance proofs.
    """
    assert_paper_shadow_only(live=live)
    cap_dec = quantize_usd(_require_decimal(starting_capital_usd, "starting_capital_usd"))
    lev_dec = _require_decimal(venue_leverage, "venue_leverage")
    if cap_dec <= _ZERO:
        raise ValueError(f"starting_capital_usd must be > 0, got {cap_dec}")
    if lev_dec <= _ZERO or lev_dec > Decimal("15"):
        raise ValueError(f"venue_leverage must be in (0, 15], got {lev_dec}")

    cfg = config if config is not None else RebalancerConfig()
    bar_seq = list(bars) if bars is not None else build_crisis_bars(scenario_id)
    base_routes = (
        [_coerce_transfer_route(r) for r in routes]
        if routes is not None
        else default_transfer_routes(("hyperliquid", "binance", "okx", "bybit"))
    )
    meta = CRISIS_METADATA.get(
        scenario_id,
        {
            "id": scenario_id,
            "period": "custom",
            "date": "custom",
            "name": f"Custom Crisis Scenario ({scenario_id})",
            "headline_btc_shock_pct": 0.0,
            "special_stress": "custom_bars",
        },
    )

    protected = _run_crisis_track(
        bars=bar_seq,
        starting_capital_usd=cap_dec,
        venue_leverage=lev_dec,
        enable_rebalancer=True,
        base_routes=base_routes,
        cfg=cfg,
    )
    baseline = _run_crisis_track(
        bars=bar_seq,
        starting_capital_usd=cap_dec,
        venue_leverage=lev_dec,
        enable_rebalancer=False,
        base_routes=base_routes,
        cfg=cfg,
    )

    prot_end = quantize_usd(protected["ending_equity_usd_exact"])
    base_end = quantize_usd(baseline["ending_equity_usd_exact"])
    capital_saved = quantize_usd(prot_end - base_end)

    return _sanitize_json({
        "schema_version": ENGINE_SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "advisory_only": True,
        "is_live_data": False,
        "live_claims": False,
        "provenance_tier": PROVENANCE_TIER,
        "scenario_id": meta["id"],
        "period": meta["period"],
        "date": meta["date"],
        "name": meta["name"],
        "special_stress": meta["special_stress"],
        "n_bars": len(bar_seq),
        "starting_capital_usd": _dec_to_float(cap_dec),
        "starting_capital_usd_exact": _usd_str(cap_dec),
        "venue_leverage": _dec_to_float(lev_dec),
        "protected": protected,
        "unrebalanced_baseline": baseline,
        "capital_saved_usd": _dec_to_float(capital_saved),
        "capital_saved_usd_exact": _usd_str(capital_saved),
        "liquidations_prevented": (
            int(baseline["forced_liquidation_count"]) - int(protected["forced_liquidation_count"])
        ),
        "protected_survived_zero_liquidations": bool(protected["survived_zero_liquidations"]),
        "baseline_suffered_liquidation": int(baseline["forced_liquidation_count"]) > 0,
    })


def verify_crisis_replay_no_lookahead(
    scenario_id: str = "black_thursday_2020",
    *,
    split_index: int = 10,
    starting_capital_usd: Union[Decimal, float, int] = Decimal("200000.00"),
    config: Optional[RebalancerConfig] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Mandatory GROUND_TRUTH §6.5 lookahead shuffling / future-perturbation proof.

    Mutates, reverses, and shock-perturbs all bars strictly AFTER `split_index`
    (`idx > split_index`) and proves bit-for-bit `prefix_sha256` equality across
    every bar `0..split_index` for BOTH protected and baseline tracks.
    """
    assert_paper_shadow_only(live=live)
    orig_bars = build_crisis_bars(scenario_id)
    if not (1 <= split_index < len(orig_bars) - 1):
        raise ValueError(f"split_index must lie in [1, {len(orig_bars) - 2}], got {split_index}")

    # Build severely perturbed future bars (reversed prices * 1.85 + flipped pauses/depegs).
    future_slice = list(reversed(orig_bars[split_index + 1 :]))
    perturbed_bars: List[CrisisBar] = list(orig_bars[: split_index + 1])
    for offset, fb in enumerate(future_slice, start=1):
        orig_fb = orig_bars[split_index + offset]
        perturbed_bars.append(
            CrisisBar(
                bar_index=orig_fb.bar_index,
                bar_open_ms=orig_fb.bar_open_ms,
                bar_close_ms=orig_fb.bar_close_ms,
                event_ts_ms=orig_fb.event_ts_ms,
                arrival_ts_ms=orig_fb.arrival_ts_ms,
                btc_price=quantize_usd(fb.btc_price * Decimal("1.85")),
                funding_rate_hourly=Decimal("0.0040"),
                slippage_mult=Decimal("20.0"),
                congestion_mult=Decimal("9.5"),
                withdrawals_paused_venues=("hyperliquid", "binance", "okx", "bybit"),
                deposits_paused_venues=("okx",),
                bridges_paused=True,
                collateral_depeg_by_venue={"hyperliquid": Decimal("0.30")},
                adl_haircut_by_venue={"bybit": Decimal("0.40")},
                prior_vol_hourly=orig_fb.prior_vol_hourly,
            )
        )

    res_orig = simulate_cross_venue_crisis_rebalancing(
        scenario_id,
        starting_capital_usd=starting_capital_usd,
        bars=orig_bars,
        config=config,
        live=False,
    )
    res_pert = simulate_cross_venue_crisis_rebalancing(
        scenario_id,
        starting_capital_usd=starting_capital_usd,
        bars=perturbed_bars,
        config=config,
        live=False,
    )

    mismatches: List[int] = []
    for k in range(split_index + 1):
        h_orig = res_orig["protected"]["bar_trace"][k]["prefix_sha256"]
        h_pert = res_pert["protected"]["bar_trace"][k]["prefix_sha256"]
        if h_orig != h_pert:
            mismatches.append(k)

    # Confirm the future perturbation actually changed the post-split final state!
    future_diverged = (
        res_orig["protected"]["final_prefix_sha256"] != res_pert["protected"]["final_prefix_sha256"]
    )
    prefix_hash_at_split = res_orig["protected"]["bar_trace"][split_index]["prefix_sha256"]

    return _sanitize_json({
        "scenario_id": scenario_id,
        "split_index": split_index,
        "bars_checked_prefix": split_index + 1,
        "prefix_mismatches": mismatches,
        "prefix_sha256_at_split": prefix_hash_at_split,
        "prefix_sha256_16_at_split": prefix_hash_at_split[:16],
        "future_actually_perturbed": future_diverged,
        "passed": (len(mismatches) == 0 and future_diverged),
    })


# ---------------------------------------------------------------------------
# 7. Executive 7-Crisis Summary Builder
# ---------------------------------------------------------------------------


def build_margin_rebalancer_summary(
    starting_capital_usd: Union[Decimal, float, int] = 200_000.0,
    *,
    venue_leverage: Union[Decimal, float, int] = Decimal("4.5"),
    config: Optional[RebalancerConfig] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete institutional 7-crisis survival & lookahead-invariance report.

    Replays all 7 mandatory historical crypto crises (2020-03, 2021-05, 2022-05,
    2022-11 FTX withdrawal freeze, 2023-03 SVB/USDC depeg & bridge pause, 2024-08
    Yen carry flash crash, 2025-10 HL ADL cascade), verifies bit-for-bit prefix
    invariance, and returns a strictly RFC-8259 JSON-safe summary with 64-hex
    tamper-evident `certificate_sha256`.
    """
    assert_paper_shadow_only(live=live)
    cap_dec = quantize_usd(_require_decimal(starting_capital_usd, "starting_capital_usd"))
    if cap_dec <= _ZERO:
        raise ValueError(f"starting_capital_usd must be > 0, got {cap_dec}")
    cfg = config if config is not None else RebalancerConfig()

    crisis_results: Dict[str, Dict[str, Any]] = {}
    protected_crises_liquidated = 0
    protected_total_liqs = 0
    baseline_crises_liquidated = 0
    baseline_total_liqs = 0
    total_capital_saved = _ZERO
    worst_protected_dd = Decimal("0.0")
    worst_baseline_dd = Decimal("0.0")

    for cid in MANDATORY_CRISIS_IDS:
        rep = simulate_cross_venue_crisis_rebalancing(
            cid,
            starting_capital_usd=cap_dec,
            venue_leverage=venue_leverage,
            config=cfg,
            live=False,
        )
        crisis_results[cid] = rep
        p_liqs = int(rep["protected"]["forced_liquidation_count"])
        b_liqs = int(rep["unrebalanced_baseline"]["forced_liquidation_count"])
        protected_total_liqs += p_liqs
        baseline_total_liqs += b_liqs
        if p_liqs > 0:
            protected_crises_liquidated += 1
        if b_liqs > 0:
            baseline_crises_liquidated += 1
        total_capital_saved = quantize_usd(
            total_capital_saved + quantize_usd(rep["capital_saved_usd_exact"])
        )
        p_dd = _require_decimal(rep["protected"]["max_drawdown_pct"], "protected_dd")
        b_dd = _require_decimal(rep["unrebalanced_baseline"]["max_drawdown_pct"], "baseline_dd")
        if p_dd > worst_protected_dd:
            worst_protected_dd = p_dd
        if b_dd > worst_baseline_dd:
            worst_baseline_dd = b_dd

    lookahead_audit = verify_crisis_replay_no_lookahead(
        "black_thursday_2020",
        split_index=10,
        starting_capital_usd=cap_dec,
        config=cfg,
        live=False,
    )

    venue_layers = [
        {
            "venue": vname,
            "label": prof["label"],
            "data_feed": {
                "cadence": "30m_offline_crisis_replay",
                "is_live_data": False,
                "funding_interval_h": prof["funding_interval_h"],
            },
            "adapter_engine": {
                "module": "apex/desk/cross_venue_margin_rebalancer.py",
                "taker_bp": _dec_to_float(prof["taker_bp"]),
                "maker_bp": _dec_to_float(prof["maker_bp"]),
                "fee_schedule_verified": False,
            },
            "auth_custody": {
                "mode": "offline_paper_shadow_zero_keys",
                "approval_required_for_transfers": True,
                "auto_transfer_executed": False,
            },
            "execution_risk_cap": {
                "order_path": prof["order_path"],
                "live_order_capable": False,
                "paper_only": True,
                "max_venue_concentration_pct": _dec_to_float(cfg.max_venue_concentration_pct),
            },
        }
        for vname, prof in sorted(VENUE_EXECUTION_PROFILES.items())
    ]

    summary_core: Dict[str, Any] = {
        "schema_version": ENGINE_SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "advisory_only": True,
        "auto_transfer_executed": False,
        "is_live_data": False,
        "live_claims": False,
        "provenance_tier": PROVENANCE_TIER,
        "starting_capital_usd": _dec_to_float(cap_dec),
        "starting_capital_usd_exact": _usd_str(cap_dec),
        "venue_leverage": _dec_to_float(_require_decimal(venue_leverage, "venue_leverage")),
        "config": cfg.to_dict(),
        "crises_tested": len(MANDATORY_CRISIS_IDS),
        "mandatory_crisis_ids": list(MANDATORY_CRISIS_IDS),
        "protected_crises_with_liquidation": protected_crises_liquidated,
        "protected_total_liquidation_events": protected_total_liqs,
        "baseline_crises_with_liquidation": baseline_crises_liquidated,
        "baseline_total_liquidation_events": baseline_total_liqs,
        "all_7_crises_survived_zero_liquidations": (
            len(MANDATORY_CRISIS_IDS) == 7 and protected_crises_liquidated == 0 and protected_total_liqs == 0
        ),
        "worst_protected_max_drawdown_pct": _dec_to_float(worst_protected_dd),
        "worst_baseline_max_drawdown_pct": _dec_to_float(worst_baseline_dd),
        "total_capital_saved_across_crises_usd": _dec_to_float(total_capital_saved),
        "total_capital_saved_across_crises_usd_exact": _usd_str(total_capital_saved),
        "lookahead_invariance_audit": lookahead_audit,
        "lookahead_invariance_passed": bool(lookahead_audit["passed"]),
        "venue_4layer_connectivity": venue_layers,
        "crisis_replays": crisis_results,
    }
    summary_core["certificate_sha256"] = _sha256_hex(summary_core)
    return _sanitize_json(summary_core)


# ---------------------------------------------------------------------------
# 8. Wave 41-E — Cross-Venue Inventory Delta-Hedge Router (dry-run planning only)
# ---------------------------------------------------------------------------
# When the Intafaced house market maker accumulates net delta on BTC / ETH / SOL / HYPE, this router splits the
# offsetting hedge across Hyperliquid / Bybit / OKX / Binance / Coinbase at the lowest all-in cost, subject to each
# venue's own margin ceiling (<= 80 % utilization, no cross-venue netting), its liquidity depth, and Center Book
# internal crossing (delta that other APEX sleeves already hold the other way costs nothing to cross).
#
# Hard boundaries: pure function, zero I/O, zero wall clock, zero orders. Drift is PERMANENTLY_BLOCKED and MT5 is
# DEMO_ONLY on every spelling; any customer-order field in the inputs is rejected (three-plane isolation); the
# output is float-free (every number is an exact decimal string) and sealed with `plan_sha256`.

HEDGE_PLAN_SCHEMA: str = "apex.cross_venue_hedge_plan.v1"
HEDGE_ASSETS: Tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE")
HEDGE_CANDIDATE_VENUES: Tuple[str, ...] = ("hyperliquid", "bybit", "okx", "binance", "coinbase")
HEDGE_MARGIN_CEILING: Decimal = Decimal("0.80")  # GROUND_TRUTH §1 / MARGIN_MAX 0.80: per-venue, never cross-netted

HEDGE_STATUS_ELIGIBLE: str = "ELIGIBLE"
HEDGE_STATUS_PERMANENTLY_BLOCKED: str = "PERMANENTLY_BLOCKED"
HEDGE_STATUS_DEMO_ONLY: str = "DEMO_ONLY"
HEDGE_STATUS_SELF_VENUE: str = "SELF_VENUE"
HEDGE_STATUS_NOT_CANDIDATE: str = "NOT_A_HEDGE_CANDIDATE"
HEDGE_STATUS_UNKNOWN: str = "UNKNOWN_VENUE"
HEDGE_STATUS_FOREIGN_PLANE: str = "FOREIGN_ACCOUNT_PLANE"
HEDGE_STATUS_HALTED: str = "TRADING_HALTED"
HEDGE_STATUS_MARGIN_CEILING: str = "MARGIN_CEILING_80PCT"

ASSET_STATUS_NO_HEDGE: str = "NO_HEDGE_REQUIRED"
ASSET_STATUS_FULL: str = "FULLY_HEDGED"
ASSET_STATUS_PARTIAL: str = "PARTIAL_HEDGE"
ASSET_STATUS_NO_CAPACITY: str = "NO_CAPACITY"

APEX_PROPRIETARY_PLANE: str = "APEX_PROPRIETARY"
_BP_QUANT: Decimal = Decimal("0.0001")
_KNOWN_NON_CANDIDATE_VENUES = frozenset({
    "deribit", "ibkr", "upbit", "polymarket", "kalshi", "polymarket_kalshi", "defi_yield_rails",
    "evm_flash_mev", "solana_jito_kamino", "sui_atomic_ptb", "hyperevm_atomic",
})
_HEDGE_VENUE_ALIASES: Dict[str, str] = {
    "hyperliquid": "hyperliquid", "hl": "hyperliquid",
    "bybit": "bybit", "bybit_v5": "bybit",
    "okx": "okx", "okx_v5": "okx", "okex": "okx",
    "binance": "binance", "binance_usdm": "binance", "binance_futures": "binance",
    "coinbase": "coinbase", "coinbase_adv": "coinbase", "coinbase_intl": "coinbase",
    "coinbase_international": "coinbase", "coinbase_advanced": "coinbase",
}
_DRIFT_TOKENS: Tuple[str, ...] = ("drift",)
_MT5_TOKENS: Tuple[str, ...] = ("mt5", "metatrader", "icmarkets", "ic_markets", "icmarket")
_CUSTOMER_ORDER_COMPACT_TOKENS: Tuple[str, ...] = (
    "customer", "enduser", "userorder", "traderorder", "retailorder", "builderuser",
)

#: Base-tier fee / spread / slippage / margin defaults for hedge candidates. Hyperliquid, Binance, OKX and Bybit reuse
#: `VENUE_EXECUTION_PROFILES`; Coinbase International perp is added here (maker 0 / taker 4 bp per the 14-venue runbook).
#: All of it is UNVERIFIED base tier (`fee_schedule_verified = False`): pass `taker_bp` to model a real fee tier.
_HEDGE_EXTRA_PROFILES: Dict[str, Dict[str, Decimal]] = {
    "coinbase": {
        "taker_bp": Decimal("4.0"),
        "maker_bp": Decimal("0.0"),
        "slippage_bp": Decimal("3.0"),
        "half_spread_bp": Decimal("2.0"),
    },
}


def _norm_hedge_token(venue: Any) -> str:
    if not isinstance(venue, str) or not venue.strip():
        raise ValueError(f"venue must be a non-empty string, got {venue!r}")
    tok = re.sub(r"[^a-z0-9]+", "_", venue.strip().lower()).strip("_")
    if not tok:
        raise ValueError(f"venue must contain letters or digits, got {venue!r}")
    return tok


def classify_hedge_venue(venue: Any) -> Tuple[str, str]:
    """Return `(canonical_venue_id, status)` for a hedge-route venue name. Fails closed on anything unrecognised.

    Drift (any spelling, including Drift-routed legs) is `PERMANENTLY_BLOCKED`; MetaTrader / IC Markets spellings are
    `DEMO_ONLY`; the house venue itself is `SELF_VENUE`; known non-perp venues are `NOT_A_HEDGE_CANDIDATE`.
    """
    tok = _norm_hedge_token(venue)
    if any(t in tok for t in _DRIFT_TOKENS):
        return "drift", HEDGE_STATUS_PERMANENTLY_BLOCKED
    if any(t in tok for t in _MT5_TOKENS):
        return "icmarkets_mt5", HEDGE_STATUS_DEMO_ONLY
    if tok == "intafaced":
        return "intafaced", HEDGE_STATUS_SELF_VENUE
    if tok in _HEDGE_VENUE_ALIASES:
        return _HEDGE_VENUE_ALIASES[tok], HEDGE_STATUS_ELIGIBLE
    if tok in _KNOWN_NON_CANDIDATE_VENUES:
        return tok, HEDGE_STATUS_NOT_CANDIDATE
    return tok, HEDGE_STATUS_UNKNOWN


def _assert_no_customer_order_fields(payload: Any, *, _what: str = "hedge router input") -> None:
    """Three-plane isolation: APEX never reads individual Intafaced customer orders. Names only the offending path."""
    active_ids: Set[int] = set()

    def _bad_key(key: Any) -> bool:
        compact = re.sub(r"[^a-z0-9]+", "", str(key).lower())
        return any(tok in compact for tok in _CUSTOMER_ORDER_COMPACT_TOKENS)

    def _walk(obj: Any, path: str) -> None:
        if obj is None or isinstance(obj, (str, bytes, bytearray, int, float, bool, Decimal)):
            return
        oid = id(obj)
        if oid in active_ids:
            return
        active_ids.add(oid)
        try:
            if isinstance(obj, Mapping):
                for k, v in obj.items():
                    child = f"{path}.{k}"
                    if _bad_key(k):
                        raise ValueError(f"customer-order field rejected in {_what} at {child} (three-plane isolation)")
                    _walk(v, child)
            elif is_dataclass(obj) and not isinstance(obj, type):
                for f in fields(obj):
                    child = f"{path}.{f.name}"
                    if _bad_key(f.name):
                        raise ValueError(f"customer-order field rejected in {_what} at {child} (three-plane isolation)")
                    _walk(getattr(obj, f.name), child)
            elif isinstance(obj, (list, tuple, set, frozenset)):
                for idx, item in enumerate(obj):
                    _walk(item, f"{path}[{idx}]")
        finally:
            active_ids.discard(oid)

    _walk(payload, "$")


@dataclass(frozen=True)
class HedgeAssetBook:
    """One venue's hedge-side book for one asset: USD depth inside the slippage budget, plus optional cost overrides."""

    depth_usd: Decimal
    half_spread_bp: Optional[Decimal] = None
    slippage_bp: Optional[Decimal] = None


@dataclass(frozen=True)
class HedgeVenueState:
    """Per-venue hedge telemetry. Margin is per venue (no cross-venue netting); `taker_bp` models the fee tier."""

    venue: str
    equity_usd: Decimal
    used_margin_usd: Decimal
    event_ts_ms: int
    arrival_ts_ms: int
    books: Mapping[str, HedgeAssetBook]
    taker_bp: Optional[Decimal] = None
    fee_tier: str = "base"
    initial_margin_rate: Decimal = DEFAULT_MAJOR_IMR
    trading_halted: bool = False
    account_plane: str = APEX_PROPRIETARY_PLANE


@dataclass(frozen=True)
class HedgeRouterConfig:
    """Router limits. The margin ceiling can be tightened but never raised above the 80 % hard cap."""

    margin_ceiling: Decimal = HEDGE_MARGIN_CEILING
    min_order_usd: Decimal = DEFAULT_MIN_ORDER_USD
    max_staleness_ms: int = DEFAULT_MAX_STALENESS_MS
    center_book_cross_cost_bp: Decimal = Decimal("0")
    hedge_band_usd: Decimal = Decimal("0.00")
    max_venue_share: Decimal = Decimal("1")

    def __post_init__(self) -> None:
        for name in ("margin_ceiling", "min_order_usd", "center_book_cross_cost_bp", "hedge_band_usd", "max_venue_share"):
            d = _parse_decimal_strict(getattr(self, name))
            if d is None:
                raise ValueError(f"{name} must be a finite number, got {getattr(self, name)!r}")
            object.__setattr__(self, name, d)
        if not (_ZERO < self.margin_ceiling <= HEDGE_MARGIN_CEILING):
            raise ValueError(f"margin_ceiling must be in (0, {HEDGE_MARGIN_CEILING}], got {self.margin_ceiling}")
        if self.min_order_usd < _ZERO or self.hedge_band_usd < _ZERO or self.center_book_cross_cost_bp < _ZERO:
            raise ValueError("min_order_usd, hedge_band_usd and center_book_cross_cost_bp must be >= 0")
        if not (_ZERO < self.max_venue_share <= _ONE):
            raise ValueError("max_venue_share must be in (0, 1]")
        if isinstance(self.max_staleness_ms, bool) or not isinstance(self.max_staleness_ms, int) or self.max_staleness_ms < 0:
            raise ValueError("max_staleness_ms must be a non-negative int")


def _hedge_profile(venue: str) -> Dict[str, Decimal]:
    if venue in _HEDGE_EXTRA_PROFILES:
        return _HEDGE_EXTRA_PROFILES[venue]
    prof = VENUE_EXECUTION_PROFILES[venue]
    return {k: prof[k] for k in ("taker_bp", "maker_bp", "slippage_bp", "half_spread_bp")}


def _bp_str(value: Decimal) -> str:
    return format(value.quantize(_BP_QUANT, rounding=ROUND_HALF_UP), "f")


def _floor_cent(value: Decimal) -> Decimal:
    q = value.quantize(_CENT, rounding=ROUND_DOWN)
    return _ZERO if q <= 0 else q


def _coerce_hedge_book(raw: Any, where: str) -> HedgeAssetBook:
    if isinstance(raw, HedgeAssetBook):
        depth, hs, sl = raw.depth_usd, raw.half_spread_bp, raw.slippage_bp
    elif isinstance(raw, Mapping):
        depth = raw["depth_usd"] if "depth_usd" in raw else None
        hs = raw["half_spread_bp"] if "half_spread_bp" in raw else None
        sl = raw["slippage_bp"] if "slippage_bp" in raw else None
    else:
        raise ValueError(f"{where} must be a HedgeAssetBook or mapping")
    d = _parse_decimal_strict(depth)
    if d is None or d < 0:
        raise ValueError(f"{where}.depth_usd must be a finite number >= 0")
    h = None if hs is None else _parse_decimal_strict(hs)
    s = None if sl is None else _parse_decimal_strict(sl)
    if (hs is not None and (h is None or h < 0)) or (sl is not None and (s is None or s < 0)):
        raise ValueError(f"{where} half_spread_bp / slippage_bp must be finite numbers >= 0")
    return HedgeAssetBook(depth_usd=d, half_spread_bp=h, slippage_bp=s)


def _coerce_hedge_venue_state(raw: Union[HedgeVenueState, Mapping[str, Any]]) -> Dict[str, Any]:
    """Normalize a venue state to a plain dict; telemetry problems become a `telemetry_ok = False` row, never a raise."""
    if isinstance(raw, HedgeVenueState):
        src: Dict[str, Any] = {f.name: getattr(raw, f.name) for f in fields(raw)}
    elif isinstance(raw, Mapping):
        src = {str(k): v for k, v in raw.items()}
    else:
        raise ValueError("each venue state must be a HedgeVenueState or mapping")
    venue_raw = src["venue"] if "venue" in src else None
    canonical, status = classify_hedge_venue(venue_raw)
    row: Dict[str, Any] = {
        "input_venue": str(venue_raw), "venue": canonical, "status": status, "telemetry_ok": True,
        "books": {}, "equity": _ZERO, "used": _ZERO, "imr": DEFAULT_MAJOR_IMR, "taker_bp": None,
        "fee_tier": str(src["fee_tier"]) if "fee_tier" in src else "base",
        "halted": bool(src["trading_halted"]) if "trading_halted" in src else False,
        "plane": str(src["account_plane"]) if "account_plane" in src else APEX_PROPRIETARY_PLANE,
        "event_ts_ms": None, "arrival_ts_ms": None,
    }
    equity = _parse_decimal_strict(src["equity_usd"] if "equity_usd" in src else None)
    used = _parse_decimal_strict(src["used_margin_usd"] if "used_margin_usd" in src else None)
    imr = _parse_decimal_strict(src["initial_margin_rate"] if "initial_margin_rate" in src else DEFAULT_MAJOR_IMR)
    ev = _require_int_ts(src["event_ts_ms"] if "event_ts_ms" in src else None)
    ar = _require_int_ts(src["arrival_ts_ms"] if "arrival_ts_ms" in src else None)
    tk_raw = src["taker_bp"] if "taker_bp" in src else None
    taker = None if tk_raw is None else _parse_decimal_strict(tk_raw)
    if (equity is None or equity <= 0 or used is None or used < 0 or imr is None or not (_ZERO < imr <= _ONE)
            or ev is None or ar is None or (tk_raw is not None and (taker is None or taker < 0))):
        row["telemetry_ok"] = False
        return row
    row.update({"equity": equity, "used": used, "imr": imr, "taker_bp": taker, "event_ts_ms": ev, "arrival_ts_ms": ar})
    books_raw = src["books"] if "books" in src else {}
    if not isinstance(books_raw, Mapping):
        row["telemetry_ok"] = False
        return row
    try:
        for asset, book in books_raw.items():
            row["books"][_canonical_instrument(str(asset))] = _coerce_hedge_book(book, f"{canonical}.books[{asset}]")
    except ValueError:
        row["telemetry_ok"] = False
    return row


def plan_cross_venue_inventory_hedge(
    inventory_delta_usd: Mapping[str, Union[Decimal, int, str]],
    venue_states: Sequence[Union[HedgeVenueState, Mapping[str, Any]]],
    *,
    decision_ts_ms: int,
    center_book_opposite_delta_usd: Optional[Mapping[str, Union[Decimal, int, str]]] = None,
    config: Optional[HedgeRouterConfig] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Plan the lowest all-in-cost split of the house-MM inventory hedge across the 5 candidate venues (dry run).

    `inventory_delta_usd[asset]` is the MM's signed net delta in USD (positive = long -> hedge by SELLING). For each
    asset (largest absolute delta first, so scarce margin goes to the biggest risk):

      1. Center Book crossing: `min(|delta|, center_book_opposite_delta_usd[asset])` is netted internally at
         `center_book_cross_cost_bp` (default 0) and consumes no external depth or margin.
      2. The residual is allocated greedily by all-in cost `taker_bp + half_spread_bp + slippage_bp` (no mid fills;
         flat per-venue costs make the greedy fill optimal), each venue capped by its book depth, by its remaining
         margin room `(ceiling * equity - used) / initial_margin_rate` (utilization stays <= 80 %), and by
         `max_venue_share`. Margin used by one asset's hedge is carried into the next asset.
      3. Legs below `min_order_usd`, and anything the capacity cannot absorb, stay in `unhedged_usd` and the plan asks
         the MM quoter for `REDUCE_ONLY_SKEW`.

    Drift is `PERMANENTLY_BLOCKED` and MT5 `DEMO_ONLY` on every spelling (listed under `blocked_venues`, never
    allocated). Customer-order fields in any input raise `ValueError`. Nothing is sent: every leg is advisory with
    `executed = False`, and `live=True` raises `PermissionError`.
    """
    assert_paper_shadow_only(live=live)
    cfg = config if config is not None else HedgeRouterConfig()
    decision = _require_int_ts(decision_ts_ms)
    if decision is None:
        raise ValueError(f"decision_ts_ms must be a non-negative integer, got {decision_ts_ms!r}")
    if not isinstance(inventory_delta_usd, Mapping):
        raise ValueError("inventory_delta_usd must be a mapping of asset -> signed USD delta")
    _assert_no_customer_order_fields(inventory_delta_usd, _what="inventory_delta_usd")
    _assert_no_customer_order_fields(venue_states, _what="venue_states")
    if center_book_opposite_delta_usd is not None:
        _assert_no_customer_order_fields(center_book_opposite_delta_usd, _what="center_book_opposite_delta_usd")

    deltas: Dict[str, Decimal] = {}
    rejected_assets: List[Dict[str, str]] = []
    for raw_asset, raw_delta in inventory_delta_usd.items():
        asset = _canonical_instrument(str(raw_asset))
        d = _require_decimal(raw_delta, f"inventory_delta_usd[{raw_asset}]")
        if asset not in HEDGE_ASSETS:
            rejected_assets.append({"asset": str(raw_asset), "reason": "UNSUPPORTED_ASSET"})
            continue
        deltas[asset] = deltas[asset] + d if asset in deltas else d
    opposite: Dict[str, Decimal] = {}
    if center_book_opposite_delta_usd is not None:
        for raw_asset, raw_opp in center_book_opposite_delta_usd.items():
            opp = _require_decimal(raw_opp, f"center_book_opposite_delta_usd[{raw_asset}]")
            if opp < 0:
                raise ValueError("center_book_opposite_delta_usd values are magnitudes and must be >= 0")
            asset = _canonical_instrument(str(raw_asset))
            opposite[asset] = opposite[asset] + opp if asset in opposite else opp

    # ---- venue admission (never raises on telemetry; blocked / invalid venues are recorded, not routed)
    runtime: Dict[str, Dict[str, Any]] = {}
    blocked: List[Dict[str, str]] = []
    venue_notes: Dict[str, str] = {}
    for raw_state in venue_states:
        row = _coerce_hedge_venue_state(raw_state)
        v, status = row["venue"], row["status"]
        if status in (HEDGE_STATUS_PERMANENTLY_BLOCKED, HEDGE_STATUS_DEMO_ONLY, HEDGE_STATUS_SELF_VENUE,
                      HEDGE_STATUS_NOT_CANDIDATE, HEDGE_STATUS_UNKNOWN):
            blocked.append({"venue": v, "status": status})
            continue
        if v in runtime:
            venue_notes[v] = "DUPLICATE_VENUE_STATE_IGNORED"
            continue
        if not row["telemetry_ok"]:
            venue_notes[v] = FLAG_VENUE_TELEMETRY_STALE
            continue
        ev, ar = row["event_ts_ms"], row["arrival_ts_ms"]
        if ar < ev or ar > decision or decision - ev > cfg.max_staleness_ms:
            venue_notes[v] = FLAG_VENUE_TELEMETRY_STALE
            continue
        if row["plane"] != APEX_PROPRIETARY_PLANE:
            venue_notes[v] = HEDGE_STATUS_FOREIGN_PLANE
            continue
        if row["halted"]:
            venue_notes[v] = HEDGE_STATUS_HALTED
            continue
        row["used_now"] = row["used"]
        runtime[v] = row
    blocked.sort(key=lambda b: (b["venue"], b["status"]))

    order = sorted(deltas, key=lambda a: (-abs(deltas[a]), a))
    asset_reports: Dict[str, Dict[str, Any]] = {}
    total_external = _ZERO
    total_crossed = _ZERO
    total_unhedged = _ZERO
    total_cost = _ZERO
    total_savings = _ZERO
    all_legs: List[Dict[str, Any]] = []

    for asset in order:
        net = deltas[asset]
        gross = quantize_usd(abs(net))
        side = "SELL" if net > 0 else "BUY"
        report: Dict[str, Any] = {
            "net_delta_usd": _usd_str(net),
            "hedge_side": side if gross > 0 else "NONE",
            "legs": [],
        }
        if gross <= cfg.hedge_band_usd or gross < _CENT:
            report.update({
                "status": ASSET_STATUS_NO_HEDGE, "internal_cross_usd": "0.00", "external_hedged_usd": "0.00",
                "unhedged_usd": "0.00", "total_cost_usd": "0.00", "blended_all_in_bp": "0.0000",
                "center_book_savings_usd": "0.00", "conservation_ok": True,
            })
            asset_reports[asset] = report
            continue

        crossed = _floor_cent(min(gross, opposite[asset] if asset in opposite else _ZERO))
        residual = gross - crossed

        offers: List[Tuple[Decimal, str, Decimal, Decimal, Decimal, Decimal]] = []
        for v in sorted(runtime):
            st = runtime[v]
            if asset not in st["books"]:
                continue
            prof = _hedge_profile(v)
            book = st["books"][asset]
            taker = st["taker_bp"] if st["taker_bp"] is not None else prof["taker_bp"]
            half = book.half_spread_bp if book.half_spread_bp is not None else prof["half_spread_bp"]
            slip = book.slippage_bp if book.slippage_bp is not None else prof["slippage_bp"]
            room = cfg.margin_ceiling * st["equity"] - st["used_now"]
            margin_cap = _floor_cent(room / st["imr"]) if room > 0 else _ZERO
            share_cap = _floor_cent(residual * cfg.max_venue_share)
            cap = min(_floor_cent(book.depth_usd), margin_cap, share_cap)
            offers.append((taker + half + slip, v, taker, half, slip, cap))
        offers.sort(key=lambda o: (o[0], o[1]))

        remaining = residual
        legs: List[Dict[str, Any]] = []
        external = _ZERO
        cost_total = _ZERO
        for all_in, v, taker, half, slip, cap in offers:
            if remaining <= 0:
                break
            take = _floor_cent(min(remaining, cap))
            if take <= 0 or take < cfg.min_order_usd:
                continue
            st = runtime[v]
            st["used_now"] = st["used_now"] + take * st["imr"]
            remaining -= take
            external += take
            leg_cost = quantize_usd(take * all_in / _BP_DIVISOR)
            cost_total += leg_cost
            leg = {
                "venue": v, "asset": asset, "side": side, "notional_usd": _usd_str(take),
                "fee_bp": _bp_str(taker), "half_spread_bp": _bp_str(half), "slippage_bp": _bp_str(slip),
                "all_in_bp": _bp_str(all_in), "fee_tier": st["fee_tier"], "cost_usd": _usd_str(leg_cost),
                "post_leg_margin_utilization": format(quantize_ratio(st["used_now"] / st["equity"]), "f"),
                "advisory_only": True, "executed": False, "approval_required": True, "risk_reducing": True,
            }
            leg["planned_client_id"] = _deterministic_cloid({
                "plan": HEDGE_PLAN_SCHEMA, "decision_ts_ms": decision, "venue": v, "asset": asset,
                "side": side, "notional": leg["notional_usd"],
            })
            legs.append(leg)

        cross_cost = quantize_usd(crossed * cfg.center_book_cross_cost_bp / _BP_DIVISOR)
        cost_total += cross_cost
        usable = [o for o in offers if o[5] >= cfg.min_order_usd and o[5] > 0]
        if crossed > 0 and usable:
            best_bp = usable[0][0]
            savings = quantize_usd(crossed * (best_bp - cfg.center_book_cross_cost_bp) / _BP_DIVISOR)
            savings = savings if savings > 0 else _ZERO
        else:
            savings = _ZERO
        unhedged = quantize_usd(residual - external)
        blended = (cost_total - cross_cost) / external * _BP_DIVISOR if external > 0 else _ZERO
        if unhedged == 0:
            status = ASSET_STATUS_FULL
        elif external == 0 and crossed == 0:
            status = ASSET_STATUS_NO_CAPACITY
        else:
            status = ASSET_STATUS_PARTIAL
        conservation = (crossed + external + unhedged) == gross
        report.update({
            "status": status,
            "internal_cross_usd": _usd_str(crossed),
            "external_hedged_usd": _usd_str(external),
            "unhedged_usd": _usd_str(unhedged),
            "total_cost_usd": _usd_str(cost_total),
            "blended_all_in_bp": _bp_str(blended),
            "center_book_savings_usd": _usd_str(savings),
            "conservation_ok": bool(conservation),
            "legs": legs,
        })
        asset_reports[asset] = report
        all_legs.extend(legs)
        total_external += external
        total_crossed += crossed
        total_unhedged += unhedged
        total_cost += cost_total
        total_savings += savings

    venue_reports: Dict[str, Dict[str, Any]] = {}
    for v in sorted(runtime):
        st = runtime[v]
        start_util = st["used"] / st["equity"]
        end_util = st["used_now"] / st["equity"]
        room_left = cfg.margin_ceiling * st["equity"] - st["used"]
        added = st["used_now"] > st["used"]
        venue_reports[v] = {
            "status": HEDGE_STATUS_MARGIN_CEILING if room_left <= 0 else HEDGE_STATUS_ELIGIBLE,
            "fee_tier": st["fee_tier"],
            "start_margin_utilization": format(quantize_ratio(start_util), "f"),
            "post_hedge_margin_utilization": format(quantize_ratio(end_util), "f"),
            "within_margin_ceiling": bool((not added) or end_util <= cfg.margin_ceiling),
            "fee_schedule_verified": False,
        }
    for v, note in sorted(venue_notes.items()):
        if v not in venue_reports:
            venue_reports[v] = {"status": note, "fee_schedule_verified": False}

    all_hedged = all(r["status"] in (ASSET_STATUS_NO_HEDGE, ASSET_STATUS_FULL) for r in asset_reports.values())
    core: Dict[str, Any] = {
        "schema": HEDGE_PLAN_SCHEMA,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "dry_run": True,
        "advisory_only": True,
        "orders_submitted": 0,
        "three_plane_isolated": True,
        "decision_ts_ms": decision,
        "margin_ceiling_frac": format(cfg.margin_ceiling.normalize(), "f"),
        "candidate_venues": list(HEDGE_CANDIDATE_VENUES),
        "assets": {a: asset_reports[a] for a in sorted(asset_reports)},
        "rejected_assets": sorted(rejected_assets, key=lambda r: r["asset"]),
        "venues": venue_reports,
        "blocked_venues": blocked,
        "totals": {
            "internal_cross_usd": _usd_str(total_crossed),
            "external_hedged_usd": _usd_str(total_external),
            "unhedged_usd": _usd_str(total_unhedged),
            "total_cost_usd": _usd_str(total_cost),
            "center_book_savings_usd": _usd_str(total_savings),
            "leg_count": len(all_legs),
            "all_conserved": all(r["conservation_ok"] for r in asset_reports.values()),
        },
        "recommended_mm_action": "NONE" if all_hedged else "REDUCE_ONLY_SKEW",
    }
    core["plan_sha256"] = _sha256_hex(core)
    return _sanitize_json(core)


def _ct_equal_text(a: str, b: str) -> bool:
    """Constant-time text equality (hmac/secrets are outside this module's pinned import allow-list)."""
    if len(a) != len(b):
        return False
    acc = 0
    for x, y in zip(a, b):
        acc |= ord(x) ^ ord(y)
    return acc == 0


def verify_cross_venue_hedge_plan(plan: Mapping[str, Any]) -> bool:
    """Tamper check: schema, constitutional flags and `plan_sha256` over the body (constant-time compare)."""
    if not isinstance(plan, Mapping) or plan.get("schema") != HEDGE_PLAN_SCHEMA:
        return False
    if (plan.get("paper_shadow_only") is not True or plan.get("live_order_capable") is not False
            or plan.get("dry_run") is not True or plan.get("orders_submitted") != 0):
        return False
    stored = plan.get("plan_sha256")
    if not isinstance(stored, str) or len(stored) != 64:
        return False
    body = {k: v for k, v in plan.items() if k != "plan_sha256"}
    try:
        expected = _sha256_hex(body)
    except (TypeError, ValueError):
        return False
    return _ct_equal_text(stored, expected)
