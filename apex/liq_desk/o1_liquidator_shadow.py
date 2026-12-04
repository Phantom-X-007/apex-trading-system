"""APEX Liquidation & Oracle Desk — O1 Flash-Loan Liquidator Shadow Scorer (Pure Lane A).

Implements `docs/APEX_MASTER_STRATEGY.md` Section 11 (O1: Liquidation Hunter) across:
  - Solana lending protocols: Kamino, MarginFi, Save (Solend), Drift
  - EVM lending protocols: Aave V3, Morpho Blue, Euler V2, Spark

Hard invariants:
  - `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `PROHIBITS_PRICE_PUSHING = True`.
  - Pure offline exact-`Decimal` math (50-digit context); zero network I/O, zero `apex.live`,
    zero wallet/signing imports, zero wall-clock reads (`now_ms` is always explicit).
  - Fails closed on raw `float`, `bool`, `NaN`, `sNaN`, `Inf`, `-Inf`, negative amounts,
    healthy accounts (`health_factor >= 1`), stale or future timestamps.
  - Models full execution economics: protocol close factor, liquidation bonus bps,
    flash-loan fee bps, DEX swap fee + price impact bps (zero mid fills), gas + Jito/MEV
    priority tip, and landing-latency race win probability vs competing searchers.
  - Emits canonically sealed `content_sha256` & `snapshot_sha256` snapshots with zero raw
    floats, plus a strict `prefix_sha256` lookahead-shuffling causality proof with a
    deliberately leaky negative control.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROHIBITS_PRICE_PUSHING: bool = True
SCHEMA: str = "apex.liq_desk.o1_liquidator_shadow.v1"

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_BPS = _D("10000")
_Q2 = _D("0.01")
_Q4 = _D("0.0001")
_Q6 = _D("0.000001")
_MAX_EPOCH_MS: int = 253_402_300_799_999
_MAX_ABS = _D("1e18")

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

SAMPLE_NOW_MS: int = 1_795_910_400_000  # 2026-11-29T00:00:00Z


@dataclass(frozen=True)
class ProtocolLiquidationSpec:
    """Protocol-level liquidation economics (read-only static parameters)."""

    protocol: str
    chain: str  # "SOLANA" or "EVM"
    default_bonus_bps: Decimal
    normal_close_factor: Decimal
    bad_debt_hf_threshold: Decimal
    bad_debt_close_factor: Decimal
    flash_loan_fee_bps: Decimal
    revert_protected_bundle: bool
    safety_note: str = ""


SOLANA_PROTOCOLS: frozenset[str] = frozenset({"kamino", "marginfi", "save", "drift"})
EVM_PROTOCOLS: frozenset[str] = frozenset({"aave", "morpho", "euler", "spark"})
SUPPORTED_PROTOCOLS: Mapping[str, ProtocolLiquidationSpec] = {
    "kamino": ProtocolLiquidationSpec(
        protocol="kamino",
        chain="SOLANA",
        default_bonus_bps=_D("500"),
        normal_close_factor=_D("0.20"),
        bad_debt_hf_threshold=_D("0.95"),
        bad_debt_close_factor=_D("1.00"),
        flash_loan_fee_bps=_D("1"),
        revert_protected_bundle=True,
        safety_note="Jito bundle atomic flash-repay; Kamino kLend close factor scales on deep underwater.",
    ),
    "marginfi": ProtocolLiquidationSpec(
        protocol="marginfi",
        chain="SOLANA",
        default_bonus_bps=_D("500"),
        normal_close_factor=_D("0.50"),
        bad_debt_hf_threshold=_D("0.95"),
        bad_debt_close_factor=_D("1.00"),
        flash_loan_fee_bps=_D("0"),
        revert_protected_bundle=True,
        safety_note="MarginFi insurance-fund split 2.5% liquidator + 2.5% fund modeled in effective bonus.",
    ),
    "save": ProtocolLiquidationSpec(
        protocol="save",
        chain="SOLANA",
        default_bonus_bps=_D("500"),
        normal_close_factor=_D("0.20"),
        bad_debt_hf_threshold=_D("0.95"),
        bad_debt_close_factor=_D("1.00"),
        flash_loan_fee_bps=_D("3"),
        revert_protected_bundle=True,
        safety_note="Save (Solend) flash-loan reserve fee 3 bps + Jito tip.",
    ),
    "drift": ProtocolLiquidationSpec(
        protocol="drift",
        chain="SOLANA",
        default_bonus_bps=_D("300"),
        normal_close_factor=_D("0.50"),
        bad_debt_hf_threshold=_D("0.92"),
        bad_debt_close_factor=_D("1.00"),
        flash_loan_fee_bps=_D("0"),
        revert_protected_bundle=True,
        safety_note="Drift v2 spot/perp keeper; flagged per Wave 33 incident quarantine review before micro-live.",
    ),
    "aave": ProtocolLiquidationSpec(
        protocol="aave",
        chain="EVM",
        default_bonus_bps=_D("500"),
        normal_close_factor=_D("0.50"),
        bad_debt_hf_threshold=_D("0.95"),
        bad_debt_close_factor=_D("1.00"),
        flash_loan_fee_bps=_D("5"),
        revert_protected_bundle=True,
        safety_note="Aave V3 5 bps flashLoanSimple fee; 100% close factor below HF 0.95.",
    ),
    "morpho": ProtocolLiquidationSpec(
        protocol="morpho",
        chain="EVM",
        default_bonus_bps=_D("450"),
        normal_close_factor=_D("1.00"),
        bad_debt_hf_threshold=_D("0.98"),
        bad_debt_close_factor=_D("1.00"),
        flash_loan_fee_bps=_D("0"),
        revert_protected_bundle=True,
        safety_note="Morpho Blue zero-fee flashLoan + LIF-based bonus up to 100% close factor.",
    ),
    "euler": ProtocolLiquidationSpec(
        protocol="euler",
        chain="EVM",
        default_bonus_bps=_D("400"),
        normal_close_factor=_D("1.00"),
        bad_debt_hf_threshold=_D("0.95"),
        bad_debt_close_factor=_D("1.00"),
        flash_loan_fee_bps=_D("0"),
        revert_protected_bundle=True,
        safety_note="Euler V2 EVC Dutch-auction discount bounded by vault maxLiquidationDiscount.",
    ),
    "spark": ProtocolLiquidationSpec(
        protocol="spark",
        chain="EVM",
        default_bonus_bps=_D("500"),
        normal_close_factor=_D("0.50"),
        bad_debt_hf_threshold=_D("0.95"),
        bad_debt_close_factor=_D("1.00"),
        flash_loan_fee_bps=_D("0"),
        revert_protected_bundle=True,
        safety_note="SparkLend zero-fee flashLoanSimple for sDAI/USDS/ETH vaults.",
    ),
}


class O1LiquidatorValidationError(ValueError):
    """Fail-closed validation error for O1 liquidator shadow scoring."""


# ---------------------------------------------------------------------------
# Strict Decimal, timestamp & canonicalization helpers
# ---------------------------------------------------------------------------


def _strict_decimal(
    value: Any,
    field: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
    max_val: Decimal | None = None,
) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise O1LiquidatorValidationError(
            f"{field} must be a finite Decimal/int/str (got {type(value).__name__})"
        )
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise O1LiquidatorValidationError(f"{field} cannot be blank")
    else:
        raw = value
    try:
        num = Decimal(raw) if not isinstance(raw, Decimal) else raw
    except (InvalidOperation, ValueError) as exc:
        raise O1LiquidatorValidationError(f"{field} is not a valid Decimal: {value!r}") from exc
    if not num.is_finite() or abs(num) > _MAX_ABS:
        raise O1LiquidatorValidationError(f"{field} must be finite and bounded")
    if not allow_negative and num < _ZERO:
        raise O1LiquidatorValidationError(f"{field} cannot be negative: {num}")
    if not allow_zero and num == _ZERO:
        raise O1LiquidatorValidationError(f"{field} must be non-zero")
    if max_val is not None and num > max_val:
        raise O1LiquidatorValidationError(f"{field} exceeds maximum {max_val}: {num}")
    return _ZERO if num == _ZERO else num


def _strict_int(value: Any, field: str, min_val: int = 0, max_val: int = _MAX_EPOCH_MS) -> int:
    if type(value) is not int:
        raise O1LiquidatorValidationError(f"{field} must be exact int (got {type(value).__name__})")
    if value < min_val or value > max_val:
        raise O1LiquidatorValidationError(f"{field} out of bounds [{min_val}, {max_val}]: {value}")
    return value


def _strict_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise O1LiquidatorValidationError(f"{field} must be a non-empty string")
    return value.strip()


def _strict_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise O1LiquidatorValidationError(f"{field} must be a bool")
    return value


def _q(val: Decimal, quant: Decimal = _Q4) -> Decimal:
    with localcontext(_CTX):
        out = val.quantize(quant, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _dec_str(val: Decimal, quant: Decimal = _Q4) -> str:
    return format(_q(val, quant), "f")


def _canonicalize(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _dec_str(obj, _Q6)
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, float):
        raise O1LiquidatorValidationError("raw float forbidden in canonical O1 snapshot")
    if isinstance(obj, Mapping):
        return {str(k): _canonicalize(obj[k]) for k in sorted(obj.keys(), key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(item) for item in obj]
    raise O1LiquidatorValidationError(f"unsupported canonical type: {type(obj).__name__}")


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k not in {"snapshot_sha256", "content_sha256"}}
    encoded = json.dumps(
        _canonicalize(body),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# Input models & configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UnderwaterLoanCandidate:
    """Single observed lending position candidate for O1 flash-loan liquidation."""

    candidate_id: str
    protocol: str
    borrower_tag: str
    collateral_asset: str
    debt_asset: str
    collateral_usd: Decimal
    debt_usd: Decimal
    liquidation_threshold: Decimal
    liquidation_bonus_bps: Decimal | None = None
    dex_fee_bps: Decimal = _D("25")
    swap_price_impact_bps: Decimal = _D("35")
    gas_fee_usd: Decimal = _D("1.50")
    priority_or_jito_tip_usd: Decimal = _D("2.00")
    our_latency_ms: int = 80
    competitor_median_latency_ms: int = 120
    observed_ts_ms: int = SAMPLE_NOW_MS - 500
    is_meme_collateral: bool = False
    o4_attack_flagged: bool = False
    override_close_factor: Decimal | None = None
    borrower_address: str | None = None


@dataclass(frozen=True)
class O1ShadowConfig:
    """Deterministic configuration for O1 liquidator shadow evaluation."""

    max_observation_age_ms: int = 15_000
    min_net_ev_usd: Decimal = _D("10.00")
    min_risk_adjusted_ev_usd: Decimal = _D("5.00")
    max_single_repay_usd: Decimal = _D("250000")
    max_meme_collateral_repay_usd: Decimal = _D("50000")
    quarantine_drift_micro_live: bool = True


def _coerce_candidate(raw: UnderwaterLoanCandidate | Mapping[str, Any]) -> UnderwaterLoanCandidate:
    if isinstance(raw, UnderwaterLoanCandidate):
        return raw
    if not isinstance(raw, Mapping):
        raise O1LiquidatorValidationError("candidate must be UnderwaterLoanCandidate or Mapping")
    return UnderwaterLoanCandidate(
        candidate_id=_strict_str(raw.get("candidate_id"), "candidate_id"),
        protocol=_strict_str(raw.get("protocol"), "protocol").lower(),
        borrower_tag=_strict_str(raw.get("borrower_tag"), "borrower_tag"),
        collateral_asset=_strict_str(raw.get("collateral_asset"), "collateral_asset").upper(),
        debt_asset=_strict_str(raw.get("debt_asset"), "debt_asset").upper(),
        collateral_usd=_strict_decimal(raw.get("collateral_usd"), "collateral_usd", allow_zero=False),
        debt_usd=_strict_decimal(raw.get("debt_usd"), "debt_usd", allow_zero=False),
        liquidation_threshold=_strict_decimal(
            raw.get("liquidation_threshold"), "liquidation_threshold", allow_zero=False, max_val=_ONE
        ),
        liquidation_bonus_bps=(
            None
            if raw.get("liquidation_bonus_bps") is None
            else _strict_decimal(raw.get("liquidation_bonus_bps"), "liquidation_bonus_bps", max_val=_D("2500"))
        ),
        dex_fee_bps=_strict_decimal(raw.get("dex_fee_bps", _D("25")), "dex_fee_bps", max_val=_D("1000")),
        swap_price_impact_bps=_strict_decimal(
            raw.get("swap_price_impact_bps", _D("35")), "swap_price_impact_bps", max_val=_D("5000")
        ),
        gas_fee_usd=_strict_decimal(raw.get("gas_fee_usd", _D("1.50")), "gas_fee_usd"),
        priority_or_jito_tip_usd=_strict_decimal(
            raw.get("priority_or_jito_tip_usd", _D("2.00")), "priority_or_jito_tip_usd"
        ),
        our_latency_ms=_strict_int(raw.get("our_latency_ms", 80), "our_latency_ms", min_val=1, max_val=600_000),
        competitor_median_latency_ms=_strict_int(
            raw.get("competitor_median_latency_ms", 120),
            "competitor_median_latency_ms",
            min_val=1,
            max_val=600_000,
        ),
        observed_ts_ms=_strict_int(raw.get("observed_ts_ms"), "observed_ts_ms", min_val=1),
        is_meme_collateral=_strict_bool(raw.get("is_meme_collateral", False), "is_meme_collateral"),
        o4_attack_flagged=_strict_bool(raw.get("o4_attack_flagged", False), "o4_attack_flagged"),
        override_close_factor=(
            None
            if raw.get("override_close_factor") is None
            else _strict_decimal(
                raw.get("override_close_factor"), "override_close_factor", allow_zero=False, max_val=_ONE
            )
        ),
        borrower_address=(
            None if raw.get("borrower_address") is None else _strict_str(raw.get("borrower_address"), "borrower_address")
        ),
    )


# ---------------------------------------------------------------------------
# Pure EV & latency-race scoring
# ---------------------------------------------------------------------------


def compute_landing_win_probability(our_latency_ms: int, competitor_median_latency_ms: int) -> Decimal:
    """Deterministic monotonic race probability P(win) in [0.05, 0.95] from latency ratio.

    Uses exact Decimal rational curve: `comp^2 / (our^2 + comp^2)` bounded to `[0.05, 0.95]`.
    """
    our = _strict_int(our_latency_ms, "our_latency_ms", min_val=1, max_val=600_000)
    comp = _strict_int(competitor_median_latency_ms, "competitor_median_latency_ms", min_val=1, max_val=600_000)
    with localcontext(_CTX):
        o2 = _D(our) * _D(our)
        c2 = _D(comp) * _D(comp)
        raw = c2 / (o2 + c2)
        if raw < _D("0.05"):
            return _D("0.0500")
        if raw > _D("0.95"):
            return _D("0.9500")
        return _q(raw, _Q4)


def score_liquidation_candidate(
    candidate: UnderwaterLoanCandidate | Mapping[str, Any],
    now_ms: int,
    cfg: O1ShadowConfig | None = None,
    *,
    sanctions: Any = None,
) -> dict[str, Any]:
    """Score a single Solana/EVM lending liquidation candidate with exact Decimal flash-loan EV. `sanctions` (W62 A8, an
    apex.sanctions_screen.SanctionsScreen): liquidating a borrower on the owner's OFAC SDN list takes their collateral, so the
    candidate is VETO_SANCTIONED_COUNTERPARTY (checked against borrower_address and an address-shaped borrower_tag)."""
    c = _coerce_candidate(candidate)
    row = _score_liquidation_candidate(c, now_ms, cfg)
    if sanctions is not None:
        verdict = sanctions.check(c.borrower_address, c.borrower_tag)
        row["sanctions_screen"] = verdict["status"]
        if verdict["hits"]:
            row.update(actionable=False, decision="VETO_SANCTIONED_COUNTERPARTY", reason_code="SANCTIONED_COUNTERPARTY",
                       sanctions_list_sha256=verdict["list_sha256"])
    return row


def _score_liquidation_candidate(
    c: UnderwaterLoanCandidate,
    now_ms: int,
    cfg: O1ShadowConfig | None,
) -> dict[str, Any]:
    now = _strict_int(now_ms, "now_ms", min_val=1)
    conf = cfg or O1ShadowConfig()
    _strict_int(conf.max_observation_age_ms, "cfg.max_observation_age_ms", min_val=1)
    min_net = _strict_decimal(conf.min_net_ev_usd, "cfg.min_net_ev_usd")
    min_ra = _strict_decimal(conf.min_risk_adjusted_ev_usd, "cfg.min_risk_adjusted_ev_usd")
    max_repay = _strict_decimal(conf.max_single_repay_usd, "cfg.max_single_repay_usd", allow_zero=False)
    max_meme_repay = _strict_decimal(
        conf.max_meme_collateral_repay_usd, "cfg.max_meme_collateral_repay_usd", allow_zero=False
    )

    proto = c.protocol.lower()
    if proto not in SUPPORTED_PROTOCOLS:
        raise O1LiquidatorValidationError(f"unsupported O1 protocol: {c.protocol!r}")
    spec = SUPPORTED_PROTOCOLS[proto]

    obs_ts = _strict_int(c.observed_ts_ms, "observed_ts_ms", min_val=1)
    if obs_ts > now:
        raise O1LiquidatorValidationError(f"future observation timestamp rejected: {obs_ts} > {now}")
    age_ms = now - obs_ts
    if age_ms > conf.max_observation_age_ms:
        raise O1LiquidatorValidationError(
            f"stale observation rejected: age {age_ms}ms > max {conf.max_observation_age_ms}ms"
        )

    col_usd = _strict_decimal(c.collateral_usd, "collateral_usd", allow_zero=False)
    debt_usd = _strict_decimal(c.debt_usd, "debt_usd", allow_zero=False)
    liq_thr = _strict_decimal(c.liquidation_threshold, "liquidation_threshold", allow_zero=False, max_val=_ONE)
    bonus_bps = (
        spec.default_bonus_bps
        if c.liquidation_bonus_bps is None
        else _strict_decimal(c.liquidation_bonus_bps, "liquidation_bonus_bps", max_val=_D("2500"))
    )
    dex_fee_bps = _strict_decimal(c.dex_fee_bps, "dex_fee_bps", max_val=_D("1000"))
    impact_bps = _strict_decimal(c.swap_price_impact_bps, "swap_price_impact_bps", max_val=_D("5000"))
    gas_usd = _strict_decimal(c.gas_fee_usd, "gas_fee_usd")
    tip_usd = _strict_decimal(c.priority_or_jito_tip_usd, "priority_or_jito_tip_usd")

    with localcontext(_CTX):
        health_factor = (col_usd * liq_thr) / debt_usd
        is_underwater = health_factor < _ONE

        if not is_underwater:
            return {
                "candidate_id": c.candidate_id,
                "protocol": spec.protocol,
                "chain": spec.chain,
                "borrower_tag": c.borrower_tag,
                "collateral_asset": c.collateral_asset,
                "debt_asset": c.debt_asset,
                "observed_ts_ms": obs_ts,
                "age_ms": age_ms,
                "health_factor": _dec_str(health_factor, _Q6),
                "is_underwater": False,
                "actionable": False,
                "decision": "SKIP",
                "reason_code": "HEALTHY_NOT_LIQUIDATABLE",
                "repay_usd": "0.00",
                "seized_collateral_usd": "0.00",
                "gross_bonus_usd": "0.00",
                "flash_loan_fee_usd": "0.00",
                "swap_cost_usd": "0.00",
                "tx_cost_usd": _dec_str(gas_usd + tip_usd, _Q2),
                "net_ev_usd": "0.00",
                "win_probability": "0.0000",
                "risk_adjusted_ev_usd": "0.00",
                "is_meme_collateral": c.is_meme_collateral,
                "coupling_14_meme_cascade": False,
                "safety_note": spec.safety_note,
            }

        if c.override_close_factor is not None:
            close_factor = _strict_decimal(
                c.override_close_factor, "override_close_factor", allow_zero=False, max_val=_ONE
            )
        elif health_factor <= spec.bad_debt_hf_threshold:
            close_factor = spec.bad_debt_close_factor
        else:
            close_factor = spec.normal_close_factor

        bonus_frac = bonus_bps / _BPS
        max_repay_by_collateral = col_usd / (_ONE + bonus_frac)
        cap_usd = max_meme_repay if c.is_meme_collateral else max_repay
        repay_usd = min(debt_usd * close_factor, max_repay_by_collateral, cap_usd)
        gross_bonus_usd = repay_usd * bonus_frac
        seized_collateral_usd = repay_usd + gross_bonus_usd
        flash_loan_fee_usd = repay_usd * (spec.flash_loan_fee_bps / _BPS)
        swap_cost_usd = seized_collateral_usd * ((dex_fee_bps + impact_bps) / _BPS)
        tx_cost_usd = gas_usd + tip_usd
        net_ev_usd = gross_bonus_usd - flash_loan_fee_usd - swap_cost_usd - tx_cost_usd

        win_prob = compute_landing_win_probability(c.our_latency_ms, c.competitor_median_latency_ms)
        failed_tx_cost = _ZERO if spec.revert_protected_bundle else gas_usd
        risk_adjusted_ev_usd = (net_ev_usd * win_prob) - (failed_tx_cost * (_ONE - win_prob))

        if c.o4_attack_flagged:
            decision = "VETO_O4_ATTACK"
            reason_code = "O4_MANIPULATION_VETO"
            actionable = False
        elif spec.protocol == "drift" and conf.quarantine_drift_micro_live:
            decision = "SHADOW_ONLY_QUARANTINED"
            reason_code = "DRIFT_QUARANTINE_SHADOW_ONLY"
            actionable = False
        elif net_ev_usd < min_net:
            decision = "SKIP"
            reason_code = "NET_EV_BELOW_THRESHOLD"
            actionable = False
        elif risk_adjusted_ev_usd < min_ra:
            decision = "SKIP"
            reason_code = "RISK_ADJUSTED_EV_BELOW_THRESHOLD"
            actionable = False
        else:
            decision = "SHADOW_EXECUTE_FLASH_LIQ"
            reason_code = "POSITIVE_FLASH_LIQ_EV"
            actionable = True

        return {
            "candidate_id": c.candidate_id,
            "protocol": spec.protocol,
            "chain": spec.chain,
            "borrower_tag": c.borrower_tag,
            "collateral_asset": c.collateral_asset,
            "debt_asset": c.debt_asset,
            "observed_ts_ms": obs_ts,
            "age_ms": age_ms,
            "health_factor": _dec_str(health_factor, _Q6),
            "is_underwater": True,
            "close_factor": _dec_str(close_factor, _Q4),
            "bonus_bps": _dec_str(bonus_bps, _Q2),
            "flash_loan_fee_bps": _dec_str(spec.flash_loan_fee_bps, _Q2),
            "repay_usd": _dec_str(repay_usd, _Q2),
            "seized_collateral_usd": _dec_str(seized_collateral_usd, _Q2),
            "gross_bonus_usd": _dec_str(gross_bonus_usd, _Q2),
            "flash_loan_fee_usd": _dec_str(flash_loan_fee_usd, _Q2),
            "swap_cost_usd": _dec_str(swap_cost_usd, _Q2),
            "tx_cost_usd": _dec_str(tx_cost_usd, _Q2),
            "net_ev_usd": _dec_str(net_ev_usd, _Q2),
            "win_probability": _dec_str(win_prob, _Q4),
            "risk_adjusted_ev_usd": _dec_str(risk_adjusted_ev_usd, _Q2),
            "our_latency_ms": c.our_latency_ms,
            "competitor_median_latency_ms": c.competitor_median_latency_ms,
            "revert_protected_bundle": spec.revert_protected_bundle,
            "is_meme_collateral": c.is_meme_collateral,
            "coupling_14_meme_cascade": bool(c.is_meme_collateral and actionable),
            "actionable": actionable,
            "decision": decision,
            "reason_code": reason_code,
            "safety_note": spec.safety_note,
        }


def evaluate_o1_liquidator_shadow_snapshot(
    candidates: Sequence[UnderwaterLoanCandidate | Mapping[str, Any]],
    now_ms: int,
    *,
    cfg: O1ShadowConfig | None = None,
    sanctions: Any = None,
) -> dict[str, Any]:
    """Evaluate a batch of Solana & EVM lending liquidation candidates into a sealed snapshot (`sanctions`: W62 A8 screen)."""
    now = _strict_int(now_ms, "now_ms", min_val=1)
    conf = cfg or O1ShadowConfig()
    scored = [score_liquidation_candidate(cand, now, conf, sanctions=sanctions) for cand in candidates]
    # Deterministic ranking: actionable first, then descending risk_adjusted_ev_usd, then candidate_id
    scored.sort(
        key=lambda row: (
            0 if row["actionable"] else 1,
            -_D(row["risk_adjusted_ev_usd"]),
            row["candidate_id"],
        )
    )

    by_chain: dict[str, dict[str, Any]] = {}
    by_protocol: dict[str, dict[str, Any]] = {}
    total_net_ev = _ZERO
    total_ra_ev = _ZERO
    total_repay = _ZERO
    actionable_count = 0
    meme_cascade_count = 0

    with localcontext(_CTX):
        for row in scored:
            ch = row["chain"]
            pr = row["protocol"]
            if ch not in by_chain:
                by_chain[ch] = {"candidates": 0, "actionable": 0, "total_risk_adjusted_ev_usd": _ZERO}
            if pr not in by_protocol:
                by_protocol[pr] = {"chain": ch, "candidates": 0, "actionable": 0, "total_risk_adjusted_ev_usd": _ZERO}
            by_chain[ch]["candidates"] += 1
            by_protocol[pr]["candidates"] += 1
            if row["actionable"]:
                actionable_count += 1
                ra = _D(row["risk_adjusted_ev_usd"])
                ne = _D(row["net_ev_usd"])
                rp = _D(row["repay_usd"])
                total_net_ev += ne
                total_ra_ev += ra
                total_repay += rp
                by_chain[ch]["actionable"] += 1
                by_chain[ch]["total_risk_adjusted_ev_usd"] += ra
                by_protocol[pr]["actionable"] += 1
                by_protocol[pr]["total_risk_adjusted_ev_usd"] += ra
                if row["coupling_14_meme_cascade"]:
                    meme_cascade_count += 1

    chain_summary = {
        k: {
            "candidates": v["candidates"],
            "actionable": v["actionable"],
            "total_risk_adjusted_ev_usd": _dec_str(v["total_risk_adjusted_ev_usd"], _Q2),
        }
        for k, v in sorted(by_chain.items())
    }
    proto_summary = {
        k: {
            "chain": v["chain"],
            "candidates": v["candidates"],
            "actionable": v["actionable"],
            "total_risk_adjusted_ev_usd": _dec_str(v["total_risk_adjusted_ev_usd"], _Q2),
        }
        for k, v in sorted(by_protocol.items())
    }

    report: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "now_ms": now,
        "supported_protocols": sorted(SUPPORTED_PROTOCOLS.keys()),
        "solana_protocols": sorted(SOLANA_PROTOCOLS),
        "evm_protocols": sorted(EVM_PROTOCOLS),
        "summary": {
            "total_candidates": len(scored),
            "actionable_count": actionable_count,
            "coupling_14_meme_cascade_count": meme_cascade_count,
            "total_actionable_repay_usd": _dec_str(total_repay, _Q2),
            "total_actionable_net_ev_usd": _dec_str(total_net_ev, _Q2),
            "total_actionable_risk_adjusted_ev_usd": _dec_str(total_ra_ev, _Q2),
        },
        "by_chain": chain_summary,
        "by_protocol": proto_summary,
        "opportunities": scored,
    }
    digest = _sha256_canonical(report)
    report["snapshot_sha256"] = digest
    report["content_sha256"] = digest
    return report


def verify_o1_liquidator_shadow_snapshot(report: Any) -> bool:
    """Verify O1 snapshot schema, shadow flags, zero-float canonicalization, and SHA-256 digests."""
    if not isinstance(report, Mapping):
        return False
    if report.get("schema") != SCHEMA:
        return False
    if (
        report.get("paper_shadow_only") is not True
        or report.get("live_order_capable") is not False
        or report.get("execution_mode") != EXECUTION_MODE
        or report.get("prohibits_price_pushing") is not True
    ):
        return False
    snap = report.get("snapshot_sha256")
    cont = report.get("content_sha256")
    if not isinstance(snap, str) or len(snap) != 64 or not isinstance(cont, str) or len(cont) != 64:
        return False
    try:
        expected = _sha256_canonical(report)
    except O1LiquidatorValidationError:
        return False
    return hmac.compare_digest(snap, expected) and hmac.compare_digest(cont, expected)


# ---------------------------------------------------------------------------
# Offline sample timeline & strict prefix_sha256 causality proof
# ---------------------------------------------------------------------------


def build_offline_o1_sample_timeline(base_ts_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Deterministic multi-step timeline covering all 8 Solana + EVM protocols."""
    protocols_cycle = ("kamino", "marginfi", "save", "drift", "aave", "morpho", "euler", "spark")
    frames: list[dict[str, Any]] = []
    for idx, proto in enumerate(protocols_cycle):
        ts = base_ts_ms + idx * 60_000
        is_sol = proto in SOLANA_PROTOCOLS
        is_meme = proto in ("kamino", "marginfi")
        cand = UnderwaterLoanCandidate(
            candidate_id=f"o1_{proto}_{idx:02d}",
            protocol=proto,
            borrower_tag=f"borrower_{proto}_{idx:02d}",
            collateral_asset="BONK" if is_meme else ("SOL" if is_sol else "WETH"),
            debt_asset="USDC",
            collateral_usd=_D("48000") + _D(idx * 2500),
            debt_usd=_D("42000") + _D(idx * 2000),
            liquidation_threshold=_D("0.82"),
            dex_fee_bps=_D("20") if is_sol else _D("15"),
            swap_price_impact_bps=_D("40") if is_meme else _D("25"),
            gas_fee_usd=_D("0.05") if is_sol else _D("6.50"),
            priority_or_jito_tip_usd=_D("3.00") if is_sol else _D("4.50"),
            our_latency_ms=65 if is_sol else 110,
            competitor_median_latency_ms=130 if is_sol else 170,
            observed_ts_ms=ts - 400,
            is_meme_collateral=is_meme,
        )
        frames.append({"now_ms": ts, "candidates": [cand]})
    return frames


def causal_o1_series(
    timeline: Sequence[Mapping[str, Any]],
    cfg: O1ShadowConfig | None = None,
) -> list[dict[str, Any]]:
    """Strictly causal O1 decision series: frame t reads ONLY frame t."""
    conf = cfg or O1ShadowConfig()
    return [
        evaluate_o1_liquidator_shadow_snapshot(frame["candidates"], frame["now_ms"], cfg=conf)
        for frame in timeline
    ]


def leaky_o1_series(
    timeline: Sequence[Mapping[str, Any]],
    cfg: O1ShadowConfig | None = None,
) -> list[dict[str, Any]]:
    """Deliberately leaky negative control: peeks at next frame's EV to alter current decision."""
    base = causal_o1_series(timeline, cfg=cfg)
    out: list[dict[str, Any]] = []
    for i, snap in enumerate(base):
        copy = dict(snap)
        if i + 1 < len(base):
            copy["leaked_next_ev_usd"] = base[i + 1]["summary"]["total_actionable_risk_adjusted_ev_usd"]
        else:
            copy["leaked_next_ev_usd"] = "0.00"
        out.append(copy)
    return out


def _prefix_sha256_o1(series: Sequence[Mapping[str, Any]], cut_idx: int) -> str:
    sliced = [
        {k: v for k, v in item.items() if k not in {"snapshot_sha256", "content_sha256"}}
        for item in series[: cut_idx + 1]
    ]
    raw = json.dumps(_canonicalize(sliced), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def prove_o1_causality(
    timeline: Sequence[Mapping[str, Any]] | None = None,
    *,
    cut_idx: int | None = None,
    seed: int = 20261202,
    series_fn: Callable[[Sequence[Mapping[str, Any]]], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Prove O1 prefix invariance under future shuffling + verify leaky negative control fails."""
    tl = list(build_offline_o1_sample_timeline() if timeline is None else timeline)
    if len(tl) < 4:
        raise O1LiquidatorValidationError("timeline requires at least 4 frames for causality proof")
    cut = (len(tl) // 2 - 1) if cut_idx is None else _strict_int(cut_idx, "cut_idx", min_val=0, max_val=len(tl) - 2)
    runner = causal_o1_series if series_fn is None else series_fn

    rng = random.Random(seed)
    mutated = list(tl[: cut + 1])
    suffix = list(tl[cut + 1 :])
    # Permute & perturb strictly after cut (preserving timestamps so frame validity holds)
    perm_idx = list(range(len(suffix)))
    rng.shuffle(perm_idx)
    if perm_idx == list(range(len(suffix))) and len(perm_idx) > 1:
        perm_idx = list(reversed(perm_idx))
    for k, src_pos in enumerate(perm_idx):
        orig_ts = suffix[k]["now_ms"]
        src_frame = suffix[src_pos]
        new_cands = []
        for raw_c in src_frame["candidates"]:
            c = _coerce_candidate(raw_c)
            new_cands.append(
                UnderwaterLoanCandidate(
                    candidate_id=f"{c.candidate_id}_mut{k}",
                    protocol=c.protocol,
                    borrower_tag=c.borrower_tag,
                    collateral_asset=c.collateral_asset,
                    debt_asset=c.debt_asset,
                    collateral_usd=c.collateral_usd + _D("3500"),
                    debt_usd=c.debt_usd + _D("3200"),
                    liquidation_threshold=c.liquidation_threshold,
                    liquidation_bonus_bps=c.liquidation_bonus_bps,
                    dex_fee_bps=c.dex_fee_bps,
                    swap_price_impact_bps=c.swap_price_impact_bps,
                    gas_fee_usd=c.gas_fee_usd,
                    priority_or_jito_tip_usd=c.priority_or_jito_tip_usd,
                    our_latency_ms=c.our_latency_ms,
                    competitor_median_latency_ms=c.competitor_median_latency_ms,
                    observed_ts_ms=orig_ts - 400,
                    is_meme_collateral=c.is_meme_collateral,
                    o4_attack_flagged=c.o4_attack_flagged,
                    override_close_factor=c.override_close_factor,
                )
            )
        mutated.append({"now_ms": orig_ts, "candidates": new_cands})

    orig_out = runner(tl)
    mut_out = runner(mutated)
    h_orig_prefix = _prefix_sha256_o1(orig_out, cut)
    h_mut_prefix = _prefix_sha256_o1(mut_out, cut)
    h_orig_full = _prefix_sha256_o1(orig_out, len(tl) - 1)
    h_mut_full = _prefix_sha256_o1(mut_out, len(tl) - 1)

    leaky_orig = leaky_o1_series(tl)
    leaky_mut = leaky_o1_series(mutated)
    leaky_caught = _prefix_sha256_o1(leaky_orig, cut) != _prefix_sha256_o1(leaky_mut, cut)

    prefix_equal = hmac.compare_digest(h_orig_prefix, h_mut_prefix)
    suffix_changed = not hmac.compare_digest(h_orig_full, h_mut_full)
    return {
        "schema": f"{SCHEMA}.causality_proof",
        "cut_idx": cut,
        "frames": len(tl),
        "prefix_sha256_original": h_orig_prefix,
        "prefix_sha256_mutated_future": h_mut_prefix,
        "prefix_equal": prefix_equal,
        "suffix_changed": suffix_changed,
        "leaky_control_caught": leaky_caught,
        "passed": bool(prefix_equal and suffix_changed and leaky_caught),
    }
