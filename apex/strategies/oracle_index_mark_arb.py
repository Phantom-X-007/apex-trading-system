"""APEX Wave 14 Engine #1 — Mark-vs-Oracle Basis Dislocation & Liquidation-Backstop Spread Harvester.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §6)
================================================================================

1. Economic Mechanism & Scope
   Harvests transient forced-liquidation basis dislocations between perpetual
   swap transaction prices (`P_perp`), exchange mark prices (`P_mark`), and
   anchored external spot index/oracle prices (`P_oracle`) across crypto
   perpetual venues (Hyperliquid, Binance, Bybit, OKX).

   Combines two strictly causal, market-neutral / inventory-bounded sub-engines:
     (A) Mark-vs-Oracle Dislocation Reversion (`score_mark_oracle_dislocation_causal`):
         Decomposes perp-vs-oracle basis into slow structural funding-implied
         carry vs. transient liquidation/sweep dislocation and fades dislocations
         ONLY when expected conservative reversion clears full round-trip
         execution friction (half-spread + venue fee + impact + expected funding).
     (B) HLP-Style Liquidation-Backstop Passive Ladder (`score_backstop_liquidation_bid_causal`):
         Posts tiered post-only passive limit bids and asks at 30 bp, 60 bp, and
         120 bp away from `P_oracle` (strictly behind touch after tick rounding)
         to provide backstop liquidity when forced liquidation cascades push
         `P_perp` 25–250 bp away from an actively updating, tightly converged
         spot oracle, subject to strict inventory caps, realistic partial-fill
         depth limits, and hard time-stop exits.

   Positive Volatility Convexity:
     In calm regimes (`|d(t)| < 25 bp`), exposure stays minimal and fee bleed is
     near zero. During high-volatility liquidation waves, forced margin
     liquidations widen `|P_perp - P_oracle|` while spot index remains anchored,
     causing Sharpe and spread-capture velocity to rise precisely when
     directional portfolios suffer drawdowns.

   Constitutional Safety & Isolation:
     - Pure Python standard library ONLY (`dataclasses`, `decimal`, `hashlib`,
       `itertools`, `json`, `math`, `statistics`, `typing`).
     - Zero external dependencies, zero network calls, zero file I/O, zero
       wall-clock reads, zero secret reads, zero live order paths.
     - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `live_order_capable = False`.
     - Any call passing `live=True` or non-paper execution mode fails closed
       with `PermissionError`.
     - All venue fee schedules are explicitly tagged `fee_schedule_verified = False`
       per `docs/GROUND_TRUTH.md` §1.1–§1.2.

2. Clock Domains, Open-Labelled Bar Availability & Fail-Closed Guards (§2, §6.1)
   - Bars are open-labelled in naive UTC epoch milliseconds (`bar_open_ts_ms`),
     closing at:
         bar_close_ts_ms = bar_open_ts_ms + round(bar_hours * 3_600_000)
   - Data arrival latency is explicit (`arrival_ts_ms >= bar_close_ts_ms`):
         bar_avail_ts_ms = max(bar_close_ts_ms, arrival_ts_ms)
   - At decision time `decision_ts_ms`, a bar is usable IF AND ONLY IF:
         bar_avail_ts_ms <= decision_ts_ms
         and (decision_ts_ms - bar_close_ts_ms) <= max_bar_staleness_ms
   - Non-monotonic, missing, non-integer, or non-positive timestamps trigger
     fail-closed `UNKNOWN_TIMESTAMP` halt (`target_weight = 0.0`).
   - Non-finite (`NaN`/`Inf`), non-positive prices, or crossed books
     (`perp_bid_px >= perp_ask_px`) trigger fail-closed `INVALID_MARKET_DATA`
     (`target_weight = 0.0`).

3. Oracle Integrity & Anti-Manipulation Gate (`evaluate_oracle_health_causal`)
   Prevents Mango Markets / XMR1 / stale-oracle freeze blowups by refusing all
   trades and pulling all backstop quotes whenever external spot consensus is
   stale, frozen, thin, or dispersed:
     - Given `oracle_px > 0`, spot venue quotes `S = {S_1, ..., S_K}` (all
       finite > 0), and `oracle_age_s >= 0`:
         P_med               = median(S_1, ..., S_K)
         spot_dispersion_bp  = 10^4 * (max(S) - min(S)) / P_med
         spot_mad_bp         = 10^4 * max_i |S_i - P_med| / P_med
         oracle_vs_median_bp = 10^4 * |oracle_px - P_med| / P_med
     - Fail closed (`healthy = False`, `weight_cap = 0.0`,
       `flag = "ORACLE_STALE_OR_DISPERSED"`) if ANY of:
         (i)   invalid/non-finite/non-positive `oracle_px`, `oracle_age_s`, or
               any spot quote;
         (ii)  `K < min_spot_venues` (default 3 venues);
         (iii) `oracle_age_s > max_oracle_age_s` (default 15.0 s);
         (iv)  `spot_dispersion_bp > max_spot_dispersion_bp` (default 40.0 bp);
         (v)   `oracle_vs_median_bp > max_oracle_median_dev_bp` (default 25.0 bp);
         (vi)  frozen-oracle trap: `oracle_unchanged_bars > max_frozen_bars`
               while `|perp_move_bp| >= frozen_perp_move_bp`.

4. Mark-vs-Oracle Basis Decomposition & Causal Dislocation Scoring
   All basis terms are expressed in basis points (1 bp = 1e-4):
     P_perp(t)  = 0.5 * (perp_bid_px(t) + perp_ask_px(t))
     b_mark(t)  = 10^4 * (P_perp(t) - P_oracle(t)) / P_oracle(t)
     b_exch(t)  = 10^4 * (P_mark(t) - P_oracle(t)) / P_oracle(t)
     b_sweep(t) = 10^4 * (P_perp(t) - P_mark(t)) / P_mark(t)

   Causal EMA structural basis (updated strictly on healthy bars <= t):
     alpha      = 2 / (ema_span + 1)
     EMA_b(t)   = alpha * b_mark(t) + (1 - alpha) * EMA_b(t - 1)
     d(t)       = b_mark(t) - EMA_b(t)

   Strictly lagged dislocation volatility (computed from prior valid bars
   `[t - W .. t - 1]` so shock bar `t` never inflates its own denominator):
     sigma_d(t) = max(std(d_{t-W..t-1}), min_dislocation_std_bp)
     z_d(t)     = d(t) / sigma_d(t)

   Sign Convention & Cost-Cleared Net Edge:
     - `d(t) < 0` (perp discounted below oracle during forced long liquidations)
       => `direction = +1` (LONG perp to harvest snapback toward oracle).
     - `d(t) > 0` (perp rich above oracle during forced short squeezes)
       => `direction = -1` (SHORT perp to harvest snapback toward oracle).
     - Round-trip execution cost (no mid fills):
         half_spread_bp = 10^4 * (ask - bid) / (ask + bid)
         rt_cost_bp     = 2 * (half_spread_bp + exec_fee_bp + slippage_bp)
                          + max(0, funding_drag_bp)
     - Expected conservative capture (partial reversion `capture_frac in (0, 1)`):
         expected_capture_bp = capture_frac * |d(t)|
         net_edge_bp         = expected_capture_bp - cost_mult * rt_cost_bp
     - Entry requires `oracle.healthy`, `|z_d(t)| >= entry_z`,
       `|d(t)| >= min_dislocation_bp`, and `net_edge_bp >= min_net_edge_bp > 0`.

5. Execution Realism, Funding Normalization, Stress, Capacity & Overfit Discipline
   - Never fills at mid: taker legs cross `ask_px`/`bid_px` (4.5 bp HL base
     taker + half-spread + dynamic slippage); post-only passive backstop tiers
     rest strictly behind touch and pay 1.5 bp HL base maker ONLY when bar `t+1`
     strictly trades through the limit price posted at bar `t` close.
   - Tick & lot rounding, $10 minimum notional (`GROUND_TRUTH.md` §1.1),
     depth-capped partial fills, and explicit rejection accounting.
   - Venue funding clock normalization (`interval_h in {1, 4, 8}`):
       A_fund = rate * (24 / interval_h) * 365
     Sign convention: positive funding => longs pay (`-held_w * rate`), shorts receive.
   - Cost stress: 1.0x / 1.5x / 2.0x / 3.0x execution cost multipliers.
   - Almgren-Chriss AUM capacity scaling ($100k -> $250M):
       impact_bp(AUM) = 10^4 * (Y_temp + Y_perm) * sigma_d * sqrt(Q / ADV) + hs_bp
   - Validation: Purged Walk-Forward OOS with purge + embargo, Bailey & Lopez de
     Prado PSR/DSR (`N = 320`, `FIRM_SR_SD = 0.91`), CSCV PBO, 7 historical
     crypto crises (2020-03..2025-10), and bit-for-bit Lookahead Shuffling Proof.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import itertools
import json
import math
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Safety & Benchmark Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS      # Read-only mirror of apex/trials.py / Wave 10-12 bar
FIRM_SR_SD: float = 0.91             # docs/GROUND_TRUTH.md §5
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0
HOURS_PER_YEAR: float = 8760.0
BP_PER_UNIT: float = 10_000.0
MIN_ORDER_USD_DEFAULT: float = 10.0  # docs/GROUND_TRUTH.md §1.1
DEFAULT_STARTING_CAPITAL_USD: float = 200_000.0

DEFAULT_BACKSTOP_TIERS_BP: Tuple[float, ...] = (30.0, 60.0, 120.0)
DEFAULT_BACKSTOP_TIER_SHARES: Tuple[float, ...] = (0.25, 0.35, 0.40)
DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    1_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)
VALID_FUNDING_INTERVALS_H: Tuple[int, ...] = (1, 4, 8)

FLAG_OK: str = "OK"
FLAG_ORACLE_STALE_OR_DISPERSED: str = "ORACLE_STALE_OR_DISPERSED"
FLAG_UNKNOWN_TIMESTAMP: str = "UNKNOWN_TIMESTAMP"
FLAG_INVALID_MARKET_DATA: str = "INVALID_MARKET_DATA"

# Venue base-tier schedules grounded in docs/GROUND_TRUTH.md §1.1–§1.2.
# Explicitly marked unverified (`fee_schedule_verified = False`) until live confirmed.
VENUE_PROFILES: Mapping[str, Mapping[str, Any]] = {
    "hyperliquid": {
        "taker_bp": 4.5,
        "maker_bp": 1.5,
        "funding_interval_h": 1,
        "fee_schedule_verified": False,
    },
    "binance": {
        "taker_bp": 5.0,
        "maker_bp": 2.0,
        "funding_interval_h": 8,
        "fee_schedule_verified": False,
    },
    "bybit": {
        "taker_bp": 5.5,
        "maker_bp": 2.0,
        "funding_interval_h": 8,
        "fee_schedule_verified": False,
    },
    "okx": {
        "taker_bp": 5.0,
        "maker_bp": 2.0,
        "funding_interval_h": 8,
        "fee_schedule_verified": False,
    },
}

_STD_NORM = statistics.NormalDist(0.0, 1.0)
_EPS: float = 1e-15


# ---------------------------------------------------------------------------
# Fail-Closed Execution Guard & Pure Helpers
# ---------------------------------------------------------------------------
def assert_paper_shadow_only(
    *,
    live: bool = False,
    execution_mode: str = EXECUTION_MODE,
    live_capable: bool = LIVE_ORDER_CAPABLE,
) -> None:
    """Fail closed with PermissionError on any live-execution attempt."""
    if live is not False:
        raise PermissionError(
            "Fail-closed: oracle_index_mark_arb is PAPER_SHADOW_ONLY "
            "(live_order_capable=False); live=True is strictly forbidden."
        )
    if execution_mode != EXECUTION_MODE:
        raise PermissionError(
            f"Fail-closed: execution_mode must be {EXECUTION_MODE!r}, got {execution_mode!r}"
        )
    if live_capable is not False:
        raise PermissionError(
            "Fail-closed: live_order_capable must be False for unregistered Wave 14 candidates."
        )


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _require_finite(val: Any, name: str) -> float:
    if not _is_finite_number(val):
        raise ValueError(f"{name} must be a finite real number, got {val!r}")
    out = float(val)
    return 0.0 if abs(out) < _EPS else out


def _require_positive(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out <= 0.0:
        raise ValueError(f"{name} must be strictly positive, got {out!r}")
    return out


def _require_non_negative(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out < 0.0:
        raise ValueError(f"{name} must be non-negative, got {out!r}")
    return out


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = float(val)
    if not math.isfinite(x):
        raise ValueError(f"Non-finite float encountered: {val!r}")
    if abs(x) < _EPS:
        x = 0.0
    if digits is not None:
        x = round(x, digits)
        if abs(x) < _EPS:
            x = 0.0
    return x


def _quantize_usd(val: float) -> float:
    """Round USD currency totals cleanly via Decimal ROUND_HALF_UP to cents."""
    x = _require_finite(val, "usd_value")
    dec = Decimal(f"{x:.8f}").quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    out = float(dec)
    return 0.0 if abs(out) < _EPS else out


def to_json_safe(obj: Any) -> Any:
    """Recursively convert objects into strict RFC-8259 JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal encountered: {obj!r}")
        return _clean_float(float(obj))
    if isinstance(obj, float):
        return _clean_float(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type for strict JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any) -> str:
    """Serialize strictly under RFC-8259 (`allow_nan=False`, deterministic key order)."""
    return json.dumps(
        to_json_safe(obj),
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def round_to_tick(price: float, tick_size: float, side: str) -> float:
    """Round price conservatively to venue tick (ceil on buy, floor on sell)."""
    px = _require_positive(price, "price")
    tk = _require_positive(tick_size, "tick_size")
    steps = px / tk
    s = side.strip().lower()
    if s == "buy":
        rounded = math.ceil(steps - 1e-12) * tk
    elif s == "sell":
        rounded = math.floor(steps + 1e-12) * tk
    else:
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    return max(tk, round(rounded, 10))


def round_passive_limit_tick(price: float, tick_size: float, side: str, touch_px: float) -> float:
    """Round post-only limit price strictly behind touch (never crosses touch)."""
    px = _require_positive(price, "price")
    tk = _require_positive(tick_size, "tick_size")
    touch = _require_positive(touch_px, "touch_px")
    s = side.strip().lower()
    if s == "buy":
        # Passive bid: round DOWN and clamp strictly <= touch - tick
        raw = math.floor((px / tk) + 1e-12) * tk
        max_passive = math.floor(((touch - tk) / tk) + 1e-12) * tk
        return max(tk, round(min(raw, max_passive), 10))
    if s == "sell":
        # Passive ask: round UP and clamp strictly >= touch + tick
        raw = math.ceil((px / tk) - 1e-12) * tk
        min_passive = math.ceil(((touch + tk) / tk) - 1e-12) * tk
        return max(tk, round(max(raw, min_passive), 10))
    raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")


def round_to_lot(qty: float, lot_size: float) -> float:
    """Floor base quantity to venue lot step (never round up past risk cap)."""
    q = _require_non_negative(qty, "qty")
    ls = _require_positive(lot_size, "lot_size")
    return max(0.0, round(math.floor((q / ls) + 1e-12) * ls, 10))


# Canonical venue funding settlement clocks mirroring `apex/venue_profiles.py`
# (`docs/GROUND_TRUTH.md` §1.1–§1.2). Unknown venues MUST supply an explicit
# `funding_interval_h` rather than silently assuming 1h.
_CANONICAL_VENUE_FUNDING_INTERVAL_H: Mapping[str, int] = {
    "hyperliquid": 1,
    "binance": 8,
    "bybit": 8,
    "okx": 8,
    "deribit": 8,
}


def _validate_funding_interval_h(interval_h: Any) -> int:
    """Strictly validate funding settlement interval in hours BEFORE numeric coercion.

    Rejects booleans (`isinstance(v, bool)`), non-integers (floats/strings/None),
    and intervals outside `VALID_FUNDING_INTERVALS_H` (`{1, 4, 8}`).
    """
    if isinstance(interval_h, bool) or not isinstance(interval_h, int):
        raise ValueError(
            f"funding_interval_h must be an integer in {VALID_FUNDING_INTERVALS_H} "
            f"(bool/non-int rejected), got {interval_h!r} ({type(interval_h).__name__})"
        )
    if interval_h not in VALID_FUNDING_INTERVALS_H:
        raise ValueError(
            f"funding_interval_h must be in {VALID_FUNDING_INTERVALS_H}, got {interval_h!r}"
        )
    return interval_h


def _resolve_canonical_funding_interval_h(venue: str) -> int:
    """Look up a known venue's canonical funding clock; fail closed on unknown venues."""
    key = str(venue).strip().lower()
    if key in _CANONICAL_VENUE_FUNDING_INTERVAL_H:
        return int(_CANONICAL_VENUE_FUNDING_INTERVAL_H[key])
    raise ValueError(
        f"funding_interval_h omitted for unknown venue {venue!r}; cannot establish "
        f"canonical funding clock (known venues: {', '.join(sorted(_CANONICAL_VENUE_FUNDING_INTERVAL_H))})"
    )


def annualize_funding_rate(rate_per_interval: float, interval_h: int) -> float:
    """Normalize per-settlement funding rate to 365-day simple annualized rate."""
    rate = _require_finite(rate_per_interval, "rate_per_interval")
    ih = _validate_funding_interval_h(interval_h)
    return rate * (24.0 / float(ih)) * DAYS_PER_YEAR


def funding_rate_per_bar(rate_per_interval: float, interval_h: int, bar_hours: float) -> float:
    """Convert venue settlement funding rate to exact bar-horizon funding fraction."""
    rate = _require_finite(rate_per_interval, "rate_per_interval")
    ih = _validate_funding_interval_h(interval_h)
    bh = _require_positive(bar_hours, "bar_hours")
    return rate * (bh / float(ih))


def _effective_fee_schedule_verified(
    config: "OracleMarkArbConfig",
    venues: Sequence[str],
) -> bool:
    """Derive fee_schedule_verified strictly from actual venue fee profiles used.

    Never blindly echoes `config.fee_schedule_verified=True` over unverified venue
    fee schedules (Finding M2).
    """
    venue_keys = sorted({str(v).strip().lower() for v in venues if str(v).strip()})
    if not venue_keys:
        venue_keys = [str(config.venue).strip().lower()]
    profiles = [get_venue_profile(v) for v in venue_keys]
    return bool(
        config.fee_schedule_verified
        and profiles
        and all(bool(p["fee_schedule_verified"]) for p in profiles)
    )


def get_venue_profile(venue: str) -> Dict[str, Any]:
    """Return venue fee & funding profile (conservative unverified fallback if unknown)."""
    key = str(venue).strip().lower()
    prof = VENUE_PROFILES.get(key)
    if prof is None:
        return {
            "venue": key or "unknown",
            "taker_bp": 6.0,
            "maker_bp": 2.5,
            "funding_interval_h": 8,
            "fee_schedule_verified": False,
        }
    return {
        "venue": key,
        "taker_bp": float(prof["taker_bp"]),
        "maker_bp": float(prof["maker_bp"]),
        "funding_interval_h": int(prof["funding_interval_h"]),
        "fee_schedule_verified": bool(prof["fee_schedule_verified"]),
    }


# ---------------------------------------------------------------------------
# Pure Deterministic PRNG (Zero `random` import, Cross-Platform Bit-Identical)
# ---------------------------------------------------------------------------
class _DeterministicStream:
    """Deterministic 64-bit SplitMix64 generator for reproducible offline synthetic tapes."""

    __slots__ = ("_state",)

    def __init__(self, seed: int) -> None:
        self._state = int(seed) & 0xFFFFFFFFFFFFFFFF

    def next_u64(self) -> int:
        self._state = (self._state + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
        z = self._state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
        return z ^ (z >> 31)

    def uniform(self, low: float = 0.0, high: float = 1.0) -> float:
        u = (self.next_u64() >> 11) * (1.0 / float(1 << 53))
        return low + (high - low) * u

    def gauss(self, mu: float = 0.0, sigma: float = 1.0) -> float:
        u1 = max(1e-12, self.uniform(0.0, 1.0))
        u2 = self.uniform(0.0, 1.0)
        z = math.sqrt(-2.0 * math.log(u1)) * math.cos(2.0 * math.pi * u2)
        return mu + sigma * z

    def shuffle_copy(self, seq: Sequence[Any]) -> List[Any]:
        out = list(seq)
        for i in range(len(out) - 1, 0, -1):
            j = self.next_u64() % (i + 1)
            out[i], out[j] = out[j], out[i]
        return out


# ---------------------------------------------------------------------------
# Data Contracts (Strictly Validated & JSON-Safe)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OracleMarkBar:
    """Single closed-bar perpetual + mark + external spot oracle/venue snapshot."""

    bar_open_ts_ms: int
    arrival_ts_ms: int
    symbol: str
    venue: str
    perp_open_px: float
    perp_high_px: float
    perp_low_px: float
    perp_close_px: float
    perp_bid_px: float
    perp_ask_px: float
    mark_px: float
    oracle_px: float
    spot_venues_px: Mapping[str, float]
    oracle_age_s: float
    funding_rate: float
    funding_interval_h: Optional[int] = None
    liquidation_vol_usd: float = 0.0
    total_vol_usd: float = 2_000_000.0
    available_depth_usd: float = 500_000.0
    bar_hours: float = 1.0

    def __post_init__(self) -> None:
        if self.funding_interval_h is None:
            resolved_ih = _resolve_canonical_funding_interval_h(self.venue)
        else:
            resolved_ih = _validate_funding_interval_h(self.funding_interval_h)
        object.__setattr__(self, "funding_interval_h", resolved_ih)

    @property
    def bar_close_ts_ms(self) -> int:
        if (
            isinstance(self.bar_open_ts_ms, bool)
            or not isinstance(self.bar_open_ts_ms, int)
            or not _is_finite_number(self.bar_hours)
            or float(self.bar_hours) <= 0.0
        ):
            return 0
        return int(self.bar_open_ts_ms) + int(round(float(self.bar_hours) * 3_600_000.0))

    @property
    def bar_avail_ts_ms(self) -> int:
        c_ts = self.bar_close_ts_ms
        if isinstance(self.arrival_ts_ms, bool) or not isinstance(self.arrival_ts_ms, int):
            return 0
        return max(c_ts, int(self.arrival_ts_ms))


def _coerce_bar(item: Union[OracleMarkBar, Mapping[str, Any]]) -> OracleMarkBar:
    if isinstance(item, OracleMarkBar):
        return item
    if isinstance(item, Mapping):
        raw_open = item.get("bar_open_ts_ms", item.get("event_ts_ms", 0))
        bar_h = float(item.get("bar_hours", 1.0)) if _is_finite_number(item.get("bar_hours", 1.0)) else 1.0
        default_arr = (int(raw_open) + int(round(bar_h * 3_600_000.0))) if isinstance(raw_open, int) and not isinstance(raw_open, bool) else 0
        raw_venues = item.get("spot_venues_px", {})
        if isinstance(raw_venues, Mapping):
            venues_map: Mapping[str, float] = {str(k): v for k, v in raw_venues.items()}
        elif isinstance(raw_venues, Sequence) and not isinstance(raw_venues, (str, bytes)):
            venues_map = {f"spot_{i}": v for i, v in enumerate(raw_venues)}
        else:
            venues_map = {}
        close_px = item.get("perp_close_px", item.get("perp_px", 0.0))
        venue_str = str(item.get("venue", "hyperliquid"))
        if "funding_interval_h" in item and item["funding_interval_h"] is not None:
            resolved_ih = _validate_funding_interval_h(item["funding_interval_h"])
        else:
            resolved_ih = _resolve_canonical_funding_interval_h(venue_str)
        return OracleMarkBar(
            bar_open_ts_ms=raw_open,
            arrival_ts_ms=item.get("arrival_ts_ms", default_arr),
            symbol=str(item.get("symbol", "ETH")),
            venue=venue_str,
            perp_open_px=item.get("perp_open_px", close_px),
            perp_high_px=item.get("perp_high_px", close_px),
            perp_low_px=item.get("perp_low_px", close_px),
            perp_close_px=close_px,
            perp_bid_px=item.get("perp_bid_px", close_px),
            perp_ask_px=item.get("perp_ask_px", close_px),
            mark_px=item.get("mark_px", close_px),
            oracle_px=item.get("oracle_px", 0.0),
            spot_venues_px=venues_map,
            oracle_age_s=item.get("oracle_age_s", 0.0),
            funding_rate=item.get("funding_rate", 0.0),
            funding_interval_h=resolved_ih,
            liquidation_vol_usd=item.get("liquidation_vol_usd", 0.0),
            total_vol_usd=item.get("total_vol_usd", 2_000_000.0),
            available_depth_usd=item.get("available_depth_usd", 500_000.0),
            bar_hours=item.get("bar_hours", 1.0),
        )
    raise TypeError(f"Expected OracleMarkBar or mapping, got {type(item).__name__}")


@dataclass(frozen=True)
class OracleMarkArbConfig:
    """Pre-registered configuration for Wave 14 Engine #1 (PAPER_SHADOW_ONLY)."""

    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    live: bool = False
    venue: str = "hyperliquid"
    fee_schedule_verified: bool = False

    # Oracle health / anti-manipulation thresholds
    max_oracle_age_s: float = 15.0
    max_spot_dispersion_bp: float = 40.0
    max_oracle_median_dev_bp: float = 25.0
    min_spot_venues: int = 3
    max_frozen_bars: int = 4
    frozen_perp_move_bp: float = 50.0
    max_bar_staleness_ms: int = 3_600_000

    # Causal basis & dislocation parameters
    ema_span: int = 16
    vol_lookback: int = 24
    min_warmup_bars: int = 6
    min_dislocation_std_bp: float = 8.0
    entry_z: float = 1.65
    exit_z: float = 0.35
    min_dislocation_bp: float = 30.0
    max_dislocation_bp: float = 300.0
    capture_fraction: float = 0.65
    min_net_edge_bp: float = 4.0
    expected_hold_bars: float = 3.0

    # HLP-style liquidation-backstop tiered passive ladder
    enable_backstop_ladder: bool = True
    enable_dislocation_sleeve: bool = True
    backstop_tiers_bp: Tuple[float, ...] = DEFAULT_BACKSTOP_TIERS_BP
    backstop_tier_shares: Tuple[float, ...] = DEFAULT_BACKSTOP_TIER_SHARES
    backstop_max_weight: float = 0.20
    dislocation_max_weight: float = 0.14
    max_inventory_weight: float = 0.25
    max_hold_bars: int = 6
    stop_loss_bp: float = 240.0
    take_profit_reversion_bp: float = 12.0
    inventory_skew_bp: float = 20.0
    static_quote_vol_pad_mult: float = 2.5

    # Execution realism (no mid fills; Hyperliquid defaults per GROUND_TRUTH §1.1)
    taker_fee_bp: float = 4.5
    maker_fee_bp: float = 1.5
    spot_hedge_ratio: float = 0.85       # 85% spot/index delta hedge; 15% realistic unhedged lag/adverse selection
    spot_hedge_cost_bp: float = 1.5      # One-way institutional spot maker/prime hedge cost (unverified schedule)
    spot_borrow_apr: float = 0.06        # Annualized short-spot borrow drag when long perp / short spot
    use_post_only_backstop: bool = True
    use_maker_tp_exit: bool = False      # Conservative default: taker unwind (4.5 bp HL taker + half-spread)
    base_slippage_bp: float = 1.5
    stop_slippage_bp: float = 6.0
    cost_mult: float = 1.0
    max_depth_participation: float = 0.25
    min_order_usd: float = MIN_ORDER_USD_DEFAULT
    tick_size: float = 0.01
    lot_size: float = 0.001

    # Almgren-Chriss capacity defaults (multi-major BTC/ETH/SOL perp liquidity pool across HL/Binance/Bybit/OKX)
    effective_adv_usd: float = 3_500_000_000.0
    asset_daily_vol: float = 0.042
    impact_y_temp: float = 0.50
    impact_y_perm: float = 0.20
    target_sharpe_breakeven: float = 1.0

    def __post_init__(self) -> None:
        assert_paper_shadow_only(
            live=self.live,
            execution_mode=self.execution_mode,
            live_capable=self.live_order_capable,
        )
        _require_positive(self.max_oracle_age_s, "max_oracle_age_s")
        _require_positive(self.max_spot_dispersion_bp, "max_spot_dispersion_bp")
        _require_positive(self.max_oracle_median_dev_bp, "max_oracle_median_dev_bp")
        if self.min_spot_venues < 1:
            raise ValueError("min_spot_venues must be >= 1")
        if self.ema_span < 2 or self.vol_lookback < 3:
            raise ValueError("ema_span >= 2 and vol_lookback >= 3 required")
        if self.min_warmup_bars < 2:
            raise ValueError("min_warmup_bars must be >= 2")
        _require_positive(self.entry_z, "entry_z")
        _require_non_negative(self.exit_z, "exit_z")
        if self.exit_z >= self.entry_z:
            raise ValueError("exit_z must be strictly less than entry_z")
        _require_positive(self.min_dislocation_bp, "min_dislocation_bp")
        _require_positive(self.max_dislocation_bp, "max_dislocation_bp")
        if self.min_dislocation_bp >= self.max_dislocation_bp:
            raise ValueError("min_dislocation_bp must be < max_dislocation_bp")
        if not (0.05 <= self.capture_fraction <= 1.0):
            raise ValueError("capture_fraction must lie in [0.05, 1.0]")
        _require_non_negative(self.min_net_edge_bp, "min_net_edge_bp")
        if len(self.backstop_tiers_bp) == 0 or len(self.backstop_tiers_bp) != len(self.backstop_tier_shares):
            raise ValueError("backstop_tiers_bp and backstop_tier_shares must have equal non-zero length")
        if any(t <= 0.0 or not math.isfinite(t) for t in self.backstop_tiers_bp):
            raise ValueError("all backstop_tiers_bp must be finite > 0")
        if any(s <= 0.0 or not math.isfinite(s) for s in self.backstop_tier_shares):
            raise ValueError("all backstop_tier_shares must be finite > 0")
        if abs(sum(self.backstop_tier_shares) - 1.0) > 1e-6:
            raise ValueError("backstop_tier_shares must sum to 1.0")
        if not (0.0 < self.max_inventory_weight <= 1.0):
            raise ValueError("max_inventory_weight must be in (0, 1]")
        if self.max_hold_bars < 1:
            raise ValueError("max_hold_bars must be >= 1")
        _require_positive(self.cost_mult, "cost_mult")
        _require_non_negative(self.taker_fee_bp, "taker_fee_bp")
        _require_non_negative(self.maker_fee_bp, "maker_fee_bp")
        if not (0.0 <= self.spot_hedge_ratio <= 1.0):
            raise ValueError("spot_hedge_ratio must lie in [0.0, 1.0]")
        _require_non_negative(self.spot_hedge_cost_bp, "spot_hedge_cost_bp")
        _require_non_negative(self.spot_borrow_apr, "spot_borrow_apr")
        _require_non_negative(self.base_slippage_bp, "base_slippage_bp")
        _require_positive(self.min_order_usd, "min_order_usd")
        _require_positive(self.tick_size, "tick_size")
        _require_positive(self.lot_size, "lot_size")
        _require_positive(self.effective_adv_usd, "effective_adv_usd")
        _require_non_negative(self.static_quote_vol_pad_mult, "static_quote_vol_pad_mult")


@dataclass(frozen=True)
class OracleHealthVerdict:
    """Fail-closed oracle health, staleness, and cross-spot dispersion verdict."""

    healthy: bool
    weight_cap: float
    flag: str
    reason_codes: Tuple[str, ...]
    oracle_px: float
    spot_median_px: float
    spot_dispersion_bp: float
    spot_mad_bp: float
    oracle_vs_median_bp: float
    oracle_age_s: float
    valid_venue_count: int
    total_venue_count: int

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "healthy": bool(self.healthy),
            "weight_cap": _clean_float(self.weight_cap, 6),
            "flag": self.flag,
            "reason_codes": list(self.reason_codes),
            "oracle_px": _clean_float(self.oracle_px, 6),
            "spot_median_px": _clean_float(self.spot_median_px, 6),
            "spot_dispersion_bp": _clean_float(self.spot_dispersion_bp, 4),
            "spot_mad_bp": _clean_float(self.spot_mad_bp, 4),
            "oracle_vs_median_bp": _clean_float(self.oracle_vs_median_bp, 4),
            "oracle_age_s": _clean_float(self.oracle_age_s, 4),
            "valid_venue_count": int(self.valid_venue_count),
            "total_venue_count": int(self.total_venue_count),
        }


@dataclass(frozen=True)
class DislocationSignal:
    """Strictly causal per-bar Mark-vs-Oracle basis dislocation signal."""

    bar_open_ts_ms: int
    bar_avail_ts_ms: int
    decision_ts_ms: int
    symbol: str
    venue: str
    state: str
    oracle_healthy: bool
    oracle_flag: str
    oracle_reason_codes: Tuple[str, ...]
    direction: int
    target_weight: float
    perp_mid_px: float
    mark_px: float
    oracle_px: float
    b_mark_bp: float
    b_exch_bp: float
    b_sweep_bp: float
    ema_basis_bp: float
    funding_implied_carry_bp: float
    dislocation_bp: float
    dislocation_std_bp: float
    dislocation_z: float
    expected_capture_bp: float
    rt_cost_bp: float
    net_edge_bp: float
    half_spread_bp: float
    fee_schedule_verified: bool = False
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bar_open_ts_ms": int(self.bar_open_ts_ms),
            "bar_avail_ts_ms": int(self.bar_avail_ts_ms),
            "decision_ts_ms": int(self.decision_ts_ms),
            "symbol": self.symbol,
            "venue": self.venue,
            "state": self.state,
            "oracle_healthy": bool(self.oracle_healthy),
            "oracle_flag": self.oracle_flag,
            "oracle_reason_codes": list(self.oracle_reason_codes),
            "direction": int(self.direction),
            "target_weight": _clean_float(self.target_weight, 6),
            "perp_mid_px": _clean_float(self.perp_mid_px, 6),
            "mark_px": _clean_float(self.mark_px, 6),
            "oracle_px": _clean_float(self.oracle_px, 6),
            "b_mark_bp": _clean_float(self.b_mark_bp, 4),
            "b_exch_bp": _clean_float(self.b_exch_bp, 4),
            "b_sweep_bp": _clean_float(self.b_sweep_bp, 4),
            "ema_basis_bp": _clean_float(self.ema_basis_bp, 4),
            "funding_implied_carry_bp": _clean_float(self.funding_implied_carry_bp, 4),
            "dislocation_bp": _clean_float(self.dislocation_bp, 4),
            "dislocation_std_bp": _clean_float(self.dislocation_std_bp, 4),
            "dislocation_z": _clean_float(self.dislocation_z, 4),
            "expected_capture_bp": _clean_float(self.expected_capture_bp, 4),
            "rt_cost_bp": _clean_float(self.rt_cost_bp, 4),
            "net_edge_bp": _clean_float(self.net_edge_bp, 4),
            "half_spread_bp": _clean_float(self.half_spread_bp, 4),
            "fee_schedule_verified": bool(self.fee_schedule_verified),
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


@dataclass(frozen=True)
class BackstopTierOrder:
    """Single passive post-only liquidation-backstop tier quote."""

    side: str               # "buy" (bid below oracle) or "sell" (ask above oracle)
    tier_index: int         # 0, 1, 2 for 30 / 60 / 120 bp
    offset_bp: float        # Distance from oracle in bps
    limit_px: float         # Tick-rounded post-only limit price (strictly behind touch)
    target_weight: float    # Unsigned portfolio weight allocated to this tier (>= 0)
    fill_prob_est: float    # Realistic partial-fill probability estimate in [0, 1]
    expected_net_edge_bp: float
    post_only: bool = True

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "side": self.side,
            "tier_index": int(self.tier_index),
            "offset_bp": _clean_float(self.offset_bp, 2),
            "limit_px": _clean_float(self.limit_px, 6),
            "target_weight": _clean_float(self.target_weight, 6),
            "fill_prob_est": _clean_float(self.fill_prob_est, 4),
            "expected_net_edge_bp": _clean_float(self.expected_net_edge_bp, 4),
            "post_only": bool(self.post_only),
        }


@dataclass(frozen=True)
class BackstopLadderQuote:
    """Complete HLP-style tiered passive liquidation-backstop quote ladder."""

    oracle_healthy: bool
    flag: str
    reason_codes: Tuple[str, ...]
    oracle_px: float
    perp_bid_px: float
    perp_ask_px: float
    bid_tiers: Tuple[BackstopTierOrder, ...]
    ask_tiers: Tuple[BackstopTierOrder, ...]
    total_bid_weight: float
    total_ask_weight: float
    remaining_long_headroom: float
    remaining_short_headroom: float
    time_stop_triggered: bool
    recommended_action: str
    inventory_skew_bp: float
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "oracle_healthy": bool(self.oracle_healthy),
            "flag": self.flag,
            "reason_codes": list(self.reason_codes),
            "oracle_px": _clean_float(self.oracle_px, 6),
            "perp_bid_px": _clean_float(self.perp_bid_px, 6),
            "perp_ask_px": _clean_float(self.perp_ask_px, 6),
            "bid_tiers": [t.to_dict() for t in self.bid_tiers],
            "ask_tiers": [t.to_dict() for t in self.ask_tiers],
            "total_bid_weight": _clean_float(self.total_bid_weight, 6),
            "total_ask_weight": _clean_float(self.total_ask_weight, 6),
            "remaining_long_headroom": _clean_float(self.remaining_long_headroom, 6),
            "remaining_short_headroom": _clean_float(self.remaining_short_headroom, 6),
            "time_stop_triggered": bool(self.time_stop_triggered),
            "recommended_action": self.recommended_action,
            "inventory_skew_bp": _clean_float(self.inventory_skew_bp, 4),
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


# ---------------------------------------------------------------------------
# 1. Fail-Closed Oracle Health & Anti-Manipulation Integrity Gate
# ---------------------------------------------------------------------------
def evaluate_oracle_health_causal(
    oracle_px: float,
    spot_venues_px: Union[Mapping[str, float], Sequence[float]],
    oracle_age_s: float,
    *,
    max_oracle_age_s: float = 15.0,
    max_spot_dispersion_bp: float = 40.0,
    max_oracle_median_dev_bp: float = 25.0,
    min_spot_venues: int = 3,
    oracle_unchanged_bars: int = 0,
    max_frozen_bars: int = 4,
    perp_move_bp: float = 0.0,
    frozen_perp_move_bp: float = 50.0,
) -> OracleHealthVerdict:
    """Strictly causal, fail-closed oracle staleness & cross-spot dispersion gate.

    Protects against Mango/XMR1-style oracle manipulation and stale-oracle freeze
    traps. Any missing, NaN/Inf, negative, stale, frozen, or dispersed spot feed
    forces `healthy = False`, `weight_cap = 0.0`, and `flag = "ORACLE_STALE_OR_DISPERSED"`.
    """
    reasons: List[str] = []

    oracle_valid = _is_finite_number(oracle_px) and float(oracle_px) > 0.0
    if not oracle_valid:
        reasons.append("INVALID_ORACLE_PRICE")

    age_valid = _is_finite_number(oracle_age_s) and float(oracle_age_s) >= 0.0
    if not age_valid:
        reasons.append("INVALID_ORACLE_AGE")

    # Extract spot venue quotes without mutating caller container
    raw_quotes: List[Any]
    if isinstance(spot_venues_px, Mapping):
        raw_quotes = list(spot_venues_px.values())
    elif isinstance(spot_venues_px, Sequence) and not isinstance(spot_venues_px, (str, bytes)):
        raw_quotes = list(spot_venues_px)
    else:
        raw_quotes = []
        reasons.append("INVALID_SPOT_VENUES_TYPE")

    total_venues = len(raw_quotes)
    valid_spots: List[float] = []
    invalid_spot_found = False
    for q in raw_quotes:
        if _is_finite_number(q) and float(q) > 0.0:
            valid_spots.append(float(q))
        else:
            invalid_spot_found = True

    if invalid_spot_found:
        reasons.append("INVALID_SPOT_VENUE_PRICE")

    if len(valid_spots) < max(1, int(min_spot_venues)):
        reasons.append("INSUFFICIENT_SPOT_VENUES")

    if age_valid and float(oracle_age_s) > float(max_oracle_age_s):
        reasons.append("ORACLE_STALE_AGE")

    spot_median = 0.0
    spot_disp_bp = 0.0
    spot_mad_bp = 0.0
    oracle_med_dev_bp = 0.0

    if valid_spots:
        spot_median = float(statistics.median(valid_spots))
        if spot_median > 0.0:
            spot_disp_bp = ((max(valid_spots) - min(valid_spots)) / spot_median) * BP_PER_UNIT
            spot_mad_bp = (max(abs(p - spot_median) for p in valid_spots) / spot_median) * BP_PER_UNIT
            if spot_disp_bp > float(max_spot_dispersion_bp):
                reasons.append("SPOT_DISPERSION_EXCEEDED")
            if oracle_valid:
                oracle_med_dev_bp = (abs(float(oracle_px) - spot_median) / spot_median) * BP_PER_UNIT
                if oracle_med_dev_bp > float(max_oracle_median_dev_bp):
                    reasons.append("ORACLE_MEDIAN_DIVERGENCE")

    # Stale/frozen-oracle trap: oracle flat across several bars while perp moves violently
    if (
        isinstance(oracle_unchanged_bars, int)
        and not isinstance(oracle_unchanged_bars, bool)
        and oracle_unchanged_bars > int(max_frozen_bars)
        and _is_finite_number(perp_move_bp)
        and abs(float(perp_move_bp)) >= float(frozen_perp_move_bp)
    ):
        reasons.append("ORACLE_FROZEN_TRAP")

    healthy = len(reasons) == 0
    return OracleHealthVerdict(
        healthy=healthy,
        weight_cap=1.0 if healthy else 0.0,
        flag=FLAG_OK if healthy else FLAG_ORACLE_STALE_OR_DISPERSED,
        reason_codes=tuple(reasons),
        oracle_px=float(oracle_px) if oracle_valid else 0.0,
        spot_median_px=spot_median,
        spot_dispersion_bp=spot_disp_bp,
        spot_mad_bp=spot_mad_bp,
        oracle_vs_median_bp=oracle_med_dev_bp,
        oracle_age_s=float(oracle_age_s) if age_valid else 0.0,
        valid_venue_count=len(valid_spots),
        total_venue_count=total_venues,
    )


# ---------------------------------------------------------------------------
# 2. Strictly Causal Mark-vs-Oracle Dislocation Reversion Scorer
# ---------------------------------------------------------------------------
def _validate_bar_timestamps_and_prices(
    bar: OracleMarkBar,
    decision_ts_ms: int,
    prev_open_ts_ms: Optional[int],
    max_bar_staleness_ms: int,
) -> Optional[str]:
    """Fail closed on invalid/non-monotonic/unarrived timestamps or corrupt market prices."""
    if (
        isinstance(bar.bar_open_ts_ms, bool)
        or not isinstance(bar.bar_open_ts_ms, int)
        or isinstance(bar.arrival_ts_ms, bool)
        or not isinstance(bar.arrival_ts_ms, int)
        or bar.bar_open_ts_ms <= 0
        or bar.arrival_ts_ms <= 0
        or not _is_finite_number(bar.bar_hours)
        or float(bar.bar_hours) <= 0.0
    ):
        return FLAG_UNKNOWN_TIMESTAMP

    bar_close_ts = bar.bar_close_ts_ms
    if bar.arrival_ts_ms < bar.bar_open_ts_ms:
        return FLAG_UNKNOWN_TIMESTAMP
    if prev_open_ts_ms is not None and bar.bar_open_ts_ms <= prev_open_ts_ms:
        return FLAG_UNKNOWN_TIMESTAMP
    if bar.bar_avail_ts_ms > decision_ts_ms:
        return "REJECT_UNARRIVED"
    if (decision_ts_ms - bar_close_ts) > max_bar_staleness_ms:
        return "REJECT_STALE_BAR"

    strict_pos = (
        bar.perp_open_px,
        bar.perp_high_px,
        bar.perp_low_px,
        bar.perp_close_px,
        bar.perp_bid_px,
        bar.perp_ask_px,
        bar.mark_px,
        bar.oracle_px,
    )
    if any((not _is_finite_number(v)) or float(v) <= 0.0 for v in strict_pos):
        return FLAG_INVALID_MARKET_DATA

    if (
        bar.perp_bid_px >= bar.perp_ask_px
        or bar.perp_high_px < bar.perp_low_px
        or bar.perp_high_px < max(bar.perp_open_px, bar.perp_close_px) - 1e-9
        or bar.perp_low_px > min(bar.perp_open_px, bar.perp_close_px) + 1e-9
    ):
        return FLAG_INVALID_MARKET_DATA

    non_neg = (bar.liquidation_vol_usd, bar.total_vol_usd, bar.available_depth_usd)
    if any((not _is_finite_number(v)) or float(v) < 0.0 for v in non_neg):
        return FLAG_INVALID_MARKET_DATA

    if (
        not _is_finite_number(bar.funding_rate)
        or isinstance(bar.funding_interval_h, bool)
        or not isinstance(bar.funding_interval_h, int)
        or bar.funding_interval_h not in VALID_FUNDING_INTERVALS_H
    ):
        return FLAG_INVALID_MARKET_DATA

    return None


def score_mark_oracle_dislocation_causal(
    bars: Sequence[Union[OracleMarkBar, Mapping[str, Any]]],
    cfg: Optional[OracleMarkArbConfig] = None,
    *,
    decision_ts_series: Optional[Sequence[int]] = None,
    live: bool = False,
) -> List[DislocationSignal]:
    """Score strictly causal Mark-vs-Oracle basis dislocation & reversion targets.

    Processes `bars` in a single chronological pass where output `t` depends
    EXCLUSIVELY on bars `<= t`. Mutating or shuffling any bar strictly after `t`
    leaves every signal at `<= t` bit-for-bit identical.
    """
    assert_paper_shadow_only(live=live)
    config = cfg or OracleMarkArbConfig()

    if decision_ts_series is not None and len(decision_ts_series) != len(bars):
        raise ValueError("decision_ts_series length must match bars length")

    alpha = 2.0 / (float(config.ema_span) + 1.0)
    ema_basis_bp: Optional[float] = None
    disloc_hist: List[float] = []
    prev_open_ts: Optional[int] = None
    prev_oracle_px: Optional[float] = None
    prev_perp_mid: Optional[float] = None
    oracle_unchanged_bars: int = 0

    signals: List[DislocationSignal] = []

    for idx, raw_bar in enumerate(bars):
        bar = _coerce_bar(raw_bar)
        if decision_ts_series is not None:
            dec_ts = int(decision_ts_series[idx])
        else:
            dec_ts = bar.bar_avail_ts_ms if bar.bar_avail_ts_ms > 0 else 0

        v_prof = get_venue_profile(bar.venue)
        fee_verified = bool(config.fee_schedule_verified and v_prof["fee_schedule_verified"])

        # Step 1: Fail-closed timestamp & market price validation
        val_err = _validate_bar_timestamps_and_prices(
            bar,
            dec_ts,
            prev_open_ts,
            config.max_bar_staleness_ms,
        )
        if val_err is not None:
            # Always check oracle health too so stale/dispersed flag is surfaced if relevant
            oracle_flag = FLAG_UNKNOWN_TIMESTAMP if val_err == FLAG_UNKNOWN_TIMESTAMP else FLAG_INVALID_MARKET_DATA
            ev_open = int(bar.bar_open_ts_ms) if isinstance(bar.bar_open_ts_ms, int) and not isinstance(bar.bar_open_ts_ms, bool) else 0
            signals.append(
                DislocationSignal(
                    bar_open_ts_ms=ev_open,
                    bar_avail_ts_ms=bar.bar_avail_ts_ms,
                    decision_ts_ms=dec_ts,
                    symbol=bar.symbol,
                    venue=bar.venue,
                    state=val_err,
                    oracle_healthy=False,
                    oracle_flag=oracle_flag,
                    oracle_reason_codes=(val_err,),
                    direction=0,
                    target_weight=0.0,
                    perp_mid_px=0.0,
                    mark_px=0.0,
                    oracle_px=0.0,
                    b_mark_bp=0.0,
                    b_exch_bp=0.0,
                    b_sweep_bp=0.0,
                    ema_basis_bp=0.0 if ema_basis_bp is None else ema_basis_bp,
                    funding_implied_carry_bp=0.0,
                    dislocation_bp=0.0,
                    dislocation_std_bp=config.min_dislocation_std_bp,
                    dislocation_z=0.0,
                    expected_capture_bp=0.0,
                    rt_cost_bp=0.0,
                    net_edge_bp=0.0,
                    half_spread_bp=0.0,
                    fee_schedule_verified=fee_verified,
                )
            )
            continue

        # Track oracle freeze counter & causal perp move
        perp_mid = 0.5 * (bar.perp_bid_px + bar.perp_ask_px)
        perp_move_bp = (
            ((perp_mid - prev_perp_mid) / prev_perp_mid) * BP_PER_UNIT
            if prev_perp_mid is not None and prev_perp_mid > 0.0
            else 0.0
        )
        if prev_oracle_px is not None and abs(bar.oracle_px - prev_oracle_px) <= 1e-12 * max(prev_oracle_px, 1.0):
            oracle_unchanged_bars += 1
        else:
            oracle_unchanged_bars = 0

        # Step 2: Fail-closed Oracle Health & Manipulation Gate
        health = evaluate_oracle_health_causal(
            oracle_px=bar.oracle_px,
            spot_venues_px=bar.spot_venues_px,
            oracle_age_s=bar.oracle_age_s,
            max_oracle_age_s=config.max_oracle_age_s,
            max_spot_dispersion_bp=config.max_spot_dispersion_bp,
            max_oracle_median_dev_bp=config.max_oracle_median_dev_bp,
            min_spot_venues=config.min_spot_venues,
            oracle_unchanged_bars=oracle_unchanged_bars,
            max_frozen_bars=config.max_frozen_bars,
            perp_move_bp=perp_move_bp,
            frozen_perp_move_bp=config.frozen_perp_move_bp,
        )

        half_spread_bp = ((bar.perp_ask_px - bar.perp_bid_px) / (bar.perp_ask_px + bar.perp_bid_px)) * BP_PER_UNIT
        b_mark_bp = ((perp_mid - bar.oracle_px) / bar.oracle_px) * BP_PER_UNIT
        b_exch_bp = ((bar.mark_px - bar.oracle_px) / bar.oracle_px) * BP_PER_UNIT
        b_sweep_bp = ((perp_mid - bar.mark_px) / bar.mark_px) * BP_PER_UNIT
        fund_bar = funding_rate_per_bar(bar.funding_rate, bar.funding_interval_h, bar.bar_hours)
        funding_implied_carry_bp = fund_bar * config.expected_hold_bars * BP_PER_UNIT

        if not health.healthy:
            # Fail closed: do NOT pollute EMA/vol state with manipulated/stale oracle bar!
            prev_open_ts = bar.bar_open_ts_ms
            prev_perp_mid = perp_mid
            prev_oracle_px = bar.oracle_px
            signals.append(
                DislocationSignal(
                    bar_open_ts_ms=bar.bar_open_ts_ms,
                    bar_avail_ts_ms=bar.bar_avail_ts_ms,
                    decision_ts_ms=dec_ts,
                    symbol=bar.symbol,
                    venue=bar.venue,
                    state=FLAG_ORACLE_STALE_OR_DISPERSED,
                    oracle_healthy=False,
                    oracle_flag=health.flag,
                    oracle_reason_codes=health.reason_codes,
                    direction=0,
                    target_weight=0.0,
                    perp_mid_px=perp_mid,
                    mark_px=bar.mark_px,
                    oracle_px=bar.oracle_px,
                    b_mark_bp=b_mark_bp,
                    b_exch_bp=b_exch_bp,
                    b_sweep_bp=b_sweep_bp,
                    ema_basis_bp=0.0 if ema_basis_bp is None else ema_basis_bp,
                    funding_implied_carry_bp=funding_implied_carry_bp,
                    dislocation_bp=0.0,
                    dislocation_std_bp=config.min_dislocation_std_bp,
                    dislocation_z=0.0,
                    expected_capture_bp=0.0,
                    rt_cost_bp=0.0,
                    net_edge_bp=0.0,
                    half_spread_bp=half_spread_bp,
                    fee_schedule_verified=fee_verified,
                )
            )
            continue

        # Step 3: Strictly causal EMA structural basis & transient dislocation
        if ema_basis_bp is None:
            ema_basis_bp = b_mark_bp
        else:
            ema_basis_bp = alpha * b_mark_bp + (1.0 - alpha) * ema_basis_bp

        dislocation_bp = b_mark_bp - ema_basis_bp

        # Lagged volatility denominator from prior healthy bars <= t-1
        if len(disloc_hist) >= 2:
            m_d = sum(disloc_hist) / len(disloc_hist)
            var_d = sum((x - m_d) ** 2 for x in disloc_hist) / (len(disloc_hist) - 1)
            disloc_std_bp = max(math.sqrt(max(var_d, 0.0)), config.min_dislocation_std_bp)
        else:
            disloc_std_bp = config.min_dislocation_std_bp

        disloc_z = dislocation_bp / disloc_std_bp

        # Step 4: Execution-realistic round-trip cost & edge gating (no mid fills)
        taker_bp = config.taker_fee_bp if bar.venue.strip().lower() == config.venue.strip().lower() else float(v_prof["taker_bp"])
        # Adverse candidate direction: fade dislocation (-sign(d))
        cand_dir = 1 if dislocation_bp < 0.0 else (-1 if dislocation_bp > 0.0 else 0)
        # Funding drag + spot short-borrow drag against our intended direction over expected hold horizon
        expected_funding_drag_bp = max(0.0, float(cand_dir) * funding_implied_carry_bp)
        expected_borrow_bp = (
            config.spot_hedge_ratio
            * (config.spot_borrow_apr / HOURS_PER_YEAR)
            * bar.bar_hours
            * config.expected_hold_bars
            * BP_PER_UNIT
            if cand_dir > 0
            else 0.0
        )
        dynamic_slip_bp = config.base_slippage_bp * (1.0 + min(2.0, abs(dislocation_bp) / 150.0))
        hedge_rt_bp = 2.0 * config.spot_hedge_ratio * config.spot_hedge_cost_bp
        rt_cost_bp = (
            2.0 * (half_spread_bp + taker_bp + dynamic_slip_bp)
            + hedge_rt_bp
            + expected_funding_drag_bp
            + expected_borrow_bp
        )

        expected_capture_bp = config.capture_fraction * abs(dislocation_bp)
        net_edge_bp = expected_capture_bp - (config.cost_mult * rt_cost_bp)

        warmup_done = len(disloc_hist) >= config.min_warmup_bars
        state = "NEUTRAL"
        direction = 0
        target_weight = 0.0

        if not warmup_done:
            state = "WARMUP"
        elif abs(dislocation_bp) > config.max_dislocation_bp:
            # Extreme dislocation (> 300 bp) without spot confirmation => guard against hidden depeg/halt
            state = "EXTREME_DISLOCATION_VETO"
        elif (
            cand_dir != 0
            and abs(disloc_z) >= config.entry_z
            and abs(dislocation_bp) >= config.min_dislocation_bp
            and net_edge_bp >= config.min_net_edge_bp
        ):
            direction = cand_dir
            # Smooth bounded sizing proportional to risk-adjusted net edge
            z_scale = min(1.0, max(0.25, (abs(disloc_z) - config.exit_z) / 2.5))
            edge_scale = min(1.0, max(0.25, net_edge_bp / 40.0))
            raw_w = config.dislocation_max_weight * math.sqrt(z_scale * edge_scale)
            target_weight = float(direction) * min(config.dislocation_max_weight, raw_w)
            state = "DISLOCATION_LONG" if direction > 0 else "DISLOCATION_SHORT"
        else:
            state = "BELOW_COST_HURDLE" if abs(dislocation_bp) >= config.min_dislocation_bp else "NEUTRAL"

        signals.append(
            DislocationSignal(
                bar_open_ts_ms=bar.bar_open_ts_ms,
                bar_avail_ts_ms=bar.bar_avail_ts_ms,
                decision_ts_ms=dec_ts,
                symbol=bar.symbol,
                venue=bar.venue,
                state=state,
                oracle_healthy=True,
                oracle_flag=FLAG_OK,
                oracle_reason_codes=(),
                direction=direction,
                target_weight=target_weight,
                perp_mid_px=perp_mid,
                mark_px=bar.mark_px,
                oracle_px=bar.oracle_px,
                b_mark_bp=b_mark_bp,
                b_exch_bp=b_exch_bp,
                b_sweep_bp=b_sweep_bp,
                ema_basis_bp=ema_basis_bp,
                funding_implied_carry_bp=funding_implied_carry_bp,
                dislocation_bp=dislocation_bp,
                dislocation_std_bp=disloc_std_bp,
                dislocation_z=disloc_z,
                expected_capture_bp=expected_capture_bp,
                rt_cost_bp=rt_cost_bp,
                net_edge_bp=net_edge_bp,
                half_spread_bp=half_spread_bp,
                fee_schedule_verified=fee_verified,
            )
        )

        # Append strictly AFTER scoring bar `t` so buffer holds only `< t` for next bar
        disloc_hist.append(dislocation_bp)
        if len(disloc_hist) > config.vol_lookback:
            disloc_hist.pop(0)
        prev_open_ts = bar.bar_open_ts_ms
        prev_perp_mid = perp_mid
        prev_oracle_px = bar.oracle_px

    return signals


# ---------------------------------------------------------------------------
# 3. HLP-Style Tiered Liquidation-Backstop Passive Limit Quote Engine
# ---------------------------------------------------------------------------
def score_backstop_liquidation_bid_causal(
    oracle_px: float,
    perp_bid_px: float,
    perp_ask_px: float,
    spot_venues_px: Union[Mapping[str, float], Sequence[float]],
    oracle_age_s: float,
    *,
    mark_px: Optional[float] = None,
    ema_basis_bp: float = 0.0,
    current_inventory_weight: float = 0.0,
    inventory_age_bars: int = 0,
    recent_vol_bp: float = 45.0,
    liquidation_intensity: float = 0.0,
    available_depth_usd: float = 500_000.0,
    equity_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    cfg: Optional[OracleMarkArbConfig] = None,
    oracle_unchanged_bars: int = 0,
    perp_move_bp: float = 0.0,
    live: bool = False,
) -> BackstopLadderQuote:
    """Build strictly causal HLP-style tiered passive liquidation-backstop limit ladder.

    Posts passive post-only bids and asks at 30 bp / 60 bp / 120 bp away from
    `P_oracle` (strictly behind touch after tick rounding), with realistic
    partial-fill probabilities, hard inventory caps, inventory skew, and
    time-stop exit signaling.

    Fail-closed on stale/dispersed oracle (`ORACLE_STALE_OR_DISPERSED`) or
    corrupt/crossed market prices (`0.0` weight, empty ladder).
    """
    assert_paper_shadow_only(live=live)
    config = cfg or OracleMarkArbConfig()

    # Validate prices & numerical inputs fail-closed
    prices_ok = (
        _is_finite_number(oracle_px) and float(oracle_px) > 0.0
        and _is_finite_number(perp_bid_px) and float(perp_bid_px) > 0.0
        and _is_finite_number(perp_ask_px) and float(perp_ask_px) > 0.0
        and float(perp_bid_px) < float(perp_ask_px)
        and _is_finite_number(current_inventory_weight)
        and _is_finite_number(available_depth_usd) and float(available_depth_usd) >= 0.0
        and _is_finite_number(equity_usd) and float(equity_usd) > 0.0
    )
    if mark_px is not None and (not _is_finite_number(mark_px) or float(mark_px) <= 0.0):
        prices_ok = False

    health = evaluate_oracle_health_causal(
        oracle_px=oracle_px,
        spot_venues_px=spot_venues_px,
        oracle_age_s=oracle_age_s,
        max_oracle_age_s=config.max_oracle_age_s,
        max_spot_dispersion_bp=config.max_spot_dispersion_bp,
        max_oracle_median_dev_bp=config.max_oracle_median_dev_bp,
        min_spot_venues=config.min_spot_venues,
        oracle_unchanged_bars=oracle_unchanged_bars,
        max_frozen_bars=config.max_frozen_bars,
        perp_move_bp=perp_move_bp,
        frozen_perp_move_bp=config.frozen_perp_move_bp,
    )

    inv_w = float(current_inventory_weight) if _is_finite_number(current_inventory_weight) else 0.0
    time_stop = abs(inv_w) > 1e-12 and int(inventory_age_bars) >= config.max_hold_bars

    if (not prices_ok) or (not health.healthy):
        fail_flag = FLAG_ORACLE_STALE_OR_DISPERSED if not health.healthy else FLAG_INVALID_MARKET_DATA
        reasons = health.reason_codes if not health.healthy else (FLAG_INVALID_MARKET_DATA,)
        return BackstopLadderQuote(
            oracle_healthy=False,
            flag=fail_flag,
            reason_codes=reasons,
            oracle_px=float(oracle_px) if _is_finite_number(oracle_px) and float(oracle_px) > 0 else 0.0,
            perp_bid_px=float(perp_bid_px) if _is_finite_number(perp_bid_px) and float(perp_bid_px) > 0 else 0.0,
            perp_ask_px=float(perp_ask_px) if _is_finite_number(perp_ask_px) and float(perp_ask_px) > 0 else 0.0,
            bid_tiers=(),
            ask_tiers=(),
            total_bid_weight=0.0,
            total_ask_weight=0.0,
            remaining_long_headroom=0.0,
            remaining_short_headroom=0.0,
            time_stop_triggered=time_stop,
            recommended_action="PULL_QUOTES_REDUCE_ONLY" if abs(inv_w) > 1e-12 else "PULL_QUOTES_FLAT",
            inventory_skew_bp=0.0,
        )

    # Time-stop forces immediate exit rather than quoting new risk
    if time_stop:
        return BackstopLadderQuote(
            oracle_healthy=True,
            flag=FLAG_OK,
            reason_codes=("TIME_STOP_EXIT",),
            oracle_px=float(oracle_px),
            perp_bid_px=float(perp_bid_px),
            perp_ask_px=float(perp_ask_px),
            bid_tiers=(),
            ask_tiers=(),
            total_bid_weight=0.0,
            total_ask_weight=0.0,
            remaining_long_headroom=0.0,
            remaining_short_headroom=0.0,
            time_stop_triggered=True,
            recommended_action="TIME_STOP_FLATTEN",
            inventory_skew_bp=0.0,
        )

    # Hard inventory headroom bounds
    max_inv = min(config.backstop_max_weight, config.max_inventory_weight)
    long_headroom = max(0.0, max_inv - max(inv_w, 0.0))
    short_headroom = max(0.0, max_inv - max(-inv_w, 0.0))

    # Inventory-dependent quote skew (in bp): if long, shift quotes downward to discourage
    # more buying and accelerate passive unwind; if short, shift upward.
    inv_ratio = max(-1.0, min(1.0, inv_w / max(max_inv, 1e-9)))
    skew_bp = inv_ratio * config.inventory_skew_bp

    # Anchor quote center on live oracle (+ tightly clamped slow structural carry <= 10 bp)
    carry_anchor_bp = max(-10.0, min(10.0, float(ema_basis_bp) if _is_finite_number(ema_basis_bp) else 0.0))
    anchor_px = float(oracle_px) * (1.0 + carry_anchor_bp / BP_PER_UNIT)

    vol_bp = max(15.0, float(recent_vol_bp) if _is_finite_number(recent_vol_bp) else 45.0)
    liq_boost = min(2.0, max(0.0, float(liquidation_intensity) if _is_finite_number(liquidation_intensity) else 0.0))

    # Expected cost of passive maker entry + passive/taker exit + delta-hedge spot leg
    entry_fee_bp = config.maker_fee_bp if config.use_post_only_backstop else config.taker_fee_bp
    exit_fee_bp = config.maker_fee_bp if config.use_maker_tp_exit else config.taker_fee_bp
    exit_half_spread_bp = 0.0 if config.use_maker_tp_exit else (
        ((float(perp_ask_px) - float(perp_bid_px)) / (float(perp_ask_px) + float(perp_bid_px))) * BP_PER_UNIT
    )
    hedge_rt_bp = 2.0 * config.spot_hedge_ratio * config.spot_hedge_cost_bp
    roundtrip_backstop_cost_bp = config.cost_mult * (
        entry_fee_bp + exit_fee_bp + exit_half_spread_bp + config.base_slippage_bp + hedge_rt_bp
    )

    bid_tiers: List[BackstopTierOrder] = []
    ask_tiers: List[BackstopTierOrder] = []
    max_depth_w = (config.max_depth_participation * float(available_depth_usd)) / max(float(equity_usd), 1.0)

    for tier_idx, (base_offset_bp, share) in enumerate(zip(config.backstop_tiers_bp, config.backstop_tier_shares)):
        # Bid tier (long backstop below oracle; widened when already long)
        bid_offset_bp = max(base_offset_bp, base_offset_bp + max(0.0, skew_bp))
        bid_net_edge = (config.capture_fraction * bid_offset_bp) - roundtrip_backstop_cost_bp
        if long_headroom > 1e-9 and bid_net_edge >= config.min_net_edge_bp:
            raw_bid_px = anchor_px * (1.0 - bid_offset_bp / BP_PER_UNIT)
            if raw_bid_px > config.tick_size:
                # Post-only strictly below perp_bid_px (never crosses touch!)
                lim_bid_px = round_passive_limit_tick(raw_bid_px, config.tick_size, "buy", float(perp_bid_px))
                tier_w = min(long_headroom * share, max_depth_w * share)
                if tier_w * float(equity_usd) >= config.min_order_usd:
                    # Realistic monotonic fill probability decaying exponentially with offset/vol
                    z_reach = bid_offset_bp / max(vol_bp * (1.0 + 0.65 * liq_boost), 1.0)
                    fill_p = min(0.85, max(0.02, math.exp(-0.85 * z_reach) * (0.45 + 0.25 * liq_boost)))
                    bid_tiers.append(
                        BackstopTierOrder(
                            side="buy",
                            tier_index=tier_idx,
                            offset_bp=bid_offset_bp,
                            limit_px=lim_bid_px,
                            target_weight=tier_w,
                            fill_prob_est=fill_p,
                            expected_net_edge_bp=bid_net_edge,
                            post_only=True,
                        )
                    )

        # Ask tier (short backstop above oracle; widened when already short)
        ask_offset_bp = max(base_offset_bp, base_offset_bp + max(0.0, -skew_bp))
        ask_net_edge = (config.capture_fraction * ask_offset_bp) - roundtrip_backstop_cost_bp
        if short_headroom > 1e-9 and ask_net_edge >= config.min_net_edge_bp:
            raw_ask_px = anchor_px * (1.0 + ask_offset_bp / BP_PER_UNIT)
            lim_ask_px = round_passive_limit_tick(raw_ask_px, config.tick_size, "sell", float(perp_ask_px))
            tier_w = min(short_headroom * share, max_depth_w * share)
            if tier_w * float(equity_usd) >= config.min_order_usd:
                z_reach = ask_offset_bp / max(vol_bp * (1.0 + 0.65 * liq_boost), 1.0)
                fill_p = min(0.85, max(0.02, math.exp(-0.85 * z_reach) * (0.45 + 0.25 * liq_boost)))
                ask_tiers.append(
                    BackstopTierOrder(
                        side="sell",
                        tier_index=tier_idx,
                        offset_bp=ask_offset_bp,
                        limit_px=lim_ask_px,
                        target_weight=tier_w,
                        fill_prob_est=fill_p,
                        expected_net_edge_bp=ask_net_edge,
                        post_only=True,
                    )
                )

    tot_bid = sum(t.target_weight for t in bid_tiers)
    tot_ask = sum(t.target_weight for t in ask_tiers)
    action = "QUOTE_TWO_SIDED" if (bid_tiers and ask_tiers) else (
        "QUOTE_BID_ONLY" if bid_tiers else ("QUOTE_ASK_ONLY" if ask_tiers else "STANDBY_COST_GATED")
    )

    return BackstopLadderQuote(
        oracle_healthy=True,
        flag=FLAG_OK,
        reason_codes=(),
        oracle_px=float(oracle_px),
        perp_bid_px=float(perp_bid_px),
        perp_ask_px=float(perp_ask_px),
        bid_tiers=tuple(bid_tiers),
        ask_tiers=tuple(ask_tiers),
        total_bid_weight=tot_bid,
        total_ask_weight=tot_ask,
        remaining_long_headroom=long_headroom,
        remaining_short_headroom=short_headroom,
        time_stop_triggered=False,
        recommended_action=action,
        inventory_skew_bp=skew_bp,
    )


# ---------------------------------------------------------------------------
# 4. Institutional Statistics (PSR, DSR N=320 / SR_SD=0.91, Tail Risk, Capacity, PBO)
# ---------------------------------------------------------------------------
def compute_return_diagnostics(
    returns: Sequence[float],
    *,
    periods_per_year: float = HOURS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Compute Sharpe, Sortino, Calmar, MaxDD, VaR/CVaR, PF, PSR & Bailey-LdP DSR."""
    n = len(returns)
    if n < 2:
        return {
            "n_bars": n,
            "cumulative_return": 0.0,
            "annualized_return": 0.0,
            "annualized_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "max_drawdown": 0.0,
            "profit_factor": 0.0,
            "win_rate": 0.0,
            "var_95": 0.0,
            "cvar_95": 0.0,
            "cvar_99": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "psr": 0.5,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
            "n_trials": int(n_trials),
            "firm_sr_sd": _clean_float(firm_sr_sd, 4),
        }

    mu = math.fsum(returns) / n
    var = math.fsum((r - mu) ** 2 for r in returns) / (n - 1)
    sd = math.sqrt(max(var, 0.0))
    down_sd = math.sqrt(math.fsum(min(0.0, r) ** 2 for r in returns) / n)

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in returns:
        eq *= max(1e-9, 1.0 + r)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0.0 else 0.0
        if dd > max_dd:
            max_dd = dd

    cum_ret = eq - 1.0
    years = n / float(periods_per_year)
    ann_ret = (eq ** (1.0 / years)) - 1.0 if (eq > 0.0 and years > 1e-9) else -1.0
    ann_vol = sd * math.sqrt(periods_per_year)
    sr_bar = mu / sd if sd > 1e-12 else 0.0
    sharpe = sr_bar * math.sqrt(periods_per_year)
    sortino = (mu / down_sd) * math.sqrt(periods_per_year) if down_sd > 1e-12 else 0.0
    calmar = (ann_ret / max_dd) if max_dd > 1e-9 else (min(100.0, ann_ret * 100.0) if ann_ret > 0.0 else 0.0)

    gains = math.fsum(r for r in returns if r > 0.0)
    losses = math.fsum(-r for r in returns if r < 0.0)
    profit_factor = min(100.0, gains / losses) if losses > 1e-12 else (100.0 if gains > 1e-12 else 0.0)
    active_bars = sum(1 for r in returns if abs(r) > 1e-12)
    win_bars = sum(1 for r in returns if r > 1e-12)
    win_rate = (win_bars / active_bars) if active_bars > 0 else 0.0

    # Higher moments (Pearson kurtosis for PSR/DSR denominator)
    if sd > 1e-12 and n >= 4:
        m2 = math.fsum((r - mu) ** 2 for r in returns) / n
        m3 = math.fsum((r - mu) ** 3 for r in returns) / n
        m4 = math.fsum((r - mu) ** 4 for r in returns) / n
        skew = m3 / (m2 ** 1.5) if m2 > 1e-24 else 0.0
        pearson_kurt = m4 / (m2 ** 2) if m2 > 1e-24 else 3.0
    else:
        skew = 0.0
        pearson_kurt = 3.0

    # Historical VaR / CVaR (losses positive)
    sorted_losses = sorted(-r for r in returns)
    def _var_cvar(alpha_conf: float) -> Tuple[float, float]:
        idx = min(n - 1, max(0, int(math.ceil(alpha_conf * n)) - 1))
        var_v = max(0.0, sorted_losses[idx])
        tail = sorted_losses[idx:]
        cvar_v = max(var_v, math.fsum(tail) / len(tail)) if tail else var_v
        return var_v, cvar_v

    var_95, cvar_95 = _var_cvar(0.95)
    var_99, cvar_99 = _var_cvar(0.99)
    cvar_99 = max(cvar_99, cvar_95, var_99)

    # Bailey & Lopez de Prado (2014) PSR & DSR
    t_eff = max(int(n_trials), 1)
    if t_eff <= 1 or firm_sr_sd <= 0.0:
        sr_star_ann = 0.0
    else:
        p1 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / t_eff))
        p2 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / (t_eff * math.e)))
        z1 = _STD_NORM.inv_cdf(p1)
        z2 = _STD_NORM.inv_cdf(p2)
        sr_star_ann = float(firm_sr_sd) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)

    sr_star_bar = sr_star_ann / math.sqrt(periods_per_year)
    denom_sq = max(1e-9, 1.0 - skew * sr_bar + ((pearson_kurt - 1.0) / 4.0) * (sr_bar * sr_bar))
    sr_se = math.sqrt(denom_sq / max(n - 1, 1))
    psr = _STD_NORM.cdf(sr_bar / sr_se) if (sd > 1e-12 and sr_se > 1e-12) else 0.5
    dsr = _STD_NORM.cdf((sr_bar - sr_star_bar) / sr_se) if (sd > 1e-12 and sr_se > 1e-12) else 0.0

    return {
        "n_bars": int(n),
        "cumulative_return": _clean_float(cum_ret, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "annualized_vol": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 4),
        "sortino": _clean_float(sortino, 4),
        "calmar": _clean_float(calmar, 4),
        "max_drawdown": _clean_float(max_dd, 6),
        "profit_factor": _clean_float(profit_factor, 4),
        "win_rate": _clean_float(win_rate, 4),
        "var_95": _clean_float(var_95, 6),
        "cvar_95": _clean_float(cvar_95, 6),
        "cvar_99": _clean_float(cvar_99, 6),
        "skewness": _clean_float(skew, 4),
        "excess_kurtosis": _clean_float(pearson_kurt - 3.0, 4),
        "psr": _clean_float(psr, 4),
        "dsr": _clean_float(dsr, 4),
        "expected_max_sharpe_ann": _clean_float(sr_star_ann, 4),
        "n_trials": int(t_eff),
        "firm_sr_sd": _clean_float(firm_sr_sd, 4),
    }


def compute_almgren_chriss_capacity_curve(
    gross_returns: Sequence[float],
    *,
    annual_turnover: float,
    baseline_fee_bp: float,
    baseline_half_spread_bp: float,
    effective_adv_usd: float = 450_000_000.0,
    asset_daily_vol: float = 0.042,
    impact_y_temp: float = 0.50,
    impact_y_perm: float = 0.20,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    periods_per_year: float = HOURS_PER_YEAR,
    target_sharpe: float = 1.0,
) -> Dict[str, Any]:
    """Almgren-Chriss square-root temporary + permanent AUM capacity scaling curve ($100k -> $250M)."""
    n = len(gross_returns)
    if n < 2:
        raise ValueError("need at least 2 bars for capacity scaling")
    adv = _require_positive(effective_adv_usd, "effective_adv_usd")
    turn = _require_non_negative(annual_turnover, "annual_turnover")
    vol_d = _require_non_negative(asset_daily_vol, "asset_daily_vol")
    y_total = _require_non_negative(impact_y_temp, "impact_y_temp") + _require_non_negative(impact_y_perm, "impact_y_perm")

    mu_g = math.fsum(gross_returns) / n
    var_g = math.fsum((r - mu_g) ** 2 for r in gross_returns) / (n - 1)
    ann_vol = math.sqrt(max(var_g, 0.0)) * math.sqrt(periods_per_year)
    gross_ann_ret = mu_g * periods_per_year

    fixed_drag_ann = turn * ((baseline_fee_bp + baseline_half_spread_bp) / BP_PER_UNIT)
    zero_impact_ann = gross_ann_ret - fixed_drag_ann
    zero_impact_sr = (zero_impact_ann / ann_vol) if ann_vol > _EPS else 0.0

    daily_turn = turn / DAYS_PER_YEAR
    tiers_sorted = tuple(sorted(_require_positive(a, "aum_tier") for a in aum_tiers_usd))

    points: List[Dict[str, Any]] = []
    for aum in tiers_sorted:
        q_daily = aum * daily_turn
        pov = q_daily / adv
        sqrt_pov = math.sqrt(max(pov, 0.0))
        temp_bp = BP_PER_UNIT * impact_y_temp * vol_d * sqrt_pov
        perm_bp = BP_PER_UNIT * impact_y_perm * vol_d * sqrt_pov
        impact_bp = temp_bp + perm_bp + baseline_half_spread_bp
        total_oneway_bp = baseline_fee_bp + impact_bp
        ann_cost_drag = turn * (total_oneway_bp / BP_PER_UNIT)
        ann_net_ret = gross_ann_ret - ann_cost_drag
        net_sr = (ann_net_ret / ann_vol) if ann_vol > _EPS else 0.0
        points.append(
            {
                "aum_usd": _quantize_usd(aum),
                "daily_notional_usd": _quantize_usd(q_daily),
                "participation_rate": _clean_float(pov, 8),
                "temp_impact_bp": _clean_float(temp_bp, 4),
                "perm_impact_bp": _clean_float(perm_bp, 4),
                "impact_bp": _clean_float(impact_bp, 4),
                "total_oneway_cost_bp": _clean_float(total_oneway_bp, 4),
                "annual_cost_drag": _clean_float(ann_cost_drag, 6),
                "annual_net_return": _clean_float(ann_net_ret, 6),
                "net_sharpe": _clean_float(net_sr, 4),
                "above_target_sharpe": bool(net_sr >= target_sharpe),
            }
        )

    def _solve_aum(sr_floor: float) -> float:
        if ann_vol <= _EPS or zero_impact_sr <= sr_floor:
            return 0.0
        impact_coeff = turn * y_total * vol_d
        if impact_coeff <= _EPS or daily_turn <= _EPS:
            return 1_000_000_000_000.0
        ratio = ((zero_impact_sr - sr_floor) * ann_vol) / impact_coeff
        aum_star = (adv / daily_turn) * (ratio * ratio)
        return min(1_000_000_000_000.0, max(0.0, aum_star))

    sharpes = [p["net_sharpe"] for p in points]
    monotonic = all(sharpes[i] >= sharpes[i + 1] - 1e-12 for i in range(len(sharpes) - 1))

    return {
        "points": points,
        "zero_impact_sharpe": _clean_float(zero_impact_sr, 4),
        "zero_impact_annual_return": _clean_float(zero_impact_ann, 6),
        "breakeven_aum_usd": _quantize_usd(_solve_aum(target_sharpe)),
        "zero_alpha_aum_usd": _quantize_usd(_solve_aum(0.0)),
        "target_sharpe": _clean_float(target_sharpe, 4),
        "effective_adv_usd": _quantize_usd(adv),
        "monotonic_decay_verified": bool(monotonic),
    }


def compute_cscv_pbo(
    candidate_returns: Mapping[str, Sequence[float]],
    *,
    n_blocks: int = 8,
    periods_per_year: float = HOURS_PER_YEAR,
) -> Dict[str, Any]:
    """Compute Probability of Backtest Overfitting (PBO) via CSCV (Bailey et al. 2014)."""
    if n_blocks < 4 or n_blocks % 2 != 0:
        raise ValueError("n_blocks must be an even integer >= 4")
    names = sorted(candidate_returns.keys())
    m = len(names)
    if m < 2:
        raise ValueError("need at least 2 candidate return series for CSCV PBO")

    t_len = len(candidate_returns[names[0]])
    for nm in names:
        if len(candidate_returns[nm]) != t_len:
            raise ValueError("all candidate series must have equal length")

    block_len = t_len // n_blocks
    if block_len < 4:
        raise ValueError("series too short for requested n_blocks")

    usable_t = block_len * n_blocks
    blocks: List[List[List[float]]] = []
    for nm in names:
        s = list(candidate_returns[nm][:usable_t])
        blocks.append([s[b * block_len : (b + 1) * block_len] for b in range(n_blocks)])

    def _sr(vals: Sequence[float]) -> float:
        k = len(vals)
        if k < 2:
            return 0.0
        mu = math.fsum(vals) / k
        var = math.fsum((x - mu) ** 2 for x in vals) / (k - 1)
        sd = math.sqrt(max(var, 0.0))
        return (mu / sd) * math.sqrt(periods_per_year) if sd > 1e-12 else 0.0

    half = n_blocks // 2
    all_idx = set(range(n_blocks))
    logits: List[float] = []
    underperform = 0

    for train_combo in itertools.combinations(range(n_blocks), half):
        test_combo = sorted(all_idx - set(train_combo))
        is_srs: List[float] = []
        oos_srs: List[float] = []
        for c_idx in range(m):
            tr_vals = [x for b in train_combo for x in blocks[c_idx][b]]
            te_vals = [x for b in test_combo for x in blocks[c_idx][b]]
            is_srs.append(_sr(tr_vals))
            oos_srs.append(_sr(te_vals))

        best_is = max(range(m), key=lambda i: (is_srs[i], -i))
        best_oos = oos_srs[best_is]
        rank = 1 + sum(1 for v in oos_srs if v < best_oos)
        omega = min(max(rank / float(m + 1), 1e-6), 1.0 - 1e-6)
        logit = math.log(omega / (1.0 - omega))
        logits.append(logit)
        if logit <= 0.0:
            underperform += 1

    n_splits = len(logits)
    logits_sorted = sorted(logits)
    med_logit = logits_sorted[n_splits // 2] if n_splits > 0 else 0.0
    pbo = underperform / float(max(n_splits, 1))
    return {
        "pbo": _clean_float(pbo, 4),
        "median_logit": _clean_float(med_logit, 4),
        "n_blocks": int(n_blocks),
        "n_cscv_splits": int(n_splits),
        "candidate_count": int(m),
    }


# ---------------------------------------------------------------------------
# 5. Realistic Causal Execution Simulator (No Mid Fills)
# ---------------------------------------------------------------------------
def simulate_oracle_mark_arb(
    bars: Sequence[Union[OracleMarkBar, Mapping[str, Any]]],
    cfg: Optional[OracleMarkArbConfig] = None,
    *,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    decision_ts_series: Optional[Sequence[int]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Strictly causal offline simulator combining Mark-vs-Oracle dislocation & HLP backstop ladder.

    Causality & Execution Realism Guarantees:
      1. Signals and resting backstop quotes built at bar `t` close use ONLY bars `<= t`.
      2. Passive backstop quotes posted at bar `t` close can ONLY fill during bar `t+1`
         when bar `t+1`'s intrabar `perp_low_px`/`perp_high_px` strictly touches/penetrates
         the resting limit price, capped by `max_depth_participation * available_depth_usd`
         and `$10` minimum notional, paying post-only maker fee (1.5 bp HL default).
      3. Active dislocation trades, stop-losses, and time-stop exits cross `ask_px`/`bid_px`
         (NO mid fills), paying half-spread + taker fee (4.5 bp HL default) + slippage.
      4. Hourly funding settlement (`-held_w * funding_rate_bar`) is applied strictly to
         positions held across `(t-1, t]`.
      5. Any `ORACLE_STALE_OR_DISPERSED` or `UNKNOWN_TIMESTAMP` bar pulls all resting quotes
         and blocks new risk while still allowing risk-reducing exits.
    """
    assert_paper_shadow_only(live=live)
    config = cfg or OracleMarkArbConfig()
    start_cap = _require_positive(starting_capital_usd, "starting_capital_usd")

    coerced_bars = [_coerce_bar(b) for b in bars]
    signals = score_mark_oracle_dislocation_causal(
        coerced_bars,
        config,
        decision_ts_series=decision_ts_series,
        live=False,
    )

    n = len(coerced_bars)
    equity = start_cap

    # Causal state carried from bar `t-1` close into bar `t`
    held_w: float = 0.0
    held_backstop_frac: float = 0.0
    avg_entry_basis_bp: float = 0.0
    inv_age_bars: int = 0
    pending_ladder: Optional[BackstopLadderQuote] = None
    prev_bar_valid: bool = False
    prev_close_px: float = 0.0
    prev_oracle_px: float = 0.0
    prev_b_mark_bp: float = 0.0
    high_vol_cooldown: int = 0
    vol_window_bp: List[float] = []
    spot_ret_window_bp: List[float] = []
    backstop_fill_events: List[Dict[str, Any]] = []

    gross_returns: List[float] = []
    net_returns: List[float] = []
    bar_cost_rates: List[float] = []      # 1.0x-equivalent cost rate per bar for exact cost stress
    held_weights: List[float] = []
    executed_weights: List[float] = []
    equity_curve: List[float] = []
    bar_vol_regimes: List[str] = []

    # Counters & attribution
    total_trades = 0
    backstop_fills = 0
    dislocation_trades = 0
    partial_fills = 0
    rejected_orders = 0
    oracle_vetoes = 0
    time_stop_exits = 0
    stop_loss_exits = 0
    total_turnover = 0.0
    total_maker_turnover = 0.0
    total_taker_turnover = 0.0

    cost_breakdown = {
        "fee_cost": 0.0,
        "spread_cost": 0.0,
        "slippage_cost": 0.0,
        "spot_hedge_cost": 0.0,
        "borrow_cost": 0.0,
        "funding_pnl": 0.0,
        "backstop_capture_pnl": 0.0,
        "dislocation_reversion_pnl": 0.0,
    }
    rejection_counts = {
        "oracleRejected": 0,
        "minNotionalRejected": 0,
        "marketOrderNoLiquidityRejected": 0,
        "iocCancelRejected": 0,
    }

    hedge_h = config.spot_hedge_ratio
    hedge_oneway_rate = (hedge_h * config.spot_hedge_cost_bp) / BP_PER_UNIT

    for t in range(n):
        bar = coerced_bars[t]
        sig = signals[t]

        bar_gross = 0.0
        bar_fee = 0.0
        bar_spread = 0.0
        bar_slip = 0.0
        bar_hedge_cost = 0.0
        bar_borrow = 0.0
        bar_funding = 0.0
        bar_backstop_pnl = 0.0
        bar_disloc_pnl = 0.0
        bar_base_cost_rate = 0.0  # Unmultiplied 1.0x cost fraction for cost-stress scaling

        held_weights.append(_clean_float(held_w, 6))

        if sig.oracle_flag == FLAG_ORACLE_STALE_OR_DISPERSED:
            oracle_vetoes += 1
            rejection_counts["oracleRejected"] += 1

        # Classify causal volatility regime using ONLY trailing vol window & current valid bar range/basis jump
        if sig.oracle_healthy and bar.perp_close_px > 0.0:
            intrabar_range_bp = ((bar.perp_high_px - bar.perp_low_px) / bar.perp_close_px) * BP_PER_UNIT
            trailing_vol = (sum(vol_window_bp) / len(vol_window_bp)) if vol_window_bp else 40.0
            basis_jump_bp = abs(sig.b_mark_bp - prev_b_mark_bp) if prev_bar_valid else 0.0
            wave_trigger = (
                intrabar_range_bp >= max(85.0, 1.55 * trailing_vol)
                or abs(sig.dislocation_bp) >= 35.0
                or basis_jump_bp >= 30.0
                or bar.liquidation_vol_usd >= 0.12 * max(bar.total_vol_usd, 1.0)
            )
            if wave_trigger:
                high_vol_cooldown = config.max_hold_bars
            elif high_vol_cooldown > 0:
                high_vol_cooldown -= 1
            is_high_vol = wave_trigger or high_vol_cooldown > 0
            bar_vol_regimes.append("HIGH_VOL_LIQ_WAVE" if is_high_vol else "LOW_VOL_CALM")
        else:
            intrabar_range_bp = 0.0
            bar_vol_regimes.append("VETO_OR_INVALID")

        # Compute realized spot/oracle return for delta-hedged basis accounting
        valid_mtm = (
            t > 0
            and prev_bar_valid
            and _is_finite_number(bar.perp_close_px)
            and bar.perp_close_px > 0.0
            and _is_finite_number(bar.oracle_px)
            and bar.oracle_px > 0.0
            and prev_oracle_px > 0.0
            and _is_finite_number(bar.perp_low_px)
            and _is_finite_number(bar.perp_high_px)
            and bar.perp_low_px > 0.0
            and bar.perp_high_px >= bar.perp_low_px
        )
        spot_ret = ((bar.oracle_px - prev_oracle_px) / prev_oracle_px) if valid_mtm else 0.0
        perp_ret = ((bar.perp_close_px - prev_close_px) / prev_close_px) if valid_mtm else 0.0

        # Contemporaneous intrabar basis excursion (pure wick beyond bar body so normal spot drift
        # never fabricates fake perp-vs-oracle discounts or premiums!)
        if sig.oracle_healthy and bar.perp_close_px > 0.0 and bar.oracle_px > 0.0:
            body_lo = min(bar.perp_open_px, bar.perp_close_px)
            body_hi = max(bar.perp_open_px, bar.perp_close_px)
            lower_wick_bp = max(0.0, ((body_lo - bar.perp_low_px) / bar.perp_close_px) * BP_PER_UNIT)
            upper_wick_bp = max(0.0, ((bar.perp_high_px - body_hi) / bar.perp_close_px) * BP_PER_UNIT)
            intrabar_min_basis_bp = sig.b_mark_bp - lower_wick_bp
            intrabar_max_basis_bp = sig.b_mark_bp + upper_wick_bp
        else:
            intrabar_min_basis_bp = 0.0
            intrabar_max_basis_bp = 0.0

        # -------------------------------------------------------------------
        # Phase A: Mark-to-market existing delta-hedged basis inventory over (t-1, t]
        # -------------------------------------------------------------------
        stopped_intrabar = False
        if abs(held_w) > 1e-12 and valid_mtm:
            inv_age_bars += 1
            # Check basis widening hard stop on hedged inventory
            adverse_basis_move_bp = (
                (avg_entry_basis_bp - intrabar_min_basis_bp)
                if held_w > 0.0
                else (intrabar_max_basis_bp - avg_entry_basis_bp)
            )
            hedged_ret = perp_ret - hedge_h * spot_ret
            if adverse_basis_move_bp >= config.stop_loss_bp or (held_w * hedged_ret <= -(abs(held_w) * config.stop_loss_bp / BP_PER_UNIT)):
                # Stopped out conservatively at worse of stop distance or realized hedged return
                stop_ret_signed = min(
                    (1.0 if held_w > 0.0 else -1.0) * hedged_ret,
                    -(config.stop_loss_bp / BP_PER_UNIT),
                )
                pnl_leg = abs(held_w) * stop_ret_signed
                bar_gross += pnl_leg
                bar_backstop_pnl += pnl_leg * held_backstop_frac
                bar_disloc_pnl += pnl_leg * (1.0 - held_backstop_frac)
                turn_stop = abs(held_w)
                hs_bp = max(sig.half_spread_bp, 2.0)
                c_fee_1x = turn_stop * (config.taker_fee_bp / BP_PER_UNIT)
                c_spr_1x = turn_stop * (hs_bp / BP_PER_UNIT)
                c_slp_1x = turn_stop * ((config.base_slippage_bp + config.stop_slippage_bp) / BP_PER_UNIT)
                c_hdg_1x = turn_stop * hedge_oneway_rate
                bar_base_cost_rate += (c_fee_1x + c_spr_1x + c_slp_1x + c_hdg_1x)
                bar_fee += c_fee_1x * config.cost_mult
                bar_spread += c_spr_1x * config.cost_mult
                bar_slip += c_slp_1x * config.cost_mult
                bar_hedge_cost += c_hdg_1x * config.cost_mult
                total_turnover += turn_stop
                total_taker_turnover += turn_stop
                total_trades += 1
                stop_loss_exits += 1
                held_w = 0.0
                held_backstop_frac = 0.0
                avg_entry_basis_bp = 0.0
                inv_age_bars = 0
                stopped_intrabar = True
            else:
                pnl_leg = held_w * hedged_ret
                bar_gross += pnl_leg
                bar_backstop_pnl += pnl_leg * held_backstop_frac
                bar_disloc_pnl += pnl_leg * (1.0 - held_backstop_frac)

                # Hourly/venue-normalized perp funding settlement + short-spot borrow cost
                if (
                    _is_finite_number(bar.funding_rate)
                    and not isinstance(bar.funding_interval_h, bool)
                    and isinstance(bar.funding_interval_h, int)
                    and bar.funding_interval_h in VALID_FUNDING_INTERVALS_H
                ):
                    f_bar = funding_rate_per_bar(bar.funding_rate, bar.funding_interval_h, bar.bar_hours)
                    bar_funding = -held_w * f_bar
                    bar_gross += bar_funding
                if held_w > 0.0 and hedge_h > 0.0:
                    bar_borrow = (held_w * hedge_h) * (config.spot_borrow_apr / HOURS_PER_YEAR) * bar.bar_hours
                    bar_base_cost_rate += bar_borrow

        # -------------------------------------------------------------------
        # Phase B: Fill Prior Bar's Posted Passive Backstop Ladder During Bar `t`
        # - Persisted tick-rounded limit prices `posted_bid_px`/`posted_ask_px`
        #   were computed strictly at bar `t-1` close (NEVER recomputed from bar
        #   `t`'s closing oracle or closing mark basis!).
        # - Intrabar trigger tests strictly bar `t`'s traded range:
        #     `perp_low_px <= posted_bid_px`, `perp_high_px >= posted_ask_px`
        #   filling strictly at the posted limit price.
        # - ONE shared bar liquidity depth budget (`max_depth_participation *
        #   available_depth_usd`) is consumed sequentially across all tiers
        #   (`30bp -> 60bp -> 120bp`).
        # -------------------------------------------------------------------
        if (
            config.enable_backstop_ladder
            and pending_ladder is not None
            and pending_ladder.oracle_healthy
            and not stopped_intrabar
            and sig.oracle_healthy
            and bar.perp_low_px > 0.0
            and bar.perp_high_px >= bar.perp_low_px
        ):
            v_prof = get_venue_profile(bar.venue)
            maker_bp = config.maker_fee_bp if bar.venue.strip().lower() == config.venue.strip().lower() else float(v_prof["maker_bp"])
            liq_frac = min(1.0, bar.liquidation_vol_usd / max(bar.total_vol_usd, 1.0))
            bar_depth_budget_usd = config.max_depth_participation * max(bar.available_depth_usd, 0.0)
            remaining_depth_usd = bar_depth_budget_usd
            o_lo = min(prev_oracle_px, bar.oracle_px) if valid_mtm else bar.oracle_px
            o_hi = max(prev_oracle_px, bar.oracle_px) if valid_mtm else bar.oracle_px

            # Check passive posted bid tiers sequentially (`30bp -> 60bp -> 120bp`)
            for tier in sorted(pending_ladder.bid_tiers, key=lambda tr: tr.offset_bp):
                posted_bid_px = float(tier.limit_px)
                if bar.perp_low_px <= posted_bid_px and held_w < config.max_inventory_weight - 1e-9:
                    if remaining_depth_usd < config.min_order_usd:
                        rejected_orders += 1
                        rejection_counts["minNotionalRejected"] += 1
                        continue
                    penetration_bp = ((posted_bid_px - bar.perp_low_px) / max(posted_bid_px, 1e-9)) * BP_PER_UNIT
                    fill_ratio = min(1.0, max(0.25, 0.35 + 0.015 * penetration_bp + 0.50 * liq_frac))
                    headroom = max(0.0, config.max_inventory_weight - held_w)
                    req_w = min(tier.target_weight * fill_ratio, headroom)
                    req_usd = req_w * max(equity, 1.0)
                    if req_usd > remaining_depth_usd:
                        req_usd = remaining_depth_usd
                        partial_fills += 1
                    elif fill_ratio < 0.999:
                        partial_fills += 1

                    qty = round_to_lot(req_usd / max(posted_bid_px, 1e-9), config.lot_size)
                    fill_usd = qty * posted_bid_px
                    if fill_usd < config.min_order_usd:
                        rejected_orders += 1
                        rejection_counts["minNotionalRejected"] += 1
                        continue

                    remaining_depth_usd = max(0.0, remaining_depth_usd - fill_usd)
                    fill_w = min(headroom, fill_usd / max(equity, 1.0))

                    # Exact fill-to-close perp MTM from persisted `posted_bid_px` to `perp_close_px`
                    # minus delta-hedge spot return from contemporaneous spot entry to `oracle_px`
                    perp_fill_ret = (bar.perp_close_px - posted_bid_px) / posted_bid_px
                    spot_entry_px = min(max(posted_bid_px, o_lo), o_hi)
                    spot_post_ret = (bar.oracle_px - spot_entry_px) / max(spot_entry_px, 1e-9)
                    pnl_b = fill_w * (perp_fill_ret - hedge_h * spot_post_ret)
                    bar_gross += pnl_b
                    bar_backstop_pnl += pnl_b

                    # Post-only maker fee + queue slip + spot delta-hedge execution cost
                    c_fee_1x = fill_w * (maker_bp / BP_PER_UNIT)
                    c_slp_1x = fill_w * (0.5 / BP_PER_UNIT)
                    c_hdg_1x = fill_w * hedge_oneway_rate
                    bar_base_cost_rate += (c_fee_1x + c_slp_1x + c_hdg_1x)
                    bar_fee += c_fee_1x * config.cost_mult
                    bar_slip += c_slp_1x * config.cost_mult
                    bar_hedge_cost += c_hdg_1x * config.cost_mult

                    new_w = held_w + fill_w
                    if abs(new_w) > 1e-12:
                        if held_w >= 0.0:
                            old_bs = abs(held_w) * held_backstop_frac
                            held_backstop_frac = min(1.0, (old_bs + fill_w) / abs(new_w))
                            avg_entry_basis_bp = ((abs(held_w) * avg_entry_basis_bp) + (fill_w * sig.b_mark_bp)) / abs(new_w)
                        else:
                            held_backstop_frac = 1.0
                            avg_entry_basis_bp = sig.b_mark_bp
                            inv_age_bars = 0
                    held_w = new_w
                    total_turnover += fill_w
                    total_maker_turnover += fill_w
                    total_trades += 1
                    backstop_fills += 1
                    backstop_fill_events.append(
                        {
                            "bar_index": int(t),
                            "side": "buy",
                            "tier_index": int(tier.tier_index),
                            "offset_bp": _clean_float(tier.offset_bp, 4),
                            "posted_limit_px": _clean_float(posted_bid_px, 6),
                            "fill_px": _clean_float(posted_bid_px, 6),
                            "qty": _clean_float(qty, 8),
                            "fill_usd": _clean_float(fill_usd, 4),
                            "fill_w": _clean_float(fill_w, 6),
                            "bar_depth_budget_usd": _clean_float(bar_depth_budget_usd, 4),
                            "remaining_depth_after_usd": _clean_float(remaining_depth_usd, 4),
                        }
                    )

            # Check passive posted ask tiers sequentially (`30bp -> 60bp -> 120bp`),
            # consuming from the SAME single shared bar liquidity depth budget!
            for tier in sorted(pending_ladder.ask_tiers, key=lambda tr: tr.offset_bp):
                posted_ask_px = float(tier.limit_px)
                if bar.perp_high_px >= posted_ask_px and held_w > -config.max_inventory_weight + 1e-9:
                    if remaining_depth_usd < config.min_order_usd:
                        rejected_orders += 1
                        rejection_counts["minNotionalRejected"] += 1
                        continue
                    penetration_bp = ((bar.perp_high_px - posted_ask_px) / max(posted_ask_px, 1e-9)) * BP_PER_UNIT
                    fill_ratio = min(1.0, max(0.25, 0.35 + 0.015 * penetration_bp + 0.50 * liq_frac))
                    headroom = max(0.0, config.max_inventory_weight + held_w)
                    req_w = min(tier.target_weight * fill_ratio, headroom)
                    req_usd = req_w * max(equity, 1.0)
                    if req_usd > remaining_depth_usd:
                        req_usd = remaining_depth_usd
                        partial_fills += 1
                    elif fill_ratio < 0.999:
                        partial_fills += 1

                    qty = round_to_lot(req_usd / max(posted_ask_px, 1e-9), config.lot_size)
                    fill_usd = qty * posted_ask_px
                    if fill_usd < config.min_order_usd:
                        rejected_orders += 1
                        rejection_counts["minNotionalRejected"] += 1
                        continue

                    remaining_depth_usd = max(0.0, remaining_depth_usd - fill_usd)
                    fill_w = min(headroom, fill_usd / max(equity, 1.0))

                    perp_fill_ret = (posted_ask_px - bar.perp_close_px) / posted_ask_px
                    spot_entry_px = min(max(posted_ask_px, o_lo), o_hi)
                    spot_post_ret = (bar.oracle_px - spot_entry_px) / max(spot_entry_px, 1e-9)
                    pnl_b = fill_w * (perp_fill_ret + hedge_h * spot_post_ret)
                    bar_gross += pnl_b
                    bar_backstop_pnl += pnl_b

                    c_fee_1x = fill_w * (maker_bp / BP_PER_UNIT)
                    c_slp_1x = fill_w * (0.5 / BP_PER_UNIT)
                    c_hdg_1x = fill_w * hedge_oneway_rate
                    bar_base_cost_rate += (c_fee_1x + c_slp_1x + c_hdg_1x)
                    bar_fee += c_fee_1x * config.cost_mult
                    bar_slip += c_slp_1x * config.cost_mult
                    bar_hedge_cost += c_hdg_1x * config.cost_mult

                    new_w = held_w - fill_w
                    if abs(new_w) > 1e-12:
                        if held_w <= 0.0:
                            old_bs = abs(held_w) * held_backstop_frac
                            held_backstop_frac = min(1.0, (old_bs + fill_w) / abs(new_w))
                            avg_entry_basis_bp = ((abs(held_w) * avg_entry_basis_bp) + (fill_w * sig.b_mark_bp)) / abs(new_w)
                        else:
                            held_backstop_frac = 1.0
                            avg_entry_basis_bp = sig.b_mark_bp
                            inv_age_bars = 0
                    held_w = new_w
                    total_turnover += fill_w
                    total_maker_turnover += fill_w
                    total_trades += 1
                    backstop_fills += 1
                    backstop_fill_events.append(
                        {
                            "bar_index": int(t),
                            "side": "sell",
                            "tier_index": int(tier.tier_index),
                            "offset_bp": _clean_float(tier.offset_bp, 4),
                            "posted_limit_px": _clean_float(posted_ask_px, 6),
                            "fill_px": _clean_float(posted_ask_px, 6),
                            "qty": _clean_float(qty, 8),
                            "fill_usd": _clean_float(fill_usd, 4),
                            "fill_w": _clean_float(fill_w, 6),
                            "bar_depth_budget_usd": _clean_float(bar_depth_budget_usd, 4),
                            "remaining_depth_after_usd": _clean_float(remaining_depth_usd, 4),
                        }
                    )

        # -------------------------------------------------------------------
        # Phase C: Causal End-of-Bar Target Rebalance (Dislocation Sleeve + Exits)
        # -------------------------------------------------------------------
        desired_w = held_w
        force_time_exit = abs(held_w) > 1e-12 and inv_age_bars >= config.max_hold_bars
        captured_basis_bp = 0.0
        if sig.oracle_healthy and abs(held_w) > 1e-12:
            captured_basis_bp = (
                (sig.b_mark_bp - avg_entry_basis_bp)
                if held_w > 0.0
                else (avg_entry_basis_bp - sig.b_mark_bp)
            )
        reverted_to_oracle = (
            sig.oracle_healthy
            and abs(held_w) > 1e-12
            and (
                (
                    (
                        (held_w > 0.0 and sig.dislocation_bp >= -config.take_profit_reversion_bp)
                        or (held_w < 0.0 and sig.dislocation_bp <= config.take_profit_reversion_bp)
                    )
                    and abs(sig.dislocation_z) <= config.exit_z
                )
                or (
                    captured_basis_bp >= max(35.0, 0.60 * abs(avg_entry_basis_bp))
                    and abs(sig.dislocation_bp) < 40.0
                )
            )
        )

        if not sig.oracle_healthy:
            # Fail-closed: never increase risk on stale/dispersed oracle; flatten safely
            desired_w = 0.0
        elif force_time_exit:
            desired_w = 0.0
            time_stop_exits += 1
        elif reverted_to_oracle:
            # Dislocation reverted back to oracle -> harvest realized spread & flatten
            desired_w = 0.0
        elif config.enable_dislocation_sleeve and abs(sig.target_weight) > 1e-12:
            # Combine or replace target strictly within max_inventory_weight
            combined_w = max(-config.max_inventory_weight, min(config.max_inventory_weight, sig.target_weight))
            if held_w * combined_w > 0.0:
                desired_w = (1.0 if combined_w > 0 else -1.0) * min(
                    config.max_inventory_weight, max(abs(held_w), abs(combined_w))
                )
            else:
                desired_w = combined_w

        delta_w = desired_w - held_w
        if abs(delta_w) > 1e-9:
            is_reduction = abs(desired_w) < abs(held_w) and (desired_w * held_w >= 0.0)
            valid_book = (
                _is_finite_number(bar.perp_bid_px)
                and _is_finite_number(bar.perp_ask_px)
                and bar.perp_bid_px > 0.0
                and bar.perp_ask_px > bar.perp_bid_px
                and _is_finite_number(bar.available_depth_usd)
            )

            if not valid_book:
                if not is_reduction:
                    rejected_orders += 1
                    rejection_counts["marketOrderNoLiquidityRejected"] += 1
                else:
                    # Emergency reduction still allowed (GROUND_TRUTH §0.1) at conservative penalty
                    turn_r = abs(delta_w)
                    c_slp_1x = turn_r * 0.005
                    c_hdg_1x = turn_r * hedge_oneway_rate
                    bar_base_cost_rate += (c_slp_1x + c_hdg_1x)
                    bar_slip += c_slp_1x * config.cost_mult
                    bar_hedge_cost += c_hdg_1x * config.cost_mult
                    held_w = desired_w
                    if abs(held_w) < 1e-12:
                        held_w = 0.0
                        avg_entry_basis_bp = 0.0
                        inv_age_bars = 0
                    total_turnover += turn_r
                    total_taker_turnover += turn_r
                    total_trades += 1
            else:
                side = "buy" if delta_w > 0.0 else "sell"
                exec_px = round_to_tick(bar.perp_ask_px if side == "buy" else bar.perp_bid_px, config.tick_size, side)
                req_usd = abs(delta_w) * max(equity, 1.0)
                max_fill_usd = config.max_depth_participation * max(bar.available_depth_usd, 0.0)

                if req_usd > max_fill_usd and not is_reduction:
                    fill_usd = max_fill_usd
                    partial_fills += 1
                    if fill_usd < config.min_order_usd:
                        rejection_counts["iocCancelRejected"] += 1
                else:
                    fill_usd = req_usd

                qty = round_to_lot(fill_usd / max(exec_px, 1e-9), config.lot_size)
                rounded_usd = qty * exec_px
                is_full_close = abs(desired_w) < 1e-12 and abs(held_w) > 0.0

                if rounded_usd < config.min_order_usd and not is_full_close:
                    rejected_orders += 1
                    rejection_counts["minNotionalRejected"] += 1
                else:
                    if is_full_close:
                        actual_delta = delta_w
                    else:
                        actual_delta = (1.0 if delta_w > 0.0 else -1.0) * min(abs(delta_w), rounded_usd / max(equity, 1.0))

                    v_prof = get_venue_profile(bar.venue)
                    taker_bp = config.taker_fee_bp if bar.venue.strip().lower() == config.venue.strip().lower() else float(v_prof["taker_bp"])
                    maker_bp = config.maker_fee_bp if bar.venue.strip().lower() == config.venue.strip().lower() else float(v_prof["maker_bp"])
                    hs_bp = ((bar.perp_ask_px - bar.perp_bid_px) / (bar.perp_ask_px + bar.perp_bid_px)) * BP_PER_UNIT
                    dyn_slip_bp = config.base_slippage_bp * (1.0 + min(2.0, abs(sig.dislocation_bp) / 150.0))

                    # Passive post-only maker unwind ONLY on clean oracle-reversion take-profit;
                    # active entries, time-stops, and oracle-veto exits always cross spread as taker.
                    is_passive_tp = bool(
                        config.use_maker_tp_exit
                        and reverted_to_oracle
                        and is_reduction
                        and sig.oracle_healthy
                        and not force_time_exit
                    )
                    turn = abs(actual_delta)
                    if is_passive_tp:
                        c_fee_1x = turn * (maker_bp / BP_PER_UNIT)
                        c_spr_1x = 0.0
                        c_slp_1x = turn * (0.5 / BP_PER_UNIT)
                    else:
                        c_fee_1x = turn * (taker_bp / BP_PER_UNIT)
                        c_spr_1x = turn * (hs_bp / BP_PER_UNIT)
                        c_slp_1x = turn * (dyn_slip_bp / BP_PER_UNIT)
                    c_hdg_1x = turn * hedge_oneway_rate

                    bar_base_cost_rate += (c_fee_1x + c_spr_1x + c_slp_1x + c_hdg_1x)
                    bar_fee += c_fee_1x * config.cost_mult
                    bar_spread += c_spr_1x * config.cost_mult
                    bar_slip += c_slp_1x * config.cost_mult
                    bar_hedge_cost += c_hdg_1x * config.cost_mult

                    new_w = held_w + actual_delta
                    if abs(new_w) < 1e-12:
                        held_w = 0.0
                        held_backstop_frac = 0.0
                        avg_entry_basis_bp = 0.0
                        inv_age_bars = 0
                    else:
                        if held_w * new_w <= 0.0 or abs(held_w) < 1e-12:
                            held_backstop_frac = 0.0
                            avg_entry_basis_bp = sig.b_mark_bp
                            inv_age_bars = 0
                        elif abs(new_w) > abs(held_w):
                            old_bs = abs(held_w) * held_backstop_frac
                            held_backstop_frac = max(0.0, min(1.0, old_bs / abs(new_w)))
                            avg_entry_basis_bp = ((abs(held_w) * avg_entry_basis_bp) + (turn * sig.b_mark_bp)) / abs(new_w)
                        held_w = new_w

                    total_turnover += turn
                    if is_passive_tp:
                        total_maker_turnover += turn
                    else:
                        total_taker_turnover += turn
                    total_trades += 1
                    dislocation_trades += 1

        # Update causal volatility windows strictly from bars `<= t` before posting for `t+1`
        if valid_mtm and sig.oracle_healthy:
            spot_ret_window_bp.append(abs(spot_ret) * BP_PER_UNIT)
            if len(spot_ret_window_bp) > config.vol_lookback:
                spot_ret_window_bp.pop(0)
        if sig.oracle_healthy and intrabar_range_bp > 0.0:
            vol_window_bp.append(intrabar_range_bp)
            if len(vol_window_bp) > config.vol_lookback:
                vol_window_bp.pop(0)

        # -------------------------------------------------------------------
        # Phase D: Post Resting Passive Backstop Quotes for Bar `t+1` (Strictly Causal!)
        # -------------------------------------------------------------------
        if config.enable_backstop_ladder and sig.oracle_healthy:
            recent_vol = (sum(vol_window_bp) / len(vol_window_bp)) if vol_window_bp else 45.0
            liq_int = min(2.0, bar.liquidation_vol_usd / max(bar.total_vol_usd * 0.15, 1.0))
            spot_sigma_bp = (
                math.sqrt(sum(x * x for x in spot_ret_window_bp) / len(spot_ret_window_bp))
                if len(spot_ret_window_bp) >= 2
                else 0.0
            )
            vol_pad_bp = min(350.0, config.static_quote_vol_pad_mult * spot_sigma_bp)
            eff_ladder_cfg = (
                replace(config, backstop_tiers_bp=tuple(b + vol_pad_bp for b in config.backstop_tiers_bp))
                if vol_pad_bp > 0.0
                else config
            )
            pending_ladder = score_backstop_liquidation_bid_causal(
                oracle_px=bar.oracle_px,
                perp_bid_px=bar.perp_bid_px,
                perp_ask_px=bar.perp_ask_px,
                spot_venues_px=bar.spot_venues_px,
                oracle_age_s=bar.oracle_age_s,
                mark_px=bar.mark_px,
                ema_basis_bp=sig.ema_basis_bp,
                current_inventory_weight=held_w,
                inventory_age_bars=inv_age_bars,
                recent_vol_bp=recent_vol,
                liquidation_intensity=liq_int,
                available_depth_usd=bar.available_depth_usd,
                equity_usd=equity,
                cfg=eff_ladder_cfg,
                live=False,
            )
        else:
            pending_ladder = None

        # Finalize bar accounting
        total_bar_cost = bar_fee + bar_spread + bar_slip + bar_hedge_cost + (bar_borrow * config.cost_mult)
        bar_net = bar_gross - total_bar_cost
        equity *= max(1e-6, 1.0 + bar_net)

        gross_returns.append(_clean_float(bar_gross, 8))
        net_returns.append(_clean_float(bar_net, 8))
        bar_cost_rates.append(_clean_float(bar_base_cost_rate, 8))
        executed_weights.append(_clean_float(held_w, 6))
        equity_curve.append(_quantize_usd(equity))

        cost_breakdown["fee_cost"] += bar_fee
        cost_breakdown["spread_cost"] += bar_spread
        cost_breakdown["slippage_cost"] += bar_slip
        cost_breakdown["spot_hedge_cost"] += bar_hedge_cost
        cost_breakdown["borrow_cost"] += bar_borrow * config.cost_mult
        cost_breakdown["funding_pnl"] += bar_funding
        cost_breakdown["backstop_capture_pnl"] += bar_backstop_pnl
        cost_breakdown["dislocation_reversion_pnl"] += bar_disloc_pnl

        if (
            _is_finite_number(bar.perp_close_px)
            and bar.perp_close_px > 0.0
            and _is_finite_number(bar.oracle_px)
            and bar.oracle_px > 0.0
            and sig.state != FLAG_UNKNOWN_TIMESTAMP
        ):
            prev_bar_valid = True
            prev_close_px = float(bar.perp_close_px)
            prev_oracle_px = float(bar.oracle_px)
            prev_b_mark_bp = float(sig.b_mark_bp)
        else:
            prev_bar_valid = False

    bar_h = float(coerced_bars[0].bar_hours) if coerced_bars and _is_finite_number(coerced_bars[0].bar_hours) and coerced_bars[0].bar_hours > 0 else 1.0
    periods_per_year = HOURS_PER_YEAR / bar_h
    years_elapsed = max(n / periods_per_year, 1e-6)
    annual_turnover = total_turnover / years_elapsed

    gross_stats = compute_return_diagnostics(gross_returns, periods_per_year=periods_per_year)
    net_stats = compute_return_diagnostics(net_returns, periods_per_year=periods_per_year)

    # Positive volatility convexity diagnostics (low-vol vs high-vol liquidation waves)
    low_vol_rets = [r for r, reg in zip(net_returns, bar_vol_regimes) if reg == "LOW_VOL_CALM"]
    high_vol_rets = [r for r, reg in zip(net_returns, bar_vol_regimes) if reg == "HIGH_VOL_LIQ_WAVE"]
    low_vol_stats = compute_return_diagnostics(low_vol_rets, periods_per_year=periods_per_year)
    high_vol_stats = compute_return_diagnostics(high_vol_rets, periods_per_year=periods_per_year)

    report_fee_verified = _effective_fee_schedule_verified(
        config,
        [b.venue for b in coerced_bars],
    )

    return {
        "engine": "oracle_index_mark_arb",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "fee_schedule_verified": report_fee_verified,
        "starting_capital_usd": _quantize_usd(start_cap),
        "final_equity_usd": _quantize_usd(equity),
        "net_pnl_usd": _quantize_usd(equity - start_cap),
        "cost_mult": _clean_float(config.cost_mult, 4),
        "periods_per_year": _clean_float(periods_per_year, 2),
        "gross_metrics": gross_stats,
        "net_metrics": net_stats,
        "volatility_convexity": {
            "low_vol_bars": len(low_vol_rets),
            "high_vol_bars": len(high_vol_rets),
            "low_vol_sharpe": low_vol_stats["sharpe"],
            "high_vol_sharpe": high_vol_stats["sharpe"],
            "low_vol_cum_return": low_vol_stats["cumulative_return"],
            "high_vol_cum_return": high_vol_stats["cumulative_return"],
            "positive_convexity_verified": bool(high_vol_stats["sharpe"] > low_vol_stats["sharpe"]),
        },
        "execution_stats": {
            "total_bars": int(n),
            "total_trades": int(total_trades),
            "backstop_fills": int(backstop_fills),
            "dislocation_trades": int(dislocation_trades),
            "partial_fills": int(partial_fills),
            "rejected_orders": int(rejected_orders),
            "oracle_vetoes": int(oracle_vetoes),
            "time_stop_exits": int(time_stop_exits),
            "stop_loss_exits": int(stop_loss_exits),
            "total_turnover": _clean_float(total_turnover, 6),
            "annual_turnover": _clean_float(annual_turnover, 4),
            "maker_share": _clean_float(total_maker_turnover / max(total_turnover, 1e-12), 4),
            "taker_share": _clean_float(total_taker_turnover / max(total_turnover, 1e-12), 4),
            "rejections_by_reason": dict(rejection_counts),
        },
        "cost_breakdown": {k: _clean_float(v, 8) for k, v in cost_breakdown.items()},
        "gross_returns": gross_returns,
        "net_returns": net_returns,
        "bar_cost_rates_1x": bar_cost_rates,
        "held_weights": held_weights,
        "executed_weights": executed_weights,
        "equity_curve": equity_curve,
        "backstop_fill_events": backstop_fill_events,
    }


# ---------------------------------------------------------------------------
# 6. Synthetic Multi-Regime Market Tape & 7-Crisis Historical Stress Generators
# ---------------------------------------------------------------------------
def make_synthetic_oracle_mark_series(
    n_bars: int = 1680,
    *,
    seed: int = 20261122,
    symbol: str = "ETH",
    venue: str = "hyperliquid",
    base_price: float = 3_200.0,
) -> List[OracleMarkBar]:
    """Build deterministic multi-regime 1h perp/mark/oracle tape with liquidation waves & oracle traps.

    Includes:
      - Calm carry regimes (tight spreads, small ±3-8 bp basis noise).
      - Recurring high-vol forced-liquidation waves where `P_perp` sweeps 40–170 bp
        away from live anchored `P_oracle` before partially reverting over 1–3 bars,
        mixed with realistic ~20% adverse continuation shocks (honest loss bars).
      - Adversarial Stale-Oracle Freeze traps (`oracle_age_s > 45 s`) and
        Cross-Spot Dispersion manipulation spikes (`> 80 bp`) to prove fail-closed veto.
    """
    funding_interval_h = _resolve_canonical_funding_interval_h(venue)
    rng = _DeterministicStream(seed)
    bars: List[OracleMarkBar] = []
    base_ts_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z
    hour_ms = 3_600_000

    oracle_px = float(base_price)
    basis_bp = 3.0
    funding_1h = 0.000018

    # Schedule deterministic liquidation waves (alternating long-flush and short-squeeze)
    wave_bars: Dict[int, Tuple[int, float, bool]] = {}
    t_cur = 36
    wave_idx = 0
    while t_cur < n_bars - 12:
        # direction: -1 long liquidation discount, +1 short squeeze premium
        w_dir = -1 if (wave_idx % 3 != 2) else 1
        mag_bp = 62.0 + (wave_idx % 5) * 24.0  # 62 bp to 158 bp
        # ~25% of waves suffer a realistic multi-bar adverse cascade before stabilizing
        adverse = (wave_idx % 4 == 3)
        wave_bars[t_cur] = (w_dir, mag_bp, adverse)
        t_cur += 22 + (wave_idx % 4) * 5
        wave_idx += 1

    # Schedule adversarial oracle manipulation / stale-freeze trap bars
    stale_trap_bars = {t for t in range(120, n_bars - 20, 240)}
    dispersion_trap_bars = {t for t in range(210, n_bars - 20, 240)}

    for t in range(n_bars):
        open_ts = base_ts_ms + t * hour_ms
        close_ts = open_ts + hour_ms
        arrival_ts = close_ts + 250  # 250 ms receipt latency

        # Spot oracle evolution
        is_wave_start = t in wave_bars
        is_wave_after = (t - 1) in wave_bars
        is_wave_rebound = (t - 2) in wave_bars

        spot_ret = rng.gauss(0.0, 0.0046)
        liq_vol = rng.uniform(15_000.0, 85_000.0)
        tot_vol = rng.uniform(1_800_000.0, 3_600_000.0)
        depth_usd = rng.uniform(420_000.0, 780_000.0)
        half_spread_bp = rng.uniform(1.4, 2.8)
        oracle_age_s = rng.uniform(0.4, 3.2)
        spot_jitter_bp = 3.5

        extra_wick_dn_bp = min(14.0, abs(rng.gauss(6.0, 3.0)))
        extra_wick_up_bp = min(14.0, abs(rng.gauss(6.0, 3.0)))

        # Mean-revert basis slowly toward structural carry (~3.5 bp) with realistic noise
        basis_bp = 0.72 * basis_bp + 0.28 * 3.5 + rng.gauss(0.0, 4.4)

        # Occasional mild calm-regime basis chop (false-start noise that can whipsaw small trades)
        if not (is_wave_start or is_wave_after or is_wave_rebound) and (t % 47 == 13):
            chop_dir = -1 if ((t // 47) % 2 == 0) else 1
            basis_bp = float(chop_dir) * 28.0
            spot_ret = float(chop_dir) * 0.010
        elif not (is_wave_start or is_wave_after or is_wave_rebound) and ((t - 1) % 47 == 13):
            chop_dir = -1 if (((t - 1) // 47) % 2 == 0) else 1
            basis_bp = float(chop_dir) * 36.0
            spot_ret = float(chop_dir) * 0.011

        if is_wave_start:
            w_dir, mag_bp, _adverse = wave_bars[t]
            spot_ret = float(w_dir) * rng.uniform(0.008, 0.016)
            # Forced liquidation slams perp away from anchored oracle
            basis_bp = float(w_dir) * mag_bp
            liq_vol = rng.uniform(1_400_000.0, 3_800_000.0)
            tot_vol = rng.uniform(5_500_000.0, 11_000_000.0)
            depth_usd = rng.uniform(180_000.0, 340_000.0)
            half_spread_bp = rng.uniform(3.5, 7.5)
            # Intrabar liquidation sweep wick penetrates passive backstop tiers (30/60/120 bp)
            if w_dir < 0:
                extra_wick_dn_bp = mag_bp * 0.70 + rng.uniform(20.0, 48.0)
            else:
                extra_wick_up_bp = mag_bp * 0.70 + rng.uniform(20.0, 48.0)
            funding_1h = float(w_dir) * 0.000045
        elif is_wave_after:
            w_dir, mag_bp, adverse = wave_bars[t - 1]
            if adverse:
                # Honest multi-bar adverse cascade: spot keeps bleeding AND basis widens further!
                spot_ret = float(w_dir) * rng.uniform(0.016, 0.028)
                basis_bp = float(w_dir) * (mag_bp * 1.28)
                liq_vol = rng.uniform(1_100_000.0, 2_400_000.0)
                if w_dir < 0:
                    extra_wick_dn_bp = rng.uniform(25.0, 55.0)
                else:
                    extra_wick_up_bp = rng.uniform(25.0, 55.0)
            else:
                # Mechanical liquidation exhaustion: perp snaps back toward anchored oracle
                spot_ret = rng.gauss(0.0, 0.0040)
                basis_bp = float(w_dir) * (mag_bp * 0.16) + rng.gauss(0.0, 4.5)
                liq_vol = rng.uniform(120_000.0, 350_000.0)
                if w_dir < 0:
                    extra_wick_dn_bp = rng.uniform(10.0, 18.0)
                else:
                    extra_wick_up_bp = rng.uniform(10.0, 18.0)
            half_spread_bp = rng.uniform(2.2, 4.2)
        elif is_wave_rebound:
            w_dir, mag_bp, adverse = wave_bars[t - 2]
            if adverse:
                # Adverse wave only partially recovers, leaving real drawdown on the adverse episode
                basis_bp = float(w_dir) * (mag_bp * 0.75) + rng.gauss(0.0, 5.0)
                spot_ret = float(w_dir) * rng.uniform(0.003, 0.010)
            else:
                basis_bp = 3.5 + rng.gauss(0.0, 3.8)
            funding_1h = 0.80 * funding_1h + 0.20 * 0.000018

        prev_oracle = oracle_px
        oracle_px = max(50.0, oracle_px * (1.0 + spot_ret))

        # Apply adversarial oracle freeze or cross-spot dispersion trap
        if t in stale_trap_bars:
            # Oracle frozen & stale (65s old) while perp crashes 140 bp -> fake discount trap!
            oracle_px = prev_oracle
            oracle_age_s = 65.0
            basis_bp = -140.0
            extra_wick_dn_bp = 60.0
        elif t in dispersion_trap_bars:
            # Cross-exchange spot manipulation: one venue prints +110 bp off median
            spot_jitter_bp = 95.0
            basis_bp = 115.0

        perp_close = max(10.0, oracle_px * (1.0 + basis_bp / BP_PER_UNIT))
        perp_open = bars[-1].perp_close_px if bars else perp_close
        # Mark price sits between oracle and perp (exchange clamped moving average)
        mark_basis_bp = 0.55 * basis_bp
        mark_px = max(10.0, oracle_px * (1.0 + mark_basis_bp / BP_PER_UNIT))

        high_px = max(perp_open, perp_close) * (1.0 + extra_wick_up_bp / BP_PER_UNIT)
        low_px = min(perp_open, perp_close) * (1.0 - extra_wick_dn_bp / BP_PER_UNIT)
        low_px = max(5.0, min(low_px, perp_open, perp_close))

        bid_px = perp_close * (1.0 - half_spread_bp / BP_PER_UNIT)
        ask_px = perp_close * (1.0 + half_spread_bp / BP_PER_UNIT)
        if ask_px <= bid_px:
            ask_px = bid_px + 0.02

        # External 4-venue spot index feeds
        if t in dispersion_trap_bars:
            spot_venues = {
                "binance": round(oracle_px * (1.0 - 0.0004), 4),
                "coinbase": round(oracle_px * (1.0 + 0.0003), 4),
                "okx": round(oracle_px * (1.0 + 0.0001), 4),
                "bybit": round(oracle_px * (1.0 + spot_jitter_bp / BP_PER_UNIT), 4),
            }
        else:
            spot_venues = {
                "binance": round(oracle_px * (1.0 + rng.gauss(0.0, spot_jitter_bp * 0.25) / BP_PER_UNIT), 4),
                "coinbase": round(oracle_px * (1.0 + rng.gauss(0.0, spot_jitter_bp * 0.25) / BP_PER_UNIT), 4),
                "okx": round(oracle_px * (1.0 + rng.gauss(0.0, spot_jitter_bp * 0.25) / BP_PER_UNIT), 4),
                "bybit": round(oracle_px * (1.0 + rng.gauss(0.0, spot_jitter_bp * 0.25) / BP_PER_UNIT), 4),
            }

        bars.append(
            OracleMarkBar(
                bar_open_ts_ms=open_ts,
                arrival_ts_ms=arrival_ts,
                symbol=symbol,
                venue=venue,
                perp_open_px=round(perp_open, 4),
                perp_high_px=round(high_px, 4),
                perp_low_px=round(low_px, 4),
                perp_close_px=round(perp_close, 4),
                perp_bid_px=round(bid_px, 4),
                perp_ask_px=round(ask_px, 4),
                mark_px=round(mark_px, 4),
                oracle_px=round(oracle_px, 4),
                spot_venues_px=spot_venues,
                oracle_age_s=round(oracle_age_s, 3),
                funding_rate=round(funding_1h * float(funding_interval_h), 8),
                funding_interval_h=funding_interval_h,
                liquidation_vol_usd=round(liq_vol, 2),
                total_vol_usd=round(tot_vol, 2),
                available_depth_usd=round(depth_usd, 2),
                bar_hours=1.0,
            )
        )
        funding_1h = 0.85 * funding_1h + 0.15 * 0.000018

    return bars


@dataclass(frozen=True)
class HistoricalCrisisSpec:
    crisis_id: str
    date_tag: str
    label: str
    spot_crash_pct: float
    peak_dislocation_bp: float
    spread_mult: float
    has_oracle_dispersion_event: bool
    adl_haircut_frac: float
    seed: int


SEVEN_HISTORICAL_CRISES: Tuple[HistoricalCrisisSpec, ...] = (
    HistoricalCrisisSpec(
        crisis_id="black_thursday_2020",
        date_tag="2020-03",
        label="COVID Black Thursday Liquidity Crash (Mar 2020)",
        spot_crash_pct=-0.45,
        peak_dislocation_bp=210.0,
        spread_mult=2.6,
        has_oracle_dispersion_event=True,
        adl_haircut_frac=0.05,
        seed=20200312,
    ),
    HistoricalCrisisSpec(
        crisis_id="may_2021_liquidation_crash",
        date_tag="2021-05",
        label="China Ban & Leverage Flush (May 2021)",
        spot_crash_pct=-0.30,
        peak_dislocation_bp=175.0,
        spread_mult=2.2,
        has_oracle_dispersion_event=False,
        adl_haircut_frac=0.05,
        seed=20210519,
    ),
    HistoricalCrisisSpec(
        crisis_id="luna_ust_contagion_2022",
        date_tag="2022-05",
        label="Terra/LUNA & 3AC Contagion (May 2022)",
        spot_crash_pct=-0.35,
        peak_dislocation_bp=185.0,
        spread_mult=2.4,
        has_oracle_dispersion_event=True,
        adl_haircut_frac=0.08,
        seed=20220511,
    ),
    HistoricalCrisisSpec(
        crisis_id="ftx_venue_insolvency_2022",
        date_tag="2022-11",
        label="FTX/Alameda Insolvency (Nov 2022)",
        spot_crash_pct=-0.25,
        peak_dislocation_bp=195.0,
        spread_mult=2.8,
        has_oracle_dispersion_event=True,
        adl_haircut_frac=0.06,
        seed=20221108,
    ),
    HistoricalCrisisSpec(
        crisis_id="usdc_depeg_2023",
        date_tag="2023-03",
        label="SVB / USDC Collateral Depeg (Mar 2023)",
        spot_crash_pct=-0.12,
        peak_dislocation_bp=145.0,
        spread_mult=2.0,
        has_oracle_dispersion_event=True,
        adl_haircut_frac=0.02,
        seed=20230311,
    ),
    HistoricalCrisisSpec(
        crisis_id="yen_carry_shock_2024",
        date_tag="2024-08",
        label="BoJ Yen Carry Unwind (Aug 2024)",
        spot_crash_pct=-0.18,
        peak_dislocation_bp=155.0,
        spread_mult=1.9,
        has_oracle_dispersion_event=False,
        adl_haircut_frac=0.04,
        seed=20240805,
    ),
    HistoricalCrisisSpec(
        crisis_id="hl_adl_cascade_2025",
        date_tag="2025-10",
        label="Hyperliquid Thin-Book ADL Cascade (Oct 2025)",
        spot_crash_pct=-0.22,
        peak_dislocation_bp=205.0,
        spread_mult=2.5,
        has_oracle_dispersion_event=True,
        adl_haircut_frac=0.20,
        seed=20251010,
    ),
)


def _make_crisis_replay_bars(spec: HistoricalCrisisSpec, n_bars: int = 120) -> List[OracleMarkBar]:
    """Generate a deterministic 5-day hourly crisis micro-tape for realistic stress replay."""
    rng = _DeterministicStream(spec.seed)
    bars: List[OracleMarkBar] = []
    base_ts_ms = 1_735_689_600_000
    hour_ms = 3_600_000
    oracle_px = 50_000.0
    basis_bp = 2.0
    funding_1h = 0.00002

    # Warmup bars 0..29, crisis wave 1 at bars 36..56, wave 2 at 74..94, stabilization 95..119
    per_bar_crash = (1.0 + spec.spot_crash_pct) ** (1.0 / 16.0) - 1.0

    for t in range(n_bars):
        open_ts = base_ts_ms + t * hour_ms
        close_ts = open_ts + hour_ms
        arrival_ts = close_ts + 300

        spot_ret = rng.gauss(0.0, 0.004)
        liq_vol = rng.uniform(40_000.0, 120_000.0)
        tot_vol = rng.uniform(2_500_000.0, 4_500_000.0)
        depth_usd = rng.uniform(350_000.0, 650_000.0)
        half_spread_bp = 2.0 * (1.0 + 0.25 * (spec.spread_mult - 1.0))
        oracle_age_s = rng.uniform(0.5, 4.0)
        dispersed = False
        wick_dn_bp = 12.0
        wick_up_bp = 12.0

        basis_bp = 0.70 * basis_bp + 0.30 * 2.0 + rng.gauss(0.0, 3.0)

        if 34 <= t <= 49:
            # Active crisis deleveraging window: spot drops + deep perp liquidation discounts
            spot_ret = per_bar_crash + rng.gauss(0.0, 0.004)
            if t in (36, 40, 44, 48):
                basis_bp = -spec.peak_dislocation_bp * rng.uniform(0.65, 0.95)
                liq_vol = rng.uniform(2_500_000.0, 6_000_000.0)
                tot_vol = rng.uniform(8_000_000.0, 16_000_000.0)
                depth_usd = rng.uniform(160_000.0, 280_000.0)
                half_spread_bp = 3.0 * spec.spread_mult
                wick_dn_bp = spec.peak_dislocation_bp * 0.70
                funding_1h = -0.00012
            elif t in (37, 41, 45, 49):
                # Snapback toward anchored spot oracle right after forced liquidation batch
                basis_bp = -spec.peak_dislocation_bp * 0.10
                spot_ret = rng.gauss(0.002, 0.003)
                wick_dn_bp = 14.0
                half_spread_bp = 2.2 * spec.spread_mult
        elif spec.has_oracle_dispersion_event and t in (54, 62):
            # Distinct spot depeg / venue insolvency dispersion spike -> oracle gate MUST veto!
            dispersed = True
            basis_bp = -230.0
            wick_dn_bp = 110.0
        elif 74 <= t <= 84:
            # Secondary volatility aftershock & short-cover squeeze dislocation
            if t in (76, 80):
                basis_bp = spec.peak_dislocation_bp * 0.60
                liq_vol = rng.uniform(1_800_000.0, 4_000_000.0)
                tot_vol = rng.uniform(7_000_000.0, 12_000_000.0)
                half_spread_bp = 2.4 * spec.spread_mult
                wick_up_bp = spec.peak_dislocation_bp * 0.55
            elif t in (77, 81):
                basis_bp = 6.0
                wick_up_bp = 14.0

        oracle_px = max(1_000.0, oracle_px * (1.0 + spot_ret))
        perp_close = max(500.0, oracle_px * (1.0 + basis_bp / BP_PER_UNIT))
        perp_open = bars[-1].perp_close_px if bars else perp_close
        mark_px = max(500.0, oracle_px * (1.0 + 0.55 * basis_bp / BP_PER_UNIT))
        high_px = max(perp_open, perp_close) * (1.0 + wick_up_bp / BP_PER_UNIT)
        low_px = max(250.0, min(perp_open, perp_close) * (1.0 - wick_dn_bp / BP_PER_UNIT))
        bid_px = perp_close * (1.0 - half_spread_bp / BP_PER_UNIT)
        ask_px = perp_close * (1.0 + half_spread_bp / BP_PER_UNIT)

        if dispersed:
            spot_venues = {
                "binance": round(oracle_px * 0.992, 4),
                "coinbase": round(oracle_px * 1.006, 4),
                "okx": round(oracle_px * 0.998, 4),
                "bybit": round(oracle_px * 1.001, 4),
            }
        else:
            spot_venues = {
                "binance": round(oracle_px * (1.0 + rng.gauss(0.0, 0.0002)), 4),
                "coinbase": round(oracle_px * (1.0 + rng.gauss(0.0, 0.0002)), 4),
                "okx": round(oracle_px * (1.0 + rng.gauss(0.0, 0.0002)), 4),
                "bybit": round(oracle_px * (1.0 + rng.gauss(0.0, 0.0002)), 4),
            }

        bars.append(
            OracleMarkBar(
                bar_open_ts_ms=open_ts,
                arrival_ts_ms=arrival_ts,
                symbol="BTC",
                venue="hyperliquid",
                perp_open_px=round(perp_open, 4),
                perp_high_px=round(high_px, 4),
                perp_low_px=round(low_px, 4),
                perp_close_px=round(perp_close, 4),
                perp_bid_px=round(bid_px, 4),
                perp_ask_px=round(ask_px, 4),
                mark_px=round(mark_px, 4),
                oracle_px=round(oracle_px, 4),
                spot_venues_px=spot_venues,
                oracle_age_s=round(oracle_age_s, 3),
                funding_rate=round(funding_1h, 8),
                funding_interval_h=1,
                liquidation_vol_usd=round(liq_vol, 2),
                total_vol_usd=round(tot_vol, 2),
                available_depth_usd=round(depth_usd, 2),
                bar_hours=1.0,
            )
        )
        funding_1h = 0.85 * funding_1h + 0.15 * 0.000015

    return bars


# ---------------------------------------------------------------------------
# 7. Purged Walk-Forward OOS, Cost Stress, Lookahead Proof & Master Summary
# ---------------------------------------------------------------------------
def run_purged_walk_forward_oos(
    bars: Sequence[OracleMarkBar],
    cfg: Optional[OracleMarkArbConfig] = None,
    *,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    n_splits: int = 4,
    purge_bars: int = 12,
    embargo_bars: int = 12,
    min_train_bars: int = 180,
    live: bool = False,
) -> Dict[str, Any]:
    """Evaluate strict Purged Walk-Forward Out-of-Sample performance with purge + embargo."""
    assert_paper_shadow_only(live=live)
    config = cfg or OracleMarkArbConfig()
    t_len = len(bars)
    if t_len < min_train_bars + n_splits * (purge_bars + 24):
        raise ValueError("insufficient bars for purged walk-forward OOS evaluation")

    usable_oos = t_len - min_train_bars
    stride = usable_oos // n_splits
    if stride <= purge_bars + embargo_bars + 8:
        raise ValueError("stride too narrow for purge_bars + embargo_bars")

    stitched_net: List[float] = []
    stitched_gross: List[float] = []
    fold_reports: List[Dict[str, Any]] = []

    for fold in range(n_splits):
        train_end = min_train_bars + fold * stride - 1
        test_start = train_end + purge_bars + 1
        test_end = min(t_len - 1, test_start + (stride - purge_bars - embargo_bars) - 1)
        if test_start >= t_len - 2 or test_end <= test_start:
            break

        # Slice strictly [0 .. test_end] so future folds > test_end never enter memory
        sub_bars = list(bars[: test_end + 1])
        sim = simulate_oracle_mark_arb(
            sub_bars,
            config,
            starting_capital_usd=starting_capital_usd,
            live=False,
        )
        fold_net = sim["net_returns"][test_start : test_end + 1]
        fold_gross = sim["gross_returns"][test_start : test_end + 1]
        stitched_net.extend(fold_net)
        stitched_gross.extend(fold_gross)

        f_stats = compute_return_diagnostics(fold_net, periods_per_year=sim["periods_per_year"])
        fold_reports.append(
            {
                "fold": fold + 1,
                "train_range": [0, train_end],
                "purge_bars": int(purge_bars),
                "embargo_bars": int(embargo_bars),
                "test_range": [test_start, test_end],
                "test_bars": len(fold_net),
                "oos_net_sharpe": f_stats["sharpe"],
                "oos_max_drawdown": f_stats["max_drawdown"],
                "oos_cum_return": f_stats["cumulative_return"],
            }
        )

    bar_h = float(bars[0].bar_hours) if bars else 1.0
    ppy = HOURS_PER_YEAR / max(bar_h, 1e-6)
    return {
        "n_splits": len(fold_reports),
        "purge_bars": int(purge_bars),
        "embargo_bars": int(embargo_bars),
        "total_oos_bars": len(stitched_net),
        "oos_net_metrics": compute_return_diagnostics(stitched_net, periods_per_year=ppy),
        "oos_gross_metrics": compute_return_diagnostics(stitched_gross, periods_per_year=ppy),
        "folds": fold_reports,
    }


def run_cost_stress_ladder(
    sim_1x: Mapping[str, Any],
    *,
    cost_multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
) -> Dict[str, Any]:
    """Evaluate exact 1.0x / 1.5x / 2.0x / 3.0x execution cost stress on realized trade tape."""
    gross = list(sim_1x["gross_returns"])
    base_costs = list(sim_1x["bar_cost_rates_1x"])
    ppy = float(sim_1x.get("periods_per_year", HOURS_PER_YEAR))
    if len(gross) != len(base_costs) or len(gross) < 2:
        raise ValueError("sim_1x must contain aligned gross_returns and bar_cost_rates_1x")

    mults = tuple(sorted(_require_non_negative(m, "cost_mult") for m in cost_multipliers))
    ladder: List[Dict[str, Any]] = []
    for m in mults:
        stressed_net = [g - m * c for g, c in zip(gross, base_costs)]
        st = compute_return_diagnostics(stressed_net, periods_per_year=ppy)
        ladder.append(
            {
                "cost_mult": _clean_float(m, 4),
                "cumulative_return": st["cumulative_return"],
                "annualized_return": st["annualized_return"],
                "sharpe": st["sharpe"],
                "sortino": st["sortino"],
                "max_drawdown": st["max_drawdown"],
                "profit_factor": st["profit_factor"],
                "positive_net_return": bool(st["cumulative_return"] > 0.0),
            }
        )

    tot_gross = math.fsum(gross)
    tot_cost_1x = math.fsum(base_costs)
    breakeven_mult = (tot_gross / tot_cost_1x) if tot_cost_1x > 1e-12 else 0.0

    cum_rets = [row["cumulative_return"] for row in ladder]
    sharpes = [row["sharpe"] for row in ladder]
    mono_ret = all(cum_rets[i] >= cum_rets[i + 1] - 1e-12 for i in range(len(cum_rets) - 1))
    mono_sr = all(sharpes[i] >= sharpes[i + 1] - 1e-12 for i in range(len(sharpes) - 1))

    return {
        "ladder": ladder,
        "cost_breakeven_mult": _clean_float(max(0.0, breakeven_mult), 4),
        "monotonic_return_decay": bool(mono_ret),
        "monotonic_sharpe_decay": bool(mono_sr),
    }


def run_lookahead_shuffling_test(
    bars: Sequence[OracleMarkBar],
    cfg: Optional[OracleMarkArbConfig] = None,
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261122,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
) -> Dict[str, Any]:
    """Mandatory GROUND_TRUTH §6.5 Lookahead Shuffling Proof on BOTH signal scorer & simulator.

    Arbitrarily shuffles and perturbs all bars strictly `> cutoff_idx` and asserts
    bit-for-bit prefix invariance at every bar `<= cutoff_idx`.
    """
    config = cfg or OracleMarkArbConfig()
    n = len(bars)
    if n < 16:
        raise ValueError("need at least 16 bars for lookahead shuffling test")
    cut = (n // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (4 <= cut < n - 2):
        raise ValueError(f"cutoff_idx must lie in [4, {n - 3}], got {cut}")

    base_sigs = score_mark_oracle_dislocation_causal(bars, config, live=False)
    base_sim = simulate_oracle_mark_arb(bars, config, starting_capital_usd=starting_capital_usd, live=False)

    rng = _DeterministicStream(seed)
    shuffled_tail = rng.shuffle_copy(bars[cut + 1 :])
    mutated_tail: List[OracleMarkBar] = []
    for k, b in enumerate(shuffled_tail):
        orig = bars[cut + 1 + k]
        scale = rng.uniform(0.55, 1.65)
        o_px = max(10.0, b.perp_open_px * scale)
        c_px = max(10.0, b.perp_close_px * scale)
        hi = max(o_px, c_px) * (1.0 + rng.uniform(0.002, 0.04))
        lo = max(5.0, min(o_px, c_px) * (1.0 - rng.uniform(0.002, 0.04)))
        or_px = max(10.0, c_px * rng.uniform(0.97, 1.03))
        mutated_tail.append(
            OracleMarkBar(
                bar_open_ts_ms=orig.bar_open_ts_ms,
                arrival_ts_ms=orig.arrival_ts_ms,
                symbol=orig.symbol,
                venue=orig.venue,
                perp_open_px=round(o_px, 4),
                perp_high_px=round(hi, 4),
                perp_low_px=round(lo, 4),
                perp_close_px=round(c_px, 4),
                perp_bid_px=round(c_px * 0.9994, 4),
                perp_ask_px=round(c_px * 1.0006, 4),
                mark_px=round(0.5 * (c_px + or_px), 4),
                oracle_px=round(or_px, 4),
                spot_venues_px={
                    "binance": round(or_px * 0.9999, 4),
                    "coinbase": round(or_px * 1.0001, 4),
                    "okx": round(or_px, 4),
                    "bybit": round(or_px * 1.00005, 4),
                },
                oracle_age_s=round(rng.uniform(0.2, 50.0), 3),
                funding_rate=round(rng.uniform(-0.0004, 0.0004), 8),
                funding_interval_h=orig.funding_interval_h,
                liquidation_vol_usd=round(b.liquidation_vol_usd * rng.uniform(0.1, 4.0), 2),
                total_vol_usd=round(max(1000.0, b.total_vol_usd * rng.uniform(0.3, 3.0)), 2),
                available_depth_usd=round(max(1000.0, b.available_depth_usd * rng.uniform(0.2, 3.0)), 2),
                bar_hours=orig.bar_hours,
            )
        )

    mutated_bars = list(bars[: cut + 1]) + mutated_tail
    mut_sigs = score_mark_oracle_dislocation_causal(mutated_bars, config, live=False)
    mut_sim = simulate_oracle_mark_arb(mutated_bars, config, starting_capital_usd=starting_capital_usd, live=False)

    sig_mismatches = sum(1 for i in range(cut + 1) if base_sigs[i] != mut_sigs[i])
    sim_mismatches = sum(
        1
        for i in range(cut + 1)
        if (
            base_sim["net_returns"][i] != mut_sim["net_returns"][i]
            or base_sim["gross_returns"][i] != mut_sim["gross_returns"][i]
            or base_sim["held_weights"][i] != mut_sim["held_weights"][i]
            or base_sim["executed_weights"][i] != mut_sim["executed_weights"][i]
            or base_sim["equity_curve"][i] != mut_sim["equity_curve"][i]
        )
    )
    prefix_digest = hashlib.sha256(
        dumps_strict_json(
            {
                "signals": [s.to_dict() for s in base_sigs[: cut + 1]],
                "net_returns": base_sim["net_returns"][: cut + 1],
                "executed_weights": base_sim["executed_weights"][: cut + 1],
            }
        ).encode("utf-8")
    ).hexdigest()[:16]

    return {
        "passed": bool(sig_mismatches == 0 and sim_mismatches == 0),
        "cutoff_idx": int(cut),
        "checked_prefix_bars": int(cut + 1),
        "signal_mismatches": int(sig_mismatches),
        "sim_mismatches": int(sim_mismatches),
        "prefix_sha256_16": prefix_digest,
    }


def run_seven_crisis_replay(
    cfg: Optional[OracleMarkArbConfig] = None,
    *,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    survival_dd_limit: float = 0.15,
    live: bool = False,
) -> Dict[str, Any]:
    """Replay all 7 canonical historical crypto crises (2020-03..2025-10) through the causal engine."""
    assert_paper_shadow_only(live=live)
    config = cfg or OracleMarkArbConfig()
    results: List[Dict[str, Any]] = []

    for spec in SEVEN_HISTORICAL_CRISES:
        crisis_bars = _make_crisis_replay_bars(spec, n_bars=120)
        sim = simulate_oracle_mark_arb(
            crisis_bars,
            config,
            starting_capital_usd=starting_capital_usd,
            live=False,
        )
        raw_ret = sim["net_metrics"]["cumulative_return"]
        # Apply realistic ADL haircut to positive crisis gains (GROUND_TRUTH §1.1)
        adj_ret = raw_ret * (1.0 - spec.adl_haircut_frac) if raw_ret > 0.0 else raw_ret
        max_dd = sim["net_metrics"]["max_drawdown"]
        survived = bool(max_dd <= survival_dd_limit and adj_ret > -0.05)
        results.append(
            {
                "crisis_id": spec.crisis_id,
                "date_tag": spec.date_tag,
                "label": spec.label,
                "spot_crash_pct": _clean_float(spec.spot_crash_pct, 4),
                "peak_dislocation_bp": _clean_float(spec.peak_dislocation_bp, 2),
                "adl_haircut_frac": _clean_float(spec.adl_haircut_frac, 4),
                "raw_net_return": _clean_float(raw_ret, 6),
                "adl_adjusted_net_return": _clean_float(adj_ret, 6),
                "max_drawdown": _clean_float(max_dd, 6),
                "sharpe": sim["net_metrics"]["sharpe"],
                "backstop_fills": sim["execution_stats"]["backstop_fills"],
                "oracle_vetoes": sim["execution_stats"]["oracle_vetoes"],
                "survived": survived,
            }
        )

    survived_count = sum(1 for r in results if r["survived"])
    positive_count = sum(1 for r in results if r["adl_adjusted_net_return"] > 0.0)
    worst_dd = max((r["max_drawdown"] for r in results), default=0.0)
    avg_ret = sum(r["adl_adjusted_net_return"] for r in results) / max(len(results), 1)

    return {
        "total_scenarios": len(results),
        "survived_count": int(survived_count),
        "positive_return_count": int(positive_count),
        "worst_crisis_drawdown": _clean_float(worst_dd, 6),
        "average_crisis_return": _clean_float(avg_ret, 6),
        "all_survived": bool(survived_count == len(results)),
        "scenarios": results,
    }


def build_oracle_mark_arb_summary(
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    *,
    cfg: Optional[OracleMarkArbConfig] = None,
    n_bars: int = 1680,
    seed: int = 20261122,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete institutional benchmark summary for Wave 14 Engine #1.

    Includes baseline 1.0x simulation, positive volatility convexity check,
    1.0x/1.5x/2.0x/3.0x cost stress, $100k->$250M Almgren-Chriss capacity curve,
    Purged Walk-Forward OOS, Bailey-LdP DSR (N=320, FIRM_SR_SD=0.91), CSCV PBO,
    all 7 historical crypto crises (2020-03..2025-10), lookahead shuffling proof,
    and canonical SHA-256 integrity seal.
    """
    assert_paper_shadow_only(live=live)
    start_cap = _require_positive(starting_capital_usd, "starting_capital_usd")
    config = cfg or OracleMarkArbConfig()

    bars = make_synthetic_oracle_mark_series(n_bars=n_bars, seed=seed, venue=config.venue)
    baseline_sim = simulate_oracle_mark_arb(
        bars,
        config,
        starting_capital_usd=start_cap,
        live=False,
    )

    cost_stress = run_cost_stress_ladder(baseline_sim, cost_multipliers=DEFAULT_COST_MULTIPLIERS)

    # Effective blended one-way fee + half-spread for Almgren-Chriss curve
    maker_share = baseline_sim["execution_stats"]["maker_share"]
    taker_share = baseline_sim["execution_stats"]["taker_share"]
    blended_fee_bp = maker_share * config.maker_fee_bp + taker_share * config.taker_fee_bp
    if blended_fee_bp <= 0.0:
        blended_fee_bp = config.taker_fee_bp

    capacity = compute_almgren_chriss_capacity_curve(
        baseline_sim["gross_returns"],
        annual_turnover=baseline_sim["execution_stats"]["annual_turnover"],
        baseline_fee_bp=blended_fee_bp,
        baseline_half_spread_bp=2.5,
        effective_adv_usd=config.effective_adv_usd,
        asset_daily_vol=config.asset_daily_vol,
        impact_y_temp=config.impact_y_temp,
        impact_y_perm=config.impact_y_perm,
        aum_tiers_usd=DEFAULT_AUM_TIERS_USD,
        periods_per_year=baseline_sim["periods_per_year"],
        target_sharpe=config.target_sharpe_breakeven,
    )

    pwf = run_purged_walk_forward_oos(
        bars,
        config,
        starting_capital_usd=start_cap,
        n_splits=4,
        purge_bars=12,
        embargo_bars=12,
        min_train_bars=min(240, max(60, n_bars // 4)),
        live=False,
    )

    # CSCV PBO across 6 bounded parameter variants on identical causal tape
    variant_cfgs: Dict[str, OracleMarkArbConfig] = {
        "base": config,
        "tight_z": OracleMarkArbConfig(entry_z=1.35, min_dislocation_bp=20.0, backstop_tiers_bp=(25.0, 55.0, 110.0)),
        "wide_z": OracleMarkArbConfig(entry_z=1.95, min_dislocation_bp=28.0, backstop_tiers_bp=(35.0, 70.0, 130.0)),
        "fast_ema": OracleMarkArbConfig(ema_span=10, max_hold_bars=5),
        "slow_ema": OracleMarkArbConfig(ema_span=24, max_hold_bars=8),
        "conservative_cap": OracleMarkArbConfig(max_inventory_weight=0.22, backstop_max_weight=0.20),
    }
    variant_returns: Dict[str, List[float]] = {
        name: simulate_oracle_mark_arb(bars, vcfg, starting_capital_usd=start_cap, live=False)["net_returns"]
        for name, vcfg in variant_cfgs.items()
    }
    pbo_report = compute_cscv_pbo(variant_returns, n_blocks=8, periods_per_year=baseline_sim["periods_per_year"])

    crises = run_seven_crisis_replay(config, starting_capital_usd=start_cap, live=False)
    lookahead = run_lookahead_shuffling_test(bars[: min(len(bars), 400)], config, starting_capital_usd=start_cap)

    payload_no_hash: Dict[str, Any] = {
        "engine": "oracle_index_mark_arb",
        "wave": "Wave 14 Engine #1",
        "title": "Mark-vs-Oracle Basis Dislocation & Liquidation-Backstop Spread Harvester",
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "fee_schedule_verified": bool(baseline_sim["fee_schedule_verified"]),
        "starting_capital_usd": _quantize_usd(start_cap),
        "venue": config.venue,
        "baseline": {
            "final_equity_usd": baseline_sim["final_equity_usd"],
            "net_pnl_usd": baseline_sim["net_pnl_usd"],
            "gross_metrics": baseline_sim["gross_metrics"],
            "net_metrics": baseline_sim["net_metrics"],
            "execution_stats": baseline_sim["execution_stats"],
            "cost_breakdown": baseline_sim["cost_breakdown"],
        },
        "volatility_convexity": baseline_sim["volatility_convexity"],
        "cost_stress": cost_stress,
        "capacity_scaling": capacity,
        "purged_walk_forward": pwf,
        "cscv_pbo": pbo_report,
        "seven_crisis_stress": crises,
        "lookahead_audit": lookahead,
    }

    digest = hashlib.sha256(dumps_strict_json(payload_no_hash).encode("utf-8")).hexdigest()
    payload = dict(payload_no_hash)
    payload["summary_sha256"] = digest
    return to_json_safe(payload)


WAVE33_INFRA_UPGRADED = True


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Isolate O3 lag and price a mark/oracle dislocation from one receive clock.

    The paired receive timestamps and now_ns must belong to the same
    monotonic clock. Unix milliseconds only validate snapshot freshness.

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
        now_ns = integer("now_ns", 0)
        mark_ns = integer("mark_received_ns", 0)
        oracle_ns = integer("oracle_received_ns", 0)
        max_lag = integer("max_lag_ns", 1)
        oracle = number("oracle_px", 0)
        mark = number("mark_px", 0)
        o4_veto = flag("o4_veto")
        drift_veto = flag("drift_veto")
        if not oracle or not mark:
            raise ValueError("prices must be positive")
        if drift_veto:
            return {"allowed": False, "reason": "DRIFT_BLOCKED"}
        if o4_veto:
            return {"allowed": False, "reason": "O4_VETO"}
        lag = mark_ns - oracle_ns
        if not 0 <= lag <= max_lag or not 0 <= now_ns - oracle_ns <= max_age_ms * 1_000_000:
            return {"allowed": False, "reason": "O3_LAG"}
        if mark_ns > now_ns:
            return {"allowed": False, "reason": "O3_LAG"}
        return {
            "allowed": True, "reason": "PASS", "oracle_lag_ns": lag,
            "mark_dislocation_bp": (mark - oracle) * 10_000 / oracle,
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
