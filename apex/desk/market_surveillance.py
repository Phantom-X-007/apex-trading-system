"""Real-Time Exchange Market Surveillance, Abuse & Toxic-Sniping Detector.

Why this module exists:
- Implements APEX's institutional exchange surveillance suite designed for Intafaced Exchange
  and commercial white-label exchange / house market-making deployments:
  1. Engine 1 — Spoofing & Layering Detector (`detect_spoofing_and_layering`)
  2. Engine 2 — Wash-Trade & Self-Cross Directed-Graph Ring Detector (`detect_wash_trade_rings`)
  3. Engine 3 — Pre-Settlement / Funding-Print & Oracle-Push Detector (`detect_settlement_marking`)
  4. Engine 4 — Strictly Causal Toxic-Sniping & House-MM Adverse-Selection Fingerprinting
     (`score_account_toxicity_causal`, scoped to fills against APEX's own house-MM accounts), and the three-plane-safe
     house-MM toxicity input (`score_own_fill_toxicity`, W62 A10b): markouts of APEX's OWN fills plus public-tape VPIN
     (`compute_public_tape_vpin`). APEX never reads individual Intafaced customer orders; the IntafacedHouseMM toxicity
     gate takes its `toxic_score` from the own-fill / public-tape score.
  5. Unified compliance & `IntafacedHouseMM` advisory report (`run_exchange_surveillance_report`)
- Pure Python stdlib + NumPy only: zero network I/O, zero disk I/O, zero wall-clock reads,
  zero signing/keys, strictly offline, deterministic, `advisory_only=True`, and JSON-safe
  (`json.dumps(..., allow_nan=False)`).
- Formal specification: `docs/pending/MARKET_SURVEILLANCE_SPEC.md`.
"""
from __future__ import annotations

import bisect
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import math
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

import numpy as np


# ------------------------------------------------------------------------------------------------ constants & enums
SCHEMA_VERSION = "1.0.0"

VALID_SIDES = ("buy", "sell")
VALID_ORDER_ACTIONS = ("NEW", "CANCEL", "MODIFY", "FILL", "PARTIAL_FILL")
_ACTION_SORT_RANK = {
    "NEW": 0,
    "MODIFY": 1,
    "PARTIAL_FILL": 2,
    "FILL": 3,
    "CANCEL": 4,
}


class SeverityTier(str, Enum):
    INFO = "INFO"
    WATCH = "WATCH"
    ALERT = "ALERT"
    CRITICAL_REVIEW = "CRITICAL_REVIEW"


_SEVERITY_RANK = {
    SeverityTier.INFO: 0,
    SeverityTier.WATCH: 1,
    SeverityTier.ALERT: 2,
    SeverityTier.CRITICAL_REVIEW: 3,
}


class ToxicityClassification(str, Enum):
    BENIGN_RETAIL = "BENIGN_RETAIL"
    NEUTRAL_FLOW = "NEUTRAL_FLOW"
    SHARP_INFORMED = "SHARP_INFORMED"
    TOXIC_LATENCY_SNIPER = "TOXIC_LATENCY_SNIPER"


# ------------------------------------------------------------------------------------------------ validation & JSON helpers
def _is_int_strict(x: Any) -> bool:
    return isinstance(x, (int, np.integer)) and not isinstance(x, bool)


def _is_finite(x: Any) -> bool:
    return isinstance(x, (int, float, np.integer, np.floating)) and not isinstance(x, bool) and math.isfinite(float(x))


def _is_finite_pos(x: Any) -> bool:
    return _is_finite(x) and float(x) > 0.0


def _is_finite_nonneg(x: Any) -> bool:
    return _is_finite(x) and float(x) >= 0.0


def _clip(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    if not math.isfinite(x):
        return lo
    return max(lo, min(hi, float(x)))


def _json_float(x: Optional[float], ndigits: Optional[int] = None) -> Optional[float]:
    if x is None:
        return None
    v = float(x)
    if not math.isfinite(v):
        return None
    if v == 0.0:
        v = 0.0  # normalize -0.0 -> 0.0
    return round(v, ndigits) if ndigits is not None else v


def _sanitize_json(value: Any) -> Any:
    """Recursively normalize structures into strictly JSON-safe primitives (`allow_nan=False`)."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        v = float(value)
        if not math.isfinite(v):
            raise ValueError(f"Non-finite float encountered during JSON serialization: {value!r}")
        return 0.0 if v == 0.0 else v
    if isinstance(value, Mapping):
        return {str(k): _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(v) for v in value]
    raise TypeError(f"Unsupported type in JSON-safe payload: {type(value).__name__}")


def _severity_from_score(score: float) -> SeverityTier:
    s = float(score)
    if s >= 80.0:
        return SeverityTier.CRITICAL_REVIEW
    if s >= 60.0:
        return SeverityTier.ALERT
    if s >= 35.0:
        return SeverityTier.WATCH
    return SeverityTier.INFO


def _deterministic_alert_id(engine: str, key_parts: Sequence[Any]) -> str:
    payload = "|".join([str(engine)] + [str(p) for p in key_parts])
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"surv-{engine.lower()}-{digest}"


# ------------------------------------------------------------------------------------------------ core dataclasses
@dataclass(frozen=True)
class OrderEvent:
    """Immutable validated exchange order-lifecycle event."""

    event_id: str
    order_id: str
    account_id: str
    symbol: str
    side: str
    action: str
    price: float
    qty: float
    ts_ms: int
    best_bid: Optional[float] = None
    best_ask: Optional[float] = None
    mid_px: Optional[float] = None
    remaining_qty: Optional[float] = None
    post_only: bool = True
    recv_ms: Optional[int] = None

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, str) or not self.event_id.strip():
            raise ValueError(f"event_id must be a non-empty string, got {self.event_id!r}")
        if not isinstance(self.order_id, str) or not self.order_id.strip():
            raise ValueError(f"order_id must be a non-empty string, got {self.order_id!r}")
        if not isinstance(self.account_id, str) or not self.account_id.strip():
            raise ValueError(f"account_id must be a non-empty string, got {self.account_id!r}")
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError(f"symbol must be a non-empty string, got {self.symbol!r}")
        if self.side not in VALID_SIDES:
            raise ValueError(f"side must be in {VALID_SIDES}, got {self.side!r}")
        if self.action not in VALID_ORDER_ACTIONS:
            raise ValueError(f"action must be in {VALID_ORDER_ACTIONS}, got {self.action!r}")
        if not _is_finite_pos(self.price):
            raise ValueError(f"price must be finite > 0, got {self.price!r}")
        if not _is_finite_pos(self.qty):
            raise ValueError(f"qty must be finite > 0, got {self.qty!r}")
        if not _is_int_strict(self.ts_ms) or int(self.ts_ms) < 0:
            raise ValueError(f"ts_ms must be int >= 0, got {self.ts_ms!r}")
        if self.best_bid is not None and not _is_finite_pos(self.best_bid):
            raise ValueError(f"best_bid must be finite > 0 when provided, got {self.best_bid!r}")
        if self.best_ask is not None and not _is_finite_pos(self.best_ask):
            raise ValueError(f"best_ask must be finite > 0 when provided, got {self.best_ask!r}")
        if self.best_bid is not None and self.best_ask is not None and float(self.best_bid) >= float(self.best_ask):
            raise ValueError(f"best_bid ({self.best_bid}) must be < best_ask ({self.best_ask})")
        if self.mid_px is not None and not _is_finite_pos(self.mid_px):
            raise ValueError(f"mid_px must be finite > 0 when provided, got {self.mid_px!r}")
        if self.remaining_qty is not None and not _is_finite_nonneg(self.remaining_qty):
            raise ValueError(f"remaining_qty must be finite >= 0 when provided, got {self.remaining_qty!r}")
        if not isinstance(self.post_only, bool):
            raise TypeError(f"post_only must be bool, got {type(self.post_only).__name__}")
        if self.recv_ms is not None:
            if not _is_int_strict(self.recv_ms) or int(self.recv_ms) < int(self.ts_ms):
                raise ValueError(f"recv_ms ({self.recv_ms!r}) must be int >= ts_ms ({self.ts_ms!r})")

    @property
    def notional_usd(self) -> float:
        return float(self.price) * float(self.qty)

    @property
    def effective_ts_ms(self) -> int:
        return int(self.ts_ms) if self.recv_ms is None else max(int(self.ts_ms), int(self.recv_ms))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "order_id": self.order_id,
            "account_id": self.account_id,
            "symbol": self.symbol,
            "side": self.side,
            "action": self.action,
            "price": _json_float(self.price),
            "qty": _json_float(self.qty),
            "notional_usd": _json_float(self.notional_usd, 4),
            "ts_ms": int(self.ts_ms),
            "best_bid": _json_float(self.best_bid),
            "best_ask": _json_float(self.best_ask),
            "mid_px": _json_float(self.mid_px),
            "remaining_qty": _json_float(self.remaining_qty),
            "post_only": bool(self.post_only),
            "recv_ms": None if self.recv_ms is None else int(self.recv_ms),
        }


@dataclass(frozen=True)
class TradeEvent:
    """Immutable validated exchange matched trade event."""

    trade_id: str
    symbol: str
    price: float
    qty: float
    ts_ms: int
    buyer_account_id: str
    seller_account_id: str
    aggressor_side: str
    buyer_order_id: Optional[str] = None
    seller_order_id: Optional[str] = None
    mid_px: Optional[float] = None
    best_bid: Optional[float] = None
    best_ask: Optional[float] = None
    recv_ms: Optional[int] = None

    def __post_init__(self) -> None:
        if not isinstance(self.trade_id, str) or not self.trade_id.strip():
            raise ValueError(f"trade_id must be a non-empty string, got {self.trade_id!r}")
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError(f"symbol must be a non-empty string, got {self.symbol!r}")
        if not _is_finite_pos(self.price):
            raise ValueError(f"price must be finite > 0, got {self.price!r}")
        if not _is_finite_pos(self.qty):
            raise ValueError(f"qty must be finite > 0, got {self.qty!r}")
        if not _is_int_strict(self.ts_ms) or int(self.ts_ms) < 0:
            raise ValueError(f"ts_ms must be int >= 0, got {self.ts_ms!r}")
        if not isinstance(self.buyer_account_id, str) or not self.buyer_account_id.strip():
            raise ValueError(f"buyer_account_id must be a non-empty string, got {self.buyer_account_id!r}")
        if not isinstance(self.seller_account_id, str) or not self.seller_account_id.strip():
            raise ValueError(f"seller_account_id must be a non-empty string, got {self.seller_account_id!r}")
        if self.aggressor_side not in VALID_SIDES:
            raise ValueError(f"aggressor_side must be in {VALID_SIDES}, got {self.aggressor_side!r}")
        if self.mid_px is not None and not _is_finite_pos(self.mid_px):
            raise ValueError(f"mid_px must be finite > 0 when provided, got {self.mid_px!r}")
        if self.best_bid is not None and not _is_finite_pos(self.best_bid):
            raise ValueError(f"best_bid must be finite > 0 when provided, got {self.best_bid!r}")
        if self.best_ask is not None and not _is_finite_pos(self.best_ask):
            raise ValueError(f"best_ask must be finite > 0 when provided, got {self.best_ask!r}")
        if self.best_bid is not None and self.best_ask is not None and float(self.best_bid) >= float(self.best_ask):
            raise ValueError(f"best_bid ({self.best_bid}) must be < best_ask ({self.best_ask})")
        if self.recv_ms is not None:
            if not _is_int_strict(self.recv_ms) or int(self.recv_ms) < int(self.ts_ms):
                raise ValueError(f"recv_ms ({self.recv_ms!r}) must be int >= ts_ms ({self.ts_ms!r})")

    @property
    def notional_usd(self) -> float:
        return float(self.price) * float(self.qty)

    @property
    def aggressor_account_id(self) -> str:
        return self.buyer_account_id if self.aggressor_side == "buy" else self.seller_account_id

    @property
    def passive_account_id(self) -> str:
        return self.seller_account_id if self.aggressor_side == "buy" else self.buyer_account_id

    @property
    def is_self_trade(self) -> bool:
        return self.buyer_account_id == self.seller_account_id

    @property
    def effective_ts_ms(self) -> int:
        return int(self.ts_ms) if self.recv_ms is None else max(int(self.ts_ms), int(self.recv_ms))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trade_id": self.trade_id,
            "symbol": self.symbol,
            "price": _json_float(self.price),
            "qty": _json_float(self.qty),
            "notional_usd": _json_float(self.notional_usd, 4),
            "ts_ms": int(self.ts_ms),
            "buyer_account_id": self.buyer_account_id,
            "seller_account_id": self.seller_account_id,
            "aggressor_side": self.aggressor_side,
            "buyer_order_id": self.buyer_order_id,
            "seller_order_id": self.seller_order_id,
            "mid_px": _json_float(self.mid_px),
            "best_bid": _json_float(self.best_bid),
            "best_ask": _json_float(self.best_ask),
            "recv_ms": None if self.recv_ms is None else int(self.recv_ms),
        }


@dataclass(frozen=True)
class SurveillanceAlert:
    """Immutable validated compliance & market-integrity alert (strictly `advisory_only=True`)."""

    alert_id: str
    engine: str
    alert_type: str
    severity: SeverityTier
    score: float
    symbol: str
    accounts: Tuple[str, ...]
    window_start_ms: int
    window_end_ms: int
    summary: str
    evidence: Mapping[str, Any] = field(default_factory=dict)
    recommended_actions: Tuple[str, ...] = ()
    advisory_only: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.alert_id, str) or not self.alert_id.strip():
            raise ValueError(f"alert_id must be a non-empty string, got {self.alert_id!r}")
        if not isinstance(self.engine, str) or not self.engine.strip():
            raise ValueError(f"engine must be a non-empty string, got {self.engine!r}")
        if not isinstance(self.alert_type, str) or not self.alert_type.strip():
            raise ValueError(f"alert_type must be a non-empty string, got {self.alert_type!r}")
        if not isinstance(self.severity, SeverityTier):
            raise TypeError(f"severity must be SeverityTier, got {type(self.severity).__name__}")
        if not _is_finite(self.score) or not (0.0 <= float(self.score) <= 100.0):
            raise ValueError(f"score must be finite in [0, 100], got {self.score!r}")
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError(f"symbol must be a non-empty string, got {self.symbol!r}")
        if not isinstance(self.accounts, tuple) or any(not isinstance(a, str) or not a.strip() for a in self.accounts):
            raise ValueError(f"accounts must be a tuple of non-empty strings, got {self.accounts!r}")
        if not _is_int_strict(self.window_start_ms) or int(self.window_start_ms) < 0:
            raise ValueError(f"window_start_ms must be int >= 0, got {self.window_start_ms!r}")
        if not _is_int_strict(self.window_end_ms) or int(self.window_end_ms) < int(self.window_start_ms):
            raise ValueError(
                f"window_end_ms ({self.window_end_ms!r}) must be int >= window_start_ms ({self.window_start_ms!r})"
            )
        if not isinstance(self.summary, str) or not self.summary.strip():
            raise ValueError("summary must be a non-empty string")
        if not isinstance(self.evidence, Mapping):
            raise TypeError(f"evidence must be a Mapping, got {type(self.evidence).__name__}")
        # Validate evidence is strictly JSON-safe (finite floats only)
        _sanitize_json(self.evidence)
        if not isinstance(self.recommended_actions, tuple) or any(
            not isinstance(r, str) for r in self.recommended_actions
        ):
            raise ValueError("recommended_actions must be a tuple of strings")
        if self.advisory_only is not True:
            raise ValueError("SurveillanceAlert must always enforce advisory_only=True")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "alert_id": self.alert_id,
            "engine": self.engine,
            "alert_type": self.alert_type,
            "severity": self.severity.value,
            "score": _json_float(self.score, 4),
            "symbol": self.symbol,
            "accounts": list(self.accounts),
            "window_start_ms": int(self.window_start_ms),
            "window_end_ms": int(self.window_end_ms),
            "summary": self.summary,
            "evidence": _sanitize_json(self.evidence),
            "recommended_actions": list(self.recommended_actions),
            "advisory_only": True,
        }


@dataclass(frozen=True)
class AccountToxicityProfile:
    """Immutable strictly-causal counterparty toxicity & house-MM advisory profile (`advisory_only=True`)."""

    account_id: str
    symbol: str
    as_of_ms: int
    classification: ToxicityClassification
    toxicity_score: float
    evaluated_fill_count: int
    total_prior_fill_count: int
    evaluated_notional_usd: float
    primary_horizon_ms: int
    primary_markout_bp: float
    primary_execution_edge_bp: float
    markout_by_horizon_bp: Mapping[int, Optional[float]]
    evaluated_fills_by_horizon: Mapping[int, int]
    markout_t_stat: float
    positive_markout_hit_rate: float
    adverse_selection_usd: float
    advisory_spread_widen_mult: float
    advisory_spread_add_bp: float
    advisory_fee_tier: str
    advisory_taker_fee_delta_bp: float
    advisory_mm_guidance: str
    advisory_only: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.account_id, str) or not self.account_id.strip():
            raise ValueError(f"account_id must be a non-empty string, got {self.account_id!r}")
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError(f"symbol must be a non-empty string, got {self.symbol!r}")
        if not _is_int_strict(self.as_of_ms) or int(self.as_of_ms) < 0:
            raise ValueError(f"as_of_ms must be int >= 0, got {self.as_of_ms!r}")
        if not isinstance(self.classification, ToxicityClassification):
            raise TypeError(f"classification must be ToxicityClassification, got {type(self.classification).__name__}")
        if not _is_finite(self.toxicity_score) or not (0.0 <= float(self.toxicity_score) <= 100.0):
            raise ValueError(f"toxicity_score must be finite in [0, 100], got {self.toxicity_score!r}")
        if not _is_int_strict(self.evaluated_fill_count) or int(self.evaluated_fill_count) < 0:
            raise ValueError(f"evaluated_fill_count must be int >= 0, got {self.evaluated_fill_count!r}")
        if not _is_int_strict(self.total_prior_fill_count) or int(self.total_prior_fill_count) < int(
            self.evaluated_fill_count
        ):
            raise ValueError("total_prior_fill_count must be int >= evaluated_fill_count")
        if not _is_finite_nonneg(self.evaluated_notional_usd):
            raise ValueError(f"evaluated_notional_usd must be finite >= 0, got {self.evaluated_notional_usd!r}")
        if not _is_int_strict(self.primary_horizon_ms) or int(self.primary_horizon_ms) <= 0:
            raise ValueError(f"primary_horizon_ms must be int > 0, got {self.primary_horizon_ms!r}")
        if not _is_finite(self.primary_markout_bp):
            raise ValueError(f"primary_markout_bp must be finite, got {self.primary_markout_bp!r}")
        if not _is_finite(self.primary_execution_edge_bp):
            raise ValueError(f"primary_execution_edge_bp must be finite, got {self.primary_execution_edge_bp!r}")
        if not isinstance(self.markout_by_horizon_bp, Mapping):
            raise TypeError("markout_by_horizon_bp must be a Mapping")
        for hk, hv in self.markout_by_horizon_bp.items():
            if not _is_int_strict(hk) or int(hk) <= 0:
                raise ValueError(f"horizon key must be int > 0, got {hk!r}")
            if hv is not None and not _is_finite(hv):
                raise ValueError(f"markout for horizon {hk} must be None or finite, got {hv!r}")
        if not isinstance(self.evaluated_fills_by_horizon, Mapping):
            raise TypeError("evaluated_fills_by_horizon must be a Mapping")
        for hk, cnt in self.evaluated_fills_by_horizon.items():
            if not _is_int_strict(hk) or int(hk) <= 0 or not _is_int_strict(cnt) or int(cnt) < 0:
                raise ValueError(f"invalid evaluated_fills_by_horizon entry ({hk!r}: {cnt!r})")
        if not _is_finite(self.markout_t_stat):
            raise ValueError(f"markout_t_stat must be finite, got {self.markout_t_stat!r}")
        if not _is_finite(self.positive_markout_hit_rate) or not (0.0 <= float(self.positive_markout_hit_rate) <= 1.0):
            raise ValueError(
                f"positive_markout_hit_rate must be finite in [0, 1], got {self.positive_markout_hit_rate!r}"
            )
        if not _is_finite(self.adverse_selection_usd):
            raise ValueError(f"adverse_selection_usd must be finite, got {self.adverse_selection_usd!r}")
        if not _is_finite(self.advisory_spread_widen_mult) or float(self.advisory_spread_widen_mult) < 1.0:
            raise ValueError(
                f"advisory_spread_widen_mult must be finite >= 1.0, got {self.advisory_spread_widen_mult!r}"
            )
        if not _is_finite_nonneg(self.advisory_spread_add_bp):
            raise ValueError(f"advisory_spread_add_bp must be finite >= 0, got {self.advisory_spread_add_bp!r}")
        if not isinstance(self.advisory_fee_tier, str) or not self.advisory_fee_tier.strip():
            raise ValueError("advisory_fee_tier must be a non-empty string")
        if not _is_finite(self.advisory_taker_fee_delta_bp):
            raise ValueError(f"advisory_taker_fee_delta_bp must be finite, got {self.advisory_taker_fee_delta_bp!r}")
        if not isinstance(self.advisory_mm_guidance, str) or not self.advisory_mm_guidance.strip():
            raise ValueError("advisory_mm_guidance must be a non-empty string")
        if self.advisory_only is not True:
            raise ValueError("AccountToxicityProfile must always enforce advisory_only=True")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "account_id": self.account_id,
            "symbol": self.symbol,
            "as_of_ms": int(self.as_of_ms),
            "classification": self.classification.value,
            "toxicity_score": _json_float(self.toxicity_score, 4),
            "evaluated_fill_count": int(self.evaluated_fill_count),
            "total_prior_fill_count": int(self.total_prior_fill_count),
            "evaluated_notional_usd": _json_float(self.evaluated_notional_usd, 4),
            "primary_horizon_ms": int(self.primary_horizon_ms),
            "primary_markout_bp": _json_float(self.primary_markout_bp, 4),
            "primary_execution_edge_bp": _json_float(self.primary_execution_edge_bp, 4),
            "markout_by_horizon_bp": {
                str(int(k)): _json_float(v, 4) for k, v in sorted(self.markout_by_horizon_bp.items())
            },
            "evaluated_fills_by_horizon": {
                str(int(k)): int(v) for k, v in sorted(self.evaluated_fills_by_horizon.items())
            },
            "markout_t_stat": _json_float(self.markout_t_stat, 4),
            "positive_markout_hit_rate": _json_float(self.positive_markout_hit_rate, 4),
            "adverse_selection_usd": _json_float(self.adverse_selection_usd, 4),
            "advisory_spread_widen_mult": _json_float(self.advisory_spread_widen_mult, 4),
            "advisory_spread_add_bp": _json_float(self.advisory_spread_add_bp, 4),
            "advisory_fee_tier": self.advisory_fee_tier,
            "advisory_taker_fee_delta_bp": _json_float(self.advisory_taker_fee_delta_bp, 4),
            "advisory_mm_guidance": self.advisory_mm_guidance,
            "advisory_only": True,
        }


# ------------------------------------------------------------------------------------------------ engine configs
@dataclass(frozen=True)
class SpoofingConfig:
    near_touch_bp: float = 25.0
    max_median_lifetime_ms: float = 500.0
    pre_trade_cancel_window_ms: int = 500
    post_trade_cancel_window_ms: int = 1_000
    min_orders: int = 5
    min_alert_score: float = 35.0

    def __post_init__(self) -> None:
        if not _is_finite_pos(self.near_touch_bp):
            raise ValueError(f"near_touch_bp must be finite > 0, got {self.near_touch_bp!r}")
        if not _is_finite_pos(self.max_median_lifetime_ms):
            raise ValueError(f"max_median_lifetime_ms must be finite > 0, got {self.max_median_lifetime_ms!r}")
        if not _is_int_strict(self.pre_trade_cancel_window_ms) or int(self.pre_trade_cancel_window_ms) < 0:
            raise ValueError("pre_trade_cancel_window_ms must be int >= 0")
        if not _is_int_strict(self.post_trade_cancel_window_ms) or int(self.post_trade_cancel_window_ms) < 0:
            raise ValueError("post_trade_cancel_window_ms must be int >= 0")
        if not _is_int_strict(self.min_orders) or int(self.min_orders) < 1:
            raise ValueError("min_orders must be int >= 1")
        if not _is_finite(self.min_alert_score) or not (0.0 <= float(self.min_alert_score) <= 100.0):
            raise ValueError("min_alert_score must be in [0, 100]")


@dataclass(frozen=True)
class WashTradeConfig:
    max_cycle_len: int = 4
    window_ms: int = 10_000
    price_tolerance_bp: float = 25.0
    min_wash_volume_fraction: float = 0.25
    min_zero_net_ratio: float = 0.70
    min_ping_pong_cycles: int = 2
    min_alert_score: float = 35.0

    def __post_init__(self) -> None:
        if not _is_int_strict(self.max_cycle_len) or not (1 <= int(self.max_cycle_len) <= 8):
            raise ValueError(f"max_cycle_len must be int in [1, 8], got {self.max_cycle_len!r}")
        if not _is_int_strict(self.window_ms) or int(self.window_ms) < 0:
            raise ValueError(f"window_ms must be int >= 0, got {self.window_ms!r}")
        if not _is_finite_nonneg(self.price_tolerance_bp):
            raise ValueError(f"price_tolerance_bp must be finite >= 0, got {self.price_tolerance_bp!r}")
        if not _is_finite(self.min_wash_volume_fraction) or not (0.0 <= float(self.min_wash_volume_fraction) <= 1.0):
            raise ValueError("min_wash_volume_fraction must be in [0, 1]")
        if not _is_finite(self.min_zero_net_ratio) or not (0.0 <= float(self.min_zero_net_ratio) <= 1.0):
            raise ValueError("min_zero_net_ratio must be in [0, 1]")
        if not _is_int_strict(self.min_ping_pong_cycles) or int(self.min_ping_pong_cycles) < 1:
            raise ValueError("min_ping_pong_cycles must be int >= 1")
        if not _is_finite(self.min_alert_score) or not (0.0 <= float(self.min_alert_score) <= 100.0):
            raise ValueError("min_alert_score must be in [0, 100]")


@dataclass(frozen=True)
class SettlementMarkingConfig:
    pre_window_s: float = 30.0
    post_window_s: float = 60.0
    baseline_window_s: float = 1_800.0
    flow_zscore_threshold: float = 3.0
    min_push_bp: float = 10.0
    min_reversion_ratio: float = 0.40
    min_baseline_buckets: int = 5
    min_alert_score: float = 35.0

    def __post_init__(self) -> None:
        if not _is_finite_pos(self.pre_window_s):
            raise ValueError("pre_window_s must be finite > 0")
        if not _is_finite_pos(self.post_window_s):
            raise ValueError("post_window_s must be finite > 0")
        if not _is_finite_pos(self.baseline_window_s) or float(self.baseline_window_s) < float(self.pre_window_s):
            raise ValueError("baseline_window_s must be finite >= pre_window_s")
        if not _is_finite_pos(self.flow_zscore_threshold):
            raise ValueError("flow_zscore_threshold must be finite > 0")
        if not _is_finite_pos(self.min_push_bp):
            raise ValueError("min_push_bp must be finite > 0")
        if not _is_finite(self.min_reversion_ratio) or not (0.0 <= float(self.min_reversion_ratio) <= 1.0):
            raise ValueError("min_reversion_ratio must be in [0, 1]")
        if not _is_int_strict(self.min_baseline_buckets) or int(self.min_baseline_buckets) < 2:
            raise ValueError("min_baseline_buckets must be int >= 2")
        if not _is_finite(self.min_alert_score) or not (0.0 <= float(self.min_alert_score) <= 100.0):
            raise ValueError("min_alert_score must be in [0, 100]")


@dataclass(frozen=True)
class ToxicityScoringConfig:
    horizon_ms: int = 5_000
    horizons_ms: Tuple[int, ...] = (1_000, 5_000, 30_000)
    passive_only: bool = True
    min_fills_for_classification: int = 5
    sniper_markout_bp: float = 10.0
    sharp_markout_bp: float = 5.0
    neutral_markout_bp: float = 2.0
    sniper_min_t_stat: float = 2.0

    def __post_init__(self) -> None:
        if not _is_int_strict(self.horizon_ms) or int(self.horizon_ms) <= 0:
            raise ValueError("horizon_ms must be int > 0")
        if not self.horizons_ms or any(not _is_int_strict(h) or int(h) <= 0 for h in self.horizons_ms):
            raise ValueError("horizons_ms must be a non-empty tuple of ints > 0")
        if not isinstance(self.passive_only, bool):
            raise TypeError("passive_only must be bool")
        if not _is_int_strict(self.min_fills_for_classification) or int(self.min_fills_for_classification) < 1:
            raise ValueError("min_fills_for_classification must be int >= 1")
        if not (
            _is_finite_nonneg(self.neutral_markout_bp)
            and _is_finite_pos(self.sharp_markout_bp)
            and _is_finite_pos(self.sniper_markout_bp)
            and float(self.neutral_markout_bp) < float(self.sharp_markout_bp) < float(self.sniper_markout_bp)
        ):
            raise ValueError("Require 0 <= neutral_markout_bp < sharp_markout_bp < sniper_markout_bp")
        if not _is_finite_nonneg(self.sniper_min_t_stat):
            raise ValueError("sniper_min_t_stat must be finite >= 0")


# ------------------------------------------------------------------------------------------------ series helpers
PriceSeriesInput = Union[
    Sequence[Tuple[int, float]],
    Sequence[Mapping[str, Any]],
    Mapping[str, Sequence[Any]],
]


def _extract_ts_px_pairs(raw_series: Sequence[Any]) -> Tuple[np.ndarray, np.ndarray]:
    """Normalize a sequence of (ts_ms, px) tuples or dicts into sorted (ts_arr, px_arr)."""
    pairs: List[Tuple[int, float]] = []
    for item in raw_series:
        if isinstance(item, Mapping):
            ts = item.get("ts_ms", item.get("timestamp_ms"))
            px = item.get("mark_px", item.get("mid_px", item.get("price", item.get("px"))))
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            ts, px = item[0], item[1]
        else:
            raise TypeError(f"Price series point must be (ts_ms, price) or dict, got {type(item).__name__}")
        if not _is_int_strict(ts) or int(ts) < 0:
            raise ValueError(f"Price series ts_ms must be int >= 0, got {ts!r}")
        if not _is_finite_pos(px):
            raise ValueError(f"Price series value must be finite > 0, got {px!r}")
        pairs.append((int(ts), float(px)))

    if not pairs:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)

    # Stable deterministic sort; if duplicate ts_ms appear, keep the last in input order
    pairs.sort(key=lambda p: p[0])
    dedup_ts: List[int] = []
    dedup_px: List[float] = []
    for ts, px in pairs:
        if dedup_ts and dedup_ts[-1] == ts:
            dedup_px[-1] = px
        else:
            dedup_ts.append(ts)
            dedup_px.append(px)

    return np.asarray(dedup_ts, dtype=np.int64), np.asarray(dedup_px, dtype=np.float64)


def _normalize_price_series_by_symbol(
    series: Optional[PriceSeriesInput],
    known_symbols: Iterable[str],
    *,
    as_of_ms: Optional[int] = None,
) -> Dict[str, Tuple[np.ndarray, np.ndarray]]:
    """Normalize single-symbol or multi-symbol price series, optionally enforcing ts_ms <= as_of_ms."""
    if series is None:
        return {}

    sym_list = sorted({str(s) for s in known_symbols if str(s).strip()})

    raw_map: Dict[str, Sequence[Any]] = {}
    if isinstance(series, Mapping):
        for sym, seq in series.items():
            raw_map[str(sym)] = seq
    else:
        if len(sym_list) == 0:
            return {}
        if len(sym_list) > 1:
            raise ValueError(
                f"Flat price series passed for multi-symbol trades {sym_list}; pass a mapping {{symbol: [(ts_ms, px), ...]}}"
            )
        raw_map[sym_list[0]] = series

    out: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
    for sym, seq in sorted(raw_map.items()):
        ts_arr, px_arr = _extract_ts_px_pairs(seq)
        if as_of_ms is not None and ts_arr.size > 0:
            cut = int(np.searchsorted(ts_arr, int(as_of_ms), side="right"))
            ts_arr = ts_arr[:cut]
            px_arr = px_arr[:cut]
        out[sym] = (ts_arr, px_arr)
    return out


def _lookup_price_at_or_before(ts_arr: np.ndarray, px_arr: np.ndarray, target_ts_ms: int) -> Optional[float]:
    if ts_arr.size == 0:
        return None
    idx = int(np.searchsorted(ts_arr, int(target_ts_ms), side="right")) - 1
    if idx < 0:
        return None
    return float(px_arr[idx])


# ------------------------------------------------------------------------------------------------ Engine 1: Spoofing & Layering
@dataclass
class _OrderLifecycle:
    order_id: str
    account_id: str
    symbol: str
    side: str
    open_ts_ms: int
    end_ts_ms: Optional[int]
    price: float
    qty: float
    best_bid: Optional[float]
    best_ask: Optional[float]
    mid_px: Optional[float]
    cancelled: bool = False
    cancel_ts_ms: Optional[int] = None
    filled_qty: float = 0.0
    filled_notional_usd: float = 0.0
    had_order_fill_event: bool = False


def _order_distance_to_touch_bp(
    order: _OrderLifecycle,
    symbol_trade_ts: Sequence[int],
    symbol_trade_px: Sequence[float],
    fallback_px: float,
) -> float:
    px = float(order.price)
    if order.side == "buy" and order.best_bid is not None and order.best_bid > 0.0:
        return max(0.0, (float(order.best_bid) - px) / float(order.best_bid) * 1e4)
    if order.side == "sell" and order.best_ask is not None and order.best_ask > 0.0:
        return max(0.0, (px - float(order.best_ask)) / float(order.best_ask) * 1e4)
    if order.mid_px is not None and order.mid_px > 0.0:
        return abs(px - float(order.mid_px)) / float(order.mid_px) * 1e4
    if order.best_bid is not None and order.best_ask is not None:
        m = 0.5 * (float(order.best_bid) + float(order.best_ask))
        return abs(px - m) / m * 1e4
    if symbol_trade_ts:
        idx = bisect.bisect_right(symbol_trade_ts, order.open_ts_ms) - 1
        ref = symbol_trade_px[idx] if idx >= 0 else symbol_trade_px[0]
        if ref > 0.0:
            return abs(px - ref) / ref * 1e4
    return abs(px - fallback_px) / max(fallback_px, 1e-12) * 1e4


def _max_concurrent_distinct_levels(
    orders: Sequence[_OrderLifecycle],
    default_end_ts_ms: int,
) -> Tuple[int, float]:
    """Exact sweep-line peak simultaneous resting price levels and resting notional on one side."""
    if not orders:
        return 0, 0.0

    # Event tuple: (ts_ms, kind, price, notional) with kind 0=ADD before 1=REMOVE at same ts
    sweep: List[Tuple[int, int, float, float]] = []
    for o in orders:
        end_ts = o.end_ts_ms if o.end_ts_ms is not None else max(default_end_ts_ms, o.open_ts_ms)
        ntl = o.price * o.qty
        sweep.append((o.open_ts_ms, 0, o.price, ntl))
        sweep.append((max(o.open_ts_ms, end_ts), 1, o.price, ntl))

    sweep.sort(key=lambda x: (x[0], x[1], x[2]))
    active_by_price: Dict[float, int] = defaultdict(int)
    active_ntl = 0.0
    max_levels = 0
    max_ntl = 0.0

    for _ts, kind, px, ntl in sweep:
        if kind == 0:
            active_by_price[px] += 1
            active_ntl += ntl
            cur_levels = len(active_by_price)
            if cur_levels > max_levels:
                max_levels = cur_levels
            if active_ntl > max_ntl:
                max_ntl = active_ntl
        else:
            active_by_price[px] -= 1
            if active_by_price[px] <= 0:
                del active_by_price[px]
            active_ntl = max(0.0, active_ntl - ntl)

    return max_levels, max_ntl


def detect_spoofing_and_layering(
    order_events: Sequence[OrderEvent],
    trade_events: Sequence[TradeEvent] = (),
    *,
    near_touch_bp: float = 25.0,
    max_median_lifetime_ms: float = 500.0,
    pre_trade_cancel_window_ms: int = 500,
    post_trade_cancel_window_ms: int = 1_000,
    min_orders: int = 5,
    min_alert_score: float = 35.0,
    config: Optional[SpoofingConfig] = None,
) -> List[SurveillanceAlert]:
    """Engine 1 — Detect spoofing & layering near the touch while keeping benign market makers clean."""
    cfg = config or SpoofingConfig(
        near_touch_bp=near_touch_bp,
        max_median_lifetime_ms=max_median_lifetime_ms,
        pre_trade_cancel_window_ms=pre_trade_cancel_window_ms,
        post_trade_cancel_window_ms=post_trade_cancel_window_ms,
        min_orders=min_orders,
        min_alert_score=min_alert_score,
    )

    if not order_events:
        return []

    for ev in order_events:
        if not isinstance(ev, OrderEvent):
            raise TypeError(f"order_events entries must be OrderEvent, got {type(ev).__name__}")
    for tr in trade_events:
        if not isinstance(tr, TradeEvent):
            raise TypeError(f"trade_events entries must be TradeEvent, got {type(tr).__name__}")

    # Deterministically sort order events and reconstruct per-order lifecycles
    sorted_orders = sorted(
        order_events,
        key=lambda e: (int(e.ts_ms), _ACTION_SORT_RANK[e.action], e.event_id),
    )

    lifecycles: Dict[Tuple[str, str, str], _OrderLifecycle] = {}
    symbol_order_prices: Dict[str, List[float]] = defaultdict(list)
    symbol_order_notionals: Dict[str, List[float]] = defaultdict(list)
    symbol_max_ts: Dict[str, int] = defaultdict(int)

    for ev in sorted_orders:
        key = (ev.account_id, ev.symbol, ev.order_id)
        symbol_max_ts[ev.symbol] = max(symbol_max_ts[ev.symbol], int(ev.ts_ms))
        lc = lifecycles.get(key)
        if lc is None:
            lc = _OrderLifecycle(
                order_id=ev.order_id,
                account_id=ev.account_id,
                symbol=ev.symbol,
                side=ev.side,
                open_ts_ms=int(ev.ts_ms),
                end_ts_ms=None,
                price=float(ev.price),
                qty=float(ev.qty),
                best_bid=ev.best_bid,
                best_ask=ev.best_ask,
                mid_px=ev.mid_px,
            )
            lifecycles[key] = lc
            symbol_order_prices[ev.symbol].append(float(ev.price))
            symbol_order_notionals[ev.symbol].append(float(ev.price) * float(ev.qty))

        if ev.action == "MODIFY":
            lc.price = float(ev.price)
            lc.qty = float(ev.qty)
            if ev.best_bid is not None:
                lc.best_bid = ev.best_bid
            if ev.best_ask is not None:
                lc.best_ask = ev.best_ask
            if ev.mid_px is not None:
                lc.mid_px = ev.mid_px
        elif ev.action in ("FILL", "PARTIAL_FILL"):
            lc.filled_qty += float(ev.qty)
            lc.filled_notional_usd += float(ev.price) * float(ev.qty)
            lc.had_order_fill_event = True
            if ev.action == "FILL" or (ev.remaining_qty is not None and float(ev.remaining_qty) <= 1e-12):
                lc.end_ts_ms = int(ev.ts_ms)
        elif ev.action == "CANCEL":
            lc.cancelled = True
            lc.cancel_ts_ms = int(ev.ts_ms)
            lc.end_ts_ms = int(ev.ts_ms)

    # Index trades by symbol and by (account, symbol, side) for opposite-side coupling & fill accounting
    sorted_trades = sorted(trade_events, key=lambda t: (int(t.ts_ms), t.trade_id))
    sym_trade_ts: Dict[str, List[int]] = defaultdict(list)
    sym_trade_px: Dict[str, List[float]] = defaultdict(list)

    # Account fills: (account, symbol, side) -> list of (ts_ms, notional_usd, is_passive, order_id)
    acct_fills: Dict[Tuple[str, str, str], List[Tuple[int, float, bool, Optional[str]]]] = defaultdict(list)
    linked_order_ids_from_trades: Set[Tuple[str, str, str]] = set()

    for tr in sorted_trades:
        sym_trade_ts[tr.symbol].append(int(tr.ts_ms))
        sym_trade_px[tr.symbol].append(float(tr.price))
        symbol_max_ts[tr.symbol] = max(symbol_max_ts[tr.symbol], int(tr.ts_ms))

        if tr.is_self_trade:
            continue

        ntl = tr.notional_usd
        buyer_passive = tr.aggressor_side == "sell"
        seller_passive = tr.aggressor_side == "buy"

        acct_fills[(tr.buyer_account_id, tr.symbol, "buy")].append(
            (int(tr.ts_ms), ntl, buyer_passive, tr.buyer_order_id)
        )
        acct_fills[(tr.seller_account_id, tr.symbol, "sell")].append(
            (int(tr.ts_ms), ntl, seller_passive, tr.seller_order_id)
        )

        if tr.buyer_order_id is not None:
            k_b = (tr.buyer_account_id, tr.symbol, tr.buyer_order_id)
            linked_order_ids_from_trades.add(k_b)
            if k_b in lifecycles and not lifecycles[k_b].had_order_fill_event:
                lifecycles[k_b].filled_qty += float(tr.qty)
                lifecycles[k_b].filled_notional_usd += ntl
        if tr.seller_order_id is not None:
            k_s = (tr.seller_account_id, tr.symbol, tr.seller_order_id)
            linked_order_ids_from_trades.add(k_s)
            if k_s in lifecycles and not lifecycles[k_s].had_order_fill_event:
                lifecycles[k_s].filled_qty += float(tr.qty)
                lifecycles[k_s].filled_notional_usd += ntl

    # Include any order-event fills that did not appear in trade_events (deduplicated by order_id)
    for key, lc in lifecycles.items():
        if lc.had_order_fill_event and key not in linked_order_ids_from_trades:
            fill_ts = lc.end_ts_ms if lc.end_ts_ms is not None else lc.open_ts_ms
            acct_fills[(lc.account_id, lc.symbol, lc.side)].append(
                (int(fill_ts), float(lc.filled_notional_usd), True, lc.order_id)
            )

    # Group reconstructed orders by (account_id, symbol)
    by_acct_sym: Dict[Tuple[str, str], List[_OrderLifecycle]] = defaultdict(list)
    for lc in lifecycles.values():
        by_acct_sym[(lc.account_id, lc.symbol)].append(lc)

    sym_fallback_px = {
        sym: float(np.median(pxs)) if pxs else 1.0 for sym, pxs in symbol_order_prices.items()
    }
    sym_median_ntl = {
        sym: float(np.median(ntls)) if ntls else 1.0 for sym, ntls in symbol_order_notionals.items()
    }

    alerts: List[SurveillanceAlert] = []

    for (acct, sym), orders in sorted(by_acct_sym.items()):
        buy_fills = acct_fills.get((acct, sym, "buy"), [])
        sell_fills = acct_fills.get((acct, sym, "sell"), [])

        buy_passive_ntl = sum(n for _, n, is_p, _ in buy_fills if is_p)
        sell_passive_ntl = sum(n for _, n, is_p, _ in sell_fills if is_p)
        buy_passive_cnt = sum(1 for _, _, is_p, _ in buy_fills if is_p)
        sell_passive_cnt = sum(1 for _, _, is_p, _ in sell_fills if is_p)

        max_pass_ntl = max(buy_passive_ntl, sell_passive_ntl)
        two_sided_fill_balance = (min(buy_passive_ntl, sell_passive_ntl) / max_pass_ntl) if max_pass_ntl > 0.0 else 0.0

        best_candidate: Optional[Tuple[float, Dict[str, Any], int, int]] = None

        for spoof_side in VALID_SIDES:
            side_orders = [o for o in orders if o.side == spoof_side]
            if len(side_orders) < cfg.min_orders:
                continue

            opp_side = "sell" if spoof_side == "buy" else "buy"
            opp_fills = acct_fills.get((acct, sym, opp_side), [])
            same_side_fills = acct_fills.get((acct, sym, spoof_side), [])

            same_side_passive_ntl = sum(n for _, n, is_p, _ in same_side_fills if is_p)
            same_side_total_ntl = sum(n for _, n, _, _ in same_side_fills)
            opp_side_total_ntl = sum(n for _, n, _, _ in opp_fills)
            opp_fill_ts_sorted = sorted(ts for ts, _, _, _ in opp_fills)

            cancelled_orders = [o for o in side_orders if o.cancelled and o.cancel_ts_ms is not None]
            cancel_rate = len(cancelled_orders) / float(len(side_orders))
            cancelled_notional = sum(o.price * o.qty for o in cancelled_orders)
            cancel_to_fill_ratio = cancelled_notional / max(same_side_passive_ntl, 1.0)

            near_touch_orders: List[_OrderLifecycle] = []
            near_touch_cancelled: List[_OrderLifecycle] = []
            for o in side_orders:
                dist_bp = _order_distance_to_touch_bp(
                    o, sym_trade_ts.get(sym, ()), sym_trade_px.get(sym, ()), sym_fallback_px[sym]
                )
                if dist_bp <= cfg.near_touch_bp + 1e-12:
                    near_touch_orders.append(o)
                    if o.cancelled and o.cancel_ts_ms is not None:
                        near_touch_cancelled.append(o)

            if near_touch_cancelled:
                lifetimes = [float(o.cancel_ts_ms - o.open_ts_ms) for o in near_touch_cancelled if o.cancel_ts_ms is not None]
            elif cancelled_orders:
                lifetimes = [float(o.cancel_ts_ms - o.open_ts_ms) for o in cancelled_orders if o.cancel_ts_ms is not None]
            else:
                lifetimes = []

            median_lifetime_ms = float(np.median(lifetimes)) if lifetimes else float(cfg.max_median_lifetime_ms * 10.0)

            max_layered_levels, peak_resting_ntl = _max_concurrent_distinct_levels(
                near_touch_orders, symbol_max_ts[sym]
            )

            # Match near-touch cancels to opposite-side executions within [-pre, +post]
            coupled_cancel_count = 0
            coupled_cancel_notional = 0.0
            coupled_trade_indices: Set[int] = set()
            if opp_fill_ts_sorted and near_touch_cancelled:
                for o in near_touch_cancelled:
                    c_ts = int(o.cancel_ts_ms)  # type: ignore[arg-type]
                    # Condition: t_f - pre <= c_ts <= t_f + post  <=>  c_ts - post <= t_f <= c_ts + pre
                    lo_t = c_ts - int(cfg.post_trade_cancel_window_ms)
                    hi_t = c_ts + int(cfg.pre_trade_cancel_window_ms)
                    idx_l = bisect.bisect_left(opp_fill_ts_sorted, lo_t)
                    idx_r = bisect.bisect_right(opp_fill_ts_sorted, hi_t)
                    if idx_r > idx_l:
                        coupled_cancel_count += 1
                        coupled_cancel_notional += o.price * o.qty
                        for tidx in range(idx_l, idx_r):
                            coupled_trade_indices.add(tidx)

            coupled_trade_count = len(coupled_trade_indices)

            # Compute 4 bounded sub-scores in [0, 1]
            u_cancel = _clip((cancel_rate - 0.65) / 0.30) * _clip(cancel_to_fill_ratio / 10.0)

            fast_floor = 0.20 * float(cfg.max_median_lifetime_ms)
            denom_life = max(1.0, float(cfg.max_median_lifetime_ms) - fast_floor)
            u_life = _clip((float(cfg.max_median_lifetime_ms) - median_lifetime_ms) / denom_life)

            opp_coupling_rate = (
                coupled_cancel_count / float(len(near_touch_cancelled)) if near_touch_cancelled else 0.0
            )
            opp_fill_coverage = (
                coupled_trade_count / float(len(opp_fill_ts_sorted)) if opp_fill_ts_sorted else 0.0
            )
            u_opp = (
                _clip(max(opp_coupling_rate, 0.75 * opp_fill_coverage) * min(1.0, coupled_cancel_count / 3.0))
                if coupled_cancel_count > 0
                else 0.0
            )

            near_touch_frac = (
                len(near_touch_cancelled) / float(len(cancelled_orders)) if cancelled_orders else 0.0
            )
            spoof_median_ntl = (
                float(np.median([o.price * o.qty for o in near_touch_cancelled]))
                if near_touch_cancelled
                else 0.0
            )
            size_ratio = spoof_median_ntl / max(sym_median_ntl[sym], 1.0)
            layering_factor = _clip((max_layered_levels - 1) / 2.0)
            size_dominance = _clip((size_ratio - 1.0) / 3.0)
            one_sided_imbalance = 1.0 - two_sided_fill_balance
            u_layer = near_touch_frac * (0.45 * max(layering_factor, size_dominance) + 0.55 * one_sided_imbalance)

            raw_score = 100.0 * (0.25 * u_cancel + 0.25 * u_life + 0.30 * u_opp + 0.20 * u_layer)

            # Benign two-sided market maker dampener
            benign_mm_dampened = False
            if (
                two_sided_fill_balance >= 0.40
                and min(buy_passive_cnt, sell_passive_cnt) >= 3
                and (coupled_cancel_count < 3 or median_lifetime_ms >= float(cfg.max_median_lifetime_ms))
            ):
                raw_score *= 0.35
                benign_mm_dampened = True

            spoof_score = _clip(raw_score, 0.0, 100.0)
            win_start = min(o.open_ts_ms for o in side_orders)
            win_end = max(o.end_ts_ms if o.end_ts_ms is not None else o.open_ts_ms for o in side_orders)
            if opp_fill_ts_sorted:
                win_start = min(win_start, opp_fill_ts_sorted[0])
                win_end = max(win_end, opp_fill_ts_sorted[-1])

            evidence = {
                "spoof_side": spoof_side,
                "opposite_side": opp_side,
                "spoof_score": _json_float(spoof_score, 4),
                "total_orders": len(side_orders),
                "cancelled_orders": len(cancelled_orders),
                "cancel_rate": _json_float(cancel_rate, 4),
                "cancelled_notional_usd": _json_float(cancelled_notional, 4),
                "same_side_passive_fill_notional_usd": _json_float(same_side_passive_ntl, 4),
                "same_side_total_fill_notional_usd": _json_float(same_side_total_ntl, 4),
                "opposite_side_fill_count": len(opp_fills),
                "opposite_side_fill_notional_usd": _json_float(opp_side_total_ntl, 4),
                "cancel_to_fill_ratio": _json_float(cancel_to_fill_ratio, 4),
                "near_touch_order_count": len(near_touch_orders),
                "near_touch_cancelled_count": len(near_touch_cancelled),
                "median_cancel_lifetime_ms": _json_float(median_lifetime_ms, 2),
                "max_concurrent_layered_levels": int(max_layered_levels),
                "peak_resting_near_touch_notional_usd": _json_float(peak_resting_ntl, 4),
                "size_ratio_vs_market_median": _json_float(size_ratio, 4),
                "opp_coupled_cancel_count": int(coupled_cancel_count),
                "opp_coupled_trade_count": int(coupled_trade_count),
                "opp_coupled_cancel_notional_usd": _json_float(coupled_cancel_notional, 4),
                "two_sided_fill_balance": _json_float(two_sided_fill_balance, 4),
                "benign_mm_dampened": benign_mm_dampened,
                "component_scores": {
                    "cancel_intensity": _json_float(25.0 * u_cancel, 4),
                    "short_lifetime": _json_float(25.0 * u_life, 4),
                    "opposite_side_coupling": _json_float(30.0 * u_opp, 4),
                    "layering_and_asymmetry": _json_float(20.0 * u_layer, 4),
                },
            }

            if best_candidate is None or spoof_score > best_candidate[0]:
                best_candidate = (spoof_score, evidence, win_start, win_end)

        if best_candidate is None:
            continue

        score, ev_dict, win_start, win_end = best_candidate
        if score < float(cfg.min_alert_score):
            continue

        sev = _severity_from_score(score)
        s_side = str(ev_dict["spoof_side"]).upper()
        o_side = str(ev_dict["opposite_side"]).upper()
        summary = (
            f"Account {acct} on {sym} exhibited spoofing/layering behavior on {s_side} side "
            f"(score={score:.1f}/100, cancel_rate={ev_dict['cancel_rate']*100:.1f}%, "
            f"median_lifetime={ev_dict['median_cancel_lifetime_ms']:.0f}ms, "
            f"max_layers={ev_dict['max_concurrent_layered_levels']}, "
            f"{ev_dict['opp_coupled_cancel_count']} near-touch cancels coupled to {o_side} fills)."
        )
        recs = (
            f"Compliance review of account {acct} full L2 order-book audit trail on {sym}.",
            "Verify whether account qualifies for registered market-maker exemption; if not, escalate per venue Rulebook.",
            "Advisory for IntafacedHouseMM: avoid leaning microprice on transient L1 depth attributed to flagged flow.",
        )
        alerts.append(
            SurveillanceAlert(
                alert_id=_deterministic_alert_id("SPOOFING_LAYERING", [sym, acct, ev_dict["spoof_side"], win_start, win_end]),
                engine="SPOOFING_LAYERING",
                alert_type="SPOOFING_LAYERING",
                severity=sev,
                score=score,
                symbol=sym,
                accounts=(acct,),
                window_start_ms=win_start,
                window_end_ms=win_end,
                summary=summary,
                evidence=ev_dict,
                recommended_actions=recs,
                advisory_only=True,
            )
        )

    alerts.sort(key=lambda a: (-_SEVERITY_RANK[a.severity], -a.score, a.alert_id))
    return alerts


# ------------------------------------------------------------------------------------------------ Engine 2: Wash-Trade & Ring Detector
def _edges_temporally_compatible(
    ts_a: Sequence[int],
    ts_b: Sequence[int],
    window_ms: int,
) -> bool:
    """Two-pointer O(n + m) exact check whether any timestamp in ts_a is within window_ms of ts_b."""
    i = 0
    j = 0
    na = len(ts_a)
    nb = len(ts_b)
    while i < na and j < nb:
        diff = ts_a[i] - ts_b[j]
        if abs(diff) <= window_ms:
            return True
        if diff < 0:
            i += 1
        else:
            j += 1
    return False


def _match_cycle_instances(
    cycle: Tuple[str, ...],
    adj: Mapping[str, Mapping[str, List[TradeEvent]]],
    window_ms: int,
    price_tolerance_bp: float,
) -> Dict[str, Any]:
    """Chronologically match non-reused trade quantities along a directed elementary cycle."""
    k = len(cycle)
    hop_trades: List[List[TradeEvent]] = []
    hop_ts: List[List[int]] = []
    for i in range(k):
        u = cycle[i]
        v = cycle[(i + 1) % k]
        trs = adj[u][v]
        hop_trades.append(trs)
        hop_ts.append([int(t.ts_ms) for t in trs])

    rem: Dict[str, float] = {}
    for trs in hop_trades:
        for t in trs:
            rem[t.trade_id] = float(t.qty)

    instances = 0
    wash_qty_total = 0.0
    wash_notional_total = 0.0
    spans_ms: List[float] = []
    disp_bps: List[float] = []
    matched_trade_ids: Set[str] = set()
    win_start: Optional[int] = None
    win_end: Optional[int] = None

    def _find_hop_combo(
        hop_idx: int,
        chosen: List[TradeEvent],
        min_ts: int,
        max_ts: int,
        min_px: float,
        max_px: float,
    ) -> Optional[List[TradeEvent]]:
        if hop_idx == k:
            return list(chosen)

        trs = hop_trades[hop_idx]
        ts_list = hop_ts[hop_idx]
        # Any valid trade on this hop must keep (new_max_ts - new_min_ts) <= window_ms
        lo_ts = max_ts - window_ms
        hi_ts = min_ts + window_ms
        idx_l = bisect.bisect_left(ts_list, lo_ts)
        idx_r = bisect.bisect_right(ts_list, hi_ts)
        if idx_l >= idx_r:
            return None

        anchor_ts = chosen[0].ts_ms
        anchor_px = chosen[0].price

        # Sort viable candidates deterministically by closeness in time and price to anchor
        candidates: List[Tuple[int, float, str, TradeEvent]] = []
        for idx in range(idx_l, idx_r):
            tr = trs[idx]
            if rem[tr.trade_id] <= 1e-12:
                continue
            n_min_ts = min(min_ts, int(tr.ts_ms))
            n_max_ts = max(max_ts, int(tr.ts_ms))
            if n_max_ts - n_min_ts > window_ms:
                continue
            n_min_px = min(min_px, float(tr.price))
            n_max_px = max(max_px, float(tr.price))
            mean_px = 0.5 * (n_min_px + n_max_px)
            disp_bp = ((n_max_px - n_min_px) / max(mean_px, 1e-12)) * 1e4
            if disp_bp > price_tolerance_bp + 1e-9:
                continue
            candidates.append((abs(int(tr.ts_ms) - int(anchor_ts)), abs(float(tr.price) - float(anchor_px)), tr.trade_id, tr))

        candidates.sort(key=lambda c: (c[0], c[1], c[2]))
        for _, _, _, tr in candidates:
            chosen.append(tr)
            res = _find_hop_combo(
                hop_idx + 1,
                chosen,
                min(min_ts, int(tr.ts_ms)),
                max(max_ts, int(tr.ts_ms)),
                min(min_px, float(tr.price)),
                max(max_px, float(tr.price)),
            )
            chosen.pop()
            if res is not None:
                return res
        return None

    for tr0 in hop_trades[0]:
        while rem[tr0.trade_id] > 1e-12:
            combo = _find_hop_combo(
                1,
                [tr0],
                int(tr0.ts_ms),
                int(tr0.ts_ms),
                float(tr0.price),
                float(tr0.price),
            )
            if combo is None:
                break
            q_match = min(rem[t.trade_id] for t in combo)
            if q_match <= 1e-12:
                break
            for t in combo:
                rem[t.trade_id] = max(0.0, rem[t.trade_id] - q_match)
                matched_trade_ids.add(t.trade_id)

            ts_vals = [int(t.ts_ms) for t in combo]
            px_vals = [float(t.price) for t in combo]
            mean_px = sum(px_vals) / float(k)
            disp_bp = ((max(px_vals) - min(px_vals)) / max(mean_px, 1e-12)) * 1e4
            span = float(max(ts_vals) - min(ts_vals))

            instances += 1
            wash_qty_total += float(k) * q_match
            wash_notional_total += sum(q_match * float(t.price) for t in combo)
            spans_ms.append(span)
            disp_bps.append(disp_bp)
            c_min_t = min(ts_vals)
            c_max_t = max(ts_vals)
            win_start = c_min_t if win_start is None else min(win_start, c_min_t)
            win_end = c_max_t if win_end is None else max(win_end, c_max_t)

    return {
        "instances": instances,
        "wash_qty": wash_qty_total,
        "wash_notional_usd": wash_notional_total,
        "mean_span_ms": (sum(spans_ms) / len(spans_ms)) if spans_ms else 0.0,
        "mean_price_dispersion_bp": (sum(disp_bps) / len(disp_bps)) if disp_bps else 0.0,
        "matched_trade_ids": sorted(matched_trade_ids),
        "window_start_ms": win_start if win_start is not None else 0,
        "window_end_ms": win_end if win_end is not None else 0,
    }


def detect_wash_trade_rings(
    trade_events: Sequence[TradeEvent],
    *,
    max_cycle_len: int = 4,
    window_ms: int = 10_000,
    price_tolerance_bp: float = 25.0,
    min_wash_volume_fraction: float = 0.25,
    min_zero_net_ratio: float = 0.70,
    min_ping_pong_cycles: int = 2,
    min_alert_score: float = 35.0,
    config: Optional[WashTradeConfig] = None,
) -> List[SurveillanceAlert]:
    """Engine 2 — Detect direct self-trades, 2-account ping-pong pairs, and multi-hop directed wash rings."""
    cfg = config or WashTradeConfig(
        max_cycle_len=max_cycle_len,
        window_ms=window_ms,
        price_tolerance_bp=price_tolerance_bp,
        min_wash_volume_fraction=min_wash_volume_fraction,
        min_zero_net_ratio=min_zero_net_ratio,
        min_ping_pong_cycles=min_ping_pong_cycles,
        min_alert_score=min_alert_score,
    )

    if not trade_events:
        return []

    for tr in trade_events:
        if not isinstance(tr, TradeEvent):
            raise TypeError(f"trade_events entries must be TradeEvent, got {type(tr).__name__}")

    by_symbol: Dict[str, List[TradeEvent]] = defaultdict(list)
    for tr in trade_events:
        by_symbol[tr.symbol].append(tr)

    alerts: List[SurveillanceAlert] = []

    for sym, raw_trades in sorted(by_symbol.items()):
        trades = sorted(raw_trades, key=lambda t: (int(t.ts_ms), t.trade_id))
        total_sym_qty = sum(float(t.qty) for t in trades)
        total_sym_ntl = sum(t.notional_usd for t in trades)

        # Per-account bought / sold quantities across ALL trades on this symbol
        acct_bought: Dict[str, float] = defaultdict(float)
        acct_sold: Dict[str, float] = defaultdict(float)
        acct_bought_ntl: Dict[str, float] = defaultdict(float)
        acct_sold_ntl: Dict[str, float] = defaultdict(float)

        self_trades_by_acct: Dict[str, List[TradeEvent]] = defaultdict(list)
        adj: Dict[str, Dict[str, List[TradeEvent]]] = defaultdict(lambda: defaultdict(list))
        adj_ts: Dict[Tuple[str, str], List[int]] = defaultdict(list)

        for tr in trades:
            q = float(tr.qty)
            ntl = tr.notional_usd
            acct_bought[tr.buyer_account_id] += q
            acct_sold[tr.seller_account_id] += q
            acct_bought_ntl[tr.buyer_account_id] += ntl
            acct_sold_ntl[tr.seller_account_id] += ntl

            if tr.is_self_trade:
                self_trades_by_acct[tr.buyer_account_id].append(tr)
            else:
                # Directed asset-flow edge: seller -> buyer
                adj[tr.seller_account_id][tr.buyer_account_id].append(tr)
                adj_ts[(tr.seller_account_id, tr.buyer_account_id)].append(int(tr.ts_ms))

        # 1) Direct self-trades (cycle length 1)
        for acct, s_trades in sorted(self_trades_by_acct.items()):
            wash_qty = sum(float(t.qty) for t in s_trades)
            wash_ntl = sum(t.notional_usd for t in s_trades)
            acct_tape_equiv_qty = 0.5 * (acct_bought[acct] + acct_sold[acct])
            wash_frac = _clip(wash_qty / max(acct_tape_equiv_qty, 1e-12))
            mkt_share = _clip(wash_qty / max(total_sym_qty, 1e-12))
            score = _clip(65.0 + 20.0 * min(1.0, len(s_trades) / 3.0) + 15.0 * wash_frac, 0.0, 100.0)
            if score < float(cfg.min_alert_score):
                continue

            sev = _severity_from_score(score)
            win_start = min(int(t.ts_ms) for t in s_trades)
            win_end = max(int(t.ts_ms) for t in s_trades)
            ev_dict = {
                "cycle_length": 1,
                "directed_cycle": [acct, acct],
                "ring_accounts": [acct],
                "self_trade_count": len(s_trades),
                "matched_cycle_instances": len(s_trades),
                "wash_volume_qty": _json_float(wash_qty, 8),
                "wash_notional_usd": _json_float(wash_ntl, 4),
                "wash_volume_fraction": _json_float(wash_frac, 4),
                "market_wash_volume_fraction": _json_float(mkt_share, 4),
                "zero_net_inventory_ratio": 1.0,
                "artificial_volume_ratio": _json_float(wash_frac, 4),
                "matched_trade_ids": [t.trade_id for t in s_trades],
            }
            alerts.append(
                SurveillanceAlert(
                    alert_id=_deterministic_alert_id("WASH_TRADE_RING", [sym, "self", acct, win_start, win_end]),
                    engine="WASH_TRADE_RING",
                    alert_type="DIRECT_SELF_TRADE",
                    severity=sev,
                    score=score,
                    symbol=sym,
                    accounts=(acct,),
                    window_start_ms=win_start,
                    window_end_ms=win_end,
                    summary=(
                        f"Direct self-trading detected for account {acct} on {sym}: "
                        f"{len(s_trades)} self-crosses (${wash_ntl:,.2f} artificial notional, "
                        f"{wash_frac*100:.1f}% of account volume)."
                    ),
                    evidence=ev_dict,
                    recommended_actions=(
                        f"Enable/verify exchange-level Self-Trade Prevention (STP) enforcement for account {acct}.",
                        f"Exclude ${wash_ntl:,.2f} self-traded notional from fee-tier/rebate volume calculations.",
                    ),
                    advisory_only=True,
                )
            )

        # 2) Multi-account directed cycles via exact bounded DFS (2 <= k <= max_cycle_len)
        if cfg.max_cycle_len < 2 or not adj:
            continue

        all_nodes = sorted(adj.keys())
        discovered_cycles: List[Tuple[str, ...]] = []

        for start in all_nodes:
            # Canonical DFS: only visit vertices strictly > start (except returning to start)
            stack_path: List[str] = [start]
            visited: Set[str] = {start}

            def _dfs(curr: str, prev_ts_list: Optional[Sequence[int]]) -> None:
                depth = len(stack_path)
                for nxt in sorted(adj.get(curr, {}).keys()):
                    edge_ts = adj_ts[(curr, nxt)]
                    if prev_ts_list is not None and not _edges_temporally_compatible(
                        prev_ts_list, edge_ts, int(cfg.window_ms)
                    ):
                        continue
                    if nxt == start:
                        if depth >= 2:
                            # Also verify closing edge is temporally compatible with hop 0
                            first_edge_ts = adj_ts[(stack_path[0], stack_path[1])]
                            if _edges_temporally_compatible(edge_ts, first_edge_ts, int(cfg.window_ms)):
                                discovered_cycles.append(tuple(stack_path))
                    elif nxt > start and nxt not in visited and depth < int(cfg.max_cycle_len):
                        visited.add(nxt)
                        stack_path.append(nxt)
                        _dfs(nxt, edge_ts)
                        stack_path.pop()
                        visited.remove(nxt)

            _dfs(start, None)

        # Evaluate each discovered canonical cycle with exact chronological flow matching
        for cycle in discovered_cycles:
            k = len(cycle)
            matched = _match_cycle_instances(cycle, adj, int(cfg.window_ms), float(cfg.price_tolerance_bp))
            instances = int(matched["instances"])
            if instances <= 0:
                continue
            if k == 2 and instances < int(cfg.min_ping_pong_cycles):
                continue

            wash_qty = float(matched["wash_qty"])
            wash_ntl = float(matched["wash_notional_usd"])

            sum_abs_net = sum(abs(acct_bought[a] - acct_sold[a]) for a in cycle)
            sum_turnover = sum(acct_bought[a] + acct_sold[a] for a in cycle)
            zero_net_ratio = _clip(1.0 - (sum_abs_net / max(sum_turnover, 1e-12)))
            ring_tape_equiv_qty = 0.5 * sum_turnover
            wash_vol_frac = _clip(wash_qty / max(ring_tape_equiv_qty, 1e-12))
            mkt_wash_frac = _clip(wash_qty / max(total_sym_qty, 1e-12))
            mkt_wash_ntl_frac = _clip(wash_ntl / max(total_sym_ntl, 1e-12))
            artificial_vol_ratio = _clip(wash_vol_frac * zero_net_ratio)

            if wash_vol_frac < float(cfg.min_wash_volume_fraction) or zero_net_ratio < float(cfg.min_zero_net_ratio):
                continue

            u_wash = _clip(wash_vol_frac / 0.80)
            u_znet = _clip((zero_net_ratio - 0.50) / 0.45)
            u_rep = _clip(instances / 3.0)
            u_tight = _clip(
                1.0 - float(matched["mean_price_dispersion_bp"]) / max(1.0, float(cfg.price_tolerance_bp))
            )
            multi_hop_bonus = 10.0 if (k >= 3 and zero_net_ratio >= 0.90 and wash_vol_frac >= 0.70) else 0.0
            score = _clip(
                100.0 * (0.40 * u_wash + 0.30 * u_znet + 0.20 * u_rep + 0.10 * u_tight) + multi_hop_bonus,
                0.0,
                100.0,
            )
            if score < float(cfg.min_alert_score):
                continue

            sev = _severity_from_score(score)
            alert_type = "WASH_PING_PONG" if k == 2 else "WASH_TRADE_RING"
            ring_sorted = tuple(sorted(cycle))
            directed_path = list(cycle) + [cycle[0]]
            per_member_net = {
                a: {
                    "bought_qty": _json_float(acct_bought[a], 8),
                    "sold_qty": _json_float(acct_sold[a], 8),
                    "net_qty": _json_float(acct_bought[a] - acct_sold[a], 8),
                    "zero_net_ratio": _json_float(
                        _clip(1.0 - abs(acct_bought[a] - acct_sold[a]) / max(acct_bought[a] + acct_sold[a], 1e-12)),
                        4,
                    ),
                }
                for a in ring_sorted
            }
            ev_dict = {
                "cycle_length": k,
                "directed_cycle": directed_path,
                "ring_accounts": list(ring_sorted),
                "matched_cycle_instances": instances,
                "wash_volume_qty": _json_float(wash_qty, 8),
                "wash_notional_usd": _json_float(wash_ntl, 4),
                "wash_volume_fraction": _json_float(wash_vol_frac, 4),
                "market_wash_volume_fraction": _json_float(mkt_wash_frac, 4),
                "market_wash_notional_fraction": _json_float(mkt_wash_ntl_frac, 4),
                "zero_net_inventory_ratio": _json_float(zero_net_ratio, 4),
                "artificial_volume_ratio": _json_float(artificial_vol_ratio, 4),
                "mean_cycle_span_ms": _json_float(matched["mean_span_ms"], 2),
                "mean_price_dispersion_bp": _json_float(matched["mean_price_dispersion_bp"], 4),
                "per_member_inventory": per_member_net,
                "matched_trade_ids": matched["matched_trade_ids"],
            }
            path_str = " -> ".join(directed_path)
            summary = (
                f"{k}-account wash-trade ring ({path_str}) detected on {sym}: "
                f"{instances} matched cycles, wash_volume_fraction={wash_vol_frac*100:.1f}%, "
                f"zero_net_inventory_ratio={zero_net_ratio*100:.1f}%, "
                f"artificial_notional=${wash_ntl:,.2f}."
            )
            recs = (
                f"Compliance KYC/beneficial-ownership linkage audit across accounts {', '.join(ring_sorted)}.",
                f"Quarantine ${wash_ntl:,.2f} suspected wash notional from maker rebate & volume-tier leaderboards.",
                "Review shared IP/API-key/device fingerprints before any account enforcement action.",
            )
            alerts.append(
                SurveillanceAlert(
                    alert_id=_deterministic_alert_id(
                        "WASH_TRADE_RING",
                        [sym, k, ",".join(cycle), matched["window_start_ms"], matched["window_end_ms"]],
                    ),
                    engine="WASH_TRADE_RING",
                    alert_type=alert_type,
                    severity=sev,
                    score=score,
                    symbol=sym,
                    accounts=ring_sorted,
                    window_start_ms=int(matched["window_start_ms"]),
                    window_end_ms=int(matched["window_end_ms"]),
                    summary=summary,
                    evidence=ev_dict,
                    recommended_actions=recs,
                    advisory_only=True,
                )
            )

    alerts.sort(key=lambda a: (-_SEVERITY_RANK[a.severity], -a.score, a.alert_id))
    return alerts


# ------------------------------------------------------------------------------------------------ Engine 3: Settlement / Funding Marking
def detect_settlement_marking(
    trade_events: Sequence[TradeEvent],
    mark_series: PriceSeriesInput,
    settlement_timestamps_ms: Sequence[int],
    *,
    pre_window_s: float = 30.0,
    post_window_s: float = 60.0,
    baseline_window_s: float = 1_800.0,
    flow_zscore_threshold: float = 3.0,
    min_push_bp: float = 10.0,
    min_reversion_ratio: float = 0.40,
    min_baseline_buckets: int = 5,
    min_alert_score: float = 35.0,
    config: Optional[SettlementMarkingConfig] = None,
) -> List[SurveillanceAlert]:
    """Engine 3 — Detect pre-settlement / funding-print aggressive flow spikes, mark pushes, and snap-back reversions."""
    cfg = config or SettlementMarkingConfig(
        pre_window_s=pre_window_s,
        post_window_s=post_window_s,
        baseline_window_s=baseline_window_s,
        flow_zscore_threshold=flow_zscore_threshold,
        min_push_bp=min_push_bp,
        min_reversion_ratio=min_reversion_ratio,
        min_baseline_buckets=min_baseline_buckets,
        min_alert_score=min_alert_score,
    )

    if not trade_events or not settlement_timestamps_ms:
        return []

    for tr in trade_events:
        if not isinstance(tr, TradeEvent):
            raise TypeError(f"trade_events entries must be TradeEvent, got {type(tr).__name__}")
    for ts in settlement_timestamps_ms:
        if not _is_int_strict(ts) or int(ts) < 0:
            raise ValueError(f"settlement_timestamps_ms entries must be int >= 0, got {ts!r}")

    by_symbol: Dict[str, List[TradeEvent]] = defaultdict(list)
    for tr in trade_events:
        by_symbol[tr.symbol].append(tr)

    mark_map = _normalize_price_series_by_symbol(mark_series, by_symbol.keys())
    pre_ms = int(round(float(cfg.pre_window_s) * 1_000.0))
    post_ms = int(round(float(cfg.post_window_s) * 1_000.0))
    base_ms = int(round(float(cfg.baseline_window_s) * 1_000.0))
    settle_sorted = sorted({int(t) for t in settlement_timestamps_ms})

    alerts: List[SurveillanceAlert] = []

    for sym, raw_trades in sorted(by_symbol.items()):
        if sym not in mark_map:
            continue
        m_ts, m_px = mark_map[sym]
        if m_ts.size < 2:
            continue

        trades = sorted(raw_trades, key=lambda t: (int(t.ts_ms), t.trade_id))
        tr_ts = np.asarray([int(t.ts_ms) for t in trades], dtype=np.int64)
        earliest_obs_ts = min(int(tr_ts[0]), int(m_ts[0]))

        for t_settle in settle_sorted:
            pre_start = t_settle - pre_ms
            post_end = t_settle + post_ms
            if pre_start < 0:
                continue

            # Pre-settlement trades in [pre_start, t_settle]
            idx_pre_l = int(np.searchsorted(tr_ts, pre_start, side="left"))
            idx_pre_r = int(np.searchsorted(tr_ts, t_settle, side="right"))
            pre_trades = trades[idx_pre_l:idx_pre_r]
            if not pre_trades:
                continue

            pre_signed_flow = 0.0
            pre_gross_vol = 0.0
            aggressor_dir_ntl: Dict[str, float] = defaultdict(float)
            for tr in pre_trades:
                sgn = 1.0 if tr.aggressor_side == "buy" else -1.0
                ntl = tr.notional_usd
                pre_signed_flow += sgn * ntl
                pre_gross_vol += ntl

            if pre_gross_vol <= 0.0:
                continue

            # Strictly causal baseline buckets backwards from pre_start
            base_floor = max(pre_start - base_ms, earliest_obs_ts)
            n_buckets = (pre_start - base_floor) // pre_ms
            if n_buckets < int(cfg.min_baseline_buckets):
                continue

            bucket_flows = np.zeros(n_buckets, dtype=np.float64)
            bucket_vols = np.zeros(n_buckets, dtype=np.float64)
            bucket_impacts: List[float] = []

            for b in range(n_buckets):
                b_end = pre_start - b * pre_ms
                b_start = b_end - pre_ms
                bl = int(np.searchsorted(tr_ts, b_start, side="left"))
                br = int(np.searchsorted(tr_ts, b_end, side="left"))
                sf = 0.0
                gv = 0.0
                for tr in trades[bl:br]:
                    sgn = 1.0 if tr.aggressor_side == "buy" else -1.0
                    ntl = tr.notional_usd
                    sf += sgn * ntl
                    gv += ntl
                bucket_flows[b] = sf
                bucket_vols[b] = gv

                if gv > 0.0:
                    mb0 = _lookup_price_at_or_before(m_ts, m_px, b_start)
                    mb1 = _lookup_price_at_or_before(m_ts, m_px, b_end)
                    if mb0 is not None and mb1 is not None and mb0 > 0.0:
                        dp_bp = abs((mb1 - mb0) / mb0 * 1e4)
                        bucket_impacts.append(dp_bp / (gv / 100_000.0))

            mu_f = float(np.mean(bucket_flows))
            sd_f = float(np.std(bucket_flows, ddof=1)) if n_buckets > 1 else 0.0
            mean_abs_f = float(np.mean(np.abs(bucket_flows)))
            eff_sd_f = max(sd_f, 0.10 * mean_abs_f, 1.0)
            z_flow = (pre_signed_flow - mu_f) / eff_sd_f

            mu_v = float(np.mean(bucket_vols))
            sd_v = float(np.std(bucket_vols, ddof=1)) if n_buckets > 1 else 0.0
            eff_sd_v = max(sd_v, 0.10 * mu_v, 1.0)
            z_vol = (pre_gross_vol - mu_v) / eff_sd_v

            # Mark-price push in [pre_start, t_settle] and post-settlement reversion in (t_settle, post_end]
            m_start = _lookup_price_at_or_before(m_ts, m_px, pre_start)
            if m_start is None:
                # Fallback to earliest mark inside [pre_start, t_settle]
                mi0 = int(np.searchsorted(m_ts, pre_start, side="left"))
                if mi0 < m_ts.size and int(m_ts[mi0]) <= t_settle:
                    m_start = float(m_px[mi0])
            m_settle = _lookup_price_at_or_before(m_ts, m_px, t_settle)

            post_l = int(np.searchsorted(m_ts, t_settle, side="right"))
            post_r = int(np.searchsorted(m_ts, post_end, side="right"))
            if m_start is None or m_settle is None or post_l >= post_r:
                continue

            post_px_slice = m_px[post_l:post_r]
            m_post_end = float(post_px_slice[-1])

            raw_push_bp = ((m_settle - m_start) / m_start) * 1e4
            direction = 1.0 if pre_signed_flow > 0.0 else (-1.0 if pre_signed_flow < 0.0 else (1.0 if raw_push_bp >= 0.0 else -1.0))
            aligned_push_bp = direction * raw_push_bp

            terminal_reversion_bp = -direction * ((m_post_end - m_settle) / m_settle) * 1e4
            if direction > 0.0:
                m_peak_rev = float(np.min(post_px_slice))
            else:
                m_peak_rev = float(np.max(post_px_slice))
            peak_reversion_bp = -direction * ((m_peak_rev - m_settle) / m_settle) * 1e4

            reversion_ratio = max(0.0, terminal_reversion_bp) / max(aligned_push_bp, 1e-9)
            peak_reversion_ratio = max(0.0, peak_reversion_bp) / max(aligned_push_bp, 1e-9)

            # Enforce directional alignment, flow z-score, mark push, and reversion gates
            if (
                aligned_push_bp < float(cfg.min_push_bp)
                or abs(z_flow) < float(cfg.flow_zscore_threshold)
                or reversion_ratio < float(cfg.min_reversion_ratio)
            ):
                continue

            # Identify aggressive accounts driving the directional push
            dir_side = "buy" if direction > 0.0 else "sell"
            dir_total_ntl = 0.0
            for tr in pre_trades:
                if tr.aggressor_side == dir_side:
                    ntl = tr.notional_usd
                    dir_total_ntl += ntl
                    aggressor_dir_ntl[tr.aggressor_account_id] += ntl

            ranked_agg = sorted(aggressor_dir_ntl.items(), key=lambda kv: (-kv[1], kv[0]))
            top_acct = ranked_agg[0][0] if ranked_agg else "UNKNOWN"
            top_share = (ranked_agg[0][1] / max(dir_total_ntl, 1e-12)) if ranked_agg else 0.0
            implicated = tuple(
                acct for acct, ntl in ranked_agg if (ntl / max(dir_total_ntl, 1e-12)) >= 0.15
            ) or (top_acct,)

            pre_impact_bp_per_100k = abs(aligned_push_bp) / max(pre_gross_vol / 100_000.0, 1e-9)
            base_impact_med = float(np.median(bucket_impacts)) if bucket_impacts else pre_impact_bp_per_100k
            thin_book_impact_ratio = pre_impact_bp_per_100k / max(base_impact_med, 1e-9)

            u_z = _clip((abs(z_flow) - 1.5) / float(cfg.flow_zscore_threshold))
            u_push = _clip(aligned_push_bp / (2.0 * float(cfg.min_push_bp)))
            u_rev = _clip(reversion_ratio / 0.80)
            u_conc = _clip((top_share - 0.25) / 0.55)
            score = _clip(100.0 * (0.35 * u_z + 0.25 * u_push + 0.30 * u_rev + 0.10 * u_conc), 0.0, 100.0)
            if score < float(cfg.min_alert_score):
                continue

            sev = _severity_from_score(score)
            dir_label = "UPWARD_BUY_PUSH" if direction > 0.0 else "DOWNWARD_SELL_PUSH"
            ev_dict = {
                "settlement_ts_ms": int(t_settle),
                "pre_window_s": _json_float(cfg.pre_window_s, 2),
                "post_window_s": _json_float(cfg.post_window_s, 2),
                "baseline_bucket_count": int(n_buckets),
                "push_direction": dir_label,
                "pre_signed_flow_usd": _json_float(pre_signed_flow, 4),
                "pre_gross_volume_usd": _json_float(pre_gross_vol, 4),
                "baseline_mean_flow_usd": _json_float(mu_f, 4),
                "baseline_std_flow_usd": _json_float(sd_f, 4),
                "aggressive_flow_zscore": _json_float(z_flow, 4),
                "volume_surge_zscore": _json_float(z_vol, 4),
                "mark_start_px": _json_float(m_start, 6),
                "mark_settlement_px": _json_float(m_settle, 6),
                "mark_post_end_px": _json_float(m_post_end, 6),
                "pre_push_bp": _json_float(aligned_push_bp, 4),
                "post_reversion_bp": _json_float(terminal_reversion_bp, 4),
                "peak_reversion_bp": _json_float(peak_reversion_bp, 4),
                "reversion_ratio": _json_float(reversion_ratio, 4),
                "peak_reversion_ratio": _json_float(peak_reversion_ratio, 4),
                "thin_book_impact_ratio": _json_float(thin_book_impact_ratio, 4),
                "top_aggressor_account": top_acct,
                "top_aggressor_share": _json_float(top_share, 4),
                "aggressor_shares": {
                    acct: _json_float(ntl / max(dir_total_ntl, 1e-12), 4) for acct, ntl in ranked_agg[:5]
                },
            }
            summary = (
                f"Pre-settlement marking detected on {sym} at settlement_ts={t_settle}: "
                f"{dir_label} pushed mark {aligned_push_bp:+.1f} bp (flow z={z_flow:+.2f}) "
                f"in final {cfg.pre_window_s:.0f}s, followed by {terminal_reversion_bp:.1f} bp "
                f"({reversion_ratio*100:.0f}%) post-settlement reversion; top aggressor {top_acct} ({top_share*100:.0f}%)."
            )
            recs = (
                f"Audit {sym} settlement TWAP/mark-price window and review account {top_acct} funding/expiry PnL benefit.",
                "Consider widening settlement TWAP averaging window or medianizing external index weights during thin-book periods.",
                "Advisory for IntafacedHouseMM: widen protective spreads in the final 30s before funding/expiry snapshots.",
            )
            alerts.append(
                SurveillanceAlert(
                    alert_id=_deterministic_alert_id("SETTLEMENT_MARKING", [sym, t_settle, dir_label]),
                    engine="SETTLEMENT_MARKING",
                    alert_type="SETTLEMENT_MARKING",
                    severity=sev,
                    score=score,
                    symbol=sym,
                    accounts=implicated,
                    window_start_ms=pre_start,
                    window_end_ms=post_end,
                    summary=summary,
                    evidence=ev_dict,
                    recommended_actions=recs,
                    advisory_only=True,
                )
            )

    alerts.sort(key=lambda a: (-_SEVERITY_RANK[a.severity], -a.score, a.alert_id))
    return alerts


# ------------------------------------------------------------------------------------------------ Engine 4: Causal Toxicity Fingerprinting
def score_account_toxicity_causal(
    trade_events: Sequence[TradeEvent],
    mid_series: PriceSeriesInput,
    as_of_ms: int,
    *,
    horizon_ms: int = 5_000,
    horizons_ms: Sequence[int] = (1_000, 5_000, 30_000),
    house_mm_accounts: Optional[Sequence[str]] = None,
    passive_only: bool = True,
    min_fills_for_classification: int = 5,
    sniper_markout_bp: float = 10.0,
    sharp_markout_bp: float = 5.0,
    neutral_markout_bp: float = 2.0,
    sniper_min_t_stat: float = 2.0,
    symbol: Optional[str] = None,
    config: Optional[ToxicityScoringConfig] = None,
) -> Dict[str, AccountToxicityProfile]:
    """Engine 4 — Strictly causal counterparty adverse-selection & toxic-sniping fingerprinting.

    Causal invariant (`GROUND_TRUTH.md` §0.6):
    - Drops every trade with `effective_ts_ms > as_of_ms` and every mid with `ts_ms > as_of_ms` FIRST.
    - For every horizon `h`, evaluates ONLY fills satisfying `fill_effective_ts_ms + h <= as_of_ms`.
    - Any change to future trades or future mids after `as_of_ms` yields bit-for-bit identical profiles.
    """
    if not _is_int_strict(as_of_ms) or int(as_of_ms) < 0:
        raise ValueError(f"as_of_ms must be int >= 0, got {as_of_ms!r}")
    if house_mm_accounts is None or not any(str(a).strip() for a in house_mm_accounts):
        # W62 A10b (I-1): only fills against APEX's own house-MM accounts are scored; a whole-tape scan of every
        # account is never run (three-plane isolation).
        raise ValueError("house_mm_accounts (APEX's own MM accounts) is required: no whole-tape account scan")

    cfg = config or ToxicityScoringConfig(
        horizon_ms=int(horizon_ms),
        horizons_ms=tuple(int(h) for h in horizons_ms),
        passive_only=passive_only,
        min_fills_for_classification=min_fills_for_classification,
        sniper_markout_bp=sniper_markout_bp,
        sharp_markout_bp=sharp_markout_bp,
        neutral_markout_bp=neutral_markout_bp,
        sniper_min_t_stat=sniper_min_t_stat,
    )

    as_of = int(as_of_ms)
    primary_h = int(cfg.horizon_ms)
    all_horizons = tuple(sorted({int(h) for h in cfg.horizons_ms} | {primary_h}))

    for tr in trade_events:
        if not isinstance(tr, TradeEvent):
            raise TypeError(f"trade_events entries must be TradeEvent, got {type(tr).__name__}")

    # STEP 1 (STRICT CAUSAL BARRIER): Strip ALL future trades > as_of_ms BEFORE any aggregation
    causal_trades = [
        tr
        for tr in trade_events
        if tr.effective_ts_ms <= as_of and (symbol is None or tr.symbol == symbol)
    ]
    causal_trades.sort(key=lambda t: (t.effective_ts_ms, int(t.ts_ms), t.trade_id))

    if not causal_trades:
        return {}

    # STEP 2 (STRICT CAUSAL BARRIER): Strip ALL future mid observations > as_of_ms BEFORE any lookup
    causal_symbols = sorted({tr.symbol for tr in causal_trades})
    mid_map = _normalize_price_series_by_symbol(mid_series, causal_symbols, as_of_ms=as_of)

    mm_set: Optional[Set[str]] = (
        {str(a) for a in house_mm_accounts if str(a).strip()} if house_mm_accounts is not None else None
    )

    # Extract eligible counterparty fills: account_id -> list of (TradeEvent, cp_sign)
    cp_fills: Dict[str, List[Tuple[TradeEvent, float]]] = defaultdict(list)
    cp_symbols: Dict[str, Set[str]] = defaultdict(set)

    for tr in causal_trades:
        if tr.is_self_trade:
            continue

        if mm_set is not None:
            if cfg.passive_only:
                if tr.passive_account_id in mm_set and tr.aggressor_account_id not in mm_set:
                    cp_acct = tr.aggressor_account_id
                    cp_sign = 1.0 if tr.aggressor_side == "buy" else -1.0
                else:
                    continue
            else:
                if tr.seller_account_id in mm_set and tr.buyer_account_id not in mm_set:
                    cp_acct = tr.buyer_account_id
                    cp_sign = 1.0
                elif tr.buyer_account_id in mm_set and tr.seller_account_id not in mm_set:
                    cp_acct = tr.seller_account_id
                    cp_sign = -1.0
                else:
                    continue
        else:
            cp_acct = tr.aggressor_account_id
            cp_sign = 1.0 if tr.aggressor_side == "buy" else -1.0

        cp_fills[cp_acct].append((tr, cp_sign))
        cp_symbols[cp_acct].add(tr.symbol)

    profiles: Dict[str, AccountToxicityProfile] = {}

    for acct in sorted(cp_fills.keys()):
        fills = cp_fills[acct]
        syms = sorted(cp_symbols[acct])
        sym_label = syms[0] if len(syms) == 1 else "MULTI"

        markout_by_h: Dict[int, Optional[float]] = {}
        count_by_h: Dict[int, int] = {}

        primary_markouts: List[float] = []
        primary_weights: List[float] = []
        primary_exec_edges: List[float] = []
        primary_as_usd = 0.0
        primary_ntl_usd = 0.0

        for h in all_horizons:
            h_markouts: List[float] = []
            h_weights: List[float] = []

            for tr, cp_sign in fills:
                t_exec = int(tr.ts_ms)
                t_eff = tr.effective_ts_ms
                # STRICT CAUSAL MATURITY GATE (respecting both exchange event clock & arrival latency):
                # Fill must have arrived (t_eff <= as_of) AND post-fill horizon must have matured (t_exec + h <= as_of).
                if t_eff > as_of or t_exec + h > as_of:
                    continue
                if tr.symbol not in mid_map:
                    continue
                m_ts, m_px = mid_map[tr.symbol]
                if m_ts.size == 0:
                    continue

                m0 = _lookup_price_at_or_before(m_ts, m_px, t_exec)
                if m0 is None:
                    m0 = tr.mid_px if tr.mid_px is not None else float(tr.price)
                mh = _lookup_price_at_or_before(m_ts, m_px, t_exec + h)
                if mh is None or m0 <= 0.0:
                    continue

                mk_bp = cp_sign * ((mh - m0) / m0) * 1e4
                ntl = tr.notional_usd
                h_markouts.append(mk_bp)
                h_weights.append(ntl)

                if h == primary_h:
                    exec_edge_bp = cp_sign * ((mh - float(tr.price)) / float(tr.price)) * 1e4
                    primary_markouts.append(mk_bp)
                    primary_weights.append(ntl)
                    primary_exec_edges.append(exec_edge_bp)
                    primary_as_usd += cp_sign * float(tr.qty) * (mh - m0)
                    primary_ntl_usd += ntl

            count_by_h[h] = len(h_markouts)
            if h_markouts:
                w_arr = np.asarray(h_weights, dtype=np.float64)
                m_arr = np.asarray(h_markouts, dtype=np.float64)
                w_sum = float(np.sum(w_arr))
                markout_by_h[h] = float(np.sum(w_arr * m_arr) / w_sum) if w_sum > 0.0 else float(np.mean(m_arr))
            else:
                markout_by_h[h] = None

        n_eval = len(primary_markouts)
        if n_eval > 0:
            w_arr = np.asarray(primary_weights, dtype=np.float64)
            m_arr = np.asarray(primary_markouts, dtype=np.float64)
            e_arr = np.asarray(primary_exec_edges, dtype=np.float64)
            w_sum = float(np.sum(w_arr))
            primary_mk_bp = float(np.sum(w_arr * m_arr) / w_sum) if w_sum > 0.0 else float(np.mean(m_arr))
            primary_exec_bp = float(np.sum(w_arr * e_arr) / w_sum) if w_sum > 0.0 else float(np.mean(e_arr))
            hit_rate = float(np.mean(m_arr > 0.0))

            if n_eval >= 2:
                sd_m = float(np.std(m_arr, ddof=1))
                if sd_m > 1e-9:
                    t_stat = primary_mk_bp / (sd_m / math.sqrt(float(n_eval)))
                elif abs(primary_mk_bp) > 1e-9:
                    sgn = 1.0 if primary_mk_bp > 0.0 else -1.0
                    t_stat = sgn * min(20.0, abs(primary_mk_bp) * math.sqrt(float(n_eval)))
                else:
                    t_stat = 0.0
            else:
                t_stat = 0.0
        else:
            primary_mk_bp = 0.0
            primary_exec_bp = 0.0
            hit_rate = 0.0
            t_stat = 0.0

        # Bounded toxicity score [0, 100]
        sample_conf = min(1.0, float(n_eval) / float(cfg.min_fills_for_classification))
        u_m = _clip(primary_mk_bp / 15.0)
        u_t = _clip(t_stat / 4.0)
        u_h = _clip((hit_rate - 0.50) / 0.40)
        tox_score = _clip(100.0 * sample_conf * (0.55 * u_m + 0.25 * u_t + 0.20 * u_h), 0.0, 100.0)

        mk_1s = markout_by_h.get(1_000)
        # 4-tier classification
        if n_eval < int(cfg.min_fills_for_classification):
            if n_eval > 0 and primary_mk_bp < float(cfg.neutral_markout_bp):
                cls = ToxicityClassification.BENIGN_RETAIL
            else:
                cls = ToxicityClassification.NEUTRAL_FLOW
        else:
            fast_sniper_trigger = (
                mk_1s is not None
                and mk_1s >= 0.8 * float(cfg.sniper_markout_bp)
                and primary_mk_bp >= 0.8 * float(cfg.sniper_markout_bp)
                and t_stat >= float(cfg.sniper_min_t_stat)
            )
            if (
                primary_mk_bp >= float(cfg.sniper_markout_bp)
                and (t_stat >= float(cfg.sniper_min_t_stat) or hit_rate >= 0.70)
            ) or fast_sniper_trigger:
                cls = ToxicityClassification.TOXIC_LATENCY_SNIPER
            elif primary_mk_bp >= float(cfg.sharp_markout_bp) and (t_stat >= 1.5 or hit_rate >= 0.55):
                cls = ToxicityClassification.SHARP_INFORMED
            elif primary_mk_bp >= float(cfg.neutral_markout_bp):
                cls = ToxicityClassification.NEUTRAL_FLOW
            else:
                cls = ToxicityClassification.BENIGN_RETAIL

        # Advisory spread-widening & fee-tier recommendations for IntafacedHouseMM (advisory_only=True)
        if cls == ToxicityClassification.TOXIC_LATENCY_SNIPER:
            widen_mult = _clip(1.0 + max(0.0, primary_mk_bp) / 5.0, 2.0, 4.0)
            spread_add = max(4.0, round(primary_mk_bp * 1.25, 2))
            fee_tier = "TOXIC_SNIPER_SURCHARGE_REVIEW"
            fee_delta_bp = 4.0
            guidance = (
                f"ADVISORY ONLY: Account {acct} shows persistent +{primary_mk_bp:.1f} bp ({primary_h/1000:.0f}s) "
                f"adverse selection (t={t_stat:.2f}, hit={hit_rate*100:.0f}%). Recommend IntafacedHouseMM operator "
                f"tighten ToxicityConfig.lead_lag_pull_bp, evaluate {widen_mult:.2f}x spread widening (+{spread_add:.1f} bp), "
                f"and submit account for +{fee_delta_bp:.1f} bp taker fee-tier / speed-bump compliance review."
            )
        elif cls == ToxicityClassification.SHARP_INFORMED:
            widen_mult = _clip(1.0 + max(0.0, primary_mk_bp) / 8.0, 1.5, 2.5)
            spread_add = max(2.0, round(primary_mk_bp * 0.75, 2))
            fee_tier = "INFORMED_TAKER_REVIEW"
            fee_delta_bp = 1.5
            guidance = (
                f"ADVISORY ONLY: Account {acct} exhibits sharp informed flow (+{primary_mk_bp:.1f} bp markout). "
                f"Recommend IntafacedHouseMM review {widen_mult:.2f}x protective spread widening (+{spread_add:.1f} bp) "
                f"and standard-to-informed taker fee tier (+{fee_delta_bp:.1f} bp) review."
            )
        elif cls == ToxicityClassification.NEUTRAL_FLOW:
            widen_mult = 1.15 if primary_mk_bp >= float(cfg.neutral_markout_bp) else 1.0
            spread_add = 1.0 if primary_mk_bp >= float(cfg.neutral_markout_bp) else 0.0
            fee_tier = "STANDARD_TIER"
            fee_delta_bp = 0.0
            guidance = (
                f"ADVISORY ONLY: Account {acct} is classified NEUTRAL_FLOW ({primary_mk_bp:+.1f} bp over {n_eval} "
                f"matured fills). Keep IntafacedHouseMM at standard quoting parameters and continue monitoring."
            )
        else:
            widen_mult = 1.0
            spread_add = 0.0
            fee_tier = "RETAIL_PREFERRED_FLOW"
            fee_delta_bp = 0.0
            guidance = (
                f"ADVISORY ONLY: Account {acct} is benign retail / non-toxic flow ({primary_mk_bp:+.1f} bp markout). "
                f"Safe for tightest competitive IntafacedHouseMM quoting and retail maker-incentive eligibility."
            )

        profiles[acct] = AccountToxicityProfile(
            account_id=acct,
            symbol=sym_label,
            as_of_ms=as_of,
            classification=cls,
            toxicity_score=tox_score,
            evaluated_fill_count=n_eval,
            total_prior_fill_count=len(fills),
            evaluated_notional_usd=primary_ntl_usd,
            primary_horizon_ms=primary_h,
            primary_markout_bp=primary_mk_bp,
            primary_execution_edge_bp=primary_exec_bp,
            markout_by_horizon_bp=markout_by_h,
            evaluated_fills_by_horizon=count_by_h,
            markout_t_stat=t_stat,
            positive_markout_hit_rate=hit_rate,
            adverse_selection_usd=primary_as_usd,
            advisory_spread_widen_mult=widen_mult,
            advisory_spread_add_bp=spread_add,
            advisory_fee_tier=fee_tier,
            advisory_taker_fee_delta_bp=fee_delta_bp,
            advisory_mm_guidance=guidance,
            advisory_only=True,
        )

    return profiles


# ------------------------------------------------------------------------------------------------ Unified Report
def compute_public_tape_vpin(
    public_trades: Sequence[Mapping[str, Any]],
    as_of_ms: int,
    *,
    bucket_notional_usd: float,
    n_buckets: int = 50,
) -> Optional[float]:
    """Volume-synchronized probability of informed trading from the PUBLIC tape (aggressor side as printed).

    Trades with ts_ms <= as_of_ms are packed in order into equal-notional buckets (a trade spanning a boundary is split);
    VPIN = mean over the last `n_buckets` full buckets of |buy - sell| / bucket. None until one bucket is full.
    """
    if not _is_int_strict(as_of_ms) or not _is_finite_pos(bucket_notional_usd) or not _is_int_strict(n_buckets) or n_buckets < 1:
        raise ValueError("as_of_ms int, bucket_notional_usd > 0 and n_buckets >= 1 are required")
    rows = []
    for t in public_trades:
        if not isinstance(t, Mapping):
            raise TypeError("public_trades entries must be mappings")
        ts, px, qty, side = t.get("ts_ms"), t.get("price"), t.get("qty", t.get("size")), t.get("aggressor_side")
        if not _is_int_strict(ts) or not _is_finite_pos(px) or not _is_finite_pos(qty) or side not in VALID_SIDES:
            raise ValueError(f"invalid public trade {t!r}")
        if int(ts) <= int(as_of_ms):
            rows.append((int(ts), float(px) * float(qty), side))
    rows.sort(key=lambda r: r[0])
    imbalances: List[float] = []
    buy = sell = 0.0
    cap = float(bucket_notional_usd)
    for _ts, ntl, side in rows:
        while ntl > 0.0:
            room = cap - (buy + sell)
            take = min(room, ntl)
            if side == "buy":
                buy += take
            else:
                sell += take
            ntl -= take
            if buy + sell >= cap * (1 - 1e-12):
                imbalances.append(abs(buy - sell) / cap)
                buy = sell = 0.0
    if not imbalances:
        return None
    recent = imbalances[-int(n_buckets):]
    return float(sum(recent) / len(recent))


def score_own_fill_toxicity(
    own_fills: Sequence[Mapping[str, Any]],
    mid_series: PriceSeriesInput,
    as_of_ms: int,
    *,
    public_trades: Sequence[Mapping[str, Any]] = (),
    horizon_ms: int = 5_000,
    vpin_bucket_notional_usd: float = 50_000.0,
    vpin_buckets: int = 50,
    adverse_markout_scale_bp: float = 10.0,
) -> Dict[str, Dict[str, Any]]:
    """House-MM toxicity per symbol from APEX's OWN fills and the public tape only (W62 A10b, three-plane safe).

    own_fills: {"ts_ms", "symbol", "side" (APEX's side), "qty", "price"}. A fill counts once `ts_ms + horizon_ms <= as_of_ms`.
    markout_bp = side_sign x (mid(t + h) - mid(t)) / mid(t) x 1e4 (positive = good for APEX); adverse_bp = max(0, -mean).
    toxic_score = 0.5 x min(1, adverse_bp / adverse_markout_scale_bp) + 0.5 x VPIN (VPIN alone when no fill matured,
    adverse part alone when the tape has no full bucket). Feeds IntafacedHouseMM.compute_quotes(toxic_score=...).
    """
    if not _is_int_strict(as_of_ms) or int(as_of_ms) < 0 or not _is_int_strict(horizon_ms) or horizon_ms <= 0:
        raise ValueError("as_of_ms >= 0 and horizon_ms > 0 must be ints")
    as_of = int(as_of_ms)
    fills = []
    for f in own_fills:
        if not isinstance(f, Mapping):
            raise TypeError("own_fills entries must be mappings")
        ts, sym, side, qty, px = f.get("ts_ms"), f.get("symbol"), f.get("side"), f.get("qty"), f.get("price")
        if not _is_int_strict(ts) or not isinstance(sym, str) or not sym.strip() or side not in VALID_SIDES \
                or not _is_finite_pos(qty) or not _is_finite_pos(px):
            raise ValueError(f"invalid own fill {f!r}")
        if int(ts) + int(horizon_ms) <= as_of:
            fills.append((int(ts), sym, side, float(qty) * float(px)))
    symbols = sorted({f[1] for f in fills} | {str(t.get("symbol")) for t in public_trades if isinstance(t, Mapping)
                                              and isinstance(t.get("symbol"), str)})
    mid_map = _normalize_price_series_by_symbol(mid_series, symbols, as_of_ms=as_of) if symbols else {}
    out: Dict[str, Dict[str, Any]] = {}
    for sym in symbols:
        marks, weights = [], []
        if sym in mid_map:
            m_ts, m_px = mid_map[sym]
            for ts, fsym, side, ntl in fills:
                if fsym != sym or m_ts.size == 0:
                    continue
                m0 = _lookup_price_at_or_before(m_ts, m_px, ts)
                mh = _lookup_price_at_or_before(m_ts, m_px, ts + int(horizon_ms))
                if m0 is None or mh is None or m0 <= 0.0:
                    continue
                marks.append((1.0 if side == "buy" else -1.0) * (mh - m0) / m0 * 1e4)
                weights.append(ntl)
        tape = [t for t in public_trades if isinstance(t, Mapping) and t.get("symbol", sym) == sym]
        vpin = compute_public_tape_vpin(tape, as_of, bucket_notional_usd=vpin_bucket_notional_usd, n_buckets=vpin_buckets)
        mean_mk = float(np.average(marks, weights=weights)) if marks else None
        adverse = None if mean_mk is None else max(0.0, -mean_mk)
        parts = []
        if adverse is not None:
            parts.append(min(1.0, adverse / float(adverse_markout_scale_bp)))
        if vpin is not None:
            parts.append(vpin)
        score = None if not parts else (0.5 * parts[0] + 0.5 * parts[1] if len(parts) == 2 else parts[0])
        out[sym] = {
            "symbol": sym,
            "own_fills_matured": len(marks),
            "own_markout_bp": _json_float(mean_mk, 4),
            "adverse_selection_bp": _json_float(adverse, 4),
            "public_vpin": _json_float(vpin, 6),
            "toxic_score": _json_float(score, 6),
            "inputs": "APEX_OWN_FILLS+PUBLIC_TAPE",
        }
    return out


def _infer_as_of_ms(
    order_events: Sequence[OrderEvent],
    trade_events: Sequence[TradeEvent],
    mark_series: Optional[PriceSeriesInput],
    mid_series: Optional[PriceSeriesInput],
) -> int:
    max_ts = 0
    for ev in order_events:
        max_ts = max(max_ts, ev.effective_ts_ms)
    for tr in trade_events:
        max_ts = max(max_ts, tr.effective_ts_ms)
    for series in (mark_series, mid_series):
        if series is None:
            continue
        seqs = series.values() if isinstance(series, Mapping) else (series,)
        for seq in seqs:
            for item in seq:
                if isinstance(item, Mapping):
                    ts = item.get("ts_ms", item.get("timestamp_ms", 0))
                elif isinstance(item, (tuple, list)) and len(item) >= 2:
                    ts = item[0]
                else:
                    ts = 0
                if _is_int_strict(ts):
                    max_ts = max(max_ts, int(ts))
    return max_ts


def _alerts_from_toxicity_profiles(profiles: Mapping[str, AccountToxicityProfile]) -> List[SurveillanceAlert]:
    alerts: List[SurveillanceAlert] = []
    for acct, prof in sorted(profiles.items()):
        if prof.classification not in (
            ToxicityClassification.TOXIC_LATENCY_SNIPER,
            ToxicityClassification.SHARP_INFORMED,
        ):
            continue
        if prof.classification == ToxicityClassification.TOXIC_LATENCY_SNIPER:
            sev = SeverityTier.CRITICAL_REVIEW if prof.toxicity_score >= 80.0 else SeverityTier.ALERT
            alert_type = "TOXIC_LATENCY_SNIPER"
        else:
            sev = SeverityTier.ALERT if prof.toxicity_score >= 60.0 else SeverityTier.WATCH
            alert_type = "SHARP_INFORMED_FLOW"

        win_start = max(0, prof.as_of_ms - max(prof.primary_horizon_ms, 30_000))
        alerts.append(
            SurveillanceAlert(
                alert_id=_deterministic_alert_id("TOXIC_SNIPING", [prof.symbol, acct, prof.as_of_ms, alert_type]),
                engine="TOXIC_SNIPING",
                alert_type=alert_type,
                severity=sev,
                score=prof.toxicity_score,
                symbol=prof.symbol,
                accounts=(acct,),
                window_start_ms=win_start,
                window_end_ms=prof.as_of_ms,
                summary=(
                    f"Account {acct} classified {prof.classification.value} on {prof.symbol} "
                    f"(markout={prof.primary_markout_bp:+.1f} bp at +{prof.primary_horizon_ms/1000:.0f}s "
                    f"across {prof.evaluated_fill_count} fills, t={prof.markout_t_stat:.2f}, "
                    f"adverse_selection=${prof.adverse_selection_usd:,.2f})."
                ),
                evidence=prof.to_dict(),
                recommended_actions=(
                    prof.advisory_mm_guidance,
                    f"Review exchange fee tier ({prof.advisory_fee_tier}, delta {prof.advisory_taker_fee_delta_bp:+.1f} bp).",
                ),
                advisory_only=True,
            )
        )
    alerts.sort(key=lambda a: (-_SEVERITY_RANK[a.severity], -a.score, a.alert_id))
    return alerts


def run_exchange_surveillance_report(
    *,
    order_events: Sequence[OrderEvent] = (),
    trade_events: Sequence[TradeEvent] = (),
    mark_series: Optional[PriceSeriesInput] = None,
    mid_series: Optional[PriceSeriesInput] = None,
    settlement_timestamps_ms: Sequence[int] = (),
    as_of_ms: Optional[int] = None,
    venue: str = "intafaced",
    house_mm_accounts: Optional[Sequence[str]] = None,
    horizon_ms: int = 5_000,
    spoofing_config: Optional[SpoofingConfig] = None,
    wash_config: Optional[WashTradeConfig] = None,
    settlement_config: Optional[SettlementMarkingConfig] = None,
    toxicity_config: Optional[ToxicityScoringConfig] = None,
) -> Dict[str, Any]:
    """Run all 4 surveillance engines deterministically and return an advisory-only, JSON-safe unified report."""
    if not isinstance(venue, str) or not venue.strip():
        raise ValueError(f"venue must be a non-empty string, got {venue!r}")

    eff_as_of_ms = (
        int(as_of_ms)
        if as_of_ms is not None
        else _infer_as_of_ms(order_events, trade_events, mark_series, mid_series)
    )
    if not _is_int_strict(eff_as_of_ms) or eff_as_of_ms < 0:
        raise ValueError(f"as_of_ms must be int >= 0, got {eff_as_of_ms!r}")

    eff_mid_series = mid_series if mid_series is not None else mark_series
    eff_mark_series = mark_series if mark_series is not None else mid_series

    spoof_alerts = detect_spoofing_and_layering(order_events, trade_events, config=spoofing_config)
    wash_alerts = detect_wash_trade_rings(trade_events, config=wash_config)
    settle_alerts = (
        detect_settlement_marking(
            trade_events, eff_mark_series, settlement_timestamps_ms, config=settlement_config
        )
        if (eff_mark_series is not None and settlement_timestamps_ms)
        else []
    )

    tox_cfg = toxicity_config or ToxicityScoringConfig(horizon_ms=int(horizon_ms))
    tox_profiles = (
        score_account_toxicity_causal(
            trade_events,
            eff_mid_series,
            eff_as_of_ms,
            house_mm_accounts=house_mm_accounts,
            config=tox_cfg,
        )
        if eff_mid_series is not None and house_mm_accounts  # W62 A10b: only fills against APEX's own MM accounts
        else {}
    )
    tox_alerts = _alerts_from_toxicity_profiles(tox_profiles)

    all_alerts = sorted(
        [*spoof_alerts, *wash_alerts, *settle_alerts, *tox_alerts],
        key=lambda a: (-_SEVERITY_RANK[a.severity], -a.score, a.alert_id),
    )

    counts_by_severity = {tier.value: 0 for tier in SeverityTier}
    counts_by_engine = {
        "SPOOFING_LAYERING": len(spoof_alerts),
        "WASH_TRADE_RING": len(wash_alerts),
        "SETTLEMENT_MARKING": len(settle_alerts),
        "TOXIC_SNIPING": len(tox_alerts),
    }
    for a in all_alerts:
        counts_by_severity[a.severity.value] += 1

    overall_sev = SeverityTier.INFO
    for a in all_alerts:
        if _SEVERITY_RANK[a.severity] > _SEVERITY_RANK[overall_sev]:
            overall_sev = a.severity

    # House-MM advisory recommendations (strictly advisory_only=True)
    house_mm_advisories: List[Dict[str, Any]] = []
    for acct, prof in sorted(
        tox_profiles.items(),
        key=lambda kv: (-kv[1].toxicity_score, kv[0]),
    ):
        if prof.classification in (
            ToxicityClassification.TOXIC_LATENCY_SNIPER,
            ToxicityClassification.SHARP_INFORMED,
        ):
            house_mm_advisories.append(
                {
                    "account_id": acct,
                    "symbol": prof.symbol,
                    "classification": prof.classification.value,
                    "primary_markout_bp": _json_float(prof.primary_markout_bp, 4),
                    "adverse_selection_usd": _json_float(prof.adverse_selection_usd, 4),
                    "advisory_spread_widen_mult": _json_float(prof.advisory_spread_widen_mult, 4),
                    "advisory_spread_add_bp": _json_float(prof.advisory_spread_add_bp, 4),
                    "advisory_fee_tier": prof.advisory_fee_tier,
                    "advisory_taker_fee_delta_bp": _json_float(prof.advisory_taker_fee_delta_bp, 4),
                    "guidance": prof.advisory_mm_guidance,
                    "advisory_only": True,
                }
            )

    sniper_count = sum(
        1 for p in tox_profiles.values() if p.classification == ToxicityClassification.TOXIC_LATENCY_SNIPER
    )
    sharp_count = sum(
        1 for p in tox_profiles.values() if p.classification == ToxicityClassification.SHARP_INFORMED
    )
    total_trade_notional = sum(tr.notional_usd for tr in trade_events)
    symbols_covered = sorted({ev.symbol for ev in order_events} | {tr.symbol for tr in trade_events})

    # Plain-English institutional executive narrative
    if not all_alerts:
        narrative = (
            f"Exchange surveillance sweep on {venue} (as_of_ms={eff_as_of_ms}) across "
            f"{len(order_events)} order events and {len(trade_events)} trades (${total_trade_notional:,.2f} notional) "
            f"completed CLEAN (overall severity: INFO). Zero spoofing/layering alerts, zero wash-trade rings, "
            f"zero settlement-marking anomalies, and zero toxic latency snipers detected. All outputs are advisory only."
        )
    else:
        parts = [
            (
                f"Exchange surveillance sweep on {venue} (as_of_ms={eff_as_of_ms}) flagged "
                f"{len(all_alerts)} advisory finding(s) — overall severity: {overall_sev.value} "
                f"(CRITICAL_REVIEW={counts_by_severity['CRITICAL_REVIEW']}, "
                f"ALERT={counts_by_severity['ALERT']}, WATCH={counts_by_severity['WATCH']})."
            )
        ]
        if spoof_alerts:
            top = spoof_alerts[0]
            parts.append(
                f"Spoofing/Layering ({len(spoof_alerts)}): highest-risk account {top.accounts[0]} on {top.symbol} "
                f"scored {top.score:.1f}/100 ({top.severity.value})."
            )
        if wash_alerts:
            top = wash_alerts[0]
            parts.append(
                f"Wash-Trade Rings ({len(wash_alerts)}): top finding {top.alert_type} on {top.symbol} "
                f"involving {', '.join(top.accounts)} scored {top.score:.1f}/100 ({top.severity.value})."
            )
        if settle_alerts:
            top = settle_alerts[0]
            parts.append(
                f"Settlement Marking ({len(settle_alerts)}): top mark-stuffing event on {top.symbol} "
                f"scored {top.score:.1f}/100 ({top.severity.value})."
            )
        if sniper_count or sharp_count:
            parts.append(
                f"House-MM Flow Toxicity: {sniper_count} TOXIC_LATENCY_SNIPER and {sharp_count} SHARP_INFORMED "
                f"counterparty account(s) fingerprinted; advisory spread-widening and fee-tier recommendations issued "
                f"for IntafacedHouseMM operator review."
            )
        parts.append("All findings are strictly advisory (advisory_only=True); no live orders or accounts were modified.")
        narrative = " ".join(parts)

    # Deduplicated prioritized operator recommendations
    rec_seen: Set[str] = set()
    recommended_actions: List[str] = []
    for a in all_alerts:
        for r in a.recommended_actions:
            if r not in rec_seen:
                rec_seen.add(r)
                recommended_actions.append(r)

    badge_map = {
        SeverityTier.INFO: "CLEAR",
        SeverityTier.WATCH: "WATCH",
        SeverityTier.ALERT: "ELEVATED",
        SeverityTier.CRITICAL_REVIEW: "CRITICAL_REVIEW",
    }

    terminal_summary = {
        "badge": badge_map[overall_sev],
        "overall_severity": overall_sev.value,
        "venue": venue,
        "as_of_ms": eff_as_of_ms,
        "headline": (
            f"{venue.upper()} Surveillance: {overall_sev.value} — "
            f"{len(all_alerts)} alert(s) | {sniper_count} toxic sniper(s) | {len(wash_alerts)} wash ring(s)"
        ),
        "kpis": {
            "total_alerts": len(all_alerts),
            "critical_review_count": counts_by_severity[SeverityTier.CRITICAL_REVIEW.value],
            "alert_count": counts_by_severity[SeverityTier.ALERT.value],
            "watch_count": counts_by_severity[SeverityTier.WATCH.value],
            "spoofing_alerts": len(spoof_alerts),
            "wash_ring_alerts": len(wash_alerts),
            "settlement_marking_alerts": len(settle_alerts),
            "toxic_sniper_accounts": sniper_count,
            "sharp_informed_accounts": sharp_count,
            "evaluated_accounts": len(tox_profiles),
            "symbols_monitored": len(symbols_covered),
            "total_trade_notional_usd": _json_float(total_trade_notional, 2),
        },
        "top_alerts": [
            {
                "alert_id": a.alert_id,
                "engine": a.engine,
                "alert_type": a.alert_type,
                "severity": a.severity.value,
                "score": _json_float(a.score, 2),
                "symbol": a.symbol,
                "accounts": list(a.accounts),
                "summary": a.summary,
            }
            for a in all_alerts[:10]
        ],
        "toxic_counterparty_watchlist": [
            {
                "account_id": prof.account_id,
                "symbol": prof.symbol,
                "classification": prof.classification.value,
                "toxicity_score": _json_float(prof.toxicity_score, 2),
                "markout_1s_bp": _json_float(prof.markout_by_horizon_bp.get(1_000), 2),
                "markout_5s_bp": _json_float(prof.markout_by_horizon_bp.get(5_000), 2),
                "markout_30s_bp": _json_float(prof.markout_by_horizon_bp.get(30_000), 2),
                "advisory_spread_widen_mult": _json_float(prof.advisory_spread_widen_mult, 2),
                "advisory_fee_tier": prof.advisory_fee_tier,
            }
            for prof in sorted(tox_profiles.values(), key=lambda p: (-p.toxicity_score, p.account_id))
            if prof.classification
            in (ToxicityClassification.TOXIC_LATENCY_SNIPER, ToxicityClassification.SHARP_INFORMED)
        ],
        "recommended_actions": recommended_actions[:10],
        "advisory_only": True,
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "advisory_only": True,
        "order_path": "none",
        "venue": venue,
        "as_of_ms": eff_as_of_ms,
        "symbols": symbols_covered,
        "overall_severity": overall_sev.value,
        "alert_counts_by_severity": counts_by_severity,
        "alert_counts_by_engine": counts_by_engine,
        "alerts": [a.to_dict() for a in all_alerts],
        "spoofing_alerts": [a.to_dict() for a in spoof_alerts],
        "wash_trade_alerts": [a.to_dict() for a in wash_alerts],
        "settlement_marking_alerts": [a.to_dict() for a in settle_alerts],
        "toxicity_alerts": [a.to_dict() for a in tox_alerts],
        "account_toxicity_profiles": {k: v.to_dict() for k, v in sorted(tox_profiles.items())},
        "house_mm_advisories": house_mm_advisories,
        "executive_narrative": narrative,
        "terminal_summary": terminal_summary,
    }


__all__ = [
    "SCHEMA_VERSION",
    "VALID_SIDES",
    "VALID_ORDER_ACTIONS",
    "SeverityTier",
    "ToxicityClassification",
    "OrderEvent",
    "TradeEvent",
    "SurveillanceAlert",
    "AccountToxicityProfile",
    "SpoofingConfig",
    "WashTradeConfig",
    "SettlementMarkingConfig",
    "ToxicityScoringConfig",
    "detect_spoofing_and_layering",
    "detect_wash_trade_rings",
    "detect_settlement_marking",
    "score_account_toxicity_causal",
    "run_exchange_surveillance_report",
]
