"""Real-time counterparty credit, exchange solvency early-warning & stablecoin reserve health monitor.

Why this exists:
  Market-neutral trading strategies remain exposed to 80-100% tail wipeouts when an exchange
  suffers a bank run, withdrawal freeze, exploit, or settlement-stablecoin depeg (Mt. Gox 2014,
  Terra/UST 2022, FTX/Alameda 2022, SVB/USDC 2023). This module scores venue solvency across
  8 objective early-warning distress signals, scores stablecoin reserve health across peg
  deviation, backing ratio, redemption congestion, and depeg velocity, propagates settlement
  stablecoin contagion to venues, throttles dynamic venue capital caps, and produces a
  prioritized, strictly human-approvable dry-run evacuation plan for APEX Terminal.

Absolute security & safety invariants:
  - Strictly OFFLINE, ADVISORY-ONLY, and DRY-RUN PLANNING.
  - Pure Python standard library only: zero network calls, zero disk I/O, zero signing/key libs.
  - Unconditionally sets `advisory_only=True`, `auto_withdraw_executed=False`,
    `execution_mode="DRY_RUN_HUMAN_APPROVAL_REQUIRED"`, `requires_explicit_owner_approval=True`.
  - Fail-closed on NaN, Inf, wrong-type, missing, or out-of-domain telemetry (never fails open).
  - Strictly deterministic and JSON-safe (`json.dumps(..., allow_nan=False)`).

Formal specification: `docs/pending/COUNTERPARTY_CREDIT_MONITOR_SPEC.md`.
"""
from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import math
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union


EXECUTION_MODE_DRY_RUN = "DRY_RUN_HUMAN_APPROVAL_REQUIRED"

TIER_PRIME = "PRIME"
TIER_NORMAL = "NORMAL"
TIER_WATCH = "WATCH"
TIER_STRESS = "STRESS"
TIER_CRITICAL_EVACUATE = "CRITICAL_EVACUATE"

TIER_ORDER: Tuple[str, ...] = (
    TIER_CRITICAL_EVACUATE,
    TIER_STRESS,
    TIER_WATCH,
    TIER_NORMAL,
    TIER_PRIME,
)

_TIER_RANK: Dict[str, int] = {tier: idx for idx, tier in enumerate(TIER_ORDER)}

TIER_CAP_MULTIPLIERS: Dict[str, float] = {
    TIER_PRIME: 1.00,
    TIER_NORMAL: 0.75,
    TIER_WATCH: 0.40,
    TIER_STRESS: 0.10,
    TIER_CRITICAL_EVACUATE: 0.00,
}

TIER_TERMINAL_STATUS_COLORS: Dict[str, str] = {
    TIER_PRIME: "green",
    TIER_NORMAL: "blue",
    TIER_WATCH: "amber",
    TIER_STRESS: "orange",
    TIER_CRITICAL_EVACUATE: "red",
}

_CENT = Decimal("0.01")

_FAIL_CLOSED_CRITICAL_CAP = 15.0
_FAIL_CLOSED_STRESS_CAP = 35.0
_FAIL_CLOSED_INCOMPLETE_CAP = 55.0
_MISSING = object()


# ---------------------------------------------------------------------------
# Recursive Secret-Field Guard (mirrors apex/desk/treasury_router.py)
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

_FORBIDDEN_COMPACT_SUBSTRINGS = (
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
    """Return True if a key/field name indicates private key, seed, mnemonic, or API secret."""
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
    """Recursively reject payloads containing secret/key/seed field names without echoing values."""
    active_ids: Set[int] = set()

    def _walk(obj: Any, path: str) -> None:
        if obj is None or isinstance(obj, (str, bytes, bytearray, int, float, bool)):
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
                            f"Forbidden secret/key field rejected in counterparty credit payload at {child_path}"
                        )
                    _walk(v, child_path)
            elif is_dataclass(obj) and not isinstance(obj, type):
                for f in fields(obj):
                    child_path = f"{path}.{f.name}"
                    if _is_forbidden_secret_key(f.name):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in counterparty credit payload at {child_path}"
                        )
                    _walk(getattr(obj, f.name), child_path)
            elif isinstance(obj, (list, tuple, set, frozenset)):
                for idx, item in enumerate(obj):
                    _walk(item, f"{path}[{idx}]")
        finally:
            active_ids.discard(obj_id)

    _walk(payload, _path)


# ---------------------------------------------------------------------------
# Venue & Stablecoin Reference Taxonomy
# ---------------------------------------------------------------------------

SUPPORTED_VENUES: Dict[str, Dict[str, Any]] = {
    "hyperliquid": {
        "venue": "hyperliquid",
        "label": "Hyperliquid",
        "category": "perp_dex",
        "settlement_stablecoin": "USDC",
        "native_token": "HYPE",
        "preferred_exit_chain": "arbitrum",
        "baseline_withdrawal_sla_s": 240,
        "custody_model": "self_custodial_l1_bridge",
    },
    "intafaced": {
        "venue": "intafaced",
        "label": "Intafaced Exchange",
        "category": "perp_exchange",
        "settlement_stablecoin": "USDC",
        "native_token": None,
        "preferred_exit_chain": "arbitrum",
        "baseline_withdrawal_sla_s": 240,
        "custody_model": "exchange_custody",
    },
    "binance": {
        "venue": "binance",
        "label": "Binance",
        "category": "cex",
        "settlement_stablecoin": "USDT",
        "native_token": "BNB",
        "preferred_exit_chain": "arbitrum",
        "baseline_withdrawal_sla_s": 300,
        "custody_model": "cex_custody",
    },
    "bybit": {
        "venue": "bybit",
        "label": "Bybit",
        "category": "cex",
        "settlement_stablecoin": "USDT",
        "native_token": None,
        "preferred_exit_chain": "arbitrum",
        "baseline_withdrawal_sla_s": 300,
        "custody_model": "cex_custody",
    },
    "okx": {
        "venue": "okx",
        "label": "OKX",
        "category": "cex",
        "settlement_stablecoin": "USDT",
        "native_token": "OKB",
        "preferred_exit_chain": "arbitrum",
        "baseline_withdrawal_sla_s": 300,
        "custody_model": "cex_custody",
    },
    "deribit": {
        "venue": "deribit",
        "label": "Deribit",
        "category": "cex",
        "settlement_stablecoin": "USDC",
        "native_token": None,
        "preferred_exit_chain": "arbitrum",
        "baseline_withdrawal_sla_s": 360,
        "custody_model": "cex_custody",
    },
    "ccxt": {
        "venue": "ccxt",
        "label": "Generic CCXT Venue",
        "category": "cex",
        "settlement_stablecoin": "USDC",
        "native_token": None,
        "preferred_exit_chain": "arbitrum",
        "baseline_withdrawal_sla_s": 360,
        "custody_model": "cex_custody",
    },
}

SUPPORTED_STABLECOINS: Dict[str, Dict[str, Any]] = {
    "USDC": {
        "symbol": "USDC",
        "display_symbol": "USDC",
        "label": "Circle USD Coin",
        "reserve_model": "fiat_backed_regulated",
        "issuer": "Circle",
        "baseline_redemption_sla_days": 1.0,
    },
    "USDT": {
        "symbol": "USDT",
        "display_symbol": "USDT",
        "label": "Tether USD",
        "reserve_model": "fiat_backed_offshore",
        "issuer": "Tether",
        "baseline_redemption_sla_days": 1.0,
    },
    "USDE": {
        "symbol": "USDE",
        "display_symbol": "USDe",
        "label": "Ethena USDe",
        "reserve_model": "crypto_delta_neutral_synthetic",
        "issuer": "Ethena",
        "baseline_redemption_sla_days": 1.0,
    },
    "DAI": {
        "symbol": "DAI",
        "display_symbol": "DAI",
        "label": "Sky / MakerDAO DAI",
        "reserve_model": "crypto_overcollateralized_rwa",
        "issuer": "Sky / MakerDAO",
        "baseline_redemption_sla_days": 0.5,
    },
}


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class VenueTelemetry:
    """Point-in-time counterparty credit telemetry snapshot for a single trading venue."""

    venue: str
    withdrawal_delay_ratio: float = 1.0
    venue_basis_anomaly_bp: float = 0.0
    reserve_outflow_24h_pct: float = 0.0
    stablecoin_peg_deviation_bp: float = 0.0
    native_token_drawdown_7d_pct: Optional[float] = None
    api_error_rate_pct: float = 0.0
    por_attestation_age_days: float = 0.0
    manual_regulatory_or_exploit_flag: bool = False
    settlement_stablecoin: Optional[str] = None
    telemetry_age_s: float = 0.0
    timestamp_utc: Optional[str] = None


@dataclass(frozen=True)
class StablecoinTelemetry:
    """Point-in-time reserve and peg-stability telemetry snapshot for a stablecoin."""

    symbol: str
    peg_deviation_bp: float = 0.0
    reserve_backing_ratio: float = 1.0
    redemption_queue_days: float = 0.0
    depeg_velocity_bp_per_h: float = 0.0
    attestation_age_days: float = 0.0
    manual_depeg_or_freeze_flag: bool = False
    telemetry_age_s: float = 0.0
    timestamp_utc: Optional[str] = None


@dataclass(frozen=True)
class CreditAssessment:
    """Deterministic advisory credit & dynamic capital-cap assessment (strictly JSON-safe)."""

    subject_id: str
    subject_type: str
    score: float
    tier: str
    cap_multiplier: float
    triggered_flags: Tuple[str, ...]
    executive_diagnosis: str
    signal_breakdown: Dict[str, Any]
    telemetry_corrupt: bool = False
    corrupt_fields: Tuple[str, ...] = ()
    telemetry_incomplete: bool = False
    missing_fields: Tuple[str, ...] = ()
    advisory_only: bool = True
    auto_withdraw_executed: bool = False
    execution_mode: str = EXECUTION_MODE_DRY_RUN
    requires_explicit_owner_approval: bool = True
    settlement_stablecoin: Optional[str] = None
    timestamp_utc: Optional[str] = None

    def __post_init__(self) -> None:
        if self.advisory_only is not True:
            raise ValueError("CreditAssessment invariant violation: advisory_only must be True")
        if self.auto_withdraw_executed is not False:
            raise ValueError("CreditAssessment invariant violation: auto_withdraw_executed must be False")
        if self.requires_explicit_owner_approval is not True:
            raise ValueError("CreditAssessment invariant violation: requires_explicit_owner_approval must be True")
        if self.execution_mode != EXECUTION_MODE_DRY_RUN:
            raise ValueError(
                f"CreditAssessment invariant violation: execution_mode must be {EXECUTION_MODE_DRY_RUN!r}"
            )
        if self.subject_type not in ("venue", "stablecoin"):
            raise ValueError(f"Unsupported subject_type: {self.subject_type!r}")
        if self.tier not in TIER_CAP_MULTIPLIERS:
            raise ValueError(f"Unsupported credit tier: {self.tier!r}")
        if isinstance(self.score, bool) or not isinstance(self.score, (int, float)) or not math.isfinite(float(self.score)):
            raise ValueError(f"CreditAssessment score must be finite (got {self.score!r})")
        if not (0.0 <= float(self.score) <= 100.0):
            raise ValueError(f"CreditAssessment score must lie in [0, 100] (got {self.score!r})")
        if (
            isinstance(self.cap_multiplier, bool)
            or not isinstance(self.cap_multiplier, (int, float))
            or not math.isfinite(float(self.cap_multiplier))
            or not (0.0 <= float(self.cap_multiplier) <= 1.0)
        ):
            raise ValueError(f"CreditAssessment cap_multiplier must lie in [0, 1] (got {self.cap_multiplier!r})")

    def to_dict(self) -> Dict[str, Any]:
        """Return a strictly JSON-safe dictionary representation."""
        return {
            "subject_id": self.subject_id,
            "subject_type": self.subject_type,
            "score": float(self.score),
            "tier": self.tier,
            "cap_multiplier": float(self.cap_multiplier),
            "terminal_status_color": TIER_TERMINAL_STATUS_COLORS[self.tier],
            "triggered_flags": list(self.triggered_flags),
            "executive_diagnosis": self.executive_diagnosis,
            "signal_breakdown": _deep_json_sanitize(self.signal_breakdown),
            "telemetry_corrupt": bool(self.telemetry_corrupt),
            "corrupt_fields": list(self.corrupt_fields),
            "telemetry_incomplete": bool(self.telemetry_incomplete),
            "missing_fields": list(self.missing_fields),
            "advisory_only": True,
            "auto_withdraw_executed": False,
            "execution_mode": EXECUTION_MODE_DRY_RUN,
            "requires_explicit_owner_approval": True,
            "signed": False,
            "broadcast": False,
            "settlement_stablecoin": self.settlement_stablecoin,
            "timestamp_utc": self.timestamp_utc,
        }


# ---------------------------------------------------------------------------
# Pure Math, Normalization & Cent-Exact Helpers
# ---------------------------------------------------------------------------

def _lerp(value: float, x0: float, x1: float, y0: float, y1: float) -> float:
    """Clamped piecewise-linear interpolation from [x0, x1] -> [y0, y1]."""
    if x1 == x0:
        return y1 if value >= x1 else y0
    t = (value - x0) / (x1 - x0)
    if t <= 0.0:
        return y0
    if t >= 1.0:
        return y1
    return y0 + (y1 - y0) * t


def _to_cents(amount_usd: float) -> int:
    """Convert a finite USD float to exact integer cents (ROUND_HALF_UP)."""
    dec = Decimal(str(float(amount_usd))).quantize(_CENT, rounding=ROUND_HALF_UP)
    return int(dec * 100)


def _from_cents(cents: int) -> float:
    """Convert integer cents back to exact 2-decimal USD float."""
    return float(Decimal(int(cents)) / Decimal(100))


def _round_score(val: float) -> float:
    clamped = max(0.0, min(100.0, float(val)))
    return round(clamped, 2)


def _round_metric(val: float, digits: int = 4) -> float:
    return round(float(val), digits)


def _deep_json_sanitize(obj: Any) -> Any:
    """Ensure nested structures contain only JSON-safe finite primitives."""
    if obj is None or isinstance(obj, (str, bool, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Mapping):
        return {str(k): _deep_json_sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_deep_json_sanitize(v) for v in obj]
    return str(obj)


def _tier_from_score(score: float) -> str:
    if score >= 85.0:
        return TIER_PRIME
    if score >= 70.0:
        return TIER_NORMAL
    if score >= 50.0:
        return TIER_WATCH
    if score >= 25.0:
        return TIER_STRESS
    return TIER_CRITICAL_EVACUATE


def _worse_tier(tier_a: str, tier_b: str) -> str:
    return tier_a if _TIER_RANK[tier_a] <= _TIER_RANK[tier_b] else tier_b


def _grade_from_score_and_tier(score: float, effective_tier: str) -> str:
    """Map numeric credit score and tail-guarded effective tier to an institutional rating grade."""
    if score >= 95.0:
        base_idx = 0  # AAA
    elif score >= 90.0:
        base_idx = 1  # AA
    elif score >= 85.0:
        base_idx = 2  # A
    elif score >= 70.0:
        base_idx = 3  # BBB
    elif score >= 55.0:
        base_idx = 4  # BB
    elif score >= 40.0:
        base_idx = 5  # B
    elif score >= 25.0:
        base_idx = 6  # CCC
    else:
        base_idx = 7  # D

    tier_floor_idx = {
        TIER_PRIME: 0,
        TIER_NORMAL: 3,
        TIER_WATCH: 4,
        TIER_STRESS: 6,
        TIER_CRITICAL_EVACUATE: 7,
    }[effective_tier]

    grades = ("AAA", "AA", "A", "BBB", "BB", "B", "CCC", "D")
    return grades[max(base_idx, tier_floor_idx)]


def normalize_venue_name(venue: Any) -> Tuple[str, bool]:
    """Normalize a venue name to canonical lowercase form; returns (canonical, is_valid)."""
    if not isinstance(venue, str) or not venue.strip():
        return "unknown_venue", False
    cleaned = venue.strip().lower().replace(" ", "_")
    return cleaned, True


def _venue_profile(canonical_venue: str) -> Tuple[Dict[str, Any], bool]:
    """Resolve venue profile from SUPPORTED_VENUES; returns (profile_dict, is_known)."""
    if canonical_venue in SUPPORTED_VENUES:
        return SUPPORTED_VENUES[canonical_venue], True
    if canonical_venue.startswith("ccxt:") and len(canonical_venue) > 5:
        base = dict(SUPPORTED_VENUES["ccxt"])
        base["venue"] = canonical_venue
        base["label"] = f"CCXT ({canonical_venue.split(':', 1)[1]})"
        return base, True
    fallback = dict(SUPPORTED_VENUES["ccxt"])
    fallback["venue"] = canonical_venue
    fallback["label"] = canonical_venue.upper()
    return fallback, False


def normalize_stablecoin_symbol(symbol: Any) -> Tuple[str, bool]:
    """Normalize a stablecoin ticker to canonical uppercase key; returns (canonical, is_valid)."""
    if not isinstance(symbol, str) or not symbol.strip():
        return "UNKNOWN_STABLECOIN", False
    cleaned = symbol.strip().upper().replace(" ", "")
    return cleaned, True


def _stablecoin_profile(canonical_symbol: str) -> Tuple[Dict[str, Any], bool]:
    if canonical_symbol in SUPPORTED_STABLECOINS:
        return SUPPORTED_STABLECOINS[canonical_symbol], True
    return (
        {
            "symbol": canonical_symbol,
            "display_symbol": canonical_symbol,
            "label": canonical_symbol,
            "reserve_model": "other_unclassified",
            "issuer": "Unknown",
            "baseline_redemption_sla_days": 1.0,
        },
        False,
    )


def _validate_numeric_field(
    raw: Any,
    *,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
    allow_none: bool = False,
) -> Tuple[Optional[float], bool, str]:
    """Strictly validate a numeric telemetry field; reject bools, NaN, Inf, and out-of-range values."""
    if raw is None:
        if allow_none:
            return None, True, "na"
        return None, False, "missing_none"
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, False, f"invalid_type:{type(raw).__name__}"
    val = float(raw)
    if not math.isfinite(val):
        return None, False, "non_finite"
    if min_val is not None and val < min_val:
        return None, False, f"below_min:{min_val}"
    if max_val is not None and val > max_val:
        return None, False, f"above_max:{max_val}"
    return val, True, "ok"


def _validate_bool_field(raw: Any) -> Tuple[Optional[bool], bool, str]:
    if isinstance(raw, bool):
        return raw, True, "ok"
    return None, False, f"invalid_bool_type:{type(raw).__name__}"


def _extract_field(source: Union[VenueTelemetry, StablecoinTelemetry, Mapping[str, Any]], name: str, default: Any) -> Any:
    if isinstance(source, Mapping):
        if name in source:
            return source[name]
        return default
    return getattr(source, name, default)


def _extract_field_present(
    source: Union[VenueTelemetry, StablecoinTelemetry, Mapping[str, Any]],
    name: str,
    default: Any,
) -> Tuple[Any, bool]:
    """Return `(value, is_present)` without fabricating synthetic defaults for absent mapping keys."""
    if isinstance(source, Mapping):
        if name in source:
            return source[name], True
        return _MISSING, False
    return getattr(source, name, default), True


def _append_unique(items: List[str], flag: str) -> None:
    if flag not in items:
        items.append(flag)


# ---------------------------------------------------------------------------
# 1. Venue Credit Scoring (8 Objective Early-Warning Distress Signals)
# ---------------------------------------------------------------------------

def score_venue_credit(telemetry: Union[VenueTelemetry, Mapping[str, Any]]) -> CreditAssessment:
    """Score counterparty solvency & operational credit risk for a single venue (0-100).

    Strictly deterministic, offline, advisory-only (`auto_withdraw_executed=False`), and
    fail-closed on NaN, Inf, wrong-type, or out-of-domain telemetry.
    """
    assert_no_secrets(telemetry, _path="$.venue_telemetry")

    if not isinstance(telemetry, (VenueTelemetry, Mapping)):
        return CreditAssessment(
            subject_id="unknown_venue",
            subject_type="venue",
            score=0.0,
            tier=TIER_CRITICAL_EVACUATE,
            cap_multiplier=TIER_CAP_MULTIPLIERS[TIER_CRITICAL_EVACUATE],
            triggered_flags=("CORRUPT_TELEMETRY:payload", "FAIL_CLOSED_TELEMETRY_INTEGRITY"),
            executive_diagnosis=(
                "CRITICAL_EVACUATE (score 0.0/100, cap 0.00x): Venue telemetry payload is corrupt or "
                "unreadable; failed closed to zero capital cap. ADVISORY ONLY — NO AUTO-WITHDRAW EXECUTED; "
                "human verification and explicit approval required."
            ),
            signal_breakdown={"payload": {"value": None, "status": "corrupt", "reason": type(telemetry).__name__}},
            telemetry_corrupt=True,
            corrupt_fields=("payload",),
            advisory_only=True,
            auto_withdraw_executed=False,
            execution_mode=EXECUTION_MODE_DRY_RUN,
            requires_explicit_owner_approval=True,
        )

    raw_venue = _extract_field(telemetry, "venue", "")
    venue_id, venue_valid = normalize_venue_name(raw_venue)
    profile, _is_known_venue = _venue_profile(venue_id)

    raw_ts = _extract_field(telemetry, "timestamp_utc", None)
    ts_utc = raw_ts if isinstance(raw_ts, str) and raw_ts.strip() else None

    raw_settle = _extract_field(telemetry, "settlement_stablecoin", None)
    if raw_settle is None or (isinstance(raw_settle, str) and not raw_settle.strip()):
        settlement_stablecoin = str(profile["settlement_stablecoin"])
    elif isinstance(raw_settle, str):
        settlement_stablecoin, _ = normalize_stablecoin_symbol(raw_settle)
    else:
        settlement_stablecoin = str(profile["settlement_stablecoin"])

    flags: List[str] = []
    corrupt_fields: List[str] = []
    solvency_critical_corrupt = False
    breakdown: Dict[str, Any] = {}
    penalties: List[float] = []
    caps: List[float] = [100.0]
    diagnosis_drivers: List[str] = []

    if not venue_valid:
        corrupt_fields.append("venue")
        solvency_critical_corrupt = True
        _append_unique(flags, "CORRUPT_TELEMETRY:venue")
        breakdown["venue"] = {"value": None, "penalty": 0.0, "status": "corrupt", "reason": "invalid_venue_name"}
        diagnosis_drivers.append("invalid venue identifier")

    solvency_triggers = 0

    # --- Signal 1: withdrawal_delay_ratio (solvency-critical) ---
    wdr_raw = _extract_field(telemetry, "withdrawal_delay_ratio", 1.0)
    wdr, wdr_ok, wdr_reason = _validate_numeric_field(wdr_raw, min_val=0.0)
    if not wdr_ok:
        corrupt_fields.append("withdrawal_delay_ratio")
        solvency_critical_corrupt = True
        _append_unique(flags, "CORRUPT_TELEMETRY:withdrawal_delay_ratio")
        p1 = 45.0
        penalties.append(p1)
        caps.append(_FAIL_CLOSED_CRITICAL_CAP)
        breakdown["withdrawal_delay_ratio"] = {
            "value": None, "penalty": p1, "status": "corrupt", "reason": wdr_reason,
        }
        diagnosis_drivers.append(f"corrupt withdrawal delay telemetry ({wdr_reason})")
    else:
        assert wdr is not None
        if wdr <= 1.5:
            p1 = 0.0
        elif wdr <= 3.0:
            p1 = _lerp(wdr, 1.5, 3.0, 0.0, 8.0)
        elif wdr <= 10.0:
            p1 = _lerp(wdr, 3.0, 10.0, 8.0, 30.0)
        else:
            p1 = _lerp(wdr, 10.0, 20.0, 30.0, 45.0)
        status1 = "ok"
        if wdr > 10.0:
            status1 = "critical"
            _append_unique(flags, "WITHDRAWAL_DELAY_CRITICAL_HALT")
            caps.append(20.0)
            solvency_triggers += 1
            diagnosis_drivers.append(f"withdrawal delay {wdr:.1f}x SLA (>10x halt signature)")
        elif wdr > 5.0:
            status1 = "stress"
            _append_unique(flags, "WITHDRAWAL_DELAY_STRESS")
            caps.append(45.0)
            solvency_triggers += 1
            diagnosis_drivers.append(f"withdrawal delay {wdr:.1f}x SLA (>5x stress)")
        elif wdr > 3.0:
            status1 = "warn"
            _append_unique(flags, "WITHDRAWAL_DELAY_WARN")
            caps.append(68.0)
            solvency_triggers += 1
            diagnosis_drivers.append(f"withdrawal delay {wdr:.1f}x SLA (>3x warn)")
        penalties.append(p1)
        breakdown["withdrawal_delay_ratio"] = {
            "value": _round_metric(wdr), "penalty": _round_metric(p1, 2), "status": status1,
        }

    # --- Signal 2: venue_basis_anomaly_bp ---
    basis_raw = _extract_field(telemetry, "venue_basis_anomaly_bp", 0.0)
    basis, basis_ok, basis_reason = _validate_numeric_field(basis_raw, min_val=-5000.0, max_val=5000.0)
    if not basis_ok:
        corrupt_fields.append("venue_basis_anomaly_bp")
        _append_unique(flags, "CORRUPT_TELEMETRY:venue_basis_anomaly_bp")
        p2 = 35.0
        penalties.append(p2)
        caps.append(_FAIL_CLOSED_STRESS_CAP)
        breakdown["venue_basis_anomaly_bp"] = {
            "value": None, "penalty": p2, "status": "corrupt", "reason": basis_reason,
        }
        diagnosis_drivers.append(f"corrupt venue basis telemetry ({basis_reason})")
    else:
        assert basis is not None
        status2 = "ok"
        if basis >= 0.0:
            if basis <= 25.0:
                p2 = 0.0
            elif basis <= 75.0:
                p2 = _lerp(basis, 25.0, 75.0, 0.0, 6.0)
            elif basis <= 150.0:
                p2 = _lerp(basis, 75.0, 150.0, 6.0, 16.0)
            elif basis <= 300.0:
                p2 = _lerp(basis, 150.0, 300.0, 16.0, 30.0)
            else:
                p2 = _lerp(basis, 300.0, 500.0, 30.0, 35.0)
            if basis > 300.0:
                status2 = "critical"
                _append_unique(flags, "VENUE_CAPITAL_FLIGHT_PREMIUM")
                _append_unique(flags, "VENUE_CAPITAL_FLIGHT_CRITICAL")
                caps.append(22.0)
                solvency_triggers += 1
                diagnosis_drivers.append(f"+{basis:.0f} bp extreme capital-flight premium")
            elif basis > 150.0:
                status2 = "stress"
                _append_unique(flags, "VENUE_CAPITAL_FLIGHT_PREMIUM")
                caps.append(45.0)
                solvency_triggers += 1
                diagnosis_drivers.append(f"+{basis:.0f} bp capital-flight premium (>+150 bp)")
            elif basis > 75.0:
                status2 = "warn"
                _append_unique(flags, "VENUE_BASIS_PREMIUM_WARN")
                diagnosis_drivers.append(f"+{basis:.0f} bp elevated venue basis premium")
        else:
            disc = abs(basis)
            if disc <= 35.0:
                p2 = 0.0
            elif disc <= 100.0:
                p2 = _lerp(disc, 35.0, 100.0, 0.0, 5.0)
            elif disc <= 250.0:
                p2 = _lerp(disc, 100.0, 250.0, 5.0, 18.0)
            else:
                p2 = _lerp(disc, 250.0, 500.0, 18.0, 28.0)
            if basis < -250.0:
                status2 = "stress"
                _append_unique(flags, "VENUE_BASIS_DISCOUNT_CRITICAL")
                caps.append(45.0)
                diagnosis_drivers.append(f"{basis:.0f} bp severe venue discount dislocation")
            elif basis < -100.0:
                status2 = "warn"
                _append_unique(flags, "VENUE_BASIS_DISCOUNT_WARN")
                diagnosis_drivers.append(f"{basis:.0f} bp venue discount")
        penalties.append(p2)
        breakdown["venue_basis_anomaly_bp"] = {
            "value": _round_metric(basis, 2), "penalty": _round_metric(p2, 2), "status": status2,
        }

    # --- Signal 3: reserve_outflow_24h_pct (solvency-critical) ---
    outflow_raw = _extract_field(telemetry, "reserve_outflow_24h_pct", 0.0)
    outflow, outflow_ok, outflow_reason = _validate_numeric_field(outflow_raw, min_val=-1000.0, max_val=100.0)
    if not outflow_ok:
        corrupt_fields.append("reserve_outflow_24h_pct")
        solvency_critical_corrupt = True
        _append_unique(flags, "CORRUPT_TELEMETRY:reserve_outflow_24h_pct")
        p3 = 40.0
        penalties.append(p3)
        caps.append(_FAIL_CLOSED_CRITICAL_CAP)
        breakdown["reserve_outflow_24h_pct"] = {
            "value": None, "penalty": p3, "status": "corrupt", "reason": outflow_reason,
        }
        diagnosis_drivers.append(f"corrupt reserve outflow telemetry ({outflow_reason})")
    else:
        assert outflow is not None
        if outflow <= 3.0:
            p3 = 0.0
        elif outflow <= 10.0:
            p3 = _lerp(outflow, 3.0, 10.0, 0.0, 8.0)
        elif outflow <= 25.0:
            p3 = _lerp(outflow, 10.0, 25.0, 8.0, 26.0)
        else:
            p3 = _lerp(outflow, 25.0, 50.0, 26.0, 40.0)
        status3 = "ok"
        if outflow > 25.0:
            status3 = "critical"
            _append_unique(flags, "RESERVE_OUTFLOW_BANK_RUN_CRITICAL")
            caps.append(20.0)
            solvency_triggers += 1
            diagnosis_drivers.append(f"{outflow:.1f}% 24h reserve outflow (>25% bank-run alert)")
        elif outflow > 10.0:
            status3 = "warn"
            _append_unique(flags, "RESERVE_OUTFLOW_24H_WARN")
            caps.append(65.0)
            solvency_triggers += 1
            diagnosis_drivers.append(f"{outflow:.1f}% 24h reserve outflow (>10% warn)")
        penalties.append(p3)
        breakdown["reserve_outflow_24h_pct"] = {
            "value": _round_metric(outflow, 2), "penalty": _round_metric(p3, 2), "status": status3,
        }

    # --- Signal 4: stablecoin_peg_deviation_bp (solvency-critical) ---
    peg_raw = _extract_field(telemetry, "stablecoin_peg_deviation_bp", 0.0)
    peg, peg_ok, peg_reason = _validate_numeric_field(peg_raw, min_val=0.0, max_val=10000.0)
    if not peg_ok:
        corrupt_fields.append("stablecoin_peg_deviation_bp")
        solvency_critical_corrupt = True
        _append_unique(flags, "CORRUPT_TELEMETRY:stablecoin_peg_deviation_bp")
        p4 = 35.0
        penalties.append(p4)
        caps.append(_FAIL_CLOSED_CRITICAL_CAP)
        breakdown["stablecoin_peg_deviation_bp"] = {
            "value": None, "penalty": p4, "status": "corrupt", "reason": peg_reason,
        }
        diagnosis_drivers.append(f"corrupt settlement stablecoin peg telemetry ({peg_reason})")
    else:
        assert peg is not None
        if peg <= 10.0:
            p4 = 0.0
        elif peg <= 25.0:
            p4 = _lerp(peg, 10.0, 25.0, 0.0, 4.0)
        elif peg <= 100.0:
            p4 = _lerp(peg, 25.0, 100.0, 4.0, 14.0)
        elif peg <= 300.0:
            p4 = _lerp(peg, 100.0, 300.0, 14.0, 28.0)
        else:
            p4 = _lerp(peg, 300.0, 1000.0, 28.0, 35.0)
        status4 = "ok"
        if peg > 300.0:
            status4 = "critical"
            _append_unique(flags, "SETTLEMENT_STABLECOIN_DEPEG_CRITICAL")
            caps.append(20.0)
            solvency_triggers += 1
            diagnosis_drivers.append(f"{settlement_stablecoin} peg deviation {peg:.0f} bp (>300 bp critical)")
        elif peg > 100.0:
            status4 = "stress"
            _append_unique(flags, "SETTLEMENT_STABLECOIN_DEPEG_STRESS")
            caps.append(45.0)
            solvency_triggers += 1
            diagnosis_drivers.append(f"{settlement_stablecoin} peg deviation {peg:.0f} bp (>100 bp stress)")
        elif peg > 25.0:
            status4 = "warn"
            _append_unique(flags, "SETTLEMENT_STABLECOIN_PEG_WARN")
            diagnosis_drivers.append(f"{settlement_stablecoin} peg deviation {peg:.0f} bp (>25 bp warn)")
        penalties.append(p4)
        breakdown["stablecoin_peg_deviation_bp"] = {
            "value": _round_metric(peg, 2), "penalty": _round_metric(p4, 2), "status": status4,
        }

    # --- Signal 5: native_token_drawdown_7d_pct (optional / None = N/A) ---
    ntd_raw = _extract_field(telemetry, "native_token_drawdown_7d_pct", None)
    ntd, ntd_ok, ntd_reason = _validate_numeric_field(ntd_raw, min_val=0.0, max_val=100.0, allow_none=True)
    if not ntd_ok:
        corrupt_fields.append("native_token_drawdown_7d_pct")
        _append_unique(flags, "CORRUPT_TELEMETRY:native_token_drawdown_7d_pct")
        p5 = 25.0
        penalties.append(p5)
        caps.append(_FAIL_CLOSED_STRESS_CAP)
        breakdown["native_token_drawdown_7d_pct"] = {
            "value": None, "penalty": p5, "status": "corrupt", "reason": ntd_reason,
        }
        diagnosis_drivers.append(f"corrupt native-token drawdown telemetry ({ntd_reason})")
    elif ntd is None:
        breakdown["native_token_drawdown_7d_pct"] = {
            "value": None, "penalty": 0.0, "status": "not_applicable",
        }
    else:
        if ntd <= 10.0:
            p5 = 0.0
        elif ntd <= 25.0:
            p5 = _lerp(ntd, 10.0, 25.0, 0.0, 5.0)
        elif ntd <= 50.0:
            p5 = _lerp(ntd, 25.0, 50.0, 5.0, 15.0)
        else:
            p5 = _lerp(ntd, 50.0, 85.0, 15.0, 25.0)
        status5 = "ok"
        if ntd > 65.0:
            status5 = "stress"
            _append_unique(flags, "NATIVE_TOKEN_CRASH_CRITICAL")
            _append_unique(flags, "NATIVE_TOKEN_COLLAPSE_STRESS")
            caps.append(40.0)
            solvency_triggers += 1
            diagnosis_drivers.append(f"native token 7d drawdown {ntd:.1f}% (FTT-style collapse)")
        elif ntd > 50.0:
            status5 = "watch"
            _append_unique(flags, "NATIVE_TOKEN_CRASH_CRITICAL")
            caps.append(55.0)
            solvency_triggers += 1
            diagnosis_drivers.append(f"native token 7d drawdown {ntd:.1f}% (>50% crash)")
        elif ntd > 25.0:
            status5 = "warn"
            _append_unique(flags, "NATIVE_TOKEN_DRAWDOWN_WARN")
            diagnosis_drivers.append(f"native token 7d drawdown {ntd:.1f}% (>25% warn)")
        penalties.append(p5)
        breakdown["native_token_drawdown_7d_pct"] = {
            "value": _round_metric(ntd, 2), "penalty": _round_metric(p5, 2), "status": status5,
        }

    # --- Signal 6: api_error_rate_pct ---
    api_raw = _extract_field(telemetry, "api_error_rate_pct", 0.0)
    api_err, api_ok, api_reason = _validate_numeric_field(api_raw, min_val=0.0, max_val=100.0)
    if not api_ok:
        corrupt_fields.append("api_error_rate_pct")
        _append_unique(flags, "CORRUPT_TELEMETRY:api_error_rate_pct")
        p6 = 25.0
        penalties.append(p6)
        caps.append(_FAIL_CLOSED_STRESS_CAP)
        breakdown["api_error_rate_pct"] = {
            "value": None, "penalty": p6, "status": "corrupt", "reason": api_reason,
        }
        diagnosis_drivers.append(f"corrupt API error-rate telemetry ({api_reason})")
    else:
        assert api_err is not None
        if api_err <= 0.5:
            p6 = 0.0
        elif api_err <= 2.0:
            p6 = _lerp(api_err, 0.5, 2.0, 0.0, 3.0)
        elif api_err <= 10.0:
            p6 = _lerp(api_err, 2.0, 10.0, 3.0, 12.0)
        elif api_err <= 25.0:
            p6 = _lerp(api_err, 10.0, 25.0, 12.0, 20.0)
        else:
            p6 = _lerp(api_err, 25.0, 60.0, 20.0, 25.0)
        status6 = "ok"
        if api_err > 50.0:
            status6 = "critical"
            _append_unique(flags, "API_OUTAGE_CRITICAL")
            _append_unique(flags, "API_TOTAL_OUTAGE_EVACUATE")
            caps.append(22.0)
            diagnosis_drivers.append(f"API error rate {api_err:.1f}% (>50% severe outage)")
        elif api_err > 25.0:
            status6 = "stress"
            _append_unique(flags, "API_OUTAGE_CRITICAL")
            caps.append(45.0)
            diagnosis_drivers.append(f"API error rate {api_err:.1f}% (>25% critical outage)")
        elif api_err > 10.0:
            status6 = "stress"
            _append_unique(flags, "API_ERROR_RATE_STRESS")
            diagnosis_drivers.append(f"API error rate {api_err:.1f}% (>10% degraded)")
        elif api_err > 2.0:
            status6 = "warn"
            _append_unique(flags, "API_ERROR_RATE_WARN")
            diagnosis_drivers.append(f"API error rate {api_err:.1f}% (>2% elevated)")
        penalties.append(p6)
        breakdown["api_error_rate_pct"] = {
            "value": _round_metric(api_err, 2), "penalty": _round_metric(p6, 2), "status": status6,
        }

    # --- Signal 7: por_attestation_age_days ---
    por_raw = _extract_field(telemetry, "por_attestation_age_days", 0.0)
    por_age, por_ok, por_reason = _validate_numeric_field(por_raw, min_val=0.0)
    if not por_ok:
        corrupt_fields.append("por_attestation_age_days")
        _append_unique(flags, "CORRUPT_TELEMETRY:por_attestation_age_days")
        p7 = 18.0
        penalties.append(p7)
        caps.append(_FAIL_CLOSED_STRESS_CAP)
        breakdown["por_attestation_age_days"] = {
            "value": None, "penalty": p7, "status": "corrupt", "reason": por_reason,
        }
        diagnosis_drivers.append(f"corrupt PoR attestation age telemetry ({por_reason})")
    else:
        assert por_age is not None
        if por_age <= 30.0:
            p7 = 0.0
        elif por_age <= 45.0:
            p7 = _lerp(por_age, 30.0, 45.0, 0.0, 4.0)
        elif por_age <= 90.0:
            p7 = _lerp(por_age, 45.0, 90.0, 4.0, 12.0)
        else:
            p7 = _lerp(por_age, 90.0, 180.0, 12.0, 18.0)
        status7 = "ok"
        if por_age > 120.0:
            status7 = "watch"
            _append_unique(flags, "POR_ATTESTATION_CRITICAL_STALE")
            caps.append(68.0)
            diagnosis_drivers.append(f"PoR attestation {por_age:.0f}d stale (>120d)")
        elif por_age > 90.0:
            status7 = "stress"
            _append_unique(flags, "POR_ATTESTATION_CRITICAL_STALE")
            diagnosis_drivers.append(f"PoR attestation {por_age:.0f}d stale (>90d)")
        elif por_age > 45.0:
            status7 = "warn"
            _append_unique(flags, "POR_ATTESTATION_STALE_WARN")
            diagnosis_drivers.append(f"PoR attestation {por_age:.0f}d stale (>45d warn)")
        penalties.append(p7)
        breakdown["por_attestation_age_days"] = {
            "value": _round_metric(por_age, 2), "penalty": _round_metric(p7, 2), "status": status7,
        }

    # --- Signal 8: manual_regulatory_or_exploit_flag (solvency-critical circuit breaker) ---
    man_raw = _extract_field(telemetry, "manual_regulatory_or_exploit_flag", False)
    man_flag, man_ok, man_reason = _validate_bool_field(man_raw)
    if not man_ok:
        corrupt_fields.append("manual_regulatory_or_exploit_flag")
        solvency_critical_corrupt = True
        _append_unique(flags, "CORRUPT_TELEMETRY:manual_regulatory_or_exploit_flag")
        penalties.append(100.0)
        caps.append(_FAIL_CLOSED_CRITICAL_CAP)
        breakdown["manual_regulatory_or_exploit_flag"] = {
            "value": None, "penalty": 100.0, "status": "corrupt", "reason": man_reason,
        }
        diagnosis_drivers.append(f"corrupt manual circuit-breaker flag ({man_reason})")
    else:
        assert man_flag is not None
        p8 = 100.0 if man_flag else 0.0
        status8 = "critical" if man_flag else "ok"
        if man_flag:
            _append_unique(flags, "MANUAL_REGULATORY_OR_EXPLOIT_BREAKER")
            caps.append(0.0)
            diagnosis_drivers.insert(0, "MANUAL REGULATORY/EXPLOIT CIRCUIT BREAKER ACTIVE")
        penalties.append(p8)
        breakdown["manual_regulatory_or_exploit_flag"] = {
            "value": man_flag, "penalty": p8, "status": status8,
        }

    # --- Causal Telemetry Freshness Guard ---
    age_raw = _extract_field(telemetry, "telemetry_age_s", 0.0)
    age_s, age_ok, age_reason = _validate_numeric_field(age_raw, min_val=0.0)
    if not age_ok:
        corrupt_fields.append("telemetry_age_s")
        _append_unique(flags, "CORRUPT_TELEMETRY:telemetry_age_s")
        p_age = 20.0
        penalties.append(p_age)
        caps.append(_FAIL_CLOSED_STRESS_CAP)
        breakdown["telemetry_age_s"] = {
            "value": None, "penalty": p_age, "status": "corrupt", "reason": age_reason,
        }
        diagnosis_drivers.append(f"corrupt telemetry age ({age_reason})")
    else:
        assert age_s is not None
        status_age = "ok"
        if age_s <= 900.0:
            p_age = 0.0
        elif age_s <= 3600.0:
            p_age = _lerp(age_s, 900.0, 3600.0, 2.0, 10.0)
            status_age = "warn"
            _append_unique(flags, "TELEMETRY_STALE_WARN")
            caps.append(68.0)
            diagnosis_drivers.append(f"telemetry stale ({age_s:.0f}s > 900s)")
        else:
            p_age = _lerp(age_s, 3600.0, 14400.0, 10.0, 20.0)
            status_age = "stress"
            _append_unique(flags, "TELEMETRY_STALE_CRITICAL")
            caps.append(40.0)
            diagnosis_drivers.append(f"telemetry critically stale ({age_s:.0f}s > 3600s)")
        penalties.append(p_age)
        breakdown["telemetry_age_s"] = {
            "value": _round_metric(age_s, 2), "penalty": _round_metric(p_age, 2), "status": status_age,
        }

    # --- Multi-Signal Bank-Run Confluence Overlay ---
    p_conf = 0.0
    if solvency_triggers >= 3:
        p_conf = 25.0
        _append_unique(flags, "MULTI_SIGNAL_BANK_RUN_CONFLUENCE")
        caps.append(15.0)
        diagnosis_drivers.insert(0, f"multi-signal bank-run confluence ({solvency_triggers} simultaneous solvency triggers)")
    elif solvency_triggers == 2:
        p_conf = 12.0
        _append_unique(flags, "MULTI_SIGNAL_SOLVENCY_CONFLUENCE")
        caps.append(40.0)
        diagnosis_drivers.insert(0, "dual solvency-signal confluence")
    penalties.append(p_conf)
    breakdown["multi_signal_confluence"] = {
        "active_solvency_triggers": solvency_triggers,
        "penalty": p_conf,
        "status": "critical" if solvency_triggers >= 3 else ("stress" if solvency_triggers == 2 else "ok"),
    }

    # --- Fail-Closed Integrity Ceiling ---
    telemetry_corrupt = len(corrupt_fields) > 0
    if telemetry_corrupt:
        _append_unique(flags, "FAIL_CLOSED_TELEMETRY_INTEGRITY")
        if solvency_critical_corrupt or len(corrupt_fields) >= 2:
            caps.append(_FAIL_CLOSED_CRITICAL_CAP)
        else:
            caps.append(_FAIL_CLOSED_STRESS_CAP)

    raw_score = max(0.0, 100.0 - sum(penalties))
    final_score = _round_score(min(raw_score, min(caps)))
    tier = _tier_from_score(final_score)
    cap_mult = TIER_CAP_MULTIPLIERS[tier]

    diagnosis = _build_venue_diagnosis(
        venue_label=str(profile["label"]),
        tier=tier,
        score=final_score,
        cap_multiplier=cap_mult,
        drivers=diagnosis_drivers,
        telemetry_corrupt=telemetry_corrupt,
    )

    return CreditAssessment(
        subject_id=venue_id,
        subject_type="venue",
        score=final_score,
        tier=tier,
        cap_multiplier=cap_mult,
        triggered_flags=tuple(flags),
        executive_diagnosis=diagnosis,
        signal_breakdown=breakdown,
        telemetry_corrupt=telemetry_corrupt,
        corrupt_fields=tuple(corrupt_fields),
        advisory_only=True,
        auto_withdraw_executed=False,
        execution_mode=EXECUTION_MODE_DRY_RUN,
        requires_explicit_owner_approval=True,
        settlement_stablecoin=settlement_stablecoin,
        timestamp_utc=ts_utc,
    )


def _build_venue_diagnosis(
    *,
    venue_label: str,
    tier: str,
    score: float,
    cap_multiplier: float,
    drivers: Sequence[str],
    telemetry_corrupt: bool,
) -> str:
    posture = {
        TIER_PRIME: "Normal operations permitted within baseline venue cap.",
        TIER_NORMAL: "Minor credit caution; venue capital cap throttled to 0.75x baseline.",
        TIER_WATCH: "Elevated distress; freeze new deposits and prepare manual de-risking to 0.40x cap.",
        TIER_STRESS: "Acute counterparty stress; slash cap to 0.10x and initiate human-approved de-risking.",
        TIER_CRITICAL_EVACUATE: (
            "Severe insolvency/bank-run/integrity alert; dynamic cap set to 0.00x — "
            "HALT new risk and prepare immediate human-approved full evacuation."
        ),
    }[tier]

    driver_text = "; ".join(drivers) if drivers else "all 8 early-warning solvency signals nominal"
    corrupt_note = " Fail-closed telemetry integrity ceiling enforced." if telemetry_corrupt else ""
    return (
        f"{venue_label} rated {tier} (score {score:.1f}/100, cap multiplier {cap_multiplier:.2f}x): "
        f"{driver_text}. {posture}{corrupt_note} "
        "ADVISORY ONLY — auto_withdraw_executed=False; explicit human approval required for any transfer."
    )


# ---------------------------------------------------------------------------
# 2. Stablecoin Reserve Health Scoring
# ---------------------------------------------------------------------------

def score_stablecoin_health(telemetry: Union[StablecoinTelemetry, Mapping[str, Any]]) -> CreditAssessment:
    """Score stablecoin peg & reserve solvency health (0-100).

    Covers peg deviation, reserve backing ratio, redemption queue days, depeg velocity,
    attestation staleness, freshness, and manual freeze breaker. Strictly deterministic,
    offline, advisory-only, and fail-closed on NaN/corrupt telemetry.
    """
    assert_no_secrets(telemetry, _path="$.stablecoin_telemetry")

    if not isinstance(telemetry, (StablecoinTelemetry, Mapping)):
        return CreditAssessment(
            subject_id="UNKNOWN_STABLECOIN",
            subject_type="stablecoin",
            score=0.0,
            tier=TIER_CRITICAL_EVACUATE,
            cap_multiplier=TIER_CAP_MULTIPLIERS[TIER_CRITICAL_EVACUATE],
            triggered_flags=("CORRUPT_TELEMETRY:payload", "FAIL_CLOSED_TELEMETRY_INTEGRITY"),
            executive_diagnosis=(
                "CRITICAL_EVACUATE (score 0.0/100, cap 0.00x): Stablecoin telemetry payload is corrupt; "
                "failed closed. ADVISORY ONLY — auto_withdraw_executed=False."
            ),
            signal_breakdown={"payload": {"value": None, "status": "corrupt", "reason": type(telemetry).__name__}},
            telemetry_corrupt=True,
            corrupt_fields=("payload",),
            advisory_only=True,
            auto_withdraw_executed=False,
            execution_mode=EXECUTION_MODE_DRY_RUN,
            requires_explicit_owner_approval=True,
        )

    raw_sym = _extract_field(telemetry, "symbol", "")
    sym_id, sym_valid = normalize_stablecoin_symbol(raw_sym)
    profile, _ = _stablecoin_profile(sym_id)
    display_sym = str(profile["display_symbol"])

    raw_ts = _extract_field(telemetry, "timestamp_utc", None)
    ts_utc = raw_ts if isinstance(raw_ts, str) and raw_ts.strip() else None

    flags: List[str] = []
    corrupt_fields: List[str] = []
    missing_fields: List[str] = []
    core_corrupt = False
    missing_solvency_critical = 0
    breakdown: Dict[str, Any] = {}
    penalties: List[float] = []
    caps: List[float] = [100.0]
    drivers: List[str] = []
    core_stress_triggers = 0

    if not sym_valid:
        corrupt_fields.append("symbol")
        core_corrupt = True
        _append_unique(flags, "CORRUPT_TELEMETRY:symbol")
        breakdown["symbol"] = {"value": None, "penalty": 0.0, "status": "corrupt", "reason": "invalid_symbol"}
        drivers.append("invalid stablecoin symbol")

    # --- Metric 1: peg_deviation_bp (signed or absolute; abs magnitude evaluated) ---
    peg_raw, peg_present = _extract_field_present(telemetry, "peg_deviation_bp", 0.0)
    if not peg_present:
        missing_fields.append("peg_deviation_bp")
        corrupt_fields.append("peg_deviation_bp")
        missing_solvency_critical += 1
        _append_unique(flags, "MISSING_TELEMETRY:peg_deviation_bp")
        _append_unique(flags, "MISSING_CRITICAL_RESERVE_TELEMETRY")
        q1 = 35.0
        penalties.append(q1)
        caps.append(_FAIL_CLOSED_STRESS_CAP)
        breakdown["peg_deviation_bp"] = {
            "value": None,
            "signed_value": None,
            "penalty": q1,
            "status": "missing",
            "reason": "missing_field",
        }
        drivers.append("missing critical peg deviation telemetry")
    else:
        peg_signed, peg_ok, peg_reason = _validate_numeric_field(peg_raw, min_val=-10000.0, max_val=10000.0)
        if not peg_ok:
            corrupt_fields.append("peg_deviation_bp")
            core_corrupt = True
            _append_unique(flags, "CORRUPT_TELEMETRY:peg_deviation_bp")
            if peg_reason == "missing_none":
                missing_fields.append("peg_deviation_bp")
                missing_solvency_critical += 1
                _append_unique(flags, "MISSING_TELEMETRY:peg_deviation_bp")
                _append_unique(flags, "MISSING_CRITICAL_RESERVE_TELEMETRY")
            q1 = 55.0
            penalties.append(q1)
            caps.append(_FAIL_CLOSED_CRITICAL_CAP)
            breakdown["peg_deviation_bp"] = {"value": None, "penalty": q1, "status": "corrupt", "reason": peg_reason}
            drivers.append(f"corrupt peg deviation telemetry ({peg_reason})")
        else:
            assert peg_signed is not None
            peg_abs = abs(peg_signed)
            if peg_abs <= 10.0:
                q1 = 0.0
            elif peg_abs <= 25.0:
                q1 = _lerp(peg_abs, 10.0, 25.0, 0.0, 5.0)
            elif peg_abs <= 100.0:
                q1 = _lerp(peg_abs, 25.0, 100.0, 5.0, 18.0)
            elif peg_abs <= 300.0:
                q1 = _lerp(peg_abs, 100.0, 300.0, 18.0, 38.0)
            else:
                q1 = _lerp(peg_abs, 300.0, 1000.0, 38.0, 55.0)
            st1 = "ok"
            if peg_abs > 300.0:
                st1 = "critical"
                _append_unique(flags, "STABLECOIN_DEPEG_CRITICAL")
                caps.append(15.0)
                core_stress_triggers += 1
                drivers.append(f"severe peg break {peg_abs:.0f} bp (>300 bp critical)")
            elif peg_abs > 100.0:
                st1 = "stress"
                _append_unique(flags, "STABLECOIN_DEPEG_STRESS")
                caps.append(42.0)
                core_stress_triggers += 1
                drivers.append(f"peg deviation {peg_abs:.0f} bp (>100 bp stress)")
            elif peg_abs > 50.0:
                st1 = "watch"
                _append_unique(flags, "STABLECOIN_PEG_WARN")
                caps.append(65.0)
                drivers.append(f"peg deviation {peg_abs:.0f} bp (>50 bp watch)")
            elif peg_abs > 25.0:
                st1 = "warn"
                _append_unique(flags, "STABLECOIN_PEG_WARN")
                drivers.append(f"peg deviation {peg_abs:.0f} bp (>25 bp warn)")
            penalties.append(q1)
            breakdown["peg_deviation_bp"] = {
                "value": _round_metric(peg_abs, 2),
                "signed_value": _round_metric(peg_signed, 2),
                "penalty": _round_metric(q1, 2),
                "status": st1,
            }

    # --- Metric 2: reserve_backing_ratio ---
    back_raw, back_present = _extract_field_present(telemetry, "reserve_backing_ratio", 1.0)
    if not back_present:
        missing_fields.append("reserve_backing_ratio")
        corrupt_fields.append("reserve_backing_ratio")
        missing_solvency_critical += 1
        _append_unique(flags, "MISSING_TELEMETRY:reserve_backing_ratio")
        _append_unique(flags, "MISSING_CRITICAL_RESERVE_TELEMETRY")
        q2 = 35.0
        penalties.append(q2)
        caps.append(_FAIL_CLOSED_STRESS_CAP)
        breakdown["reserve_backing_ratio"] = {
            "value": None,
            "penalty": q2,
            "status": "missing",
            "reason": "missing_field",
        }
        drivers.append("missing critical reserve backing telemetry")
    else:
        backing, back_ok, back_reason = _validate_numeric_field(back_raw, min_val=0.0, max_val=10.0)
        if not back_ok:
            corrupt_fields.append("reserve_backing_ratio")
            core_corrupt = True
            _append_unique(flags, "CORRUPT_TELEMETRY:reserve_backing_ratio")
            if back_reason == "missing_none":
                missing_fields.append("reserve_backing_ratio")
                missing_solvency_critical += 1
                _append_unique(flags, "MISSING_TELEMETRY:reserve_backing_ratio")
                _append_unique(flags, "MISSING_CRITICAL_RESERVE_TELEMETRY")
            q2 = 55.0
            penalties.append(q2)
            caps.append(_FAIL_CLOSED_CRITICAL_CAP)
            breakdown["reserve_backing_ratio"] = {
                "value": None,
                "penalty": q2,
                "status": "corrupt",
                "reason": back_reason,
            }
            drivers.append(f"corrupt reserve backing telemetry ({back_reason})")
        else:
            assert backing is not None
            if backing >= 1.00:
                q2 = 0.0
            elif backing >= 0.98:
                q2 = _lerp(1.00 - backing, 0.0, 0.02, 0.0, 12.0)
            elif backing >= 0.95:
                q2 = _lerp(0.98 - backing, 0.0, 0.03, 12.0, 30.0)
            else:
                q2 = _lerp(0.95 - backing, 0.0, 0.25, 30.0, 55.0)
            st2 = "ok"
            if backing < 0.95:
                st2 = "critical"
                _append_unique(flags, "STABLECOIN_INSOLVENT_RESERVES_CRITICAL")
                caps.append(18.0)
                core_stress_triggers += 1
                drivers.append(f"insolvent reserve backing {backing:.3f}x (<0.95x critical)")
            elif backing < 0.98:
                st2 = "stress"
                _append_unique(flags, "STABLECOIN_RESERVE_DEFICIT_STRESS")
                caps.append(45.0)
                core_stress_triggers += 1
                drivers.append(f"reserve deficit {backing:.3f}x (<0.98x stress)")
            elif backing < 1.00:
                st2 = "watch"
                _append_unique(flags, "STABLECOIN_UNDERCOLLATERALIZED_WARN")
                caps.append(68.0)
                drivers.append(f"fractional reserve backing {backing:.4f}x (<1.00x)")
            penalties.append(q2)
            breakdown["reserve_backing_ratio"] = {
                "value": _round_metric(backing, 4), "penalty": _round_metric(q2, 2), "status": st2,
            }

    # --- Metric 3: redemption_queue_days ---
    rq_raw, rq_present = _extract_field_present(telemetry, "redemption_queue_days", 0.0)
    if not rq_present:
        missing_fields.append("redemption_queue_days")
        _append_unique(flags, "MISSING_TELEMETRY:redemption_queue_days")
        _append_unique(flags, "MISSING_CRITICAL_RESERVE_TELEMETRY")
        q3 = 15.0
        penalties.append(q3)
        caps.append(_FAIL_CLOSED_INCOMPLETE_CAP)
        breakdown["redemption_queue_days"] = {
            "value": None,
            "penalty": q3,
            "status": "missing",
            "reason": "missing_field",
        }
        drivers.append("missing redemption queue telemetry")
    else:
        rq_days, rq_ok, rq_reason = _validate_numeric_field(rq_raw, min_val=0.0)
        if not rq_ok:
            corrupt_fields.append("redemption_queue_days")
            core_corrupt = True
            _append_unique(flags, "CORRUPT_TELEMETRY:redemption_queue_days")
            if rq_reason == "missing_none":
                missing_fields.append("redemption_queue_days")
                _append_unique(flags, "MISSING_TELEMETRY:redemption_queue_days")
                _append_unique(flags, "MISSING_CRITICAL_RESERVE_TELEMETRY")
            q3 = 45.0
            penalties.append(q3)
            caps.append(_FAIL_CLOSED_CRITICAL_CAP)
            breakdown["redemption_queue_days"] = {"value": None, "penalty": q3, "status": "corrupt", "reason": rq_reason}
            drivers.append(f"corrupt redemption queue telemetry ({rq_reason})")
        else:
            assert rq_days is not None
            if rq_days <= 1.0:
                q3 = 0.0
            elif rq_days <= 3.0:
                q3 = _lerp(rq_days, 1.0, 3.0, 0.0, 8.0)
            elif rq_days <= 7.0:
                q3 = _lerp(rq_days, 3.0, 7.0, 8.0, 20.0)
            elif rq_days <= 14.0:
                q3 = _lerp(rq_days, 7.0, 14.0, 20.0, 34.0)
            else:
                q3 = _lerp(rq_days, 14.0, 30.0, 34.0, 45.0)
            st3 = "ok"
            if rq_days > 14.0:
                st3 = "critical"
                _append_unique(flags, "STABLECOIN_REDEMPTION_GATE_CRITICAL")
                caps.append(20.0)
                core_stress_triggers += 1
                drivers.append(f"redemption gate jammed at {rq_days:.1f}d (>14d critical)")
            elif rq_days > 7.0:
                st3 = "stress"
                _append_unique(flags, "STABLECOIN_REDEMPTION_CONGESTION_STRESS")
                caps.append(45.0)
                core_stress_triggers += 1
                drivers.append(f"redemption queue {rq_days:.1f}d (>7d stress)")
            elif rq_days > 3.0:
                st3 = "warn"
                _append_unique(flags, "STABLECOIN_REDEMPTION_QUEUE_WARN")
                drivers.append(f"redemption queue {rq_days:.1f}d (>3d warn)")
            penalties.append(q3)
            breakdown["redemption_queue_days"] = {
                "value": _round_metric(rq_days, 2), "penalty": _round_metric(q3, 2), "status": st3,
            }

    # --- Metric 4: depeg_velocity_bp_per_h ---
    vel_raw, vel_present = _extract_field_present(telemetry, "depeg_velocity_bp_per_h", 0.0)
    if not vel_present:
        missing_fields.append("depeg_velocity_bp_per_h")
        _append_unique(flags, "MISSING_TELEMETRY:depeg_velocity_bp_per_h")
        _append_unique(flags, "MISSING_CRITICAL_RESERVE_TELEMETRY")
        q4 = 15.0
        penalties.append(q4)
        caps.append(_FAIL_CLOSED_INCOMPLETE_CAP)
        breakdown["depeg_velocity_bp_per_h"] = {
            "value": None,
            "penalty": q4,
            "status": "missing",
            "reason": "missing_field",
        }
        drivers.append("missing depeg velocity telemetry")
    else:
        vel, vel_ok, vel_reason = _validate_numeric_field(vel_raw, min_val=0.0)
        if not vel_ok:
            corrupt_fields.append("depeg_velocity_bp_per_h")
            core_corrupt = True
            _append_unique(flags, "CORRUPT_TELEMETRY:depeg_velocity_bp_per_h")
            if vel_reason == "missing_none":
                missing_fields.append("depeg_velocity_bp_per_h")
                _append_unique(flags, "MISSING_TELEMETRY:depeg_velocity_bp_per_h")
                _append_unique(flags, "MISSING_CRITICAL_RESERVE_TELEMETRY")
            q4 = 45.0
            penalties.append(q4)
            caps.append(_FAIL_CLOSED_CRITICAL_CAP)
            breakdown["depeg_velocity_bp_per_h"] = {"value": None, "penalty": q4, "status": "corrupt", "reason": vel_reason}
            drivers.append(f"corrupt depeg velocity telemetry ({vel_reason})")
        else:
            assert vel is not None
            if vel <= 5.0:
                q4 = 0.0
            elif vel <= 15.0:
                q4 = _lerp(vel, 5.0, 15.0, 0.0, 5.0)
            elif vel <= 50.0:
                q4 = _lerp(vel, 15.0, 50.0, 5.0, 16.0)
            elif vel <= 150.0:
                q4 = _lerp(vel, 50.0, 150.0, 16.0, 32.0)
            else:
                q4 = _lerp(vel, 150.0, 300.0, 32.0, 45.0)
            st4 = "ok"
            if vel > 150.0:
                st4 = "critical"
                _append_unique(flags, "STABLECOIN_DEATH_SPIRAL_VELOCITY_CRITICAL")
                caps.append(15.0)
                core_stress_triggers += 1
                drivers.append(f"death-spiral depeg velocity {vel:.0f} bp/h (>150 bp/h)")
            elif vel > 50.0:
                st4 = "stress"
                _append_unique(flags, "STABLECOIN_DEPEG_VELOCITY_STRESS")
                caps.append(42.0)
                core_stress_triggers += 1
                drivers.append(f"rapid depeg velocity {vel:.0f} bp/h (>50 bp/h)")
            elif vel > 15.0:
                st4 = "warn"
                _append_unique(flags, "STABLECOIN_DEPEG_VELOCITY_WARN")
                drivers.append(f"elevated depeg velocity {vel:.0f} bp/h (>15 bp/h)")
            penalties.append(q4)
            breakdown["depeg_velocity_bp_per_h"] = {
                "value": _round_metric(vel, 2), "penalty": _round_metric(q4, 2), "status": st4,
            }

    # --- Secondary Metric 5: attestation_age_days ---
    att_raw = _extract_field(telemetry, "attestation_age_days", 0.0)
    att_age, att_ok, att_reason = _validate_numeric_field(att_raw, min_val=0.0)
    if not att_ok:
        corrupt_fields.append("attestation_age_days")
        _append_unique(flags, "CORRUPT_TELEMETRY:attestation_age_days")
        q5 = 15.0
        penalties.append(q5)
        caps.append(_FAIL_CLOSED_STRESS_CAP)
        breakdown["attestation_age_days"] = {"value": None, "penalty": q5, "status": "corrupt", "reason": att_reason}
        drivers.append(f"corrupt reserve attestation age ({att_reason})")
    else:
        assert att_age is not None
        if att_age <= 30.0:
            q5 = 0.0
        elif att_age <= 45.0:
            q5 = _lerp(att_age, 30.0, 45.0, 0.0, 3.0)
        elif att_age <= 90.0:
            q5 = _lerp(att_age, 45.0, 90.0, 3.0, 10.0)
        else:
            q5 = _lerp(att_age, 90.0, 180.0, 10.0, 15.0)
        st5 = "warn" if att_age > 45.0 else "ok"
        if att_age > 45.0:
            _append_unique(flags, "STABLECOIN_ATTESTATION_STALE_WARN")
            drivers.append(f"reserve attestation {att_age:.0f}d stale (>45d)")
        penalties.append(q5)
        breakdown["attestation_age_days"] = {
            "value": _round_metric(att_age, 2), "penalty": _round_metric(q5, 2), "status": st5,
        }

    # --- Manual Freeze / Depeg Circuit Breaker ---
    man_raw = _extract_field(telemetry, "manual_depeg_or_freeze_flag", False)
    man_flag, man_ok, man_reason = _validate_bool_field(man_raw)
    if not man_ok:
        corrupt_fields.append("manual_depeg_or_freeze_flag")
        core_corrupt = True
        _append_unique(flags, "CORRUPT_TELEMETRY:manual_depeg_or_freeze_flag")
        penalties.append(100.0)
        caps.append(_FAIL_CLOSED_CRITICAL_CAP)
        breakdown["manual_depeg_or_freeze_flag"] = {
            "value": None, "penalty": 100.0, "status": "corrupt", "reason": man_reason,
        }
        drivers.append(f"corrupt stablecoin freeze flag ({man_reason})")
    else:
        assert man_flag is not None
        q6 = 100.0 if man_flag else 0.0
        if man_flag:
            _append_unique(flags, "STABLECOIN_MANUAL_FREEZE_BREAKER")
            caps.append(0.0)
            drivers.insert(0, "MANUAL STABLECOIN FREEZE/DEPEG BREAKER ACTIVE")
        penalties.append(q6)
        breakdown["manual_depeg_or_freeze_flag"] = {
            "value": man_flag, "penalty": q6, "status": "critical" if man_flag else "ok",
        }

    # --- Causal Telemetry Freshness ---
    age_raw = _extract_field(telemetry, "telemetry_age_s", 0.0)
    age_s, age_ok, age_reason = _validate_numeric_field(age_raw, min_val=0.0)
    if not age_ok:
        corrupt_fields.append("telemetry_age_s")
        _append_unique(flags, "CORRUPT_TELEMETRY:telemetry_age_s")
        q_age = 20.0
        penalties.append(q_age)
        caps.append(_FAIL_CLOSED_STRESS_CAP)
        breakdown["telemetry_age_s"] = {"value": None, "penalty": q_age, "status": "corrupt", "reason": age_reason}
        drivers.append(f"corrupt stablecoin telemetry age ({age_reason})")
    else:
        assert age_s is not None
        if age_s <= 900.0:
            q_age = 0.0
            st_age = "ok"
        elif age_s <= 3600.0:
            q_age = _lerp(age_s, 900.0, 3600.0, 2.0, 10.0)
            st_age = "warn"
            _append_unique(flags, "TELEMETRY_STALE_WARN")
            caps.append(68.0)
            drivers.append(f"telemetry stale ({age_s:.0f}s > 900s)")
        else:
            q_age = _lerp(age_s, 3600.0, 14400.0, 10.0, 20.0)
            st_age = "stress"
            _append_unique(flags, "TELEMETRY_STALE_CRITICAL")
            caps.append(40.0)
            drivers.append(f"telemetry critically stale ({age_s:.0f}s > 3600s)")
        penalties.append(q_age)
        breakdown["telemetry_age_s"] = {
            "value": _round_metric(age_s, 2), "penalty": _round_metric(q_age, 2), "status": st_age,
        }

    # --- Multi-Factor Death-Spiral Confluence ---
    q_conf = 0.0
    if core_stress_triggers >= 2:
        q_conf = 15.0
        _append_unique(flags, "STABLECOIN_DEATH_SPIRAL_CONFLUENCE")
        caps.append(20.0)
        drivers.insert(0, f"multi-factor depeg confluence ({core_stress_triggers} critical indicators)")
    penalties.append(q_conf)
    breakdown["death_spiral_confluence"] = {
        "active_core_triggers": core_stress_triggers,
        "penalty": q_conf,
        "status": "critical" if core_stress_triggers >= 2 else "ok",
    }

    telemetry_incomplete = len(missing_fields) > 0
    if missing_solvency_critical >= 2:
        core_corrupt = True
    telemetry_corrupt = len(corrupt_fields) > 0
    if telemetry_corrupt:
        _append_unique(flags, "FAIL_CLOSED_TELEMETRY_INTEGRITY")
        if core_corrupt or len(corrupt_fields) >= 2:
            caps.append(_FAIL_CLOSED_CRITICAL_CAP)
        else:
            caps.append(_FAIL_CLOSED_STRESS_CAP)
    elif telemetry_incomplete:
        caps.append(_FAIL_CLOSED_INCOMPLETE_CAP)

    raw_score = max(0.0, 100.0 - sum(penalties))
    final_score = _round_score(min(raw_score, min(caps)))
    tier = _tier_from_score(final_score)
    cap_mult = TIER_CAP_MULTIPLIERS[tier]

    driver_text = "; ".join(drivers) if drivers else "peg, reserve backing, and redemptions nominal"
    posture = {
        TIER_PRIME: "Collateral eligible at baseline haircut.",
        TIER_NORMAL: "Minor caution; monitor redemption velocity and peg spreads.",
        TIER_WATCH: "Elevated stablecoin stress; halt increasing exposure and stage diversification.",
        TIER_STRESS: "Acute depeg/reserve stress; prepare manual human-approved rotation out of asset.",
        TIER_CRITICAL_EVACUATE: (
            "CRITICAL depeg/insolvency signature; suspend acceptance and initiate immediate "
            "human-approved collateral evacuation."
        ),
    }[tier]
    corrupt_note = (
        " Fail-closed telemetry integrity ceiling enforced."
        if telemetry_corrupt
        else (" Fail-closed incomplete-telemetry ceiling enforced." if telemetry_incomplete else "")
    )
    diagnosis = (
        f"{display_sym} ({profile['reserve_model']}) rated {tier} "
        f"(score {final_score:.1f}/100, cap multiplier {cap_mult:.2f}x): {driver_text}. "
        f"{posture}{corrupt_note} ADVISORY ONLY — auto_withdraw_executed=False."
    )

    return CreditAssessment(
        subject_id=sym_id,
        subject_type="stablecoin",
        score=final_score,
        tier=tier,
        cap_multiplier=cap_mult,
        triggered_flags=tuple(flags),
        executive_diagnosis=diagnosis,
        signal_breakdown=breakdown,
        telemetry_corrupt=telemetry_corrupt,
        corrupt_fields=tuple(corrupt_fields),
        telemetry_incomplete=telemetry_incomplete,
        missing_fields=tuple(missing_fields),
        advisory_only=True,
        auto_withdraw_executed=False,
        execution_mode=EXECUTION_MODE_DRY_RUN,
        requires_explicit_owner_approval=True,
        settlement_stablecoin=sym_id,
        timestamp_utc=ts_utc,
    )


# ---------------------------------------------------------------------------
# 3. Portfolio Counterparty Evaluation & Human-Approvable Evacuation Planner
# ---------------------------------------------------------------------------

def _deterministic_action_id(rank: int, venue: str, priority: str, excess_cents: int) -> str:
    raw = f"{rank}|{venue}|{priority}|{excess_cents}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:12]
    return f"evac-plan-{rank:02d}-{digest}"


def _normalize_venue_telemetry_collection(
    venues_telemetry: Union[
        Sequence[Union[VenueTelemetry, Mapping[str, Any]]],
        Mapping[str, Union[VenueTelemetry, Mapping[str, Any]]],
    ],
) -> Dict[str, CreditAssessment]:
    assessments: Dict[str, CreditAssessment] = {}
    items: List[Tuple[Optional[str], Any]] = []
    if isinstance(venues_telemetry, Mapping):
        for k in sorted(venues_telemetry.keys(), key=lambda x: str(x).lower()):
            items.append((str(k), venues_telemetry[k]))
    else:
        for item in venues_telemetry:
            items.append((None, item))

    for explicit_key, item in items:
        if isinstance(item, Mapping) and "venue" not in item and explicit_key is not None:
            item_with_venue = dict(item)
            item_with_venue["venue"] = explicit_key
            assessment = score_venue_credit(item_with_venue)
        else:
            assessment = score_venue_credit(item)

        key = assessment.subject_id
        if explicit_key is not None:
            norm_k, ok_k = normalize_venue_name(explicit_key)
            if ok_k:
                key = norm_k
        if key in assessments:
            raise ValueError(f"Duplicate venue telemetry supplied for canonical venue: {key!r}")
        assessments[key] = assessment
    return assessments


def _normalize_stablecoin_telemetry_collection(
    stablecoins_telemetry: Optional[
        Union[
            Sequence[Union[StablecoinTelemetry, Mapping[str, Any]]],
            Mapping[str, Union[StablecoinTelemetry, Mapping[str, Any]]],
        ]
    ],
) -> Dict[str, CreditAssessment]:
    if stablecoins_telemetry is None:
        return {}
    assessments: Dict[str, CreditAssessment] = {}
    items: List[Tuple[Optional[str], Any]] = []
    if isinstance(stablecoins_telemetry, Mapping):
        for k in sorted(stablecoins_telemetry.keys(), key=lambda x: str(x).upper()):
            items.append((str(k), stablecoins_telemetry[k]))
    else:
        for item in stablecoins_telemetry:
            items.append((None, item))

    for explicit_key, item in items:
        if isinstance(item, Mapping) and "symbol" not in item and explicit_key is not None:
            item_with_sym = dict(item)
            item_with_sym["symbol"] = explicit_key
            assessment = score_stablecoin_health(item_with_sym)
        else:
            assessment = score_stablecoin_health(item)

        key = assessment.subject_id
        if explicit_key is not None:
            norm_k, ok_k = normalize_stablecoin_symbol(explicit_key)
            if ok_k:
                key = norm_k
        if key in assessments:
            raise ValueError(f"Duplicate stablecoin telemetry supplied for canonical symbol: {key!r}")
        assessments[key] = assessment
    return assessments


def _missing_venue_fail_closed_assessment(venue_id: str) -> CreditAssessment:
    profile, _ = _venue_profile(venue_id)
    return CreditAssessment(
        subject_id=venue_id,
        subject_type="venue",
        score=_FAIL_CLOSED_CRITICAL_CAP,
        tier=TIER_CRITICAL_EVACUATE,
        cap_multiplier=0.00,
        triggered_flags=("MISSING_VENUE_TELEMETRY", "FAIL_CLOSED_TELEMETRY_INTEGRITY"),
        executive_diagnosis=(
            f"{profile['label']} rated CRITICAL_EVACUATE (score {_FAIL_CLOSED_CRITICAL_CAP:.1f}/100, "
            "cap multiplier 0.00x): live capital allocated without counterparty telemetry; failed closed "
            "to zero cap until telemetry is restored or capital is manually evacuated. "
            "ADVISORY ONLY — auto_withdraw_executed=False; explicit human approval required."
        ),
        signal_breakdown={
            "telemetry_presence": {"value": False, "penalty": 85.0, "status": "corrupt", "reason": "missing"},
        },
        telemetry_corrupt=True,
        corrupt_fields=("telemetry_presence",),
        advisory_only=True,
        auto_withdraw_executed=False,
        execution_mode=EXECUTION_MODE_DRY_RUN,
        requires_explicit_owner_approval=True,
        settlement_stablecoin=str(profile["settlement_stablecoin"]),
    )


def evaluate_counterparty_portfolio(
    venues_telemetry: Union[
        Sequence[Union[VenueTelemetry, Mapping[str, Any]]],
        Mapping[str, Union[VenueTelemetry, Mapping[str, Any]]],
    ],
    allocations_usd: Mapping[str, float],
    stablecoins_telemetry: Optional[
        Union[
            Sequence[Union[StablecoinTelemetry, Mapping[str, Any]]],
            Mapping[str, Union[StablecoinTelemetry, Mapping[str, Any]]],
        ]
    ] = None,
    base_venue_cap_frac: float = 0.35,
) -> Dict[str, Any]:
    """Evaluate portfolio-wide counterparty credit, dynamic venue caps, and dry-run evacuation plan.

    Strictly offline, deterministic, JSON-safe (`allow_nan=False`), advisory-only, and never
    executes withdrawals (`auto_withdraw_executed=False`).
    """
    assert_no_secrets(venues_telemetry, _path="$.venues_telemetry")
    assert_no_secrets(allocations_usd, _path="$.allocations_usd")
    if stablecoins_telemetry is not None:
        assert_no_secrets(stablecoins_telemetry, _path="$.stablecoins_telemetry")

    if (
        isinstance(base_venue_cap_frac, bool)
        or not isinstance(base_venue_cap_frac, (int, float))
        or not math.isfinite(float(base_venue_cap_frac))
        or not (0.0 < float(base_venue_cap_frac) <= 1.0)
    ):
        raise ValueError(f"base_venue_cap_frac must be finite in (0, 1.0] (got {base_venue_cap_frac!r})")
    base_cap_f = float(base_venue_cap_frac)

    if not isinstance(allocations_usd, Mapping):
        raise ValueError("allocations_usd must be a mapping of venue -> USD exposure")

    norm_alloc_cents: Dict[str, int] = {}
    for raw_v, raw_amt in allocations_usd.items():
        v_id, v_ok = normalize_venue_name(raw_v)
        if not v_ok:
            raise ValueError(f"Invalid venue name in allocations_usd: {raw_v!r}")
        if (
            isinstance(raw_amt, bool)
            or not isinstance(raw_amt, (int, float))
            or not math.isfinite(float(raw_amt))
            or float(raw_amt) < 0.0
        ):
            raise ValueError(f"Allocation for venue {raw_v!r} must be finite and >= 0 (got {raw_amt!r})")
        if v_id in norm_alloc_cents:
            raise ValueError(f"Duplicate canonical venue key in allocations_usd: {v_id!r}")
        norm_alloc_cents[v_id] = _to_cents(float(raw_amt))

    stable_assessments = _normalize_stablecoin_telemetry_collection(stablecoins_telemetry)
    venue_assessments = _normalize_venue_telemetry_collection(venues_telemetry)

    warnings: List[str] = []

    # Fail closed on any funded venue present in allocations_usd but absent from venues_telemetry
    for v_id in sorted(norm_alloc_cents.keys()):
        if v_id not in venue_assessments:
            venue_assessments[v_id] = _missing_venue_fail_closed_assessment(v_id)
            warnings.append(
                f"Venue {v_id!r} present in allocations_usd without telemetry; failed closed to CRITICAL_EVACUATE (0.00x cap)."
            )

    all_venues = sorted(set(venue_assessments.keys()) | set(norm_alloc_cents.keys()))
    total_allocated_cents = sum(norm_alloc_cents.get(v, 0) for v in all_venues)
    total_allocated_usd = _from_cents(total_allocated_cents)

    if not all_venues:
        warnings.append("no_venues_monitored")

    # Apply settlement-stablecoin contagion overlay & compute dynamic caps per venue
    venue_reports: Dict[str, Dict[str, Any]] = {}
    healthy_headroom_venues: List[Tuple[float, str, float]] = []  # (-headroom, venue, headroom_usd)

    effective_scores: Dict[str, float] = {}
    effective_tiers: Dict[str, str] = {}
    effective_caps_cents: Dict[str, int] = {}
    excess_cents_by_venue: Dict[str, int] = {}

    for v_id in all_venues:
        base_assess = venue_assessments[v_id]
        profile, _ = _venue_profile(v_id)
        settle_sym = base_assess.settlement_stablecoin or str(profile["settlement_stablecoin"])

        eff_score = base_assess.score
        eff_tier = base_assess.tier
        eff_mult = base_assess.cap_multiplier
        eff_flags = list(base_assess.triggered_flags)
        eff_diag = base_assess.executive_diagnosis
        contagion_applied = False
        contagion_source: Optional[Dict[str, Any]] = None

        stable_assess = stable_assessments.get(settle_sym)
        if stable_assess is not None and stable_assess.score < eff_score:
            contagion_applied = True
            eff_score = stable_assess.score
            eff_tier = _worse_tier(eff_tier, stable_assess.tier)
            eff_mult = min(eff_mult, stable_assess.cap_multiplier)
            _append_unique(eff_flags, f"SETTLEMENT_STABLECOIN_CONTAGION:{settle_sym}:{stable_assess.tier}")
            contagion_source = {
                "stablecoin": settle_sym,
                "stablecoin_score": stable_assess.score,
                "stablecoin_tier": stable_assess.tier,
                "stablecoin_cap_multiplier": stable_assess.cap_multiplier,
            }
            eff_diag = (
                f"{eff_diag} Settlement stablecoin contagion applied from {settle_sym} "
                f"({stable_assess.tier}, score {stable_assess.score:.1f}/100) -> effective tier {eff_tier}, "
                f"effective cap multiplier {eff_mult:.2f}x."
            )

        alloc_c = norm_alloc_cents.get(v_id, 0)
        alloc_usd = _from_cents(alloc_c)
        alloc_frac = (alloc_c / total_allocated_cents) if total_allocated_cents > 0 else 0.0

        adj_cap_frac = round(base_cap_f * eff_mult, 6)
        adj_cap_c = _to_cents(total_allocated_usd * adj_cap_frac) if total_allocated_cents > 0 else 0
        excess_c = max(0, alloc_c - adj_cap_c)
        target_post_c = alloc_c - excess_c
        headroom_c = max(0, adj_cap_c - alloc_c)

        effective_scores[v_id] = eff_score
        effective_tiers[v_id] = eff_tier
        effective_caps_cents[v_id] = adj_cap_c
        excess_cents_by_venue[v_id] = excess_c

        if eff_tier in (TIER_PRIME, TIER_NORMAL) and headroom_c > 0:
            healthy_headroom_venues.append((-_from_cents(headroom_c), v_id, _from_cents(headroom_c)))

        report = base_assess.to_dict()
        report.update({
            "venue": v_id,
            "venue_label": str(profile["label"]),
            "category": str(profile["category"]),
            "preferred_exit_chain": str(profile["preferred_exit_chain"]),
            "standalone_score": base_assess.score,
            "standalone_tier": base_assess.tier,
            "standalone_cap_multiplier": base_assess.cap_multiplier,
            "score": eff_score,
            "tier": eff_tier,
            "cap_multiplier": eff_mult,
            "terminal_status_color": TIER_TERMINAL_STATUS_COLORS[eff_tier],
            "triggered_flags": eff_flags,
            "executive_diagnosis": eff_diag,
            "stablecoin_contagion_applied": contagion_applied,
            "stablecoin_contagion_source": contagion_source,
            "allocation_usd": alloc_usd,
            "allocation_frac": round(alloc_frac, 6),
            "base_venue_cap_frac": round(base_cap_f, 6),
            "adjusted_cap_frac": adj_cap_frac,
            "adjusted_cap_usd": _from_cents(adj_cap_c),
            "excess_exposure_usd": _from_cents(excess_c),
            "target_post_action_exposure_usd": _from_cents(target_post_c),
            "available_headroom_usd": _from_cents(headroom_c),
            "over_allocated": excess_c > 0,
        })
        venue_reports[v_id] = report

    healthy_headroom_venues.sort()
    safe_harbor_venues = [
        {"venue": v_id, "available_headroom_usd": h_usd}
        for _, v_id, h_usd in healthy_headroom_venues
    ]

    # Build prioritized Human-Approvable De-Risking / Evacuation Action Plan
    priority_spec = {
        TIER_CRITICAL_EVACUATE: (0, "P0_IMMEDIATE_EVACUATE"),
        TIER_STRESS: (1, "P1_URGENT_DERISK"),
        TIER_WATCH: (2, "P2_THROTTLE_AND_REDUCE"),
        TIER_NORMAL: (2, "P2_THROTTLE_AND_REDUCE"),
        TIER_PRIME: (3, "P3_CONCENTRATION_TRIM"),
    }

    action_candidates: List[Tuple[Tuple[Any, ...], str, int, str]] = []
    for v_id in all_venues:
        excess_c = excess_cents_by_venue[v_id]
        if excess_c <= 0:
            continue
        tier = effective_tiers[v_id]
        prio_rank, prio_label = priority_spec[tier]
        sort_key = (prio_rank, effective_scores[v_id], -excess_c, v_id)
        action_candidates.append((sort_key, v_id, excess_c, prio_label))

    action_candidates.sort(key=lambda row: row[0])

    evacuation_action_plan: List[Dict[str, Any]] = []
    for rank, (_, v_id, excess_c, prio_label) in enumerate(action_candidates, start=1):
        vrep = venue_reports[v_id]
        tier = vrep["tier"]
        excess_usd = _from_cents(excess_c)
        exit_chain = vrep["preferred_exit_chain"]

        if tier == TIER_CRITICAL_EVACUATE:
            rec_dest = "self_custodial_treasury_wallet"
            rec_action = (
                f"HALT new orders, FLATTEN open positions on {vrep['venue_label']}, and prepare "
                f"immediate manual withdrawal of ${excess_usd:,.2f} to self-custodial treasury wallet "
                f"via {exit_chain}."
            )
        elif tier == TIER_STRESS:
            rec_dest = "self_custodial_treasury_wallet"
            rec_action = (
                f"Freeze deposits on {vrep['venue_label']}, reduce positions, and initiate manual "
                f"withdrawal of ${excess_usd:,.2f} excess exposure to self-custodial treasury wallet "
                f"(target cap ${vrep['adjusted_cap_usd']:,.2f})."
            )
        elif tier in (TIER_WATCH, TIER_NORMAL):
            rec_dest = "self_custodial_treasury_wallet_or_prime_venue"
            rec_action = (
                f"Freeze new deposits on {vrep['venue_label']} and trim ${excess_usd:,.2f} excess "
                f"exposure down to dynamic cap ${vrep['adjusted_cap_usd']:,.2f}."
            )
        else:
            rec_dest = "prime_venue_rebalance_or_self_custody"
            rec_action = (
                f"Routine concentration rebalance: trim ${excess_usd:,.2f} on {vrep['venue_label']} "
                f"to respect {base_cap_f * 100.0:.1f}% baseline venue cap."
            )

        evacuation_action_plan.append({
            "action_id": _deterministic_action_id(rank, v_id, prio_label, excess_c),
            "priority_rank": rank,
            "priority": prio_label,
            "venue": v_id,
            "venue_label": vrep["venue_label"],
            "tier": tier,
            "score": vrep["score"],
            "current_exposure_usd": vrep["allocation_usd"],
            "adjusted_cap_usd": vrep["adjusted_cap_usd"],
            "excess_exposure_usd": excess_usd,
            "target_post_action_exposure_usd": vrep["target_post_action_exposure_usd"],
            "recommended_action": rec_action,
            "recommended_destination": rec_dest,
            "suggested_settlement_chain": exit_chain,
            "safe_harbor_venues": safe_harbor_venues if tier not in (TIER_CRITICAL_EVACUATE, TIER_STRESS) else [],
            "triggered_flags": list(vrep["triggered_flags"]),
            "rationale": vrep["executive_diagnosis"],
            "execution_mode": EXECUTION_MODE_DRY_RUN,
            "advisory_only": True,
            "auto_withdraw_executed": False,
            "requires_explicit_owner_approval": True,
            "signed": False,
            "broadcast": False,
        })

    # Stablecoin Alerts (for any monitored stablecoin at WATCH / STRESS / CRITICAL_EVACUATE)
    stablecoin_reports: Dict[str, Dict[str, Any]] = {}
    stablecoin_alerts: List[Dict[str, Any]] = []
    for sym in sorted(stable_assessments.keys()):
        st_assess = stable_assessments[sym]
        st_dict = st_assess.to_dict()
        stablecoin_reports[sym] = st_dict
        if st_assess.tier in (TIER_CRITICAL_EVACUATE, TIER_STRESS, TIER_WATCH):
            alert_prio = {
                TIER_CRITICAL_EVACUATE: "P0_STABLECOIN_DEPEG_CRITICAL",
                TIER_STRESS: "P1_STABLECOIN_STRESS",
                TIER_WATCH: "P2_STABLECOIN_WATCH",
            }[st_assess.tier]
            affected = [
                v_id for v_id in all_venues
                if venue_reports[v_id]["settlement_stablecoin"] == sym
            ]
            stablecoin_alerts.append({
                "priority": alert_prio,
                "symbol": sym,
                "tier": st_assess.tier,
                "score": st_assess.score,
                "cap_multiplier": st_assess.cap_multiplier,
                "affected_venues": affected,
                "triggered_flags": list(st_assess.triggered_flags),
                "executive_diagnosis": st_assess.executive_diagnosis,
                "execution_mode": EXECUTION_MODE_DRY_RUN,
                "advisory_only": True,
                "auto_withdraw_executed": False,
                "requires_explicit_owner_approval": True,
            })
    stablecoin_alerts.sort(key=lambda a: (_TIER_RANK[a["tier"]], a["score"], a["symbol"]))

    # Portfolio Weighted Credit Rating & Tail-Risk Guarded Effective Tier
    total_excess_cents = sum(excess_cents_by_venue.values())
    total_excess_usd = _from_cents(total_excess_cents)
    total_excess_pct = round((total_excess_cents / total_allocated_cents) * 100.0, 4) if total_allocated_cents > 0 else 0.0

    if total_allocated_cents > 0:
        weighted_score_raw = sum(
            (norm_alloc_cents.get(v_id, 0) / total_allocated_cents) * effective_scores[v_id]
            for v_id in all_venues
        )
        portfolio_weighted_score = _round_score(weighted_score_raw)
    elif all_venues:
        portfolio_weighted_score = _round_score(min(effective_scores.values()))
    else:
        portfolio_weighted_score = 0.0

    portfolio_weighted_tier = _tier_from_score(portfolio_weighted_score)
    portfolio_effective_tier = portfolio_weighted_tier

    # Tail-risk guard: live capital on any CRITICAL_EVACUATE or STRESS venue cannot be masked
    critical_funded_cents = sum(
        norm_alloc_cents.get(v_id, 0)
        for v_id in all_venues
        if effective_tiers[v_id] == TIER_CRITICAL_EVACUATE and norm_alloc_cents.get(v_id, 0) > 0
    )
    stress_funded_cents = sum(
        norm_alloc_cents.get(v_id, 0)
        for v_id in all_venues
        if effective_tiers[v_id] == TIER_STRESS and norm_alloc_cents.get(v_id, 0) > 0
    )

    if total_allocated_cents > 0:
        crit_share = critical_funded_cents / total_allocated_cents
        stress_share = stress_funded_cents / total_allocated_cents
        if crit_share >= 0.05:
            portfolio_effective_tier = TIER_CRITICAL_EVACUATE
        elif critical_funded_cents > 0:
            portfolio_effective_tier = _worse_tier(portfolio_effective_tier, TIER_STRESS)
        elif stress_share >= 0.10:
            portfolio_effective_tier = _worse_tier(portfolio_effective_tier, TIER_STRESS)
        elif stress_funded_cents > 0:
            portfolio_effective_tier = _worse_tier(portfolio_effective_tier, TIER_WATCH)

    # Also elevate portfolio alert if any monitored stablecoin is CRITICAL_EVACUATE
    if any(a.tier == TIER_CRITICAL_EVACUATE for a in stable_assessments.values()):
        if total_allocated_cents == 0:
            portfolio_effective_tier = TIER_CRITICAL_EVACUATE

    portfolio_rating_grade = _grade_from_score_and_tier(portfolio_weighted_score, portfolio_effective_tier)

    worst_venue_id: Optional[str] = None
    worst_venue_score: Optional[float] = None
    worst_venue_tier: Optional[str] = None
    if all_venues:
        worst_venue_id = min(all_venues, key=lambda v: (effective_scores[v], v))
        worst_venue_score = effective_scores[worst_venue_id]
        worst_venue_tier = effective_tiers[worst_venue_id]

    critical_venue_count = sum(1 for v in all_venues if effective_tiers[v] == TIER_CRITICAL_EVACUATE)
    stressed_venue_count = sum(1 for v in all_venues if effective_tiers[v] == TIER_STRESS)
    watch_venue_count = sum(1 for v in all_venues if effective_tiers[v] == TIER_WATCH)

    headline = (
        f"Portfolio Counterparty Credit: {portfolio_rating_grade} / {portfolio_effective_tier} "
        f"(weighted {portfolio_weighted_score:.1f}/100) | "
        f"Excess Exposure: ${total_excess_usd:,.2f} ({total_excess_pct:.1f}%) | "
        f"Actions Queued: {len(evacuation_action_plan)} (DRY-RUN / HUMAN APPROVAL REQUIRED)"
    )

    if evacuation_action_plan:
        top = evacuation_action_plan[0]
        exec_summary = (
            f"{headline}. Highest-priority advisory: [{top['priority']}] {top['venue_label']} "
            f"(score {top['score']:.1f}/100, {top['tier']}) has ${top['excess_exposure_usd']:,.2f} "
            f"excess exposure above its ${top['adjusted_cap_usd']:,.2f} dynamic cap. "
            "ADVISORY ONLY — auto_withdraw_executed=False; explicit owner approval required."
        )
    else:
        exec_summary = (
            f"{headline}. All monitored venues are within dynamic credit-adjusted capital caps. "
            "ADVISORY ONLY — auto_withdraw_executed=False."
        )

    terminal_summary = {
        "portfolio_rating_grade": portfolio_rating_grade,
        "portfolio_weighted_score": portfolio_weighted_score,
        "portfolio_weighted_tier": portfolio_weighted_tier,
        "portfolio_effective_tier": portfolio_effective_tier,
        "status_color": TIER_TERMINAL_STATUS_COLORS[portfolio_effective_tier],
        "headline": headline,
        "monitored_venue_count": len(all_venues),
        "monitored_stablecoin_count": len(stablecoin_reports),
        "critical_venue_count": critical_venue_count,
        "stressed_venue_count": stressed_venue_count,
        "watch_venue_count": watch_venue_count,
        "worst_venue_id": worst_venue_id,
        "worst_venue_score": worst_venue_score,
        "worst_venue_tier": worst_venue_tier,
        "total_allocated_usd": total_allocated_usd,
        "total_excess_exposure_usd": total_excess_usd,
        "total_excess_exposure_pct": total_excess_pct,
        "action_count": len(evacuation_action_plan),
        "stablecoin_alert_count": len(stablecoin_alerts),
        "advisory_only": True,
        "auto_withdraw_executed": False,
        "execution_mode": EXECUTION_MODE_DRY_RUN,
    }

    return {
        "advisory_only": True,
        "auto_withdraw_executed": False,
        "execution_mode": EXECUTION_MODE_DRY_RUN,
        "requires_explicit_owner_approval": True,
        "signed": False,
        "broadcast": False,
        "base_venue_cap_frac": round(base_cap_f, 6),
        "total_allocated_usd": total_allocated_usd,
        "total_excess_exposure_usd": total_excess_usd,
        "total_excess_exposure_pct": total_excess_pct,
        "portfolio_weighted_score": portfolio_weighted_score,
        "portfolio_weighted_tier": portfolio_weighted_tier,
        "portfolio_effective_tier": portfolio_effective_tier,
        "portfolio_rating_grade": portfolio_rating_grade,
        "terminal_summary": terminal_summary,
        "venues": venue_reports,
        "stablecoins": stablecoin_reports,
        "evacuation_action_plan": evacuation_action_plan,
        "stablecoin_alerts": stablecoin_alerts,
        "executive_summary": exec_summary,
        "warnings": warnings,
    }
