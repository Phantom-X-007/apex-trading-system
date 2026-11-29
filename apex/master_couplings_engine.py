"""APEX Master Strategy Cross-Desk Couplings Engine (All 15 Couplings + carry_sameday Gate).

Pure, deterministic, offline, exact-``Decimal``, causally verified (``prefix_sha256``)
engine implementing:
  - ALL 15 Cross-Desk Couplings from ``docs/APEX_MASTER_STRATEGY.md`` Sections 8 & 14:
      1. ``C01_SHIELD_X_PERPS``: Meme Shield concentration/rot score -> HL meme perp short
      2. ``C02_ROC_RESET_X_CARRY``: Trend/MA200 filter gating carry long legs
      3. ``C03_WHALE_X_ROC_RESET``: Vetted wallet-book confluence gating trend entries
      4. ``C04_TWAP_X_FADE_VETO``: Hard veto blocking weekend fade against working HL TWAP
      5. ``C05_WEATHER_X_ENERGY_XYZ``: Extreme heat/cold weather ensembles -> ``xyz:`` energy perp bias
      6. ``C06_DISTRESS_X_CARRY``: Depeg-with-redemption buy paired with extreme perp funding carry
      7. ``C07_SHIELD_M1_M3_CONFLUENCE``: M1 sniper + M3 smart-wallet same-slot -> 2x size
         (Shield exit trigger overrides everything)
      8. ``C08_M2_INVERSE_FACTORY_BLACKLIST``: M2 factory signature exported as hard never-buy
         blacklist to M1/M3/M4
      9. ``C09_RATE_X_CARRY``: R1/R2 European box-financed carry active ONLY while
         ``carry - box_rate >= 2%/yr`` (rejects American options fail-closed)
     10. ``C10_BOX_STRESS_X_ALL``: Box-spread stress spike (``>= 100 bp`` over T-bill) smoothly
         cutting leverage across all sleeves
     11. ``C11_O2_CASCADE_VETO_X_FADE``: Hard veto blocking weekend fade into dense HL
         liquidation clusters (C244: cascades continue)
     12. ``C12_G2_X_M5_HIGH_CONVICTION_SHORT``: On-chain rot + team/VC unlock CEX inflow ->
         high-conviction alt/meme short
     13. ``C13_S3_X_ROC_RESET``: Measured session-drift window gating trend entries
     14. ``C14_O1_X_MEME_COLLAPSE_LIQ``: Memecoin collapse routing simultaneously into
         Meme Desk exit + O1 lending liquidation watch
     15. ``C15_G1_X_S1_THERMAL_OVERNIGHT``: Point-in-time AI roof thermal gap entered
         specifically in overnight session
  - Track F #1 ``evaluate_carry_sameday_readiness(...)``: HL_EDGE §137 Phase-A coverage &
    Spearman rank-correlation gate (28 days, rank corr >= 0.95, coverage >= 90%, >= 15 coins)
    plus implementation-shortfall tracker against the 25% home-PC shortfall baseline.

Hard Safety & Lane-A Invariants:
  - ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``.
  - Zero ``apex.live`` imports, zero network I/O, zero wall-clock reads (explicit timestamps),
    zero wallet/signing/key imports, zero order execution.
  - Exact ``decimal.Decimal`` arithmetic (50-digit context); raw Python ``float``, ``bool``,
    ``NaN``, ``Inf``, missing/stale telemetry, and future timestamps fail closed.
  - Risk reductions (hard vetoes, Shield exit overrides, factory blacklists, box-stress
    de-leveraging, carry-spread auto-cuts) are NEVER blocked.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from decimal import (
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    ROUND_HALF_EVEN,
    localcontext,
)
from typing import Any, Mapping, Sequence

# ---------------------------------------------------------------------------
# Module-level lane, mode & safety boundaries
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROHIBITS_PRICE_PUSHING: bool = True
SCHEMA: str = "apex.master_couplings_engine.v1"

# ---------------------------------------------------------------------------
# Exact Decimal arithmetic context & constants
# ---------------------------------------------------------------------------
_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HALF = _D("0.5")
_HUNDRED = _D("100")
_Q4 = _D("0.0001")
_Q6 = _D("0.000001")
_MAX_EPOCH_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}$")
_DAY_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

ALL_COUPLING_IDS: tuple[str, ...] = (
    "C01_SHIELD_X_PERPS",
    "C02_ROC_RESET_X_CARRY",
    "C03_WHALE_X_ROC_RESET",
    "C04_TWAP_X_FADE_VETO",
    "C05_WEATHER_X_ENERGY_XYZ",
    "C06_DISTRESS_X_CARRY",
    "C07_SHIELD_M1_M3_CONFLUENCE",
    "C08_M2_INVERSE_FACTORY_BLACKLIST",
    "C09_RATE_X_CARRY",
    "C10_BOX_STRESS_X_ALL",
    "C11_O2_CASCADE_VETO_X_FADE",
    "C12_G2_X_M5_HIGH_CONVICTION_SHORT",
    "C13_S3_X_ROC_RESET",
    "C14_O1_X_MEME_COLLAPSE_LIQ",
    "C15_G1_X_S1_THERMAL_OVERNIGHT",
)

DEFAULT_APEX_DESKS: tuple[str, ...] = (
    "trend",
    "carry",
    "fade",
    "meme",
    "liq_oracle",
    "rate",
    "ground_truth",
    "session",
    "prediction",
    "flow",
)

VALID_SESSIONS: frozenset[str] = frozenset({
    "ASIA",
    "EUROPE",
    "US_CASH",
    "US_CLOSE_FUNDING",
    "WEEKEND",
})

VALID_LENDING_PROTOCOLS: frozenset[str] = frozenset({
    "kamino",
    "marginfi",
    "save",
    "drift",
    "aave",
    "morpho",
    "euler",
    "spark",
    "hyperlend",
    "felix",
})

# Strategy thresholds (docs/APEX_MASTER_STRATEGY.md Sections 1, 2, 2B, 7, 8, 10-14, 14C)
C01_SHIELD_ROT_MAX_SCORE = _D("35")
C01_TOP10_ROT_PCT = _D("35")
C01_CLUSTER_BUBBLEMAPS_PCT = _D("30")
C01_FDV_LIQ_PAPER_RATIO = _D("15")
C01_CROWDED_SHORT_FUNDING_BP_H = _D("-25")

C02_DEFAULT_PEAK_MIN = _D("0.10")
C02_DEFAULT_RESET_BAND = _D("0.05")
C02_DEFAULT_STOP_ROC = _D("0.10")

C03_DEFAULT_MIN_WALLETS = 3
C03_DEFAULT_NET_LONG_RATIO = _D("0.20")
C03_MAX_STALE_WALLET_FRAC = _D("0.50")

C04_DEFAULT_MIN_TWAP_USD = _D("100000")

C05_EXTREME_HEAT_C = _D("5.0")
C05_EXTREME_COLD_C = _D("-5.0")
C05_MIN_AGREEMENT = _D("0.70")

C06_MAX_DEPEG_PRICE_USD = _D("0.97")
C06_MAX_REDEMPTION_DAYS = _D("14")
C06_MIN_EXTREME_FUNDING_ANN_PCT = _D("20.0")

C08_FACTORY_LAUNCHES_30D = 20
C08_BUNDLE_SUPPLY_PCT = _D("10")

C09_MIN_SPREAD_PCT = _D("2.00")
C09_MAX_BORROW_TO_EQUITY = _D("0.50")

C10_STRESS_START_BP = _D("100")
C10_STRESS_BASE_MULT = _D("0.75")
C10_STRESS_SLOPE_PER_BP = _D("0.005")
C10_STRESS_FLOOR_MULT = _D("0.20")

C11_MAX_CLUSTER_DISTANCE_PCT = _D("2.50")
C11_MIN_CLUSTER_OI_FRAC = _D("0.03")
C11_MIN_CLUSTER_USD = _D("1000000")

C12_MIN_ROT_SCORE = _D("60")
C12_MIN_UNLOCK_INFLOW_USD = _D("500000")
C12_MIN_UNLOCK_MCAP_PCT = _D("0.25")

C13_MIN_NET_DRIFT_BP = _D("2.0")
C13_MIN_T_STAT = _D("1.50")

C14_COLLAPSE_DRAWDOWN_PCT = _D("35")
C14_COLLAPSE_LIQ_DRAIN_PCT = _D("40")
C14_WATCH_HEALTH_FACTOR = _D("1.15")

C15_MIN_THERMAL_GAP_PCT = _D("20.0")
C15_MAX_FUNDING_DRAG_BP = _D("15.0")

# Track F #1 carry_sameday Phase-A & shortfall constants (HL_EDGE §137 + §14C B/F)
CARRY_SAMEDAY_PHASE_A_DAYS: int = 28
CARRY_SAMEDAY_MIN_RANK_CORR: Decimal = _D("0.95")
CARRY_SAMEDAY_MIN_COVERAGE_FRAC: Decimal = _D("0.90")
CARRY_SAMEDAY_MIN_COINS_PER_DAY: int = 15
HOME_PC_BASELINE_SHORTFALL_FRAC: Decimal = _D("0.25")
TARGET_MAX_SHORTFALL_FRAC: Decimal = _D("0.10")
TARGET_MAX_FILL_DELAY_HOURS: Decimal = _D("1.0")

SAMPLE_DECISION_TS_MS: int = 1_795_910_400_000  # 2026-11-29T00:00:00Z


# ---------------------------------------------------------------------------
# Fail-closed exceptions
# ---------------------------------------------------------------------------
class CouplingValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class CausalityViolationError(CouplingValidationError):
    """Raised whenever future/lookahead or post-earnings data enters a causal decision."""


# ---------------------------------------------------------------------------
# Strict Decimal, clock, string & canonical JSON helpers
# ---------------------------------------------------------------------------
def _q4(val: Decimal) -> Decimal:
    return val.quantize(_Q4, rounding=ROUND_HALF_EVEN)


def _q6(val: Decimal) -> Decimal:
    return val.quantize(_Q6, rounding=ROUND_HALF_EVEN)


def _strict_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise CouplingValidationError(
            "INVALID_DECIMAL_TYPE",
            f"{field} must be a finite Decimal, int, or decimal str (floats and bools are forbidden)",
        )
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise CouplingValidationError("EMPTY_DECIMAL", f"{field} cannot be an empty string")
        raw: Any = stripped
    else:
        raw = value
    try:
        num = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise CouplingValidationError("MALFORMED_DECIMAL", f"{field} is not a valid Decimal: {value!r}") from exc
    if not num.is_finite() or (num != _ZERO and abs(num.adjusted()) > 999):
        raise CouplingValidationError("NON_FINITE_DECIMAL", f"{field} must be a finite Decimal in safe range")
    return _ZERO if num == _ZERO else num


def _strict_nonneg(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < _ZERO:
        raise CouplingValidationError("NEGATIVE_VALUE", f"{field} must be >= 0 (got {num})")
    return num


def _strict_positive(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num <= _ZERO:
        raise CouplingValidationError("NON_POSITIVE_VALUE", f"{field} must be > 0 (got {num})")
    return num


def _strict_range(value: Any, field: str, lo: Decimal, hi: Decimal) -> Decimal:
    num = _strict_decimal(value, field)
    if num < lo or num > hi:
        raise CouplingValidationError("OUT_OF_RANGE", f"{field} must lie in [{lo}, {hi}] (got {num})")
    return num


def _strict_int(value: Any, field: str, *, minimum: int = 0, maximum: int | None = None) -> int:
    if type(value) is not int:
        raise CouplingValidationError("INVALID_INT", f"{field} must be an exact int (got {type(value).__name__})")
    if value < minimum:
        raise CouplingValidationError("INT_BELOW_MIN", f"{field} must be >= {minimum} (got {value})")
    if maximum is not None and value > maximum:
        raise CouplingValidationError("INT_ABOVE_MAX", f"{field} must be <= {maximum} (got {value})")
    return value


def _strict_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise CouplingValidationError("INVALID_BOOL", f"{field} must be an exact bool")
    return value


def _strict_ident(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value.strip()):
        raise CouplingValidationError("INVALID_IDENTIFIER", f"{field} has invalid identifier: {value!r}")
    return value.strip()


def _strict_enum(value: Any, field: str, allowed: frozenset[str]) -> str:
    if not isinstance(value, str):
        raise CouplingValidationError("INVALID_ENUM", f"{field} must be a string")
    norm = value.strip().upper()
    if norm not in allowed:
        raise CouplingValidationError("INVALID_ENUM", f"{field} must be one of {sorted(allowed)} (got {value!r})")
    return norm


def _check_causal_freshness(
    obs_ts_ms: Any,
    decision_ts_ms: Any,
    max_age_ms: Any,
    *,
    label: str = "obs_ts_ms",
) -> tuple[int, int, int]:
    obs = _strict_int(obs_ts_ms, label, minimum=0, maximum=_MAX_EPOCH_MS)
    dec = _strict_int(decision_ts_ms, "decision_ts_ms", minimum=0, maximum=_MAX_EPOCH_MS)
    max_age = _strict_int(max_age_ms, "max_age_ms", minimum=0)
    if obs > dec:
        raise CausalityViolationError(
            "FUTURE_OBSERVATION",
            f"Causality violation: {label}={obs} is after decision_ts_ms={dec}",
        )
    age = dec - obs
    if age > max_age:
        raise CouplingValidationError(
            "STALE_TELEMETRY",
            f"Stale telemetry: age_ms={age} exceeds max_age_ms={max_age}",
        )
    return obs, dec, age


def _decimal_text(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError("Expected finite Decimal")
    if value == _ZERO:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _normalize_for_json(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _decimal_text(obj)
    if isinstance(obj, Mapping):
        return {str(k): _normalize_for_json(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_normalize_for_json(v) for v in obj]
    if isinstance(obj, (str, int, bool)) or obj is None:
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _normalize_for_json(obj.to_dict())
    raise TypeError(f"Unsupported type for canonical JSON: {type(obj).__name__}")


def canonical_json(data: Any) -> str:
    """Deterministic UTF-8 ASCII JSON with exact Decimal string representation."""
    return json.dumps(
        _normalize_for_json(data),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def canonical_sha256(data: Any) -> str:
    return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()


def _clamp(val: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


# ---------------------------------------------------------------------------
# Unified Decision Model
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CouplingDecision:
    coupling_id: str
    section_ref: str
    symbol: str
    decision_ts_ms: int
    active: bool
    action: str
    direction: str
    size_multiplier: Decimal
    conviction: Decimal
    veto: bool
    risk_reduction: bool
    reason_codes: tuple[str, ...]
    metrics: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "coupling_id": self.coupling_id,
            "section_ref": self.section_ref,
            "symbol": self.symbol,
            "decision_ts_ms": self.decision_ts_ms,
            "active": self.active,
            "action": self.action,
            "direction": self.direction,
            "size_multiplier": _decimal_text(_q4(self.size_multiplier)),
            "conviction": _decimal_text(_q4(self.conviction)),
            "veto": self.veto,
            "risk_reduction": self.risk_reduction,
            "reason_codes": list(self.reason_codes),
            "metrics": _normalize_for_json(self.metrics),
        }


# ---------------------------------------------------------------------------
# Input Dataclasses for ALL 15 Couplings
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ShieldPerpsInput:
    symbol: str
    obs_ts_ms: int
    perp_listed_on_hl: bool
    shield_score: Decimal
    top10_holder_pct: Decimal
    cluster_share_pct: Decimal
    fdv_to_real_liq: Decimal
    whales_distributing: bool = False
    dev_to_cex_inflow_usd: Decimal = _ZERO
    hl_funding_rate_hourly_bp: Decimal = _ZERO
    max_age_ms: int = 300_000


@dataclass(frozen=True)
class RocResetCarryInput:
    symbol: str
    obs_ts_ms: int
    carry_side: str
    close: Decimal
    ma200: Decimal
    ma200_slope: Decimal
    roc50: Decimal
    roc_peak_60d: Decimal
    roc_vol_unit: Decimal = _ONE
    btc_above_rising_ma200: bool = True
    peak_min: Decimal = C02_DEFAULT_PEAK_MIN
    reset_band: Decimal = C02_DEFAULT_RESET_BAND
    stop_roc: Decimal = C02_DEFAULT_STOP_ROC
    max_age_ms: int = 86_400_000


@dataclass(frozen=True)
class WhaleRocResetInput:
    symbol: str
    obs_ts_ms: int
    roc_reset_signal: bool
    vetted_wallet_count: int
    net_whale_long_usd: Decimal
    gross_whale_usd: Decimal
    stale_wallet_fraction: Decimal = _ZERO
    min_vetted_wallets: int = C03_DEFAULT_MIN_WALLETS
    whale_long_ratio_min: Decimal = C03_DEFAULT_NET_LONG_RATIO
    max_age_ms: int = 3_600_000


@dataclass(frozen=True)
class TwapFadeVetoInput:
    symbol: str
    obs_ts_ms: int
    fade_direction: str
    twap_active: bool
    twap_direction: str
    twap_remaining_notional_usd: Decimal
    twap_remaining_minutes: Decimal
    twap_aborted: bool = False
    min_twap_notional_usd: Decimal = C04_DEFAULT_MIN_TWAP_USD
    max_age_ms: int = 300_000


@dataclass(frozen=True)
class WeatherEnergyInput:
    symbol: str
    obs_ts_ms: int
    weather_recorder_healthy: bool
    ensemble_anomaly_c: Decimal
    ensemble_agreement_frac: Decimal
    extreme_heat_threshold_c: Decimal = C05_EXTREME_HEAT_C
    extreme_cold_threshold_c: Decimal = C05_EXTREME_COLD_C
    min_ensemble_agreement: Decimal = C05_MIN_AGREEMENT
    max_age_ms: int = 21_600_000


@dataclass(frozen=True)
class DistressCarryInput:
    symbol: str
    obs_ts_ms: int
    spot_price_usd: Decimal
    redemption_credible: bool
    redemption_days: Decimal
    perp_funding_ann_pct: Decimal
    redemption_par_usd: Decimal = _ONE
    execution_cost_pct: Decimal = _D("0.50")
    max_depeg_entry_price: Decimal = C06_MAX_DEPEG_PRICE_USD
    max_redemption_days: Decimal = C06_MAX_REDEMPTION_DAYS
    min_extreme_funding_abs_pct: Decimal = C06_MIN_EXTREME_FUNDING_ANN_PCT
    max_age_ms: int = 300_000


@dataclass(frozen=True)
class ShieldM1M3Input:
    token_mint: str
    obs_ts_ms: int
    m1_sniper_entry: bool
    m1_entry_slot: int
    m3_smart_wallet_buy: bool
    m3_buy_slot: int
    m3_wallet_vetted: bool
    shield_instant_pass: bool
    shield_exit_trigger: bool = False
    dev_or_top5_sold: bool = False
    base_size_sol: Decimal = _D("0.30")
    max_age_ms: int = 5_000


@dataclass(frozen=True)
class M2InverseBlacklistInput:
    token_mint: str
    deployer_id: str
    obs_ts_ms: int
    known_factory_network: bool
    deployer_launches_30d: int
    same_block_bundle_buys: int
    bundle_supply_pct: Decimal
    m2_latency_beats_dump: bool = False
    target_modules: tuple[str, ...] = ("M1", "M3", "M4")
    max_age_ms: int = 60_000


@dataclass(frozen=True)
class RateCarryInput:
    symbol: str
    obs_ts_ms: int
    carry_net_yield_ann_pct: Decimal
    box_borrow_rate_ann_pct: Decimal
    sleeve_equity_usd: Decimal
    requested_borrow_usd: Decimal
    exercise_style: str = "EUROPEAN"
    sleeve_proven_passed: bool = True
    min_spread_pct: Decimal = C09_MIN_SPREAD_PCT
    max_borrow_to_equity: Decimal = C09_MAX_BORROW_TO_EQUITY
    max_age_ms: int = 3_600_000


@dataclass(frozen=True)
class BoxStressAllInput:
    obs_ts_ms: int
    box_rate_ann_pct: Decimal
    tbill_rate_ann_pct: Decimal
    sleeves: tuple[str, ...] = DEFAULT_APEX_DESKS
    stress_start_bp: Decimal = C10_STRESS_START_BP
    max_age_ms: int = 3_600_000


@dataclass(frozen=True)
class O2CascadeFadeVetoInput:
    symbol: str
    obs_ts_ms: int
    fade_direction: str
    move_direction: str
    nearest_cluster_side: str
    cluster_distance_pct: Decimal
    cluster_notional_usd: Decimal
    market_open_interest_usd: Decimal
    max_cluster_distance_pct: Decimal = C11_MAX_CLUSTER_DISTANCE_PCT
    min_cluster_oi_frac: Decimal = C11_MIN_CLUSTER_OI_FRAC
    min_cluster_usd: Decimal = C11_MIN_CLUSTER_USD
    max_age_ms: int = 300_000


@dataclass(frozen=True)
class G2M5ShortInput:
    symbol: str
    obs_ts_ms: int
    perp_listed_on_hl: bool
    m5_rot_score: Decimal
    g2_unlock_cex_inflow_usd: Decimal
    circulating_mcap_usd: Decimal
    g2_protocol_fee_change_30d_pct: Decimal = _ZERO
    min_rot_score: Decimal = C12_MIN_ROT_SCORE
    min_unlock_inflow_usd: Decimal = C12_MIN_UNLOCK_INFLOW_USD
    min_unlock_mcap_pct: Decimal = C12_MIN_UNLOCK_MCAP_PCT
    max_age_ms: int = 3_600_000


@dataclass(frozen=True)
class S3RocResetInput:
    symbol: str
    obs_ts_ms: int
    roc_reset_signal: bool
    current_session: str
    session_net_drift_bp: Decimal
    session_t_stat: Decimal
    random_session_control_bp: Decimal
    min_net_drift_bp: Decimal = C13_MIN_NET_DRIFT_BP
    min_t_stat: Decimal = C13_MIN_T_STAT
    max_age_ms: int = 3_600_000


@dataclass(frozen=True)
class O1MemeCollapseInput:
    token_mint: str
    symbol: str
    obs_ts_ms: int
    drawdown_from_peak_pct: Decimal
    liquidity_drain_pct: Decimal
    dev_dump_detected: bool
    listed_on_lending_protocols: tuple[str, ...] = ()
    min_health_factor: Decimal | None = None
    estimated_liquidation_bonus_pct: Decimal = _D("5.0")
    max_age_ms: int = 10_000


@dataclass(frozen=True)
class G1S1ThermalOvernightInput:
    symbol: str
    obs_ts_ms: int
    publication_ts_ms: int
    earnings_ts_ms: int
    claimed_utilization_pct: Decimal
    observed_thermal_utilization_pct: Decimal
    is_overnight_session: bool
    overnight_funding_drag_bp: Decimal = _ZERO
    min_thermal_gap_pct: Decimal = C15_MIN_THERMAL_GAP_PCT
    max_funding_drag_bp: Decimal = C15_MAX_FUNDING_DRAG_BP
    venue: str = "hl_xyz"


# ---------------------------------------------------------------------------
# Coupling #1: C01_SHIELD_X_PERPS
# ---------------------------------------------------------------------------
def evaluate_c01_shield_x_perps(inp: ShieldPerpsInput, *, decision_ts_ms: int) -> CouplingDecision:
    """Section 8 #1: Meme Shield concentration/rot score -> HL meme perp short signal."""
    sym = _strict_ident(inp.symbol, "symbol")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    listed = _strict_bool(inp.perp_listed_on_hl, "perp_listed_on_hl")
    shield_score = _strict_range(inp.shield_score, "shield_score", _ZERO, _HUNDRED)
    top10 = _strict_range(inp.top10_holder_pct, "top10_holder_pct", _ZERO, _HUNDRED)
    cluster = _strict_range(inp.cluster_share_pct, "cluster_share_pct", _ZERO, _HUNDRED)
    fdv_liq = _strict_nonneg(inp.fdv_to_real_liq, "fdv_to_real_liq")
    whales_dist = _strict_bool(inp.whales_distributing, "whales_distributing")
    dev_inflow = _strict_nonneg(inp.dev_to_cex_inflow_usd, "dev_to_cex_inflow_usd")
    funding_bp = _strict_decimal(inp.hl_funding_rate_hourly_bp, "hl_funding_rate_hourly_bp")

    with localcontext(_CTX):
        rot_components = [
            (_HUNDRED - shield_score) * _D("0.45"),
            _clamp(top10 - C01_CLUSTER_BUBBLEMAPS_PCT, _ZERO, _D("70")) * _D("0.50"),
            _clamp(cluster - C01_CLUSTER_BUBBLEMAPS_PCT, _ZERO, _D("70")) * _D("0.35"),
            _clamp(fdv_liq - C01_FDV_LIQ_PAPER_RATIO, _ZERO, _D("35")) * _D("0.60"),
            _D("12") if whales_dist else _ZERO,
            _D("10") if dev_inflow >= _D("250000") else _ZERO,
        ]
        rot_score = _clamp(sum(rot_components, _ZERO), _ZERO, _HUNDRED)

        reasons: list[str] = []
        if shield_score <= C01_SHIELD_ROT_MAX_SCORE:
            reasons.append("SHIELD_SCORE_ROT")
        if top10 > C01_TOP10_ROT_PCT:
            reasons.append("TOP10_CONCENTRATION_HIGH")
        if cluster > C01_CLUSTER_BUBBLEMAPS_PCT:
            reasons.append("BUBBLEMAPS_CLUSTER_OVER_30PCT")
        if fdv_liq > C01_FDV_LIQ_PAPER_RATIO:
            reasons.append("PAPER_VS_REAL_LIQ_OVER_15X")
        if whales_dist:
            reasons.append("WHALES_DISTRIBUTING")
        if dev_inflow >= _D("250000"):
            reasons.append("DEV_TO_CEX_INFLOW")

        rot_triggered = (
            shield_score <= C01_SHIELD_ROT_MAX_SCORE
            or (
                top10 > C01_TOP10_ROT_PCT
                and (cluster > C01_CLUSTER_BUBBLEMAPS_PCT or fdv_liq > C01_FDV_LIQ_PAPER_RATIO or whales_dist)
            )
        )

        if not listed:
            return CouplingDecision(
                coupling_id="C01_SHIELD_X_PERPS",
                section_ref="S8#1",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=False,
                action="NO_ACTION_NOT_LISTED",
                direction="FLAT",
                size_multiplier=_ZERO,
                conviction=_ZERO,
                veto=False,
                risk_reduction=False,
                reason_codes=("NOT_PERP_LISTED_ON_HL",),
                metrics={"age_ms": age_ms, "rot_score": _q4(rot_score), "shield_score": _q4(shield_score)},
            )

        if not rot_triggered:
            return CouplingDecision(
                coupling_id="C01_SHIELD_X_PERPS",
                section_ref="S8#1",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=False,
                action="NO_ACTION",
                direction="FLAT",
                size_multiplier=_ZERO,
                conviction=_q4(rot_score / _HUNDRED),
                veto=False,
                risk_reduction=False,
                reason_codes=("SHIELD_ROT_BELOW_THRESHOLD",),
                metrics={"age_ms": age_ms, "rot_score": _q4(rot_score), "shield_score": _q4(shield_score)},
            )

        conviction = _clamp(rot_score / _HUNDRED, _D("0.50"), _ONE)
        size_mult = _q4(_D("0.50") + _D("0.50") * ((rot_score - _D("40")) / _D("60")))
        size_mult = _clamp(size_mult, _D("0.50"), _ONE)
        if funding_bp < C01_CROWDED_SHORT_FUNDING_BP_H:
            size_mult = _q4(size_mult * _HALF)
            reasons.append("CROWDED_SHORT_FUNDING_HAIRCUT")

        return CouplingDecision(
            coupling_id="C01_SHIELD_X_PERPS",
            section_ref="S8#1",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=True,
            action="SHORT_HL_MEME_PERP",
            direction="SHORT",
            size_multiplier=_q4(size_mult),
            conviction=_q4(conviction),
            veto=False,
            risk_reduction=False,
            reason_codes=tuple(reasons),
            metrics={
                "age_ms": age_ms,
                "rot_score": _q4(rot_score),
                "shield_score": _q4(shield_score),
                "top10_holder_pct": _q4(top10),
                "cluster_share_pct": _q4(cluster),
                "fdv_to_real_liq": _q4(fdv_liq),
                "hl_funding_rate_hourly_bp": _q4(funding_bp),
            },
        )


# ---------------------------------------------------------------------------
# Coupling #2: C02_ROC_RESET_X_CARRY
# ---------------------------------------------------------------------------
def evaluate_c02_roc_reset_x_carry(inp: RocResetCarryInput, *, decision_ts_ms: int) -> CouplingDecision:
    """Section 8 #2: Trend/MA200 + ROC-reset filter gating carry long legs."""
    sym = _strict_ident(inp.symbol, "symbol")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    side = _strict_enum(inp.carry_side, "carry_side", frozenset({"LONG", "SHORT"}))
    close = _strict_positive(inp.close, "close")
    ma200 = _strict_positive(inp.ma200, "ma200")
    ma200_slope = _strict_decimal(inp.ma200_slope, "ma200_slope")
    roc50 = _strict_decimal(inp.roc50, "roc50")
    roc_peak = _strict_decimal(inp.roc_peak_60d, "roc_peak_60d")
    vol_unit = _strict_positive(inp.roc_vol_unit, "roc_vol_unit")
    btc_ok = _strict_bool(inp.btc_above_rising_ma200, "btc_above_rising_ma200")
    peak_min = _strict_positive(inp.peak_min, "peak_min")
    reset_band = _strict_positive(inp.reset_band, "reset_band")
    stop_roc = _strict_positive(inp.stop_roc, "stop_roc")

    with localcontext(_CTX):
        scaled_peak_min = peak_min * vol_unit
        scaled_reset_band = reset_band * vol_unit
        scaled_stop_roc = stop_roc * vol_unit
        above_ma200 = close > ma200
        rising_ma200 = ma200_slope > _ZERO
        roc_stopped = roc50 <= -scaled_stop_roc
        roc_reset_hit = (
            above_ma200
            and rising_ma200
            and roc_peak >= scaled_peak_min
            and abs(roc50) <= scaled_reset_band
            and not roc_stopped
        )

        metrics = {
            "age_ms": age_ms,
            "carry_side": side,
            "close_over_ma200": _q6(close / ma200),
            "ma200_slope": _q6(ma200_slope),
            "roc50": _q6(roc50),
            "roc_peak_60d": _q6(roc_peak),
            "roc_reset_hit": roc_reset_hit,
            "btc_above_rising_ma200": btc_ok,
        }

        if side == "SHORT":
            return CouplingDecision(
                coupling_id="C02_ROC_RESET_X_CARRY",
                section_ref="S8#2",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=False,
                action="ALLOW_CARRY_SHORT_EXEMPT",
                direction="SHORT",
                size_multiplier=_ONE,
                conviction=_D("0.60"),
                veto=False,
                risk_reduction=False,
                reason_codes=("SHORT_LEG_EXEMPT_FROM_LONG_TREND_GATE",),
                metrics=metrics,
            )

        if not btc_ok:
            return CouplingDecision(
                coupling_id="C02_ROC_RESET_X_CARRY",
                section_ref="S8#2",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="BLOCK_CARRY_LONG",
                direction="VETO",
                size_multiplier=_ZERO,
                conviction=_ONE,
                veto=True,
                risk_reduction=True,
                reason_codes=("BTC_REGIME_BELOW_RISING_MA200",),
                metrics=metrics,
            )

        if roc_reset_hit:
            return CouplingDecision(
                coupling_id="C02_ROC_RESET_X_CARRY",
                section_ref="S8#2",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="ALLOW_CARRY_LONG_ROC_RESET",
                direction="LONG",
                size_multiplier=_ONE,
                conviction=_D("0.90"),
                veto=False,
                risk_reduction=False,
                reason_codes=("ABOVE_RISING_MA200", "ROC50_CONSOLIDATION_RESET"),
                metrics=metrics,
            )

        if above_ma200 and rising_ma200 and not roc_stopped:
            return CouplingDecision(
                coupling_id="C02_ROC_RESET_X_CARRY",
                section_ref="S8#2",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="ALLOW_CARRY_LONG_TREND_OK",
                direction="LONG",
                size_multiplier=_D("0.75"),
                conviction=_D("0.65"),
                veto=False,
                risk_reduction=False,
                reason_codes=("ABOVE_RISING_MA200", "NOT_IN_ROC_RESET_BAND"),
                metrics=metrics,
            )

        reasons: list[str] = []
        if not above_ma200:
            reasons.append("CLOSE_BELOW_MA200")
        if not rising_ma200:
            reasons.append("MA200_SLOPE_NON_POSITIVE")
        if roc_stopped:
            reasons.append("ROC50_STOP_BREACHED")

        return CouplingDecision(
            coupling_id="C02_ROC_RESET_X_CARRY",
            section_ref="S8#2",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=True,
            action="BLOCK_CARRY_LONG",
            direction="VETO",
            size_multiplier=_ZERO,
            conviction=_D("0.95"),
            veto=True,
            risk_reduction=True,
            reason_codes=tuple(reasons),
            metrics=metrics,
        )


# ---------------------------------------------------------------------------
# Coupling #3: C03_WHALE_X_ROC_RESET
# ---------------------------------------------------------------------------
def evaluate_c03_whale_x_roc_reset(inp: WhaleRocResetInput, *, decision_ts_ms: int) -> CouplingDecision:
    """Section 8 #3: Vetted wallet-book confluence gating ROC-reset trend entries."""
    sym = _strict_ident(inp.symbol, "symbol")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    roc_sig = _strict_bool(inp.roc_reset_signal, "roc_reset_signal")
    wallet_cnt = _strict_int(inp.vetted_wallet_count, "vetted_wallet_count", minimum=0)
    min_wallets = _strict_int(inp.min_vetted_wallets, "min_vetted_wallets", minimum=1)
    net_long = _strict_decimal(inp.net_whale_long_usd, "net_whale_long_usd")
    gross = _strict_nonneg(inp.gross_whale_usd, "gross_whale_usd")
    stale_frac = _strict_range(inp.stale_wallet_fraction, "stale_wallet_fraction", _ZERO, _ONE)
    ratio_min = _strict_range(inp.whale_long_ratio_min, "whale_long_ratio_min", _ZERO, _ONE)

    with localcontext(_CTX):
        if abs(net_long) > gross and gross > _ZERO:
            raise CouplingValidationError("INCONSISTENT_WHALE_BOOK", "|net_whale_long_usd| cannot exceed gross_whale_usd")
        net_lean = (net_long / gross) if gross > _ZERO else _ZERO
        metrics = {
            "age_ms": age_ms,
            "vetted_wallet_count": wallet_cnt,
            "net_whale_lean": _q4(net_lean),
            "stale_wallet_fraction": _q4(stale_frac),
            "gross_whale_usd": _q4(gross),
        }

        if not roc_sig:
            return CouplingDecision(
                coupling_id="C03_WHALE_X_ROC_RESET",
                section_ref="S8#3",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=False,
                action="NO_ACTION",
                direction="FLAT",
                size_multiplier=_ZERO,
                conviction=_ZERO,
                veto=False,
                risk_reduction=False,
                reason_codes=("NO_ROC_RESET_ENTRY",),
                metrics=metrics,
            )

        fail_reasons: list[str] = []
        if wallet_cnt < min_wallets:
            fail_reasons.append("INSUFFICIENT_VETTED_WALLETS")
        if stale_frac > C03_MAX_STALE_WALLET_FRAC:
            fail_reasons.append("WHALE_CROWD_STALE_OVER_50PCT")
        if gross <= _ZERO:
            fail_reasons.append("ZERO_GROSS_WHALE_BOOK")

        if fail_reasons:
            return CouplingDecision(
                coupling_id="C03_WHALE_X_ROC_RESET",
                section_ref="S8#3",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="BLOCK_TREND_COVERAGE_FAIL_CLOSED",
                direction="VETO",
                size_multiplier=_ZERO,
                conviction=_ONE,
                veto=True,
                risk_reduction=True,
                reason_codes=tuple(fail_reasons),
                metrics=metrics,
            )

        if net_lean >= ratio_min:
            strong = net_lean >= _D("0.50")
            mult = _D("1.25") if strong else _ONE
            conv = _clamp(_D("0.60") + net_lean * _D("0.40"), _D("0.60"), _ONE)
            reasons = ("WHALE_CONFLUENCE_STRONG",) if strong else ("WHALE_CONFLUENCE_PASS",)
            return CouplingDecision(
                coupling_id="C03_WHALE_X_ROC_RESET",
                section_ref="S8#3",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="ALLOW_TREND_ENTRY",
                direction="LONG",
                size_multiplier=_q4(mult),
                conviction=_q4(conv),
                veto=False,
                risk_reduction=False,
                reason_codes=reasons,
                metrics=metrics,
            )

        return CouplingDecision(
            coupling_id="C03_WHALE_X_ROC_RESET",
            section_ref="S8#3",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=True,
            action="BLOCK_TREND_NO_WHALE_CONFLUENCE",
            direction="VETO",
            size_multiplier=_ZERO,
            conviction=_D("0.85"),
            veto=True,
            risk_reduction=True,
            reason_codes=("VETTED_WALLETS_NOT_NET_LONG",),
            metrics=metrics,
        )


# ---------------------------------------------------------------------------
# Coupling #4: C04_TWAP_X_FADE_VETO
# ---------------------------------------------------------------------------
def evaluate_c04_twap_x_fade_veto(inp: TwapFadeVetoInput, *, decision_ts_ms: int) -> CouplingDecision:
    """Section 8 #4: Hard veto blocking weekend fade against a working HL TWAP."""
    sym = _strict_ident(inp.symbol, "symbol")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    fade_dir = _strict_enum(inp.fade_direction, "fade_direction", frozenset({"LONG", "SHORT"}))
    twap_active = _strict_bool(inp.twap_active, "twap_active")
    twap_dir = _strict_enum(inp.twap_direction, "twap_direction", frozenset({"BUY", "SELL", "NONE"}))
    rem_usd = _strict_nonneg(inp.twap_remaining_notional_usd, "twap_remaining_notional_usd")
    rem_min = _strict_nonneg(inp.twap_remaining_minutes, "twap_remaining_minutes")
    aborted = _strict_bool(inp.twap_aborted, "twap_aborted")
    min_usd = _strict_positive(inp.min_twap_notional_usd, "min_twap_notional_usd")

    working = twap_active and (not aborted) and twap_dir != "NONE" and rem_usd >= min_usd and rem_min > _ZERO
    opposing = (fade_dir == "SHORT" and twap_dir == "BUY") or (fade_dir == "LONG" and twap_dir == "SELL")
    aligned = (fade_dir == "LONG" and twap_dir == "BUY") or (fade_dir == "SHORT" and twap_dir == "SELL")

    metrics = {
        "age_ms": age_ms,
        "fade_direction": fade_dir,
        "twap_working": working,
        "twap_direction": twap_dir,
        "twap_remaining_notional_usd": _q4(rem_usd),
        "twap_remaining_minutes": _q4(rem_min),
        "twap_aborted": aborted,
    }

    if working and opposing:
        return CouplingDecision(
            coupling_id="C04_TWAP_X_FADE_VETO",
            section_ref="S8#4",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=True,
            action="VETO_FADE_WORKING_TWAP",
            direction="VETO",
            size_multiplier=_ZERO,
            conviction=_ONE,
            veto=True,
            risk_reduction=True,
            reason_codes=("WORKING_OPPOSING_HL_TWAP_HARD_VETO",),
            metrics=metrics,
        )

    if working and aligned:
        return CouplingDecision(
            coupling_id="C04_TWAP_X_FADE_VETO",
            section_ref="S8#4",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=False,
            action="ALLOW_FADE_TWAP_ALIGNED",
            direction=fade_dir,
            size_multiplier=_ONE,
            conviction=_D("0.75"),
            veto=False,
            risk_reduction=False,
            reason_codes=("WORKING_ALIGNED_HL_TWAP",),
            metrics=metrics,
        )

    return CouplingDecision(
        coupling_id="C04_TWAP_X_FADE_VETO",
        section_ref="S8#4",
        symbol=sym,
        decision_ts_ms=dec_ms,
        active=False,
        action="ALLOW_FADE",
        direction=fade_dir,
        size_multiplier=_ONE,
        conviction=_HALF,
        veto=False,
        risk_reduction=False,
        reason_codes=("NO_OPPOSING_WORKING_TWAP",),
        metrics=metrics,
    )


# ---------------------------------------------------------------------------
# Coupling #5: C05_WEATHER_X_ENERGY_XYZ
# ---------------------------------------------------------------------------
def evaluate_c05_weather_x_energy_xyz(inp: WeatherEnergyInput, *, decision_ts_ms: int) -> CouplingDecision:
    """Section 8 #5: Extreme heat/cold weather ensembles feeding xyz: energy perp bias."""
    sym = _strict_ident(inp.symbol, "symbol")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    healthy = _strict_bool(inp.weather_recorder_healthy, "weather_recorder_healthy")
    anomaly = _strict_decimal(inp.ensemble_anomaly_c, "ensemble_anomaly_c")
    agreement = _strict_range(inp.ensemble_agreement_frac, "ensemble_agreement_frac", _ZERO, _ONE)
    heat_thr = _strict_positive(inp.extreme_heat_threshold_c, "extreme_heat_threshold_c")
    cold_thr = _strict_decimal(inp.extreme_cold_threshold_c, "extreme_cold_threshold_c")
    if cold_thr >= _ZERO:
        raise CouplingValidationError("INVALID_COLD_THRESHOLD", "extreme_cold_threshold_c must be < 0")
    min_agree = _strict_range(inp.min_ensemble_agreement, "min_ensemble_agreement", _ZERO, _ONE)

    metrics = {
        "age_ms": age_ms,
        "weather_recorder_healthy": healthy,
        "ensemble_anomaly_c": _q4(anomaly),
        "ensemble_agreement_frac": _q4(agreement),
    }

    if not healthy:
        return CouplingDecision(
            coupling_id="C05_WEATHER_X_ENERGY_XYZ",
            section_ref="S8#5",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=False,
            action="BLOCK_WEATHER_RECORDER_UNAVAILABLE",
            direction="FLAT",
            size_multiplier=_ZERO,
            conviction=_ZERO,
            veto=True,
            risk_reduction=True,
            reason_codes=("WEATHER_RECORDER_UNHEALTHY",),
            metrics=metrics,
        )

    if not sym.lower().startswith("xyz:"):
        return CouplingDecision(
            coupling_id="C05_WEATHER_X_ENERGY_XYZ",
            section_ref="S8#5",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=False,
            action="BLOCK_NON_XYZ_ENERGY_SYMBOL",
            direction="FLAT",
            size_multiplier=_ZERO,
            conviction=_ZERO,
            veto=True,
            risk_reduction=True,
            reason_codes=("SYMBOL_NOT_HL_XYZ_PERP",),
            metrics=metrics,
        )

    is_heat = anomaly >= heat_thr
    is_cold = anomaly <= cold_thr
    if (is_heat or is_cold) and agreement >= min_agree:
        with localcontext(_CTX):
            excess = (anomaly - heat_thr) if is_heat else (cold_thr - anomaly)
            conv = _clamp(agreement * _D("0.75") + _clamp(excess / _D("10"), _ZERO, _D("0.25")), _D("0.55"), _ONE)
            size_mult = _clamp(_HALF + _HALF * conv, _D("0.60"), _ONE)
        reason = "EXTREME_HEAT_CDD_ENERGY_BIAS" if is_heat else "EXTREME_COLD_HDD_ENERGY_BIAS"
        return CouplingDecision(
            coupling_id="C05_WEATHER_X_ENERGY_XYZ",
            section_ref="S8#5",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=True,
            action="LONG_XYZ_ENERGY_WEATHER_BIAS",
            direction="LONG",
            size_multiplier=_q4(size_mult),
            conviction=_q4(conv),
            veto=False,
            risk_reduction=False,
            reason_codes=(reason, "ENSEMBLE_AGREEMENT_CONFIRMED"),
            metrics=metrics,
        )

    return CouplingDecision(
        coupling_id="C05_WEATHER_X_ENERGY_XYZ",
        section_ref="S8#5",
        symbol=sym,
        decision_ts_ms=dec_ms,
        active=False,
        action="NO_ACTION",
        direction="FLAT",
        size_multiplier=_ZERO,
        conviction=_ZERO,
        veto=False,
        risk_reduction=False,
        reason_codes=("WEATHER_WITHIN_CLIMATOLOGY_OR_LOW_AGREEMENT",),
        metrics=metrics,
    )


# ---------------------------------------------------------------------------
# Coupling #6: C06_DISTRESS_X_CARRY
# ---------------------------------------------------------------------------
def evaluate_c06_distress_x_carry(inp: DistressCarryInput, *, decision_ts_ms: int) -> CouplingDecision:
    """Section 8 #6: Depeg-with-redemption buy paired with extreme perp funding carry leg."""
    sym = _strict_ident(inp.symbol, "symbol")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    spot = _strict_positive(inp.spot_price_usd, "spot_price_usd")
    par = _strict_positive(inp.redemption_par_usd, "redemption_par_usd")
    credible = _strict_bool(inp.redemption_credible, "redemption_credible")
    red_days = _strict_nonneg(inp.redemption_days, "redemption_days")
    funding_ann = _strict_decimal(inp.perp_funding_ann_pct, "perp_funding_ann_pct")
    cost_pct = _strict_nonneg(inp.execution_cost_pct, "execution_cost_pct")
    max_entry = _strict_positive(inp.max_depeg_entry_price, "max_depeg_entry_price")
    max_days = _strict_positive(inp.max_redemption_days, "max_redemption_days")
    min_fund = _strict_positive(inp.min_extreme_funding_abs_pct, "min_extreme_funding_abs_pct")

    with localcontext(_CTX):
        discount_pct = ((par - spot) / spot) * _HUNDRED
        net_redemption_pct = discount_pct - cost_pct
        effective_days = max(red_days, _ONE)
        ann_redemption_pct = (net_redemption_pct * _D("365")) / effective_days
        metrics = {
            "age_ms": age_ms,
            "spot_price_usd": _q6(spot),
            "discount_pct": _q4(discount_pct),
            "net_redemption_pct": _q4(net_redemption_pct),
            "ann_redemption_pct": _q4(ann_redemption_pct),
            "perp_funding_ann_pct": _q4(funding_ann),
            "redemption_days": _q4(red_days),
            "redemption_credible": credible,
        }

        if not credible:
            return CouplingDecision(
                coupling_id="C06_DISTRESS_X_CARRY",
                section_ref="S8#6",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="VETO_UNCREDIBLE_REDEMPTION",
                direction="VETO",
                size_multiplier=_ZERO,
                conviction=_ONE,
                veto=True,
                risk_reduction=True,
                reason_codes=("NO_CREDIBLE_ONCHAIN_REDEMPTION",),
                metrics=metrics,
            )

        if spot >= max_entry or red_days > max_days or net_redemption_pct <= _ZERO:
            reasons: list[str] = []
            if spot >= max_entry:
                reasons.append("NO_DEPEG_BELOW_THRESHOLD")
            if red_days > max_days:
                reasons.append("REDEMPTION_WINDOW_TOO_LONG")
            if net_redemption_pct <= _ZERO:
                reasons.append("DISCOUNT_BELOW_COSTS")
            return CouplingDecision(
                coupling_id="C06_DISTRESS_X_CARRY",
                section_ref="S8#6",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=False,
                action="NO_ACTION",
                direction="FLAT",
                size_multiplier=_ZERO,
                conviction=_ZERO,
                veto=False,
                risk_reduction=False,
                reason_codes=tuple(reasons),
                metrics=metrics,
            )

        if funding_ann >= min_fund:
            # Delta-neutral pair: BUY depegged spot + SHORT perp collecting positive funding
            combined_ann = ann_redemption_pct + funding_ann
            conv = _clamp(_D("0.75") + (funding_ann / _D("200")), _D("0.75"), _ONE)
            metrics["combined_ann_yield_pct"] = _q4(combined_ann)
            metrics["carry_leg"] = "SHORT_PERP_COLLECT_POSITIVE_FUNDING"
            return CouplingDecision(
                coupling_id="C06_DISTRESS_X_CARRY",
                section_ref="S8#6",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="PAIRED_DEPEG_BUY_AND_SHORT_PERP_CARRY",
                direction="LONG",
                size_multiplier=_ONE,
                conviction=_q4(conv),
                veto=False,
                risk_reduction=False,
                reason_codes=("DEPEG_WITH_CREDIBLE_REDEMPTION", "EXTREME_POSITIVE_FUNDING_HEDGED"),
                metrics=metrics,
            )

        if funding_ann <= -min_fund:
            # Panic short crowding: shorts pay longs; spot + long perp is directional so cap at 0.50x
            funding_received = abs(funding_ann)
            combined_ann = ann_redemption_pct + funding_received
            conv = _clamp(_D("0.60") + (funding_received / _D("250")), _D("0.60"), _D("0.85"))
            metrics["combined_ann_yield_pct"] = _q4(combined_ann)
            metrics["carry_leg"] = "LONG_PERP_COLLECT_NEGATIVE_FUNDING_CAPPED"
            return CouplingDecision(
                coupling_id="C06_DISTRESS_X_CARRY",
                section_ref="S8#6",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="PAIRED_DEPEG_BUY_AND_LONG_FUNDING_CAPPED",
                direction="LONG",
                size_multiplier=_HALF,
                conviction=_q4(conv),
                veto=False,
                risk_reduction=False,
                reason_codes=("DEPEG_WITH_CREDIBLE_REDEMPTION", "EXTREME_NEGATIVE_FUNDING_DIRECTIONAL_CAP"),
                metrics=metrics,
            )

        metrics["carry_leg"] = "NONE_FUNDING_NOT_EXTREME"
        return CouplingDecision(
            coupling_id="C06_DISTRESS_X_CARRY",
            section_ref="S8#6",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=True,
            action="SPOT_DEPEG_REDEMPTION_ONLY",
            direction="LONG",
            size_multiplier=_D("0.75"),
            conviction=_D("0.65"),
            veto=False,
            risk_reduction=False,
            reason_codes=("DEPEG_WITH_CREDIBLE_REDEMPTION", "FUNDING_NOT_EXTREME"),
            metrics=metrics,
        )


# ---------------------------------------------------------------------------
# Coupling #7: C07_SHIELD_M1_M3_CONFLUENCE
# ---------------------------------------------------------------------------
def evaluate_c07_shield_m1_m3_confluence(inp: ShieldM1M3Input, *, decision_ts_ms: int) -> CouplingDecision:
    """Section 8 #7: M1 sniper + M3 smart-wallet same-slot -> 2x size; Shield exit overrides ALL."""
    mint = _strict_ident(inp.token_mint, "token_mint")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    m1_entry = _strict_bool(inp.m1_sniper_entry, "m1_sniper_entry")
    m1_slot = _strict_int(inp.m1_entry_slot, "m1_entry_slot", minimum=0)
    m3_buy = _strict_bool(inp.m3_smart_wallet_buy, "m3_smart_wallet_buy")
    m3_slot = _strict_int(inp.m3_buy_slot, "m3_buy_slot", minimum=0)
    m3_vetted = _strict_bool(inp.m3_wallet_vetted, "m3_wallet_vetted")
    shield_pass = _strict_bool(inp.shield_instant_pass, "shield_instant_pass")
    shield_exit = _strict_bool(inp.shield_exit_trigger, "shield_exit_trigger")
    dev_sold = _strict_bool(inp.dev_or_top5_sold, "dev_or_top5_sold")
    base_sol = _strict_positive(inp.base_size_sol, "base_size_sol")

    same_slot = m1_entry and m3_buy and m3_vetted and (m1_slot == m3_slot)
    metrics: dict[str, Any] = {
        "age_ms": age_ms,
        "m1_entry_slot": m1_slot,
        "m3_buy_slot": m3_slot,
        "same_slot_confluence": same_slot,
        "base_size_sol": _q4(base_sol),
        "effective_size_sol": _ZERO,
    }

    # Priority 1: Shield exit trigger / dev-or-top5 sell OVERRIDES EVERYTHING (unblockable risk reduction)
    if shield_exit or dev_sold:
        reasons = []
        if shield_exit:
            reasons.append("SHIELD_EXIT_TRIGGER_OVERRIDE")
        if dev_sold:
            reasons.append("DEV_OR_TOP5_SELL_OVERRIDE")
        return CouplingDecision(
            coupling_id="C07_SHIELD_M1_M3_CONFLUENCE",
            section_ref="S8#7",
            symbol=mint,
            decision_ts_ms=dec_ms,
            active=True,
            action="FORCE_EXIT_SHIELD_OVERRIDE",
            direction="EXIT",
            size_multiplier=_ZERO,
            conviction=_ONE,
            veto=True,
            risk_reduction=True,
            reason_codes=tuple(reasons),
            metrics=metrics,
        )

    # Priority 2: Instant shield gate must pass
    if not shield_pass:
        return CouplingDecision(
            coupling_id="C07_SHIELD_M1_M3_CONFLUENCE",
            section_ref="S8#7",
            symbol=mint,
            decision_ts_ms=dec_ms,
            active=True,
            action="BLOCK_SHIELD_INSTANT_FAIL",
            direction="VETO",
            size_multiplier=_ZERO,
            conviction=_ONE,
            veto=True,
            risk_reduction=True,
            reason_codes=("SHIELD_INSTANT_GATE_FAILED",),
            metrics=metrics,
        )

    # Priority 3: Same-slot M1 + vetted M3 confluence -> exact 2x size
    with localcontext(_CTX):
        if same_slot:
            eff_sol = _q4(base_sol * _TWO)
            metrics["effective_size_sol"] = eff_sol
            return CouplingDecision(
                coupling_id="C07_SHIELD_M1_M3_CONFLUENCE",
                section_ref="S8#7",
                symbol=mint,
                decision_ts_ms=dec_ms,
                active=True,
                action="SIZE_2X_SAME_SLOT_CONFLUENCE",
                direction="LONG",
                size_multiplier=_TWO,
                conviction=_D("0.95"),
                veto=False,
                risk_reduction=False,
                reason_codes=("SHIELD_PASS", "M1_M3_SAME_SLOT_2X_SIZE"),
                metrics=metrics,
            )

        if m1_entry:
            metrics["effective_size_sol"] = _q4(base_sol)
            return CouplingDecision(
                coupling_id="C07_SHIELD_M1_M3_CONFLUENCE",
                section_ref="S8#7",
                symbol=mint,
                decision_ts_ms=dec_ms,
                active=True,
                action="SIZE_1X_M1_SNIPER",
                direction="LONG",
                size_multiplier=_ONE,
                conviction=_D("0.70"),
                veto=False,
                risk_reduction=False,
                reason_codes=("SHIELD_PASS", "M1_ONLY_NO_SAME_SLOT_M3"),
                metrics=metrics,
            )

        if m3_buy and m3_vetted:
            metrics["effective_size_sol"] = _q4(base_sol)
            return CouplingDecision(
                coupling_id="C07_SHIELD_M1_M3_CONFLUENCE",
                section_ref="S8#7",
                symbol=mint,
                decision_ts_ms=dec_ms,
                active=True,
                action="SIZE_1X_M3_COPY",
                direction="LONG",
                size_multiplier=_ONE,
                conviction=_D("0.70"),
                veto=False,
                risk_reduction=False,
                reason_codes=("SHIELD_PASS", "M3_VETTED_COPY_ONLY"),
                metrics=metrics,
            )

    return CouplingDecision(
        coupling_id="C07_SHIELD_M1_M3_CONFLUENCE",
        section_ref="S8#7",
        symbol=mint,
        decision_ts_ms=dec_ms,
        active=False,
        action="NO_ACTION",
        direction="FLAT",
        size_multiplier=_ZERO,
        conviction=_ZERO,
        veto=False,
        risk_reduction=False,
        reason_codes=("NO_M1_OR_VETTED_M3_ENTRY",),
        metrics=metrics,
    )


# ---------------------------------------------------------------------------
# Coupling #8: C08_M2_INVERSE_FACTORY_BLACKLIST
# ---------------------------------------------------------------------------
def evaluate_c08_m2_inverse_factory_blacklist(
    inp: M2InverseBlacklistInput,
    *,
    decision_ts_ms: int,
) -> CouplingDecision:
    """Section 8 #8: M2 factory signature exported as hard never-buy blacklist to M1/M3/M4."""
    mint = _strict_ident(inp.token_mint, "token_mint")
    deployer = _strict_ident(inp.deployer_id, "deployer_id")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    known_net = _strict_bool(inp.known_factory_network, "known_factory_network")
    launches_30d = _strict_int(inp.deployer_launches_30d, "deployer_launches_30d", minimum=0)
    bundle_buys = _strict_int(inp.same_block_bundle_buys, "same_block_bundle_buys", minimum=0)
    bundle_pct = _strict_range(inp.bundle_supply_pct, "bundle_supply_pct", _ZERO, _HUNDRED)
    m2_beats = _strict_bool(inp.m2_latency_beats_dump, "m2_latency_beats_dump")
    targets = tuple(_strict_ident(m, "target_module") for m in inp.target_modules)
    if not targets:
        raise CouplingValidationError("EMPTY_TARGETS", "target_modules cannot be empty")

    reasons: list[str] = []
    if known_net:
        reasons.append("KNOWN_FACTORY_NETWORK_MEMBER")
    if launches_30d >= C08_FACTORY_LAUNCHES_30D:
        reasons.append("DEPLOYER_LAUNCHES_30D_GE_20")
    if bundle_buys >= 1 and bundle_pct > C08_BUNDLE_SUPPLY_PCT:
        reasons.append("SAME_BLOCK_BUNDLE_OVER_10PCT")

    is_factory = bool(reasons)
    metrics = {
        "age_ms": age_ms,
        "deployer_id": deployer,
        "deployer_launches_30d": launches_30d,
        "same_block_bundle_buys": bundle_buys,
        "bundle_supply_pct": _q4(bundle_pct),
        "blacklisted_modules": list(targets) if is_factory else [],
        "m2_latency_war_eligible": bool(is_factory and m2_beats),
    }

    if is_factory:
        return CouplingDecision(
            coupling_id="C08_M2_INVERSE_FACTORY_BLACKLIST",
            section_ref="S8#8",
            symbol=mint,
            decision_ts_ms=dec_ms,
            active=True,
            action="BLACKLIST_NEVER_BUY",
            direction="BLACKLIST",
            size_multiplier=_ZERO,
            conviction=_ONE,
            veto=True,
            risk_reduction=True,
            reason_codes=tuple(reasons),
            metrics=metrics,
        )

    return CouplingDecision(
        coupling_id="C08_M2_INVERSE_FACTORY_BLACKLIST",
        section_ref="S8#8",
        symbol=mint,
        decision_ts_ms=dec_ms,
        active=False,
        action="ALLOW_NON_FACTORY",
        direction="NEUTRAL",
        size_multiplier=_ONE,
        conviction=_HALF,
        veto=False,
        risk_reduction=False,
        reason_codes=("NO_FACTORY_SIGNATURE",),
        metrics=metrics,
    )


# ---------------------------------------------------------------------------
# Coupling #9: C09_RATE_X_CARRY
# ---------------------------------------------------------------------------
def evaluate_c09_rate_x_carry(inp: RateCarryInput, *, decision_ts_ms: int) -> CouplingDecision:
    """Section 14 #9: R1/R2 European box-financed carry active ONLY while carry - box >= 2%/yr."""
    sym = _strict_ident(inp.symbol, "symbol")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    carry_pct = _strict_decimal(inp.carry_net_yield_ann_pct, "carry_net_yield_ann_pct")
    box_pct = _strict_decimal(inp.box_borrow_rate_ann_pct, "box_borrow_rate_ann_pct")
    equity = _strict_positive(inp.sleeve_equity_usd, "sleeve_equity_usd")
    req_borrow = _strict_nonneg(inp.requested_borrow_usd, "requested_borrow_usd")
    proven = _strict_bool(inp.sleeve_proven_passed, "sleeve_proven_passed")
    min_spread = _strict_positive(inp.min_spread_pct, "min_spread_pct")
    max_b2e = _strict_range(inp.max_borrow_to_equity, "max_borrow_to_equity", _ZERO, C09_MAX_BORROW_TO_EQUITY)

    if not isinstance(inp.exercise_style, str) or inp.exercise_style.strip().upper() != "EUROPEAN":
        raise CouplingValidationError(
            "AMERICAN_OPTION_REJECTED",
            f"Box financing requires European-style options ONLY (got {inp.exercise_style!r})",
        )

    with localcontext(_CTX):
        spread = carry_pct - box_pct
        max_borrow_usd = _q4(equity * max_b2e)
        metrics: dict[str, Any] = {
            "age_ms": age_ms,
            "carry_net_yield_ann_pct": _q4(carry_pct),
            "box_borrow_rate_ann_pct": _q4(box_pct),
            "carry_minus_box_spread_pct": _q4(spread),
            "sleeve_equity_usd": _q4(equity),
            "max_borrow_usd": max_borrow_usd,
            "approved_borrow_usd": _ZERO,
            "exercise_style": "EUROPEAN",
            "sleeve_proven_passed": proven,
        }

        if not proven:
            return CouplingDecision(
                coupling_id="C09_RATE_X_CARRY",
                section_ref="S14#9",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="DENY_FINANCING_UNPROVEN_SLEEVE",
                direction="VETO",
                size_multiplier=_ONE,
                conviction=_ONE,
                veto=True,
                risk_reduction=True,
                reason_codes=("SLEEVE_NOT_PROVEN_PASSED_R3",),
                metrics=metrics,
            )

        if spread < min_spread:
            return CouplingDecision(
                coupling_id="C09_RATE_X_CARRY",
                section_ref="S14#9",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="CUT_BOX_FINANCING_SPREAD_BELOW_2PCT",
                direction="VETO",
                size_multiplier=_ONE,
                conviction=_ONE,
                veto=True,
                risk_reduction=True,
                reason_codes=("CARRY_MINUS_BOX_BELOW_2PCT_AUTO_CUT",),
                metrics=metrics,
            )

        approved = min(req_borrow, max_borrow_usd)
        lev_mult = _q4((equity + approved) / equity)
        metrics["approved_borrow_usd"] = _q4(approved)
        reasons = ["EUROPEAN_BOX_SPREAD_GE_2PCT"]
        if req_borrow > max_borrow_usd:
            reasons.append("CAPPED_AT_50PCT_EQUITY_R3")

        return CouplingDecision(
            coupling_id="C09_RATE_X_CARRY",
            section_ref="S14#9",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=True,
            action="ALLOW_BOX_FINANCED_CARRY",
            direction="LONG",
            size_multiplier=lev_mult,
            conviction=_clamp(_D("0.65") + (spread - min_spread) / _D("25"), _D("0.65"), _ONE),
            veto=False,
            risk_reduction=False,
            reason_codes=tuple(reasons),
            metrics=metrics,
        )


# ---------------------------------------------------------------------------
# Coupling #10: C10_BOX_STRESS_X_ALL
# ---------------------------------------------------------------------------
def evaluate_c10_box_stress_x_all(inp: BoxStressAllInput, *, decision_ts_ms: int) -> CouplingDecision:
    """Section 14 #10: Box-spread stress spike (>= 100 bp over T-bill) smoothly cutting leverage."""
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    box_pct = _strict_decimal(inp.box_rate_ann_pct, "box_rate_ann_pct")
    tbill_pct = _strict_decimal(inp.tbill_rate_ann_pct, "tbill_rate_ann_pct")
    stress_start = _strict_positive(inp.stress_start_bp, "stress_start_bp")
    sleeves = tuple(_strict_ident(s, "sleeve") for s in inp.sleeves)
    if not sleeves:
        raise CouplingValidationError("EMPTY_SLEEVES", "sleeves cannot be empty")

    with localcontext(_CTX):
        spread_bp = (box_pct - tbill_pct) * _HUNDRED
        if spread_bp < stress_start:
            mult = _ONE
            regime = "NORMAL"
            active = False
            lend_into_spike = False
            risk_red = False
            action = "NORMAL_LEVERAGE"
            reasons = ("BOX_OVER_TBILL_BELOW_100BP",)
        else:
            excess_bp = spread_bp - stress_start
            raw_mult = C10_STRESS_BASE_MULT - (excess_bp * C10_STRESS_SLOPE_PER_BP)
            mult = _q4(_clamp(raw_mult, C10_STRESS_FLOOR_MULT, C10_STRESS_BASE_MULT))
            active = True
            lend_into_spike = True
            risk_red = True
            if spread_bp >= _D("210"):
                regime = "EXTREME_CRISIS_FLOOR"
                reasons = ("BOX_STRESS_SPIKE_GE_100BP", "CRISIS_FLOOR_ACTIVE", "LEND_INTO_SPIKE")
            elif spread_bp >= _D("130"):
                regime = "CRISIS_CUT"
                reasons = ("BOX_STRESS_SPIKE_GE_100BP", "OCT_2008_STRESS_BAND", "LEND_INTO_SPIKE")
            else:
                regime = "STRESS_CUT"
                reasons = ("BOX_STRESS_SPIKE_GE_100BP", "LEND_INTO_SPIKE")
            action = "SMOOTH_LEVERAGE_CUT_ALL_SLEEVES"

        sleeve_mults = {s: _decimal_text(mult) for s in sleeves}
        return CouplingDecision(
            coupling_id="C10_BOX_STRESS_X_ALL",
            section_ref="S14#10",
            symbol="ALL_SLEEVES",
            decision_ts_ms=dec_ms,
            active=active,
            action=action,
            direction="NEUTRAL" if not active else "VETO",
            size_multiplier=mult,
            conviction=_ONE if active else _ZERO,
            veto=False,
            risk_reduction=risk_red,
            reason_codes=reasons,
            metrics={
                "age_ms": age_ms,
                "box_over_tbill_bp": _q4(spread_bp),
                "regime": regime,
                "new_borrowing_blocked": active,
                "lend_into_spike": lend_into_spike,
                "sleeve_multipliers": sleeve_mults,
            },
        )


# ---------------------------------------------------------------------------
# Coupling #11: C11_O2_CASCADE_VETO_X_FADE
# ---------------------------------------------------------------------------
def evaluate_c11_o2_cascade_veto_x_fade(
    inp: O2CascadeFadeVetoInput,
    *,
    decision_ts_ms: int,
) -> CouplingDecision:
    """Section 14 #11: Hard veto blocking weekend fade into dense HL liquidation clusters (C244)."""
    sym = _strict_ident(inp.symbol, "symbol")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    fade_dir = _strict_enum(inp.fade_direction, "fade_direction", frozenset({"LONG", "SHORT"}))
    move_dir = _strict_enum(inp.move_direction, "move_direction", frozenset({"UP", "DOWN"}))
    cluster_side = _strict_enum(inp.nearest_cluster_side, "nearest_cluster_side", frozenset({"LONG_LIQ", "SHORT_LIQ", "NONE"}))
    dist_pct = _strict_nonneg(inp.cluster_distance_pct, "cluster_distance_pct")
    cluster_usd = _strict_nonneg(inp.cluster_notional_usd, "cluster_notional_usd")
    oi_usd = _strict_positive(inp.market_open_interest_usd, "market_open_interest_usd")
    max_dist = _strict_positive(inp.max_cluster_distance_pct, "max_cluster_distance_pct")
    min_oi_frac = _strict_range(inp.min_cluster_oi_frac, "min_cluster_oi_frac", _ZERO, _ONE)
    min_usd = _strict_positive(inp.min_cluster_usd, "min_cluster_usd")

    with localcontext(_CTX):
        cluster_oi_frac = cluster_usd / oi_usd
        dense = cluster_side != "NONE" and cluster_usd >= min_usd and cluster_oi_frac >= min_oi_frac and dist_pct <= max_dist
        running_into_cluster = (
            (move_dir == "DOWN" and cluster_side == "LONG_LIQ" and fade_dir == "LONG")
            or (move_dir == "UP" and cluster_side == "SHORT_LIQ" and fade_dir == "SHORT")
        )

        metrics = {
            "age_ms": age_ms,
            "fade_direction": fade_dir,
            "move_direction": move_dir,
            "nearest_cluster_side": cluster_side,
            "cluster_distance_pct": _q4(dist_pct),
            "cluster_notional_usd": _q4(cluster_usd),
            "cluster_oi_frac": _q6(cluster_oi_frac),
            "cluster_is_dense": dense,
        }

        if dense and running_into_cluster:
            return CouplingDecision(
                coupling_id="C11_O2_CASCADE_VETO_X_FADE",
                section_ref="S14#11",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="VETO_FADE_DENSE_LIQ_CASCADE_C244",
                direction="VETO",
                size_multiplier=_ZERO,
                conviction=_ONE,
                veto=True,
                risk_reduction=True,
                reason_codes=("DENSE_HL_LIQUIDATION_CLUSTER_MAGNET", "C244_CASCADES_CONTINUE_VETO"),
                metrics=metrics,
            )

        return CouplingDecision(
            coupling_id="C11_O2_CASCADE_VETO_X_FADE",
            section_ref="S14#11",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=False,
            action="ALLOW_FADE",
            direction=fade_dir,
            size_multiplier=_ONE,
            conviction=_HALF,
            veto=False,
            risk_reduction=False,
            reason_codes=("NO_DENSE_CASCADE_CLUSTER_IN_PATH",),
            metrics=metrics,
        )


# ---------------------------------------------------------------------------
# Coupling #12: C12_G2_X_M5_HIGH_CONVICTION_SHORT
# ---------------------------------------------------------------------------
def evaluate_c12_g2_x_m5_high_conviction_short(
    inp: G2M5ShortInput,
    *,
    decision_ts_ms: int,
) -> CouplingDecision:
    """Section 14 #12: On-chain rot (M5) + team/VC unlock CEX inflow (G2) -> high-conviction short."""
    sym = _strict_ident(inp.symbol, "symbol")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    listed = _strict_bool(inp.perp_listed_on_hl, "perp_listed_on_hl")
    rot_score = _strict_range(inp.m5_rot_score, "m5_rot_score", _ZERO, _HUNDRED)
    inflow_usd = _strict_nonneg(inp.g2_unlock_cex_inflow_usd, "g2_unlock_cex_inflow_usd")
    mcap = _strict_positive(inp.circulating_mcap_usd, "circulating_mcap_usd")
    fee_chg = _strict_decimal(inp.g2_protocol_fee_change_30d_pct, "g2_protocol_fee_change_30d_pct")
    min_rot = _strict_range(inp.min_rot_score, "min_rot_score", _ZERO, _HUNDRED)
    min_inflow = _strict_positive(inp.min_unlock_inflow_usd, "min_unlock_inflow_usd")
    min_mcap_pct = _strict_positive(inp.min_unlock_mcap_pct, "min_unlock_mcap_pct")

    with localcontext(_CTX):
        inflow_mcap_pct = (inflow_usd / mcap) * _HUNDRED
        rot_hit = rot_score >= min_rot
        unlock_hit = inflow_usd >= min_inflow and inflow_mcap_pct >= min_mcap_pct
        cold_roof_defi = fee_chg <= _D("-25")

        metrics = {
            "age_ms": age_ms,
            "m5_rot_score": _q4(rot_score),
            "g2_unlock_cex_inflow_usd": _q4(inflow_usd),
            "unlock_inflow_mcap_pct": _q4(inflow_mcap_pct),
            "g2_protocol_fee_change_30d_pct": _q4(fee_chg),
            "cold_roof_defi": cold_roof_defi,
        }

        if not listed:
            return CouplingDecision(
                coupling_id="C12_G2_X_M5_HIGH_CONVICTION_SHORT",
                section_ref="S14#12",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=False,
                action="NO_ACTION_NOT_LISTED",
                direction="FLAT",
                size_multiplier=_ZERO,
                conviction=_ZERO,
                veto=False,
                risk_reduction=False,
                reason_codes=("NOT_PERP_LISTED_ON_HL",),
                metrics=metrics,
            )

        if rot_hit and unlock_hit:
            reasons = ["M5_ONCHAIN_ROT_CONFIRMED", "G2_TEAM_VC_UNLOCK_CEX_INFLOW"]
            conv = _D("0.90")
            if cold_roof_defi:
                reasons.append("G2_COLD_ROOF_DEFI_FEE_COLLAPSE")
                conv = _D("0.98")
            return CouplingDecision(
                coupling_id="C12_G2_X_M5_HIGH_CONVICTION_SHORT",
                section_ref="S14#12",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="HIGH_CONVICTION_ALT_MEME_SHORT",
                direction="SHORT",
                size_multiplier=_D("1.50"),
                conviction=conv,
                veto=False,
                risk_reduction=False,
                reason_codes=tuple(reasons),
                metrics=metrics,
            )

        if rot_hit or unlock_hit:
            reason = "M5_ROT_ONLY" if rot_hit else "G2_UNLOCK_INFLOW_ONLY"
            return CouplingDecision(
                coupling_id="C12_G2_X_M5_HIGH_CONVICTION_SHORT",
                section_ref="S14#12",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="STANDARD_SHORT_SINGLE_SIGNAL",
                direction="SHORT",
                size_multiplier=_D("0.75"),
                conviction=_D("0.65"),
                veto=False,
                risk_reduction=False,
                reason_codes=(reason,),
                metrics=metrics,
            )

        return CouplingDecision(
            coupling_id="C12_G2_X_M5_HIGH_CONVICTION_SHORT",
            section_ref="S14#12",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=False,
            action="NO_ACTION",
            direction="FLAT",
            size_multiplier=_ZERO,
            conviction=_ZERO,
            veto=False,
            risk_reduction=False,
            reason_codes=("NO_ROT_OR_UNLOCK_INFLOW",),
            metrics=metrics,
        )


# ---------------------------------------------------------------------------
# Coupling #13: C13_S3_X_ROC_RESET
# ---------------------------------------------------------------------------
def evaluate_c13_s3_x_roc_reset(inp: S3RocResetInput, *, decision_ts_ms: int) -> CouplingDecision:
    """Section 14 #13: Measured crypto session-drift window gating ROC-reset trend entries."""
    sym = _strict_ident(inp.symbol, "symbol")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    roc_sig = _strict_bool(inp.roc_reset_signal, "roc_reset_signal")
    session = _strict_enum(inp.current_session, "current_session", VALID_SESSIONS)
    drift_bp = _strict_decimal(inp.session_net_drift_bp, "session_net_drift_bp")
    t_stat = _strict_decimal(inp.session_t_stat, "session_t_stat")
    ctrl_bp = _strict_decimal(inp.random_session_control_bp, "random_session_control_bp")
    min_drift = _strict_positive(inp.min_net_drift_bp, "min_net_drift_bp")
    min_t = _strict_positive(inp.min_t_stat, "min_t_stat")

    with localcontext(_CTX):
        beats_ctrl = drift_bp > ctrl_bp
        good_session = drift_bp >= min_drift and beats_ctrl and t_stat >= min_t
        metrics = {
            "age_ms": age_ms,
            "current_session": session,
            "session_net_drift_bp": _q4(drift_bp),
            "random_session_control_bp": _q4(ctrl_bp),
            "excess_over_control_bp": _q4(drift_bp - ctrl_bp),
            "session_t_stat": _q4(t_stat),
        }

        if not roc_sig:
            return CouplingDecision(
                coupling_id="C13_S3_X_ROC_RESET",
                section_ref="S14#13",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=False,
                action="NO_ACTION",
                direction="FLAT",
                size_multiplier=_ZERO,
                conviction=_ZERO,
                veto=False,
                risk_reduction=False,
                reason_codes=("NO_ROC_RESET_ENTRY",),
                metrics=metrics,
            )

        if good_session:
            conv = _clamp(_D("0.60") + (t_stat / _D("10")), _D("0.60"), _ONE)
            return CouplingDecision(
                coupling_id="C13_S3_X_ROC_RESET",
                section_ref="S14#13",
                symbol=sym,
                decision_ts_ms=dec_ms,
                active=True,
                action="ALLOW_TREND_ENTRY_OPTIMAL_SESSION",
                direction="LONG",
                size_multiplier=_ONE,
                conviction=_q4(conv),
                veto=False,
                risk_reduction=False,
                reason_codes=("S3_DRIFT_SESSION_CONFIRMED", "BEATS_RANDOM_SESSION_CONTROL"),
                metrics=metrics,
            )

        reasons: list[str] = []
        if drift_bp < min_drift:
            reasons.append("SESSION_NET_DRIFT_TOO_LOW")
        if not beats_ctrl:
            reasons.append("BELOW_RANDOM_SESSION_CONTROL")
        if t_stat < min_t:
            reasons.append("SESSION_T_STAT_TOO_LOW")

        return CouplingDecision(
            coupling_id="C13_S3_X_ROC_RESET",
            section_ref="S14#13",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=True,
            action="DEFER_TREND_ENTRY_ADVERSE_SESSION",
            direction="VETO",
            size_multiplier=_ZERO,
            conviction=_D("0.85"),
            veto=True,
            risk_reduction=True,
            reason_codes=tuple(reasons),
            metrics=metrics,
        )


# ---------------------------------------------------------------------------
# Coupling #14: C14_O1_X_MEME_COLLAPSE_LIQ
# ---------------------------------------------------------------------------
def evaluate_c14_o1_x_meme_collapse_liq(
    inp: O1MemeCollapseInput,
    *,
    decision_ts_ms: int,
) -> CouplingDecision:
    """Section 14 #14: Memecoin collapse routed simultaneously to Meme Desk exit + O1 liq watch."""
    mint = _strict_ident(inp.token_mint, "token_mint")
    sym = _strict_ident(inp.symbol, "symbol")
    _, dec_ms, age_ms = _check_causal_freshness(inp.obs_ts_ms, decision_ts_ms, inp.max_age_ms)
    dd_pct = _strict_range(inp.drawdown_from_peak_pct, "drawdown_from_peak_pct", _ZERO, _HUNDRED)
    liq_drain = _strict_range(inp.liquidity_drain_pct, "liquidity_drain_pct", _ZERO, _HUNDRED)
    dev_dump = _strict_bool(inp.dev_dump_detected, "dev_dump_detected")
    bonus_pct = _strict_range(inp.estimated_liquidation_bonus_pct, "estimated_liquidation_bonus_pct", _ZERO, _D("50"))
    hf = None if inp.min_health_factor is None else _strict_nonneg(inp.min_health_factor, "min_health_factor")

    protocols: list[str] = []
    for p in inp.listed_on_lending_protocols:
        norm = _strict_ident(p, "lending_protocol").lower()
        if norm not in VALID_LENDING_PROTOCOLS:
            raise CouplingValidationError("UNKNOWN_LENDING_PROTOCOL", f"Unsupported lending protocol: {p!r}")
        if norm not in protocols:
            protocols.append(norm)

    collapse_reasons: list[str] = []
    if dd_pct >= C14_COLLAPSE_DRAWDOWN_PCT:
        collapse_reasons.append("MEME_DRAWDOWN_GE_35PCT")
    if liq_drain >= C14_COLLAPSE_LIQ_DRAIN_PCT:
        collapse_reasons.append("LIQUIDITY_DRAIN_GE_40PCT")
    if dev_dump:
        collapse_reasons.append("DEV_DUMP_DETECTED")

    collapsed = bool(collapse_reasons)
    if not collapsed:
        return CouplingDecision(
            coupling_id="C14_O1_X_MEME_COLLAPSE_LIQ",
            section_ref="S14#14",
            symbol=sym,
            decision_ts_ms=dec_ms,
            active=False,
            action="NO_ACTION",
            direction="NEUTRAL",
            size_multiplier=_ONE,
            conviction=_ZERO,
            veto=False,
            risk_reduction=False,
            reason_codes=("NO_COLLAPSE_TRIGGER",),
            metrics={
                "age_ms": age_ms,
                "token_mint": mint,
                "drawdown_from_peak_pct": _q4(dd_pct),
                "liquidity_drain_pct": _q4(liq_drain),
                "routes": {"meme_desk": "HOLD", "o1_liq_desk": "IDLE"},
            },
        )

    if protocols:
        if hf is not None and hf < _ONE:
            o1_action = "O1_LIQUIDATE_NOW"
            collapse_reasons.append("O1_BORROWER_UNDERWATER_HF_LT_1")
        elif hf is not None and hf < C14_WATCH_HEALTH_FACTOR:
            o1_action = "O1_HIGH_PRIORITY_WATCH"
            collapse_reasons.append("O1_BORROWER_NEAR_LIQUIDATION")
        else:
            o1_action = "O1_COLLATERAL_WATCH"
            collapse_reasons.append("O1_LENDING_COLLATERAL_ALERT")
        action = "ROUTE_MEME_EXIT_AND_O1_LIQ"
    else:
        o1_action = "O1_NOT_LISTED"
        action = "ROUTE_MEME_EXIT_ONLY"

    return CouplingDecision(
        coupling_id="C14_O1_X_MEME_COLLAPSE_LIQ",
        section_ref="S14#14",
        symbol=sym,
        decision_ts_ms=dec_ms,
        active=True,
        action=action,
        direction="EXIT",
        size_multiplier=_ZERO,
        conviction=_ONE,
        veto=True,
        risk_reduction=True,
        reason_codes=tuple(collapse_reasons),
        metrics={
            "age_ms": age_ms,
            "token_mint": mint,
            "drawdown_from_peak_pct": _q4(dd_pct),
            "liquidity_drain_pct": _q4(liq_drain),
            "lending_protocols": protocols,
            "min_health_factor": None if hf is None else _decimal_text(_q4(hf)),
            "estimated_liquidation_bonus_pct": _q4(bonus_pct),
            "routes": {
                "meme_desk": "FORCE_EXIT_MEME",
                "o1_liq_desk": o1_action,
            },
        },
    )


# ---------------------------------------------------------------------------
# Coupling #15: C15_G1_X_S1_THERMAL_OVERNIGHT
# ---------------------------------------------------------------------------
def evaluate_c15_g1_x_s1_thermal_overnight(
    inp: G1S1ThermalOvernightInput,
    *,
    decision_ts_ms: int,
) -> CouplingDecision:
    """Section 14 #15: Point-in-time AI roof thermal gap entered strictly in overnight session."""
    sym = _strict_ident(inp.symbol, "symbol")
    obs = _strict_int(inp.obs_ts_ms, "obs_ts_ms", minimum=0, maximum=_MAX_EPOCH_MS)
    pub = _strict_int(inp.publication_ts_ms, "publication_ts_ms", minimum=0, maximum=_MAX_EPOCH_MS)
    dec = _strict_int(decision_ts_ms, "decision_ts_ms", minimum=0, maximum=_MAX_EPOCH_MS)
    earn = _strict_int(inp.earnings_ts_ms, "earnings_ts_ms", minimum=0, maximum=_MAX_EPOCH_MS)

    # Strict Point-in-Time Causality: obs <= pub <= decision < earnings
    if not (obs <= pub <= dec < earn):
        raise CausalityViolationError(
            "POINT_IN_TIME_VIOLATION",
            f"G1xS1 requires obs({obs}) <= pub({pub}) <= decision({dec}) < earnings({earn})",
        )

    claimed = _strict_range(inp.claimed_utilization_pct, "claimed_utilization_pct", _ZERO, _HUNDRED)
    observed = _strict_range(inp.observed_thermal_utilization_pct, "observed_thermal_utilization_pct", _ZERO, _HUNDRED)
    overnight = _strict_bool(inp.is_overnight_session, "is_overnight_session")
    funding_drag = _strict_decimal(inp.overnight_funding_drag_bp, "overnight_funding_drag_bp")
    min_gap = _strict_positive(inp.min_thermal_gap_pct, "min_thermal_gap_pct")
    max_drag = _strict_positive(inp.max_funding_drag_bp, "max_funding_drag_bp")
    venue = _strict_enum(inp.venue, "venue", frozenset({"HL_XYZ", "MT5_DEMO"}))

    with localcontext(_CTX):
        gap = observed - claimed
        abs_gap = abs(gap)
        metrics = {
            "claimed_utilization_pct": _q4(claimed),
            "observed_thermal_utilization_pct": _q4(observed),
            "thermal_gap_pct": _q4(gap),
            "is_overnight_session": overnight,
            "overnight_funding_drag_bp": _q4(funding_drag),
            "hours_until_earnings": _q4(_D(earn - dec) / _D("3600000")),
            "venue": venue.lower(),
        }

        if abs_gap < min_gap:
            return CouplingDecision(
                coupling_id="C15_G1_X_S1_THERMAL_OVERNIGHT",
                section_ref="S14#15",
                symbol=sym,
                decision_ts_ms=dec,
                active=False,
                action="NO_ACTION",
                direction="FLAT",
                size_multiplier=_ZERO,
                conviction=_ZERO,
                veto=False,
                risk_reduction=False,
                reason_codes=("THERMAL_GAP_BELOW_THRESHOLD",),
                metrics=metrics,
            )

        target_dir = "LONG" if gap > _ZERO else "SHORT"
        gap_reason = "HOT_ROOF_AHEAD_OF_GUIDANCE" if gap > _ZERO else "COLD_ROOF_DELAYED_CAPACITY"

        if not overnight:
            return CouplingDecision(
                coupling_id="C15_G1_X_S1_THERMAL_OVERNIGHT",
                section_ref="S14#15",
                symbol=sym,
                decision_ts_ms=dec,
                active=True,
                action="WAIT_FOR_OVERNIGHT_SESSION",
                direction="VETO",
                size_multiplier=_ZERO,
                conviction=_D("0.80"),
                veto=True,
                risk_reduction=True,
                reason_codes=(gap_reason, "S1_CASH_HOURS_FLAT_GATE"),
                metrics=metrics,
            )

        if target_dir == "LONG" and funding_drag > max_drag:
            return CouplingDecision(
                coupling_id="C15_G1_X_S1_THERMAL_OVERNIGHT",
                section_ref="S14#15",
                symbol=sym,
                decision_ts_ms=dec,
                active=True,
                action="VETO_OVERNIGHT_FUNDING_DRAG",
                direction="VETO",
                size_multiplier=_ZERO,
                conviction=_D("0.90"),
                veto=True,
                risk_reduction=True,
                reason_codes=(gap_reason, "OVERNIGHT_FUNDING_DRAG_EXCEEDS_CAP"),
                metrics=metrics,
            )

        conv = _clamp(_D("0.65") + (abs_gap - min_gap) / _D("80"), _D("0.65"), _ONE)
        return CouplingDecision(
            coupling_id="C15_G1_X_S1_THERMAL_OVERNIGHT",
            section_ref="S14#15",
            symbol=sym,
            decision_ts_ms=dec,
            active=True,
            action="ENTER_OVERNIGHT_THERMAL",
            direction=target_dir,
            size_multiplier=_ONE,
            conviction=_q4(conv),
            veto=False,
            risk_reduction=False,
            reason_codes=(gap_reason, "S1_OVERNIGHT_DRIFT_WINDOW_ACTIVE"),
            metrics=metrics,
        )


# ---------------------------------------------------------------------------
# Combined Engine Evaluation (ALL 15 Couplings + C10 Stress Overlay)
# ---------------------------------------------------------------------------
_EVALUATOR_BY_ID = {
    "C01_SHIELD_X_PERPS": (ShieldPerpsInput, evaluate_c01_shield_x_perps),
    "C02_ROC_RESET_X_CARRY": (RocResetCarryInput, evaluate_c02_roc_reset_x_carry),
    "C03_WHALE_X_ROC_RESET": (WhaleRocResetInput, evaluate_c03_whale_x_roc_reset),
    "C04_TWAP_X_FADE_VETO": (TwapFadeVetoInput, evaluate_c04_twap_x_fade_veto),
    "C05_WEATHER_X_ENERGY_XYZ": (WeatherEnergyInput, evaluate_c05_weather_x_energy_xyz),
    "C06_DISTRESS_X_CARRY": (DistressCarryInput, evaluate_c06_distress_x_carry),
    "C07_SHIELD_M1_M3_CONFLUENCE": (ShieldM1M3Input, evaluate_c07_shield_m1_m3_confluence),
    "C08_M2_INVERSE_FACTORY_BLACKLIST": (M2InverseBlacklistInput, evaluate_c08_m2_inverse_factory_blacklist),
    "C09_RATE_X_CARRY": (RateCarryInput, evaluate_c09_rate_x_carry),
    "C10_BOX_STRESS_X_ALL": (BoxStressAllInput, evaluate_c10_box_stress_x_all),
    "C11_O2_CASCADE_VETO_X_FADE": (O2CascadeFadeVetoInput, evaluate_c11_o2_cascade_veto_x_fade),
    "C12_G2_X_M5_HIGH_CONVICTION_SHORT": (G2M5ShortInput, evaluate_c12_g2_x_m5_high_conviction_short),
    "C13_S3_X_ROC_RESET": (S3RocResetInput, evaluate_c13_s3_x_roc_reset),
    "C14_O1_X_MEME_COLLAPSE_LIQ": (O1MemeCollapseInput, evaluate_c14_o1_x_meme_collapse_liq),
    "C15_G1_X_S1_THERMAL_OVERNIGHT": (G1S1ThermalOvernightInput, evaluate_c15_g1_x_s1_thermal_overnight),
}


def evaluate_all_couplings(
    inputs: Mapping[str, Any],
    *,
    decision_ts_ms: int,
) -> dict[str, Any]:
    """Evaluate any subset or all 15 couplings deterministically, applying C10 stress overlay."""
    dec_ms = _strict_int(decision_ts_ms, "decision_ts_ms", minimum=0, maximum=_MAX_EPOCH_MS)
    if not isinstance(inputs, Mapping):
        raise CouplingValidationError("INVALID_INPUTS", "inputs must be a mapping of coupling_id -> input dataclass")
    unknown = sorted(set(inputs.keys()) - set(ALL_COUPLING_IDS))
    if unknown:
        raise CouplingValidationError("UNKNOWN_COUPLING_ID", f"Unknown coupling ID(s): {unknown}")

    raw_decisions: dict[str, CouplingDecision] = {}
    for cid in ALL_COUPLING_IDS:
        if cid not in inputs or inputs[cid] is None:
            continue
        expected_cls, fn = _EVALUATOR_BY_ID[cid]
        item = inputs[cid]
        if not isinstance(item, expected_cls):
            raise CouplingValidationError(
                "WRONG_INPUT_TYPE",
                f"{cid} expects {expected_cls.__name__} (got {type(item).__name__})",
            )
        raw_decisions[cid] = fn(item, decision_ts_ms=dec_ms)

    # Global C10 box-stress multiplier overlay (NEVER blocks risk reductions / exits / vetoes)
    box_stress_mult = _ONE
    c10 = raw_decisions.get("C10_BOX_STRESS_X_ALL")
    if c10 is not None and c10.active:
        box_stress_mult = c10.size_multiplier

    decisions_out: dict[str, dict[str, Any]] = {}
    active_vetoes: list[str] = []
    active_exits: list[str] = []
    blacklisted_mints: list[str] = []
    risk_reductions: list[str] = []

    with localcontext(_CTX):
        for cid in ALL_COUPLING_IDS:
            dec = raw_decisions.get(cid)
            if dec is None:
                continue
            row = dec.to_dict()
            if cid != "C10_BOX_STRESS_X_ALL" and not dec.risk_reduction and not dec.veto and dec.size_multiplier > _ZERO:
                eff_mult = _q4(dec.size_multiplier * box_stress_mult)
                row["effective_size_multiplier"] = _decimal_text(eff_mult)
                row["c10_overlay_applied"] = box_stress_mult < _ONE
            else:
                row["effective_size_multiplier"] = _decimal_text(_q4(dec.size_multiplier))
                row["c10_overlay_applied"] = False
            decisions_out[cid] = row

            if dec.veto:
                active_vetoes.append(cid)
            if dec.direction == "EXIT":
                active_exits.append(cid)
            if dec.direction == "BLACKLIST":
                blacklisted_mints.append(dec.symbol)
            if dec.risk_reduction:
                risk_reductions.append(cid)

    payload = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "decision_ts_ms": dec_ms,
        "evaluated_count": len(decisions_out),
        "total_supported_couplings": len(ALL_COUPLING_IDS),
        "box_stress_multiplier": _decimal_text(_q4(box_stress_mult)),
        "active_vetoes": active_vetoes,
        "active_exits": active_exits,
        "blacklisted_mints": sorted(set(blacklisted_mints)),
        "risk_reductions": risk_reductions,
        "decisions": decisions_out,
    }
    return payload | {"snapshot_sha256": canonical_sha256(payload)}


# ---------------------------------------------------------------------------
# Track F #1: carry_sameday Phase-A Coverage Gate & Implementation Shortfall
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CarrySamedayDayRecord:
    day_utc: str
    obs_ts_ms: int
    universe_coins: tuple[str, ...]
    predicted_7d_by_coin: Mapping[str, Decimal]
    settled_7d_by_coin: Mapping[str, Decimal]
    scored_return_bp: Decimal | None = None
    executed_return_bp: Decimal | None = None
    fill_delay_hours: Decimal | None = None
    missed_monday: bool = False
    maker_fill_fraction: Decimal | None = None


def _average_ranks(values: Sequence[Decimal]) -> list[Decimal]:
    """Exact Decimal average ranks (1-based) with deterministic tie handling."""
    n = len(values)
    indexed = sorted(enumerate(values), key=lambda pair: pair[1])
    ranks = [_ZERO] * n
    i = 0
    with localcontext(_CTX):
        while i < n:
            j = i + 1
            while j < n and indexed[j][1] == indexed[i][1]:
                j += 1
            avg_rank = (_D(i + 1) + _D(j)) / _TWO
            for k in range(i, j):
                ranks[indexed[k][0]] = avg_rank
            i = j
    return ranks


def _exact_spearman_rank_corr(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal | None:
    """Exact Decimal Spearman rank correlation (returns None if < 2 points or zero variance)."""
    n = len(xs)
    if n < 2 or n != len(ys):
        return None
    rx = _average_ranks(xs)
    ry = _average_ranks(ys)
    with localcontext(_CTX):
        dn = _D(n)
        mx = sum(rx, _ZERO) / dn
        my = sum(ry, _ZERO) / dn
        cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
        vx = sum((a - mx) * (a - mx) for a in rx)
        vy = sum((b - my) * (b - my) for b in ry)
        if vx <= _ZERO or vy <= _ZERO:
            return None
        corr = cov / (vx * vy).sqrt()
        return _clamp(corr, -_ONE, _ONE)


def evaluate_carry_sameday_readiness(
    daily_observations: Sequence[CarrySamedayDayRecord],
    *,
    decision_ts_ms: int,
    required_phase_a_days: int = CARRY_SAMEDAY_PHASE_A_DAYS,
    min_rank_corr: Decimal = CARRY_SAMEDAY_MIN_RANK_CORR,
    min_coverage_frac: Decimal = CARRY_SAMEDAY_MIN_COVERAGE_FRAC,
    min_coins_per_day: int = CARRY_SAMEDAY_MIN_COINS_PER_DAY,
    home_pc_baseline_shortfall_frac: Decimal = HOME_PC_BASELINE_SHORTFALL_FRAC,
    target_max_shortfall_frac: Decimal = TARGET_MAX_SHORTFALL_FRAC,
    max_fill_delay_hours: Decimal = TARGET_MAX_FILL_DELAY_HOURS,
) -> dict[str, Any]:
    """Track F #1: Evaluate HL_EDGE §137 carry_sameday Phase-A gate + 25% shortfall tracker."""
    dec_ms = _strict_int(decision_ts_ms, "decision_ts_ms", minimum=0, maximum=_MAX_EPOCH_MS)
    req_days = _strict_int(required_phase_a_days, "required_phase_a_days", minimum=1, maximum=365)
    min_rc = _strict_range(min_rank_corr, "min_rank_corr", -_ONE, _ONE)
    min_cov = _strict_range(min_coverage_frac, "min_coverage_frac", _ZERO, _ONE)
    min_coins = _strict_int(min_coins_per_day, "min_coins_per_day", minimum=2)
    base_sf = _strict_range(home_pc_baseline_shortfall_frac, "home_pc_baseline_shortfall_frac", _ZERO, _ONE)
    target_sf = _strict_range(target_max_shortfall_frac, "target_max_shortfall_frac", _ZERO, _ONE)
    max_delay = _strict_positive(max_fill_delay_hours, "max_fill_delay_hours")

    seen_days: set[str] = set()
    ordered = sorted(daily_observations, key=lambda r: (r.day_utc, r.obs_ts_ms))

    day_reports: list[dict[str, Any]] = []
    compared_rows: list[dict[str, Any]] = []

    total_scored_bp = _ZERO
    total_executed_bp = _ZERO
    shortfall_days = 0
    missed_mondays = 0
    delays: list[Decimal] = []
    maker_fracs: list[Decimal] = []

    with localcontext(_CTX):
        for rec in ordered:
            if not isinstance(rec, CarrySamedayDayRecord):
                raise CouplingValidationError("INVALID_RECORD", "Expected CarrySamedayDayRecord")
            if not isinstance(rec.day_utc, str) or not _DAY_UTC_RE.fullmatch(rec.day_utc):
                raise CouplingValidationError("INVALID_DAY_UTC", f"day_utc must be YYYY-MM-DD (got {rec.day_utc!r})")
            if rec.day_utc in seen_days:
                raise CouplingValidationError("DUPLICATE_DAY", f"Duplicate day_utc: {rec.day_utc}")
            seen_days.add(rec.day_utc)

            obs_ms = _strict_int(rec.obs_ts_ms, "obs_ts_ms", minimum=0, maximum=_MAX_EPOCH_MS)
            if obs_ms > dec_ms:
                raise CausalityViolationError(
                    "FUTURE_CARRY_OBSERVATION",
                    f"day {rec.day_utc} obs_ts_ms={obs_ms} exceeds decision_ts_ms={dec_ms}",
                )

            universe = tuple(dict.fromkeys(_strict_ident(c, "universe_coin") for c in rec.universe_coins))
            if not universe:
                raise CouplingValidationError("EMPTY_UNIVERSE", f"day {rec.day_utc} has empty universe_coins")

            pred_clean = {
                _strict_ident(k, "pred_coin"): _strict_decimal(v, f"predicted[{k}]")
                for k, v in rec.predicted_7d_by_coin.items()
            }
            sett_clean = {
                _strict_ident(k, "settled_coin"): _strict_decimal(v, f"settled[{k}]")
                for k, v in rec.settled_7d_by_coin.items()
            }

            common = [c for c in universe if c in pred_clean and c in sett_clean]
            coverage = _D(len(common)) / _D(len(universe))
            has_settled = any(c in sett_clean for c in universe)

            rank_corr: Decimal | None = None
            mae: Decimal | None = None
            if common:
                xs = [pred_clean[c] for c in common]
                ys = [sett_clean[c] for c in common]
                rank_corr = _exact_spearman_rank_corr(xs, ys)
                mae = sum(abs(x - y) for x, y in zip(xs, ys)) / _D(len(common))

            fail_reasons: list[str] = []
            if len(common) < min_coins:
                fail_reasons.append("COINS_BELOW_MIN")
            if coverage < min_cov:
                fail_reasons.append("COVERAGE_BELOW_90PCT")
            if rank_corr is None or rank_corr < min_rc:
                fail_reasons.append("RANK_CORR_BELOW_0_95")

            day_pass = has_settled and not fail_reasons
            row = {
                "day_utc": rec.day_utc,
                "universe_count": len(universe),
                "compared_count": len(common),
                "coverage_frac": _decimal_text(_q6(coverage)),
                "rank_corr": None if rank_corr is None else _decimal_text(_q6(rank_corr)),
                "mae": None if mae is None else _decimal_text(_q6(mae)),
                "has_settled_comparison": has_settled,
                "phase_a_day_pass": day_pass,
                "fail_reasons": fail_reasons if has_settled else ["AWAITING_BINANCE_ARCHIVE"],
            }
            day_reports.append(row)
            if has_settled:
                compared_rows.append(row)

            # Implementation-shortfall & execution hygiene tracking
            if _strict_bool(rec.missed_monday, "missed_monday"):
                missed_mondays += 1
            if rec.scored_return_bp is not None or rec.executed_return_bp is not None:
                if rec.scored_return_bp is None or rec.executed_return_bp is None:
                    raise CouplingValidationError(
                        "PARTIAL_SHORTFALL_PAIR",
                        f"day {rec.day_utc} must supply both scored_return_bp and executed_return_bp",
                    )
                scored_bp = _strict_decimal(rec.scored_return_bp, "scored_return_bp")
                exec_bp = _strict_decimal(rec.executed_return_bp, "executed_return_bp")
                total_scored_bp += scored_bp
                total_executed_bp += exec_bp
                shortfall_days += 1
            if rec.fill_delay_hours is not None:
                delays.append(_strict_nonneg(rec.fill_delay_hours, "fill_delay_hours"))
            if rec.maker_fill_fraction is not None:
                maker_fracs.append(_strict_range(rec.maker_fill_fraction, "maker_fill_fraction", _ZERO, _ONE))

        # Phase-A verdict decided strictly on the first `req_days` compared days (HL_EDGE §137)
        window = compared_rows[:req_days]
        failed_in_window = [r["day_utc"] for r in window if not r["phase_a_day_pass"]]
        if failed_in_window:
            phase_a_status = "FAIL_VOID"
        elif len(window) >= req_days:
            phase_a_status = "PASS"
        else:
            phase_a_status = "COLLECTING"

        total_shortfall_bp = total_scored_bp - total_executed_bp
        capture_ratio: Decimal | None = None
        shortfall_frac: Decimal | None = None
        shortfall_improvement: Decimal | None = None
        if shortfall_days > 0 and total_scored_bp > _ZERO:
            capture_ratio = _q6(total_executed_bp / total_scored_bp)
            shortfall_frac = _q6(_ONE - capture_ratio)
            shortfall_improvement = _q6(base_sf - shortfall_frac)

        median_delay: Decimal | None = None
        max_delay_obs: Decimal | None = None
        if delays:
            s_delays = sorted(delays)
            mid = len(s_delays) // 2
            median_delay = _q4(s_delays[mid] if len(s_delays) % 2 == 1 else (s_delays[mid - 1] + s_delays[mid]) / _TWO)
            max_delay_obs = _q4(s_delays[-1])

        mean_maker = _q4(sum(maker_fracs, _ZERO) / _D(len(maker_fracs))) if maker_fracs else None
        beats_home_pc = (
            shortfall_frac is not None
            and shortfall_frac < base_sf
            and missed_mondays == 0
        )

        readiness_blockers: list[str] = []
        if phase_a_status != "PASS":
            readiness_blockers.append(f"PHASE_A_{phase_a_status}")
        if missed_mondays > 0:
            readiness_blockers.append("MISSED_MONDAY_REBALANCE")
        if shortfall_frac is not None and shortfall_frac > target_sf:
            readiness_blockers.append("SHORTFALL_ABOVE_TARGET")
        if max_delay_obs is not None and max_delay_obs > max_delay:
            readiness_blockers.append("FILL_DELAY_EXCEEDS_SERVER_TARGET")

        ready_for_owner_go = not readiness_blockers

        payload = {
            "schema": "apex.carry_sameday_readiness.v1",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "requires_owner_approval": True,
            "decision_ts_ms": dec_ms,
            "phase_a_status": phase_a_status,
            "phase_a_required_days": req_days,
            "phase_a_compared_days": len(compared_rows),
            "phase_a_window_passed_days": sum(1 for r in window if r["phase_a_day_pass"]),
            "phase_a_failed_days": failed_in_window,
            "shortfall": {
                "observed_days": shortfall_days,
                "total_scored_return_bp": _decimal_text(_q4(total_scored_bp)),
                "total_executed_return_bp": _decimal_text(_q4(total_executed_bp)),
                "total_shortfall_bp": _decimal_text(_q4(total_shortfall_bp)),
                "capture_ratio": None if capture_ratio is None else _decimal_text(capture_ratio),
                "shortfall_frac": None if shortfall_frac is None else _decimal_text(shortfall_frac),
                "home_pc_baseline_shortfall_frac": _decimal_text(base_sf),
                "shortfall_improvement_vs_home_pc": None if shortfall_improvement is None else _decimal_text(shortfall_improvement),
                "beats_home_pc_shortfall": beats_home_pc,
                "missed_mondays": missed_mondays,
                "median_fill_delay_hours": None if median_delay is None else _decimal_text(median_delay),
                "max_fill_delay_hours": None if max_delay_obs is None else _decimal_text(max_delay_obs),
                "mean_maker_fill_fraction": None if mean_maker is None else _decimal_text(mean_maker),
            },
            "ready_for_owner_go": ready_for_owner_go,
            "readiness_blockers": readiness_blockers,
            "days": day_reports,
        }
        return payload | {"report_sha256": canonical_sha256(payload)}


# ---------------------------------------------------------------------------
# Causal Lookahead-Shuffling Proof (prefix_sha256)
# ---------------------------------------------------------------------------
def _evaluate_timeline(frames: Sequence[tuple[int, Mapping[str, Any]]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    prev_ts: int | None = None
    for ts_ms, coupling_inputs in frames:
        cur_ts = _strict_int(ts_ms, "frame.decision_ts_ms", minimum=0, maximum=_MAX_EPOCH_MS)
        if prev_ts is not None and cur_ts < prev_ts:
            raise CouplingValidationError("NON_MONOTONIC_TIMELINE", "Timeline frames must be monotonically ordered")
        prev_ts = cur_ts
        out.append(evaluate_all_couplings(coupling_inputs, decision_ts_ms=cur_ts))
    return out


def prove_causality(
    frames: Sequence[tuple[int, Mapping[str, Any]]],
    *,
    split_index: int | None = None,
) -> dict[str, Any]:
    """Prove strict causality via prefix_sha256 invariance under future-suffix perturbation."""
    if len(frames) < 2:
        raise CouplingValidationError("TIMELINE_TOO_SHORT", "prove_causality requires at least 2 timeline frames")
    idx = (len(frames) // 2) if split_index is None else _strict_int(split_index, "split_index", minimum=1, maximum=len(frames) - 1)

    orig_results = _evaluate_timeline(frames)
    prefix_orig_sha = canonical_sha256(orig_results[:idx])
    suffix_orig_sha = canonical_sha256(orig_results[idx:])

    # Perturb the future suffix: inject a severe C10 crisis shock + reverse future frames
    suffix = frames[idx:]
    future_timestamps = [ts for ts, _ in suffix]
    future_payloads = [payload for _, payload in reversed(suffix)]
    perturbed_suffix: list[tuple[int, Mapping[str, Any]]] = []
    for k, (ts_ms, payload) in enumerate(zip(future_timestamps, future_payloads)):
        adjusted: dict[str, Any] = {}
        for cid, item in payload.items():
            if cid == "C15_G1_X_S1_THERMAL_OVERNIGHT" and isinstance(item, G1S1ThermalOvernightInput):
                adjusted[cid] = G1S1ThermalOvernightInput(
                    symbol=item.symbol,
                    obs_ts_ms=ts_ms - 60_000,
                    publication_ts_ms=ts_ms - 30_000,
                    earnings_ts_ms=ts_ms + 86_400_000,
                    claimed_utilization_pct=item.claimed_utilization_pct,
                    observed_thermal_utilization_pct=item.observed_thermal_utilization_pct,
                    is_overnight_session=item.is_overnight_session,
                    overnight_funding_drag_bp=item.overnight_funding_drag_bp,
                    min_thermal_gap_pct=item.min_thermal_gap_pct,
                    max_funding_drag_bp=item.max_funding_drag_bp,
                    venue=item.venue,
                )
            elif hasattr(item, "obs_ts_ms"):
                fields = {f: getattr(item, f) for f in item.__dataclass_fields__}
                fields["obs_ts_ms"] = ts_ms - 1_000
                adjusted[cid] = type(item)(**fields)
            else:
                adjusted[cid] = item
        # Guarantee non-trivial future suffix mutation via extreme C10 box-stress spike
        adjusted["C10_BOX_STRESS_X_ALL"] = BoxStressAllInput(
            obs_ts_ms=ts_ms - 1_000,
            box_rate_ann_pct=_D("6.80") + _D(k) * _D("0.10"),
            tbill_rate_ann_pct=_D("4.50"),
        )
        perturbed_suffix.append((ts_ms, adjusted))

    perturbed_frames = list(frames[:idx]) + perturbed_suffix
    pert_results = _evaluate_timeline(perturbed_frames)
    prefix_pert_sha = canonical_sha256(pert_results[:idx])
    suffix_pert_sha = canonical_sha256(pert_results[idx:])

    causal_ok = hmac.compare_digest(prefix_orig_sha, prefix_pert_sha)
    suffix_changed = not hmac.compare_digest(suffix_orig_sha, suffix_pert_sha)
    return {
        "causal_ok": causal_ok,
        "suffix_perturbed": suffix_changed,
        "split_index": idx,
        "total_frames": len(frames),
        "prefix_sha256": prefix_orig_sha,
        "prefix_sha256_perturbed": prefix_pert_sha,
    }


# ---------------------------------------------------------------------------
# Deterministic Offline Sample & CLI
# ---------------------------------------------------------------------------
def build_offline_sample_inputs(decision_ts_ms: int = SAMPLE_DECISION_TS_MS) -> dict[str, Any]:
    """Build deterministic sample inputs covering ALL 15 cross-desk couplings."""
    t = _strict_int(decision_ts_ms, "decision_ts_ms", minimum=100_000, maximum=_MAX_EPOCH_MS - 86_400_000)
    return {
        "C01_SHIELD_X_PERPS": ShieldPerpsInput(
            symbol="KIMCHI",
            obs_ts_ms=t - 10_000,
            perp_listed_on_hl=True,
            shield_score=_D("18"),
            top10_holder_pct=_D("62"),
            cluster_share_pct=_D("48"),
            fdv_to_real_liq=_D("21"),
            whales_distributing=True,
            dev_to_cex_inflow_usd=_D("450000"),
            hl_funding_rate_hourly_bp=_D("2"),
        ),
        "C02_ROC_RESET_X_CARRY": RocResetCarryInput(
            symbol="SOL",
            obs_ts_ms=t - 60_000,
            carry_side="LONG",
            close=_D("210"),
            ma200=_D("165"),
            ma200_slope=_D("0.04"),
            roc50=_D("0.01"),
            roc_peak_60d=_D("0.22"),
            btc_above_rising_ma200=True,
        ),
        "C03_WHALE_X_ROC_RESET": WhaleRocResetInput(
            symbol="SOL",
            obs_ts_ms=t - 60_000,
            roc_reset_signal=True,
            vetted_wallet_count=8,
            net_whale_long_usd=_D("4200000"),
            gross_whale_usd=_D("7000000"),
            stale_wallet_fraction=_D("0.10"),
        ),
        "C04_TWAP_X_FADE_VETO": TwapFadeVetoInput(
            symbol="xyz:NVDA",
            obs_ts_ms=t - 5_000,
            fade_direction="SHORT",
            twap_active=True,
            twap_direction="BUY",
            twap_remaining_notional_usd=_D("850000"),
            twap_remaining_minutes=_D("45"),
        ),
        "C05_WEATHER_X_ENERGY_XYZ": WeatherEnergyInput(
            symbol="xyz:NG",
            obs_ts_ms=t - 600_000,
            weather_recorder_healthy=True,
            ensemble_anomaly_c=_D("7.5"),
            ensemble_agreement_frac=_D("0.84"),
        ),
        "C06_DISTRESS_X_CARRY": DistressCarryInput(
            symbol="USDe",
            obs_ts_ms=t - 15_000,
            spot_price_usd=_D("0.945"),
            redemption_credible=True,
            redemption_days=_D("5"),
            perp_funding_ann_pct=_D("38.0"),
        ),
        "C07_SHIELD_M1_M3_CONFLUENCE": ShieldM1M3Input(
            token_mint="MintCleanLaunch001",
            obs_ts_ms=t - 500,
            m1_sniper_entry=True,
            m1_entry_slot=310_000_100,
            m3_smart_wallet_buy=True,
            m3_buy_slot=310_000_100,
            m3_wallet_vetted=True,
            shield_instant_pass=True,
            shield_exit_trigger=False,
            base_size_sol=_D("0.30"),
        ),
        "C08_M2_INVERSE_FACTORY_BLACKLIST": M2InverseBlacklistInput(
            token_mint="MintFactoryTrap002",
            deployer_id="FactoryDeployer43",
            obs_ts_ms=t - 1_000,
            known_factory_network=True,
            deployer_launches_30d=42,
            same_block_bundle_buys=3,
            bundle_supply_pct=_D("34"),
            m2_latency_beats_dump=False,
        ),
        "C09_RATE_X_CARRY": RateCarryInput(
            symbol="carry_sameday",
            obs_ts_ms=t - 60_000,
            carry_net_yield_ann_pct=_D("16.50"),
            box_borrow_rate_ann_pct=_D("4.50"),
            sleeve_equity_usd=_D("100000"),
            requested_borrow_usd=_D("40000"),
            exercise_style="EUROPEAN",
            sleeve_proven_passed=True,
        ),
        "C10_BOX_STRESS_X_ALL": BoxStressAllInput(
            obs_ts_ms=t - 60_000,
            box_rate_ann_pct=_D("4.85"),
            tbill_rate_ann_pct=_D("4.50"),
        ),
        "C11_O2_CASCADE_VETO_X_FADE": O2CascadeFadeVetoInput(
            symbol="ETH",
            obs_ts_ms=t - 5_000,
            fade_direction="LONG",
            move_direction="DOWN",
            nearest_cluster_side="LONG_LIQ",
            cluster_distance_pct=_D("1.20"),
            cluster_notional_usd=_D("18000000"),
            market_open_interest_usd=_D("300000000"),
        ),
        "C12_G2_X_M5_HIGH_CONVICTION_SHORT": G2M5ShortInput(
            symbol="UNLOCKMEME",
            obs_ts_ms=t - 60_000,
            perp_listed_on_hl=True,
            m5_rot_score=_D("78"),
            g2_unlock_cex_inflow_usd=_D("2500000"),
            circulating_mcap_usd=_D("200000000"),
            g2_protocol_fee_change_30d_pct=_D("-45"),
        ),
        "C13_S3_X_ROC_RESET": S3RocResetInput(
            symbol="BTC",
            obs_ts_ms=t - 60_000,
            roc_reset_signal=True,
            current_session="US_CLOSE_FUNDING",
            session_net_drift_bp=_D("6.5"),
            session_t_stat=_D("2.40"),
            random_session_control_bp=_D("1.2"),
        ),
        "C14_O1_X_MEME_COLLAPSE_LIQ": O1MemeCollapseInput(
            token_mint="MintCollapse003",
            symbol="POPCAT",
            obs_ts_ms=t - 1_000,
            drawdown_from_peak_pct=_D("48"),
            liquidity_drain_pct=_D("52"),
            dev_dump_detected=True,
            listed_on_lending_protocols=("kamino", "marginfi"),
            min_health_factor=_D("0.96"),
        ),
        "C15_G1_X_S1_THERMAL_OVERNIGHT": G1S1ThermalOvernightInput(
            symbol="xyz:NVDA",
            obs_ts_ms=t - 7_200_000,
            publication_ts_ms=t - 3_600_000,
            earnings_ts_ms=t + 86_400_000 * 5,
            claimed_utilization_pct=_D("95"),
            observed_thermal_utilization_pct=_D("40"),
            is_overnight_session=True,
            overnight_funding_drag_bp=_D("3.0"),
        ),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="APEX Master Strategy 15 Cross-Desk Couplings Engine (offline)")
    parser.add_argument("--offline-sample", action="store_true", help="Run all 15 couplings on deterministic fixtures")
    parser.add_argument("--prove-causality", action="store_true", help="Run prefix_sha256 causality proof")
    args = parser.parse_args(argv)

    t0 = SAMPLE_DECISION_TS_MS
    snap = evaluate_all_couplings(build_offline_sample_inputs(t0), decision_ts_ms=t0)
    out: dict[str, Any] = {"snapshot": snap}
    if args.prove_causality or args.offline_sample:
        frames = [
            (t0, build_offline_sample_inputs(t0)),
            (t0 + 60_000, build_offline_sample_inputs(t0 + 60_000)),
            (t0 + 120_000, build_offline_sample_inputs(t0 + 120_000)),
            (t0 + 180_000, build_offline_sample_inputs(t0 + 180_000)),
        ]
        out["causality"] = prove_causality(frames, split_index=2)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
