"""APEX Live-Ready Multi-Sleeve Paper Shadow Runner & Telemetry Bridge.

Why this module exists:
- Connects APEX's merged 15-sleeve `StrategyStackOrchestrator` (`CentralBookNetter`),
  causal 4-state `classify_market_regime_causal` + `RegimeMetaAllocator` gross scaling,
  `IntafacedHouseMM` quote/toxicity telemetry, `ops_reconcile.attribute_pnl_waterfall`,
  and `ops_incident_sentinel.evaluate_desk_health` into ONE deterministic, tick-callable,
  fail-closed paper-shadow engine strictly offline.
- Eliminates unrealistic mid-price fills by simulating finite-depth L2 book walks (when
  order books are provided) or half-spread + size-impact crossing plus Hyperliquid's
  4.5 bp taker fee and exact hourly funding settlement on prior held positions.
- Enforces exact Decimal mark-to-market equity conservation verified on every tick via
  `ops_reconcile.attribute_pnl_waterfall()` (|residual| <= 1e-6 USD), atomic durable
  state persistence (`paper_stack_state.json`), and a tamper-evident SHA-256 hash-chained
  append-only journal (`paper_stack_journal.jsonl`).

Absolute fail-closed safety boundaries (`docs/GROUND_TRUTH.md` §0, §4, §6):
- `EXECUTION_MODE = "PAPER_SHADOW_ONLY"` and `live_orders_sent = 0` always.
- Refuses `live=True` anywhere with `PermissionError`.
- Refuses any `state_dir` pointing to or underneath `state/mainnet` with `PermissionError`.
- Zero network I/O, zero exchange signing, zero secret reads; strictly JSON-safe
  (`json.dumps(..., allow_nan=False)`).
- Full specification: `docs/pending/MULTI_SLEEVE_PAPER_RUNNER_SPEC.md`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

from apex import fsutil
from apex import ops_incident_sentinel as sentinel_mod
from apex import ops_reconcile as recon_mod
from apex.desk.intafaced_adapter import IntafacedHouseMM
from apex.fund.strategy_stack_orchestrator import (
    SleeveState,
    StackRiskLimits,
    StrategyStackOrchestrator,
)
from apex.strategies.regime_meta_allocator import (
    DEFAULT_REGIME_GROSS_SCALES,
    PROB_COLUMNS,
    REGIMES,
    classify_market_regime_causal,
)

# --------------------------------------------------------------------------- Constants

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA_VERSION: str = "1.0"
GENESIS_HASH: str = "0" * 64
DEFAULT_PAPER_STATE_DIR: Path = Path("state") / "paper" / "multi_sleeve_stack"
STATE_FILENAME: str = "paper_stack_state.json"
JOURNAL_FILENAME: str = "paper_stack_journal.jsonl"

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_TEN_THOUSAND = Decimal("10000")
_HUNDRED_THOUSAND = Decimal("100000")
_USD_QUANT = Decimal("0.00000001")   # 1e-8 USD exact accounting precision
_QTY_QUANT = Decimal("0.0000000001") # 1e-10 base-unit precision
_CLEAN_WEIGHT_EPS: float = 1e-10
_BTC_RETURN_BUFFER_MAX: int = 1024

# Deterministic bridge from regime_meta_allocator (4 regimes) -> StrategyStackOrchestrator (5 regimes).
MARKET_TO_STACK_REGIME: Dict[str, str] = {
    "CALM_CARRY": "CALM_CARRY",
    "TRENDING_MOMENTUM": "TRENDING_BREAKOUT",
    "CHOPPY_MEAN_REVERT": "DISLOCATION_DEPEG",
    "STRESS_LIQUIDATION": "VOL_SHOCK_CASCADE",
}

_REPO_ROOT: Path = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------- Safety & Validation Helpers


def _refuse_live(live: Any, context: str = "MultiSleevePaperRunner") -> None:
    """Fail-closed guard: strictly refuse any attempt to enable live execution."""
    if live is not False:
        raise PermissionError(
            f"fail-closed: {context} is strictly {EXECUTION_MODE}; live={live!r} is forbidden"
        )


def _has_state_mainnet_segment(parts: Sequence[str]) -> bool:
    norm = [str(p).strip().lower() for p in parts if str(p).strip()]
    for idx in range(len(norm) - 1):
        if norm[idx] == "state" and norm[idx + 1] == "mainnet":
            return True
    return False


def validate_paper_state_dir(state_dir: Union[str, Path]) -> Path:
    """Validate and canonicalize `state_dir`, strictly refusing any path under `state/mainnet`."""
    if state_dir is None or isinstance(state_dir, bool):
        raise ValueError("state_dir must be a valid non-empty filesystem path")
    raw_str = str(state_dir).strip()
    if not raw_str:
        raise ValueError("state_dir must not be empty")

    raw_path = Path(raw_str)
    # Check both raw lexical path and fully resolved path (catches `state/paper/../mainnet`, casing, symlinks).
    lexical_norm = Path(os.path.normpath(raw_str))
    resolved = raw_path.expanduser().resolve(strict=False)
    mainnet_root = (_REPO_ROOT / "state" / "mainnet").resolve(strict=False)

    if (
        _has_state_mainnet_segment(raw_path.parts)
        or _has_state_mainnet_segment(lexical_norm.parts)
        or _has_state_mainnet_segment(resolved.parts)
        or resolved == mainnet_root
        or mainnet_root in resolved.parents
    ):
        raise PermissionError(
            f"fail-closed: MultiSleevePaperRunner strictly refuses state_dir under state/mainnet "
            f"(got {raw_str!r} -> {str(resolved)!r})"
        )
    return resolved


def _to_decimal(value: Any, name: str = "value") -> Decimal:
    """Parse finite numeric value into exact Decimal; rejects bool, None, NaN, and Inf."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name}: expected finite number, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, (float, np.floating)):
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError(f"{name}: non-finite float {value!r}")
        dec = Decimal(str(fval))
    elif isinstance(value, (np.integer,)):
        dec = Decimal(int(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{name}: empty numeric string")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{name}: invalid decimal string {value!r}") from exc
    else:
        raise ValueError(f"{name}: unsupported numeric type {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name}: non-finite decimal {dec!r}")
    return dec


def _q_usd(val: Decimal) -> Decimal:
    q = val.quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
    return _ZERO if q == _ZERO else q


def _q_qty(val: Decimal) -> Decimal:
    q = val.quantize(_QTY_QUANT, rounding=ROUND_HALF_EVEN)
    return _ZERO if q == _ZERO else q


def _dec_float(val: Decimal, digits: Optional[int] = None) -> float:
    fval = float(val)
    if not math.isfinite(fval):
        raise ValueError(f"non-finite float from decimal {val!r}")
    if digits is not None:
        fval = round(fval, digits)
    return 0.0 if fval == 0.0 else fval


def _clean_float(val: Any, digits: Optional[int] = None) -> float:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"expected finite number, got {val!r}")
    fval = float(val)
    if not math.isfinite(fval):
        raise ValueError(f"non-finite float: {val!r}")
    if digits is not None:
        fval = round(fval, digits)
    return 0.0 if fval == 0.0 else fval


def _sanitize_json(obj: Any) -> Any:
    """Recursively convert structures to strict JSON-safe primitives (rejects NaN/Inf)."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        return _dec_float(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        fval = float(obj)
        if not math.isfinite(fval):
            raise ValueError(f"non-finite float in JSON payload: {obj!r}")
        return 0.0 if fval == 0.0 else fval
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    raise TypeError(f"unsupported non-JSON value type: {type(obj).__name__}")


def _canonical_json_bytes(obj: Any) -> bytes:
    """Deterministic canonical UTF-8 JSON bytes with strict allow_nan=False."""
    clean = _sanitize_json(obj)
    return json.dumps(clean, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _parse_utc_timestamp(ts_utc: Union[str, datetime, int, float], name: str = "ts_utc") -> Tuple[str, float, str]:
    """Parse UTC timestamp into `(iso_utc_z, epoch_seconds, utc_date_str)`."""
    if isinstance(ts_utc, bool) or ts_utc is None:
        raise ValueError(f"{name}: missing or invalid timestamp {ts_utc!r}")
    if isinstance(ts_utc, datetime):
        dt_val = ts_utc if ts_utc.tzinfo is not None else ts_utc.replace(tzinfo=timezone.utc)
        dt_utc = dt_val.astimezone(timezone.utc)
    elif isinstance(ts_utc, (int, float, np.integer, np.floating)):
        fval = float(ts_utc)
        if not math.isfinite(fval):
            raise ValueError(f"{name}: non-finite epoch timestamp {ts_utc!r}")
        dt_utc = datetime.fromtimestamp(fval, tz=timezone.utc)
    elif isinstance(ts_utc, str):
        text = ts_utc.strip()
        if not text:
            raise ValueError(f"{name}: empty timestamp string")
        norm = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        dt_val = datetime.fromisoformat(norm)
        dt_utc = dt_val.astimezone(timezone.utc) if dt_val.tzinfo is not None else dt_val.replace(tzinfo=timezone.utc)
    else:
        raise TypeError(f"{name}: unsupported timestamp type {type(ts_utc).__name__}")

    epoch_s = float(dt_utc.timestamp())
    if dt_utc.microsecond:
        iso_z = dt_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    else:
        iso_z = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    return iso_z, epoch_s, dt_utc.strftime("%Y-%m-%d")


def _hl_tick_size(mid: float) -> float:
    """Hyperliquid 5-significant-figure tick size (`docs/GROUND_TRUTH.md` §1.1)."""
    if not math.isfinite(mid) or mid <= 0.0:
        raise ValueError(f"mid must be finite and > 0, got {mid!r}")
    return float(10.0 ** (math.floor(math.log10(mid)) - 4))


# --------------------------------------------------------------------------- Dataclasses


@dataclass(frozen=True)
class PaperStackConfig:
    """Configuration for the fail-closed Multi-Sleeve Paper Shadow Runner."""

    initial_equity_usd: float = 250_000.0
    max_gross: float = 2.0
    max_net: float = 0.25
    max_coin: float = 0.05
    max_venue_share: float = 0.35
    dd_hard_stop: float = 0.10
    max_day_loss: Optional[float] = None
    min_order_usd: float = 10.0

    # Execution realism (docs/GROUND_TRUTH.md §1.1, §6.2 — NEVER mid fills)
    taker_fee_bp: float = 4.5
    default_spread_bp: float = 4.0
    min_spread_bp: float = 0.5
    depth_impact_bp_per_100k: float = 0.5
    max_open_slippage_bp: float = 100.0
    perp_leverage: float = 5.0

    # Freshness & funding conventions
    max_snapshot_age_s: float = 30.0
    scale_funding_by_elapsed_hours: bool = True

    # Orchestrator & RegimeMetaAllocator settings
    include_sim_sleeves: bool = False
    apply_meta_regime_gross_scale: bool = True
    regime_realized_vol_window: int = 24
    regime_trend_window: int = 72
    regime_stress_vol_z: float = 2.0
    regime_vol_baseline_window: Optional[int] = None
    regime_prob_ema_alpha: float = 0.35

    # IntafacedHouseMM read-only telemetry parameters
    house_mm_symbol: str = "BTC"
    house_mm_insurance_fund_usd: float = 50_000.0

    # Reconciliation tolerance
    pnl_residual_tol_usd: float = 1e-6

    # Absolute fail-closed safety guards
    execution_mode: str = EXECUTION_MODE
    live: bool = False

    def __post_init__(self) -> None:
        _refuse_live(self.live, context="PaperStackConfig")
        if self.execution_mode != EXECUTION_MODE:
            raise PermissionError(
                f"fail-closed: PaperStackConfig.execution_mode must be {EXECUTION_MODE!r}, got {self.execution_mode!r}"
            )
        for name in (
            "initial_equity_usd",
            "max_gross",
            "max_coin",
            "dd_hard_stop",
            "min_spread_bp",
            "default_spread_bp",
            "max_open_slippage_bp",
            "perp_leverage",
            "max_snapshot_age_s",
            "pnl_residual_tol_usd",
        ):
            val = float(getattr(self, name))
            if not math.isfinite(val) or val <= 0.0:
                raise ValueError(f"{name} must be finite and > 0, got {val!r}")
        for name in ("max_net", "min_order_usd", "taker_fee_bp", "depth_impact_bp_per_100k", "house_mm_insurance_fund_usd"):
            val = float(getattr(self, name))
            if not math.isfinite(val) or val < 0.0:
                raise ValueError(f"{name} must be finite and >= 0, got {val!r}")
        if not math.isfinite(float(self.max_venue_share)) or not (0.0 < float(self.max_venue_share) <= 1.0):
            raise ValueError(f"max_venue_share must be in (0, 1], got {self.max_venue_share!r}")
        if self.default_spread_bp < self.min_spread_bp:
            raise ValueError(
                f"default_spread_bp ({self.default_spread_bp}) must be >= min_spread_bp ({self.min_spread_bp})"
            )
        if self.max_day_loss is not None:
            mdl = float(self.max_day_loss)
            if not math.isfinite(mdl) or not (0.0 < mdl <= 1.0):
                raise ValueError(f"max_day_loss must be None or in (0, 1], got {self.max_day_loss!r}")
        if self.regime_realized_vol_window < 2 or self.regime_trend_window < 2:
            raise ValueError("regime_realized_vol_window and regime_trend_window must be >= 2")
        if self.regime_vol_baseline_window is not None and self.regime_vol_baseline_window < 2:
            raise ValueError("regime_vol_baseline_window must be None or >= 2")
        if not math.isfinite(float(self.regime_stress_vol_z)):
            raise ValueError(f"regime_stress_vol_z must be finite, got {self.regime_stress_vol_z!r}")
        if not (0.0 < float(self.regime_prob_ema_alpha) <= 1.0):
            raise ValueError(f"regime_prob_ema_alpha must be in (0, 1], got {self.regime_prob_ema_alpha!r}")
        if not isinstance(self.house_mm_symbol, str) or not self.house_mm_symbol.strip():
            raise ValueError("house_mm_symbol must be a non-empty string")

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "apply_meta_regime_gross_scale": bool(self.apply_meta_regime_gross_scale),
                "dd_hard_stop": self.dd_hard_stop,
                "default_spread_bp": self.default_spread_bp,
                "depth_impact_bp_per_100k": self.depth_impact_bp_per_100k,
                "execution_mode": EXECUTION_MODE,
                "house_mm_insurance_fund_usd": self.house_mm_insurance_fund_usd,
                "house_mm_symbol": self.house_mm_symbol,
                "include_sim_sleeves": bool(self.include_sim_sleeves),
                "initial_equity_usd": self.initial_equity_usd,
                "live": False,
                "max_coin": self.max_coin,
                "max_day_loss": self.max_day_loss,
                "max_gross": self.max_gross,
                "max_net": self.max_net,
                "max_open_slippage_bp": self.max_open_slippage_bp,
                "max_snapshot_age_s": self.max_snapshot_age_s,
                "max_venue_share": self.max_venue_share,
                "min_order_usd": self.min_order_usd,
                "min_spread_bp": self.min_spread_bp,
                "perp_leverage": self.perp_leverage,
                "pnl_residual_tol_usd": self.pnl_residual_tol_usd,
                "regime_prob_ema_alpha": self.regime_prob_ema_alpha,
                "regime_realized_vol_window": int(self.regime_realized_vol_window),
                "regime_stress_vol_z": self.regime_stress_vol_z,
                "regime_trend_window": int(self.regime_trend_window),
                "regime_vol_baseline_window": self.regime_vol_baseline_window,
                "scale_funding_by_elapsed_hours": bool(self.scale_funding_by_elapsed_hours),
                "taker_fee_bp": self.taker_fee_bp,
            }
        )


def _coerce_config(config: Optional[Union[PaperStackConfig, Mapping[str, Any]]]) -> PaperStackConfig:
    if config is None:
        return PaperStackConfig()
    if isinstance(config, PaperStackConfig):
        return config
    if isinstance(config, Mapping):
        return PaperStackConfig(**dict(config))
    raise TypeError(f"config must be PaperStackConfig, Mapping, or None, got {type(config).__name__}")


@dataclass(frozen=True)
class PaperTickResult:
    """Deterministic, strictly JSON-safe output of one paper-shadow tick."""

    seq: int
    ts_utc: str
    cycle_id: str
    execution_mode: str = EXECUTION_MODE
    live_orders_sent: int = 0
    freshness_ok: bool = False
    freshness_status: str = "UNKNOWN_TIMESTAMP"
    feed_age_s: Optional[float] = None
    market_regime: str = "CALM_CARRY"
    stack_regime: str = "CALM_CARRY"
    regime_probabilities: Dict[str, float] = field(default_factory=dict)
    regime_features: Dict[str, float] = field(default_factory=dict)
    meta_regime_gross_scale: float = 1.0
    halt_active: bool = False
    flatten_active: bool = False
    start_equity_usd: float = 0.0
    end_equity_usd: float = 0.0
    peak_equity_usd: float = 0.0
    drawdown_pct: float = 0.0
    day_return_pct: float = 0.0
    price_alpha_usd: float = 0.0
    funding_carry_usd: float = 0.0
    taker_fees_usd: float = 0.0
    slippage_impact_usd: float = 0.0
    net_pnl_usd: float = 0.0
    pnl_residual_usd: float = 0.0
    pnl_identity_holds: bool = True
    pre_net_gross: float = 0.0
    post_net_gross: float = 0.0
    net_exposure: float = 0.0
    max_coin_exposure: float = 0.0
    internalized_usd: float = 0.0
    netting_efficiency_pct: float = 0.0
    estimated_fee_savings_usd: float = 0.0
    roundtrip_lifecycle_savings_usd: float = 0.0
    active_sleeves: Tuple[str, ...] = ()
    positions_qty: Dict[str, float] = field(default_factory=dict)
    positions_usd: Dict[str, float] = field(default_factory=dict)
    positions_weight: Dict[str, float] = field(default_factory=dict)
    fills: Tuple[Dict[str, Any], ...] = ()
    rejected_tickets: Tuple[Dict[str, Any], ...] = ()
    risk_clips: Tuple[Dict[str, Any], ...] = ()
    pnl_waterfall: Dict[str, Any] = field(default_factory=dict)
    sentinel: Dict[str, Any] = field(default_factory=dict)
    house_mm: Dict[str, Any] = field(default_factory=dict)
    prev_hash: str = GENESIS_HASH
    entry_hash: str = ""

    def __post_init__(self) -> None:
        if self.execution_mode != EXECUTION_MODE:
            raise PermissionError(
                f"fail-closed: PaperTickResult.execution_mode must be {EXECUTION_MODE!r}, got {self.execution_mode!r}"
            )
        if self.live_orders_sent != 0 or isinstance(self.live_orders_sent, bool):
            raise PermissionError(
                f"fail-closed: PaperTickResult.live_orders_sent must always be 0, got {self.live_orders_sent!r}"
            )

    def to_payload_dict(self) -> Dict[str, Any]:
        """JSON-safe dictionary of tick payload fields (excluding hash envelope)."""
        return _sanitize_json(
            {
                "active_sleeves": list(self.active_sleeves),
                "cycle_id": self.cycle_id,
                "day_return_pct": self.day_return_pct,
                "drawdown_pct": self.drawdown_pct,
                "end_equity_usd": self.end_equity_usd,
                "estimated_fee_savings_usd": self.estimated_fee_savings_usd,
                "execution_mode": EXECUTION_MODE,
                "feed_age_s": self.feed_age_s,
                "fills": list(self.fills),
                "flatten_active": bool(self.flatten_active),
                "freshness_ok": bool(self.freshness_ok),
                "freshness_status": self.freshness_status,
                "funding_carry_usd": self.funding_carry_usd,
                "halt_active": bool(self.halt_active),
                "house_mm": self.house_mm,
                "internalized_usd": self.internalized_usd,
                "live_orders_sent": 0,
                "market_regime": self.market_regime,
                "max_coin_exposure": self.max_coin_exposure,
                "meta_regime_gross_scale": self.meta_regime_gross_scale,
                "net_exposure": self.net_exposure,
                "net_pnl_usd": self.net_pnl_usd,
                "netting_efficiency_pct": self.netting_efficiency_pct,
                "peak_equity_usd": self.peak_equity_usd,
                "pnl_identity_holds": bool(self.pnl_identity_holds),
                "pnl_residual_usd": self.pnl_residual_usd,
                "pnl_waterfall": self.pnl_waterfall,
                "positions_qty": self.positions_qty,
                "positions_usd": self.positions_usd,
                "positions_weight": self.positions_weight,
                "post_net_gross": self.post_net_gross,
                "pre_net_gross": self.pre_net_gross,
                "price_alpha_usd": self.price_alpha_usd,
                "regime_features": self.regime_features,
                "regime_probabilities": self.regime_probabilities,
                "rejected_tickets": list(self.rejected_tickets),
                "risk_clips": list(self.risk_clips),
                "roundtrip_lifecycle_savings_usd": self.roundtrip_lifecycle_savings_usd,
                "sentinel": self.sentinel,
                "seq": int(self.seq),
                "slippage_impact_usd": self.slippage_impact_usd,
                "stack_regime": self.stack_regime,
                "start_equity_usd": self.start_equity_usd,
                "taker_fees_usd": self.taker_fees_usd,
                "ts_utc": self.ts_utc,
            }
        )

    def to_dict(self) -> Dict[str, Any]:
        """Full JSON-safe dictionary including SHA-256 chain hashes."""
        out = self.to_payload_dict()
        out["prev_hash"] = self.prev_hash
        out["entry_hash"] = self.entry_hash
        return _sanitize_json(out)

    def to_json(self, indent: Optional[int] = None) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, allow_nan=False, indent=indent)


# --------------------------------------------------------------------------- L2 Book Walk Helper


def _parse_book_levels(raw_levels: Any, side_name: str) -> List[Tuple[Decimal, Decimal]]:
    if not isinstance(raw_levels, Sequence) or isinstance(raw_levels, (str, bytes)):
        raise ValueError(f"book {side_name} must be a sequence of price/size levels")
    levels: List[Tuple[Decimal, Decimal]] = []
    for idx, lvl in enumerate(raw_levels):
        if isinstance(lvl, Mapping):
            px_raw = lvl.get("px", lvl.get("price"))
            sz_raw = lvl.get("sz", lvl.get("size", lvl.get("qty")))
        elif isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
            px_raw, sz_raw = lvl[0], lvl[1]
        else:
            raise ValueError(f"book {side_name}[{idx}]: invalid level {lvl!r}")
        px = _to_decimal(px_raw, f"book.{side_name}[{idx}].px")
        sz = _to_decimal(sz_raw, f"book.{side_name}[{idx}].sz")
        if px <= _ZERO or sz < _ZERO:
            raise ValueError(f"book {side_name}[{idx}]: price must be > 0 and size >= 0")
        if sz > _ZERO:
            levels.append((px, sz))
    return levels


def _walk_l2_book(
    book: Mapping[str, Any],
    side: str,
    req_abs_qty: Decimal,
    mid_px: Decimal,
) -> Tuple[Optional[Decimal], Optional[Decimal], Decimal, Optional[str]]:
    """Walk finite-depth L2 book for `side` ('buy' walks asks asc, 'sell' walks bids desc).

    Returns `(filled_abs_qty, vwap_px, unfilled_abs_qty, reject_reason)`.
    Rejects crossed books or books whose top of book violates strict non-mid execution.
    """
    try:
        bids = sorted(_parse_book_levels(book.get("bids", ()), "bids"), key=lambda x: x[0], reverse=True)
        asks = sorted(_parse_book_levels(book.get("asks", ()), "asks"), key=lambda x: x[0])
    except ValueError as exc:
        return None, None, req_abs_qty, f"invalid_book:{exc}"

    if not bids or not asks:
        return None, None, req_abs_qty, "empty_book"
    if bids[0][0] >= asks[0][0]:
        return None, None, req_abs_qty, "crossed_book"
    if side == "buy" and asks[0][0] <= mid_px:
        return None, None, req_abs_qty, "invalid_ask_not_above_mid"
    if side == "sell" and bids[0][0] >= mid_px:
        return None, None, req_abs_qty, "invalid_bid_not_below_mid"

    levels = asks if side == "buy" else bids
    rem = req_abs_qty
    filled = _ZERO
    notional = _ZERO
    for lvl_px, lvl_sz in levels:
        if rem <= _ZERO:
            break
        take = rem if rem <= lvl_sz else lvl_sz
        filled += take
        notional += take * lvl_px
        rem -= take

    if filled <= _ZERO:
        return None, None, req_abs_qty, "no_book_liquidity"
    vwap = notional / filled
    return filled, vwap, max(_ZERO, req_abs_qty - filled), None


# --------------------------------------------------------------------------- Main Runner


class MultiSleevePaperRunner:
    """Deterministic, tick-callable, fail-closed Multi-Sleeve Paper Shadow Runner & Telemetry Bridge."""

    def __init__(
        self,
        state_dir: Union[str, Path] = DEFAULT_PAPER_STATE_DIR,
        config: Optional[Union[PaperStackConfig, Mapping[str, Any]]] = None,
        *,
        live: bool = False,
        orchestrator: Optional[StrategyStackOrchestrator] = None,
    ) -> None:
        _refuse_live(live, context="MultiSleevePaperRunner.__init__")
        self.config: PaperStackConfig = _coerce_config(config)
        self.state_dir: Path = validate_paper_state_dir(state_dir)
        self.state_path: Path = self.state_dir / STATE_FILENAME
        self.journal_path: Path = self.state_dir / JOURNAL_FILENAME

        # Instantiate or validate 15-sleeve StrategyStackOrchestrator (zero LIVE_AUTHORIZED sleeves).
        if orchestrator is not None:
            live_sleeves = [
                sid for sid, spec in orchestrator.sleeves.items() if spec.state == SleeveState.LIVE_AUTHORIZED
            ]
            if live_sleeves:
                raise PermissionError(
                    f"fail-closed: MultiSleevePaperRunner refuses orchestrator with LIVE_AUTHORIZED sleeves: {live_sleeves}"
                )
            self.orchestrator: StrategyStackOrchestrator = orchestrator
        else:
            self.orchestrator = StrategyStackOrchestrator(
                default_limits=StackRiskLimits(
                    equity_usd=self.config.initial_equity_usd,
                    max_gross=self.config.max_gross,
                    max_net=self.config.max_net,
                    max_coin=self.config.max_coin,
                    max_venue_share=self.config.max_venue_share,
                    dd_hard_stop=self.config.dd_hard_stop,
                    min_order_usd=self.config.min_order_usd,
                ),
                roundtrip_cost_bp=2.0 * self.config.taker_fee_bp,
            )

        # Read-only IntafacedHouseMM telemetry bridge (strictly order_path="paper").
        self.house_mm: IntafacedHouseMM = IntafacedHouseMM(
            symbol=self.config.house_mm_symbol,
            order_path="paper",
            insurance_fund_usd=self.config.house_mm_insurance_fund_usd,
        )

        # Exact Decimal paper-account state (rehydrated from disk if state_path or .bak exists).
        self._init_fresh_state()
        self._load_state_if_present()

    # ---- state init / persistence

    def _init_fresh_state(self) -> None:
        init_eq = _q_usd(_to_decimal(self.config.initial_equity_usd, "initial_equity_usd"))
        self._tick_count: int = 0
        self._last_tick_ts_utc: Optional[str] = None
        self._last_tick_ts_epoch: Optional[float] = None
        self._last_journal_hash: str = GENESIS_HASH
        self._initial_equity_usd: Decimal = init_eq
        self._equity_usd: Decimal = init_eq
        self._peak_equity_usd: Decimal = init_eq
        self._day_utc: Optional[str] = None
        self._day_start_equity_usd: Decimal = init_eq
        self._positions_qty: Dict[str, Decimal] = {}
        self._last_mids: Dict[str, Decimal] = {}
        self._btc_return_buffer: List[float] = []
        self._cum_price_alpha_usd: Decimal = _ZERO
        self._cum_funding_carry_usd: Decimal = _ZERO
        self._cum_taker_fees_usd: Decimal = _ZERO
        self._cum_slippage_impact_usd: Decimal = _ZERO
        self._cum_net_pnl_usd: Decimal = _ZERO
        self._cum_internalized_usd: Decimal = _ZERO
        self._cum_fee_savings_usd: Decimal = _ZERO
        self._cum_lifecycle_savings_usd: Decimal = _ZERO
        self._cum_traded_notional_usd: Decimal = _ZERO
        self._cum_fills_count: int = 0
        self._cum_rejected_tickets_count: int = 0
        self._last_market_regime: str = "CALM_CARRY"
        self._last_stack_regime: str = "CALM_CARRY"
        self._last_regime_probabilities: Dict[str, float] = {
            r: (1.0 if r == "CALM_CARRY" else 0.0) for r in REGIMES
        }
        self._last_meta_regime_gross_scale: float = 1.0
        self._last_sentinel: Dict[str, Any] = {
            "advisory_only": True,
            "highest_severity": "INFO",
            "incidents": [],
            "level": "NOMINAL",
            "mutated_live_state": False,
            "summary": "No ticks executed yet.",
        }
        self._last_tick_summary: Optional[Dict[str, Any]] = None

    def _load_state_if_present(self) -> None:
        bak_path = self.state_path.with_name(self.state_path.name + fsutil.BAK)
        if not self.state_path.exists() and not bak_path.exists():
            return

        # Fail closed on unreadable primary + bak (raises fsutil.CorruptFile).
        data = fsutil.read_json_safe(
            self.state_path,
            default=None,
            strict=True,
            notify=lambda _msg: None,
        )
        if not isinstance(data, Mapping):
            raise fsutil.CorruptFile(f"{self.state_path} must contain a JSON object")
        if data.get("execution_mode") != EXECUTION_MODE:
            raise PermissionError(
                f"fail-closed: persisted state execution_mode must be {EXECUTION_MODE!r}, "
                f"got {data.get('execution_mode')!r}"
            )
        if data.get("live_orders_sent") != 0 or isinstance(data.get("live_orders_sent"), bool):
            raise PermissionError(
                f"fail-closed: persisted state live_orders_sent must be 0, got {data.get('live_orders_sent')!r}"
            )

        self._tick_count = int(data["tick_count"])
        if self._tick_count > 0 and self.orchestrator._cycle_count == 0:
            self.orchestrator._cycle_count = self._tick_count
        self._last_tick_ts_utc = data.get("last_tick_ts_utc")
        raw_epoch = data.get("last_tick_ts_epoch")
        self._last_tick_ts_epoch = None if raw_epoch is None else _clean_float(raw_epoch)
        self._last_journal_hash = str(data.get("last_journal_hash") or GENESIS_HASH)

        self._initial_equity_usd = _q_usd(_to_decimal(data["initial_equity_usd"], "state.initial_equity_usd"))
        self._equity_usd = _q_usd(_to_decimal(data["equity_usd"], "state.equity_usd"))
        self._peak_equity_usd = _q_usd(_to_decimal(data["peak_equity_usd"], "state.peak_equity_usd"))
        self._day_utc = data.get("day_utc")
        self._day_start_equity_usd = _q_usd(
            _to_decimal(data.get("day_start_equity_usd", self._equity_usd), "state.day_start_equity_usd")
        )

        self._positions_qty = {
            str(sym): _q_qty(_to_decimal(qty, f"state.positions_qty[{sym}]"))
            for sym, qty in (data.get("positions_qty") or {}).items()
            if _q_qty(_to_decimal(qty, f"state.positions_qty[{sym}]")) != _ZERO
        }
        self._last_mids = {
            str(sym): _to_decimal(px, f"state.last_mids[{sym}]")
            for sym, px in (data.get("last_mids") or {}).items()
        }
        self._btc_return_buffer = [_clean_float(x) for x in (data.get("btc_return_buffer") or [])][
            -_BTC_RETURN_BUFFER_MAX:
        ]

        cum = data.get("cumulative_pnl") or {}
        self._cum_price_alpha_usd = _q_usd(_to_decimal(cum.get("price_alpha_usd", "0"), "cum.price_alpha_usd"))
        self._cum_funding_carry_usd = _q_usd(_to_decimal(cum.get("funding_carry_usd", "0"), "cum.funding_carry_usd"))
        self._cum_taker_fees_usd = _q_usd(_to_decimal(cum.get("taker_fees_usd", "0"), "cum.taker_fees_usd"))
        self._cum_slippage_impact_usd = _q_usd(
            _to_decimal(cum.get("slippage_impact_usd", "0"), "cum.slippage_impact_usd")
        )
        self._cum_net_pnl_usd = _q_usd(_to_decimal(cum.get("net_pnl_usd", "0"), "cum.net_pnl_usd"))
        self._cum_internalized_usd = _q_usd(_to_decimal(cum.get("internalized_usd", "0"), "cum.internalized_usd"))
        self._cum_fee_savings_usd = _q_usd(_to_decimal(cum.get("estimated_fee_savings_usd", "0"), "cum.fee_savings"))
        self._cum_lifecycle_savings_usd = _q_usd(
            _to_decimal(cum.get("roundtrip_lifecycle_savings_usd", "0"), "cum.lifecycle_savings")
        )
        self._cum_traded_notional_usd = _q_usd(
            _to_decimal(cum.get("traded_notional_usd", "0"), "cum.traded_notional_usd")
        )
        self._cum_fills_count = int(cum.get("fills_count", 0))
        self._cum_rejected_tickets_count = int(cum.get("rejected_tickets_count", 0))

        self._last_market_regime = str(data.get("last_market_regime") or "CALM_CARRY")
        self._last_stack_regime = str(data.get("last_stack_regime") or "CALM_CARRY")
        probs = data.get("last_regime_probabilities")
        if isinstance(probs, Mapping) and probs:
            self._last_regime_probabilities = {str(k): _clean_float(v) for k, v in probs.items()}
        self._last_meta_regime_gross_scale = _clean_float(data.get("last_meta_regime_gross_scale", 1.0))
        if isinstance(data.get("last_sentinel"), Mapping):
            self._last_sentinel = dict(data["last_sentinel"])
        if isinstance(data.get("last_tick_summary"), Mapping):
            self._last_tick_summary = dict(data["last_tick_summary"])

    def _serialize_state_dict(self) -> Dict[str, Any]:
        dd_pct = self._current_drawdown_pct()
        return _sanitize_json(
            {
                "btc_return_buffer": list(self._btc_return_buffer[-_BTC_RETURN_BUFFER_MAX:]),
                "config": self.config.to_dict(),
                "cumulative_pnl": {
                    "estimated_fee_savings_usd": str(self._cum_fee_savings_usd),
                    "fills_count": int(self._cum_fills_count),
                    "funding_carry_usd": str(self._cum_funding_carry_usd),
                    "internalized_usd": str(self._cum_internalized_usd),
                    "net_pnl_usd": str(self._cum_net_pnl_usd),
                    "price_alpha_usd": str(self._cum_price_alpha_usd),
                    "rejected_tickets_count": int(self._cum_rejected_tickets_count),
                    "roundtrip_lifecycle_savings_usd": str(self._cum_lifecycle_savings_usd),
                    "slippage_impact_usd": str(self._cum_slippage_impact_usd),
                    "taker_fees_usd": str(self._cum_taker_fees_usd),
                    "traded_notional_usd": str(self._cum_traded_notional_usd),
                },
                "day_start_equity_usd": str(self._day_start_equity_usd),
                "day_utc": self._day_utc,
                "drawdown_pct": dd_pct,
                "equity_usd": str(self._equity_usd),
                "equity_usd_float": _dec_float(self._equity_usd, 6),
                "execution_mode": EXECUTION_MODE,
                "initial_equity_usd": str(self._initial_equity_usd),
                "last_journal_hash": self._last_journal_hash,
                "last_market_regime": self._last_market_regime,
                "last_mids": {sym: str(px) for sym, px in sorted(self._last_mids.items())},
                "last_meta_regime_gross_scale": self._last_meta_regime_gross_scale,
                "last_regime_probabilities": self._last_regime_probabilities,
                "last_sentinel": self._last_sentinel,
                "last_stack_regime": self._last_stack_regime,
                "last_tick_summary": self._last_tick_summary,
                "last_tick_ts_epoch": self._last_tick_ts_epoch,
                "last_tick_ts_utc": self._last_tick_ts_utc,
                "live_orders_sent": 0,
                "peak_equity_usd": str(self._peak_equity_usd),
                "positions_qty": {
                    sym: str(qty) for sym, qty in sorted(self._positions_qty.items()) if qty != _ZERO
                },
                "schema_version": SCHEMA_VERSION,
                "tick_count": int(self._tick_count),
            }
        )

    def _snapshot_in_memory_state(self) -> Dict[str, Any]:
        return {
            "_tick_count": self._tick_count,
            "_last_tick_ts_utc": self._last_tick_ts_utc,
            "_last_tick_ts_epoch": self._last_tick_ts_epoch,
            "_last_journal_hash": self._last_journal_hash,
            "_initial_equity_usd": self._initial_equity_usd,
            "_equity_usd": self._equity_usd,
            "_peak_equity_usd": self._peak_equity_usd,
            "_day_utc": self._day_utc,
            "_day_start_equity_usd": self._day_start_equity_usd,
            "_positions_qty": dict(self._positions_qty),
            "_last_mids": dict(self._last_mids),
            "_btc_return_buffer": list(self._btc_return_buffer),
            "_cum_price_alpha_usd": self._cum_price_alpha_usd,
            "_cum_funding_carry_usd": self._cum_funding_carry_usd,
            "_cum_taker_fees_usd": self._cum_taker_fees_usd,
            "_cum_slippage_impact_usd": self._cum_slippage_impact_usd,
            "_cum_net_pnl_usd": self._cum_net_pnl_usd,
            "_cum_internalized_usd": self._cum_internalized_usd,
            "_cum_fee_savings_usd": self._cum_fee_savings_usd,
            "_cum_lifecycle_savings_usd": self._cum_lifecycle_savings_usd,
            "_cum_traded_notional_usd": self._cum_traded_notional_usd,
            "_cum_fills_count": self._cum_fills_count,
            "_cum_rejected_tickets_count": self._cum_rejected_tickets_count,
            "_last_market_regime": self._last_market_regime,
            "_last_stack_regime": self._last_stack_regime,
            "_last_regime_probabilities": dict(self._last_regime_probabilities),
            "_last_meta_regime_gross_scale": self._last_meta_regime_gross_scale,
            "_last_sentinel": dict(self._last_sentinel),
            "_last_tick_summary": None if self._last_tick_summary is None else dict(self._last_tick_summary),
            "orch_cycle_count": self.orchestrator._cycle_count,
            "orch_last_cycle": self.orchestrator._last_cycle,
            "mm_symbol": self.house_mm.symbol,
            "mm_last_quote": self.house_mm._last_quote,
        }

    def _restore_in_memory_state(self, snap: Mapping[str, Any]) -> None:
        self._tick_count = snap["_tick_count"]
        self._last_tick_ts_utc = snap["_last_tick_ts_utc"]
        self._last_tick_ts_epoch = snap["_last_tick_ts_epoch"]
        self._last_journal_hash = snap["_last_journal_hash"]
        self._initial_equity_usd = snap["_initial_equity_usd"]
        self._equity_usd = snap["_equity_usd"]
        self._peak_equity_usd = snap["_peak_equity_usd"]
        self._day_utc = snap["_day_utc"]
        self._day_start_equity_usd = snap["_day_start_equity_usd"]
        self._positions_qty = dict(snap["_positions_qty"])
        self._last_mids = dict(snap["_last_mids"])
        self._btc_return_buffer = list(snap["_btc_return_buffer"])
        self._cum_price_alpha_usd = snap["_cum_price_alpha_usd"]
        self._cum_funding_carry_usd = snap["_cum_funding_carry_usd"]
        self._cum_taker_fees_usd = snap["_cum_taker_fees_usd"]
        self._cum_slippage_impact_usd = snap["_cum_slippage_impact_usd"]
        self._cum_net_pnl_usd = snap["_cum_net_pnl_usd"]
        self._cum_internalized_usd = snap["_cum_internalized_usd"]
        self._cum_fee_savings_usd = snap["_cum_fee_savings_usd"]
        self._cum_lifecycle_savings_usd = snap["_cum_lifecycle_savings_usd"]
        self._cum_traded_notional_usd = snap["_cum_traded_notional_usd"]
        self._cum_fills_count = snap["_cum_fills_count"]
        self._cum_rejected_tickets_count = snap["_cum_rejected_tickets_count"]
        self._last_market_regime = snap["_last_market_regime"]
        self._last_stack_regime = snap["_last_stack_regime"]
        self._last_regime_probabilities = dict(snap["_last_regime_probabilities"])
        self._last_meta_regime_gross_scale = snap["_last_meta_regime_gross_scale"]
        self._last_sentinel = dict(snap["_last_sentinel"])
        self._last_tick_summary = None if snap["_last_tick_summary"] is None else dict(snap["_last_tick_summary"])
        self.orchestrator._cycle_count = snap["orch_cycle_count"]
        self.orchestrator._last_cycle = snap["orch_last_cycle"]
        self.house_mm.symbol = snap["mm_symbol"]
        self.house_mm._last_quote = snap["mm_last_quote"]

    def _assert_journal_aligned_for_append(self) -> None:
        """Fail closed before appending if journal head and persisted checkpoint disagree."""
        if not self.journal_path.exists():
            if self._tick_count != 0 or self._last_journal_hash != GENESIS_HASH:
                raise RuntimeError(
                    f"fail-closed: journal file missing at {self.journal_path} while checkpoint "
                    f"reports tick_count={self._tick_count}; refusing to fork journal chain"
                )
            return
        chain = self.verify_journal_chain()
        if (
            not chain["valid"]
            or chain["entries"] != self._tick_count
            or chain["head_hash"] != self._last_journal_hash
        ):
            raise RuntimeError(
                f"fail-closed: journal/state head mismatch before append "
                f"(checkpoint ticks={self._tick_count}, hash={self._last_journal_hash}; "
                f"journal entries={chain['entries']}, head={chain['head_hash']}, "
                f"errors={chain['errors']})"
            )

    def _append_journal_and_save_state(self, journal_record: Mapping[str, Any]) -> None:
        # Re-verify path boundary defensively before any filesystem write.
        validate_paper_state_dir(self.state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # Pre-serialize both payloads before mutating anything on disk.
        state_bytes = json.dumps(
            self._serialize_state_dict(),
            sort_keys=True,
            indent=2,
            allow_nan=False,
        ).encode("utf-8")
        line_bytes = _canonical_json_bytes(journal_record) + b"\n"

        bak_path = self.state_path.with_name(self.state_path.name + fsutil.BAK)
        prior_state_bytes: Optional[bytes] = None
        prior_bak_bytes: Optional[bytes] = None
        if self.state_path.exists():
            try:
                prior_state_bytes = self.state_path.read_bytes()
            except OSError:
                prior_state_bytes = None
        if bak_path.exists():
            try:
                prior_bak_bytes = bak_path.read_bytes()
            except OSError:
                prior_bak_bytes = None

        # 1. Commit atomic durable checkpoint FIRST so a failed write_durable NEVER leaves
        #    the append-only journal ahead of paper_stack_state.json (W3-04).
        fsutil.write_durable(self.state_path, state_bytes, backup=True)

        # 2. Append-only fsync'd journal line; roll back checkpoint on OSError.
        try:
            with open(self.journal_path, "ab") as fh:
                fh.write(line_bytes)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            try:
                if prior_state_bytes is not None:
                    fsutil.write_durable(self.state_path, prior_state_bytes, backup=False)
                    if prior_bak_bytes is not None:
                        fsutil.write_durable(bak_path, prior_bak_bytes, backup=False)
                else:
                    if self.state_path.exists():
                        self.state_path.unlink()
                    if bak_path.exists():
                        bak_path.unlink()
            except OSError:
                pass
            raise

    # ---- properties

    @property
    def equity_usd(self) -> float:
        return _dec_float(self._equity_usd)

    @property
    def peak_equity_usd(self) -> float:
        return _dec_float(self._peak_equity_usd)

    @property
    def tick_count(self) -> int:
        return self._tick_count

    @property
    def positions_qty(self) -> Dict[str, float]:
        return {sym: _dec_float(qty) for sym, qty in sorted(self._positions_qty.items()) if qty != _ZERO}

    def _current_drawdown_pct(self) -> float:
        if self._peak_equity_usd <= _ZERO:
            return 0.0
        dd = max(_ZERO, _ONE - (self._equity_usd / self._peak_equity_usd))
        return _dec_float(dd, 8)

    # ---- regime classification & IntafacedHouseMM bridge

    def _classify_regime(
        self,
        mids_dec: Mapping[str, Decimal],
        btc_return_history: Optional[Union[Sequence[float], pd.Series, np.ndarray]],
    ) -> Tuple[str, str, Dict[str, float], Dict[str, float], float, List[float]]:
        """Run strictly causal 4-state regime classifier and bridge to orchestrator regime."""
        new_buffer = list(self._btc_return_buffer)
        if "BTC" in mids_dec and "BTC" in self._last_mids and self._last_mids["BTC"] > _ZERO:
            r_btc = float((mids_dec["BTC"] / self._last_mids["BTC"]) - _ONE)
            if math.isfinite(r_btc):
                new_buffer.append(r_btc)
                if len(new_buffer) > _BTC_RETURN_BUFFER_MAX:
                    new_buffer = new_buffer[-_BTC_RETURN_BUFFER_MAX:]

        if btc_return_history is not None:
            if isinstance(btc_return_history, pd.Series):
                raw_vals = btc_return_history.to_numpy(dtype=float, copy=False)
            else:
                raw_vals = np.asarray(list(btc_return_history), dtype=float)
            if raw_vals.ndim != 1:
                raise ValueError(f"btc_return_history must be 1D, got shape {raw_vals.shape}")
            if len(raw_vals) > 0 and not np.all(np.isfinite(raw_vals)):
                raise ValueError("btc_return_history must contain only finite floats")
            series = pd.Series(raw_vals if len(raw_vals) > 0 else np.array([0.0], dtype=float))
        else:
            series = pd.Series(new_buffer if new_buffer else [0.0], dtype=float)

        regime_df = classify_market_regime_causal(
            series,
            realized_vol_window=self.config.regime_realized_vol_window,
            trend_window=self.config.regime_trend_window,
            stress_vol_z=self.config.regime_stress_vol_z,
            vol_baseline_window=self.config.regime_vol_baseline_window,
            prob_ema_alpha=self.config.regime_prob_ema_alpha,
        )
        last_row = regime_df.iloc[-1]
        market_regime = str(last_row["regime"])
        stack_regime = MARKET_TO_STACK_REGIME.get(market_regime, "RISK_OFF_DEFENSIVE")

        probs: Dict[str, float] = {}
        for reg, col in zip(REGIMES, PROB_COLUMNS):
            probs[reg] = _clean_float(last_row[col], 6)

        features: Dict[str, float] = {
            "choppiness": _clean_float(last_row["choppiness"], 6),
            "efficiency_ratio": _clean_float(last_row["efficiency_ratio"], 6),
            "realized_vol": _clean_float(last_row["realized_vol"], 8),
            "rolling_dd": _clean_float(last_row["rolling_dd"], 6),
            "trend_tstat": _clean_float(last_row["trend_tstat"], 6),
            "vol_z": _clean_float(last_row["vol_z"], 6),
        }

        meta_gross_scale = sum(probs[r] * float(DEFAULT_REGIME_GROSS_SCALES[r]) for r in REGIMES)
        meta_gross_scale = _clean_float(max(0.0, min(1.0, meta_gross_scale)), 6)
        return market_regime, stack_regime, probs, features, meta_gross_scale, new_buffer

    def _update_house_mm_telemetry(
        self,
        mids_dec: Mapping[str, Decimal],
        positions_qty: Mapping[str, Decimal],
        equity_usd: Decimal,
        realized_vol: float,
        stress_prob: float,
        spread_bp_by_coin: Mapping[str, float],
        books: Optional[Mapping[str, Mapping[str, Any]]],
    ) -> Dict[str, Any]:
        """Update read-only `IntafacedHouseMM` quote and risk telemetry for APEX Terminal."""
        sym = self.config.house_mm_symbol
        if sym not in mids_dec:
            sym = sorted(mids_dec.keys())[0]
        mid_f = _dec_float(mids_dec[sym])
        tick_sz = _hl_tick_size(mid_f)
        inv_qty = _dec_float(positions_qty.get(sym, _ZERO))
        eq_f = max(1.0, _dec_float(equity_usd))
        max_inv_qty = max(1e-6, (self.config.max_coin * eq_f) / mid_f)

        # Scale-invariant Avellaneda-Stoikov parameterization across arbitrary asset price levels.
        ret_vol = max(float(realized_vol), 0.002)
        sigma_px = mid_f * ret_vol
        gamma = 1.0 / (mid_f * 10.0)
        kappa = 2000.0 / mid_f

        best_bid: Optional[float] = None
        best_ask: Optional[float] = None
        if books and sym in books:
            try:
                bids = sorted(_parse_book_levels(books[sym].get("bids", ()), "bids"), key=lambda x: x[0], reverse=True)
                asks = sorted(_parse_book_levels(books[sym].get("asks", ()), "asks"), key=lambda x: x[0])
                if bids and asks and bids[0][0] < asks[0][0]:
                    best_bid = _dec_float(bids[0][0])
                    best_ask = _dec_float(asks[0][0])
            except ValueError:
                best_bid = None
                best_ask = None
        if best_bid is None or best_ask is None:
            sp_bp = max(float(spread_bp_by_coin.get(sym, self.config.default_spread_bp)), self.config.min_spread_bp)
            half_px = max(tick_sz, mid_f * (sp_bp * 0.5e-4))
            best_bid = max(tick_sz, mid_f - half_px)
            best_ask = mid_f + half_px

        self.house_mm.symbol = sym
        self.house_mm.compute_quotes(
            mid=mid_f,
            sigma=sigma_px,
            inventory=inv_qty,
            max_inventory=max_inv_qty,
            gamma=gamma,
            kappa=kappa,
            toxic_score=max(0.0, min(1.0, float(stress_prob))),
            external_mid=mid_f,
            fee_bp=self.config.taker_fee_bp,
            tick_size=tick_sz,
            best_bid=best_bid,
            best_ask=best_ask,
        )
        return _sanitize_json(self.house_mm.desk_snapshot())

    # ---- realistic paper fill simulator

    def _simulate_ticket_fills(
        self,
        tickets: Sequence[Mapping[str, Any]],
        positions_qty: Dict[str, Decimal],
        mids_dec: Mapping[str, Decimal],
        spread_bp_map: Mapping[str, Decimal],
        books: Optional[Mapping[str, Mapping[str, Any]]],
        *,
        effective_halt: bool,
        effective_flatten: bool,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Decimal, Decimal, Decimal]:
        """Execute reduction-first tickets with realistic non-mid spread/depth + taker fee fills."""
        fills_out: List[Dict[str, Any]] = []
        rejected_out: List[Dict[str, Any]] = []
        total_taker_fees = _ZERO
        total_slippage_impact = _ZERO
        total_traded_notional = _ZERO

        fee_rate = _to_decimal(self.config.taker_fee_bp, "taker_fee_bp") / _TEN_THOUSAND
        impact_per_100k = _to_decimal(self.config.depth_impact_bp_per_100k, "depth_impact_bp_per_100k")
        max_open_slip_bp = _to_decimal(self.config.max_open_slippage_bp, "max_open_slippage_bp")
        min_spread_bp = _to_decimal(self.config.min_spread_bp, "min_spread_bp")
        default_spread_bp = _to_decimal(self.config.default_spread_bp, "default_spread_bp")

        # Synthesize explicit full-close tickets for any sub-epsilon dust held during FLATTEN.
        ticket_list: List[Dict[str, Any]] = [dict(t) for t in tickets]
        if effective_flatten:
            covered_close_syms = {
                str(t["symbol"])
                for t in ticket_list
                if bool(t.get("reduce_only")) and abs(float(t.get("target_weight", 0.0))) <= _CLEAN_WEIGHT_EPS
            }
            for sym, cur_q in sorted(positions_qty.items()):
                if cur_q != _ZERO and sym not in covered_close_syms:
                    mid_px = mids_dec[sym]
                    delta_usd_val = -cur_q * mid_px
                    ticket_list.insert(
                        0,
                        {
                            "client_order_id_seed": hashlib.sha256(f"flatten-dust|{sym}".encode("utf-8")).hexdigest()[:32],
                            "current_weight": 0.0,
                            "delta_usd": _dec_float(delta_usd_val, 2),
                            "execution_mode": EXECUTION_MODE,
                            "notional_usd": _dec_float(abs(delta_usd_val), 2),
                            "order_type": "IOC_LIMIT",
                            "reduce_only": True,
                            "side": "sell" if cur_q > _ZERO else "buy",
                            "source_sleeves": [],
                            "symbol": sym,
                            "target_weight": 0.0,
                            "venue": "hyperliquid",
                        },
                    )

        # Enforce strict reduction-first ordering defensively.
        ticket_list.sort(key=lambda t: (0 if bool(t.get("reduce_only")) else 1))

        for tk in ticket_list:
            sym = str(tk["symbol"])
            venue = str(tk.get("venue") or "hyperliquid")
            side = str(tk["side"]).lower()
            reduce_only = bool(tk.get("reduce_only", False))
            target_weight = float(tk.get("target_weight", 0.0))
            cloid_seed = str(tk.get("client_order_id_seed") or "")

            if effective_halt and not reduce_only:
                rejected_out.append(
                    {
                        "client_order_id_seed": cloid_seed,
                        "reason": "halt_blocked_opening",
                        "reduce_only": False,
                        "side": side,
                        "symbol": sym,
                        "venue": venue,
                    }
                )
                continue

            if sym not in mids_dec:
                rejected_out.append(
                    {
                        "client_order_id_seed": cloid_seed,
                        "reason": "missing_mid_price",
                        "reduce_only": reduce_only,
                        "side": side,
                        "symbol": sym,
                        "venue": venue,
                    }
                )
                continue

            mid_px = mids_dec[sym]
            cur_q = positions_qty.get(sym, _ZERO)
            is_full_close = reduce_only and abs(target_weight) <= _CLEAN_WEIGHT_EPS

            if is_full_close:
                if cur_q == _ZERO:
                    continue
                signed_req_q = -cur_q
                side = "buy" if signed_req_q > _ZERO else "sell"
            else:
                delta_usd_d = _to_decimal(tk["delta_usd"], f"ticket[{sym}].delta_usd")
                if delta_usd_d == _ZERO:
                    continue
                signed_req_q = _q_qty(delta_usd_d / mid_px)
                if signed_req_q == _ZERO:
                    continue
                if reduce_only:
                    if cur_q == _ZERO:
                        rejected_out.append(
                            {
                                "client_order_id_seed": cloid_seed,
                                "reason": "reduce_only_no_open_position",
                                "reduce_only": True,
                                "side": side,
                                "symbol": sym,
                                "venue": venue,
                            }
                        )
                        continue
                    if (cur_q > _ZERO and signed_req_q > _ZERO) or (cur_q < _ZERO and signed_req_q < _ZERO):
                        rejected_out.append(
                            {
                                "client_order_id_seed": cloid_seed,
                                "reason": "reduce_only_wrong_direction",
                                "reduce_only": True,
                                "side": side,
                                "symbol": sym,
                                "venue": venue,
                            }
                        )
                        continue
                    if abs(signed_req_q) > abs(cur_q):
                        signed_req_q = -cur_q
                side = "buy" if signed_req_q > _ZERO else "sell"

            req_abs_q = abs(signed_req_q)
            unfilled_abs_q = _ZERO
            fill_model = "spread_impact"

            if books is not None and sym in books:
                fill_model = "l2_book_walk"
                filled_abs_q, fill_px, unfilled_abs_q, reject_reason = _walk_l2_book(
                    books[sym], side=side, req_abs_qty=req_abs_q, mid_px=mid_px
                )
                if reject_reason is not None or filled_abs_q is None or fill_px is None:
                    rejected_out.append(
                        {
                            "client_order_id_seed": cloid_seed,
                            "reason": reject_reason or "book_rejected",
                            "reduce_only": reduce_only,
                            "requested_qty": _dec_float(req_abs_q),
                            "side": side,
                            "symbol": sym,
                            "venue": venue,
                        }
                    )
                    continue
                slip_bp = abs(fill_px - mid_px) / mid_px * _TEN_THOUSAND
                if not reduce_only and slip_bp > max_open_slip_bp:
                    rejected_out.append(
                        {
                            "client_order_id_seed": cloid_seed,
                            "reason": "price_band_exceeded",
                            "reduce_only": False,
                            "side": side,
                            "slippage_bp": _dec_float(slip_bp, 4),
                            "symbol": sym,
                            "venue": venue,
                        }
                    )
                    continue
                if unfilled_abs_q > _ZERO:
                    rejected_out.append(
                        {
                            "client_order_id_seed": cloid_seed,
                            "filled_qty": _dec_float(filled_abs_q),
                            "reason": "partial_fill_depth_exhausted",
                            "reduce_only": reduce_only,
                            "side": side,
                            "symbol": sym,
                            "unfilled_qty": _dec_float(unfilled_abs_q),
                            "venue": venue,
                        }
                    )
            else:
                full_sp = max(min_spread_bp, spread_bp_map.get(sym, default_spread_bp))
                half_sp = full_sp / _TWO
                mid_notional = req_abs_q * mid_px
                impact_bp = (mid_notional / _HUNDRED_THOUSAND) * impact_per_100k
                slip_bp = half_sp + impact_bp
                if not reduce_only and slip_bp > max_open_slip_bp:
                    rejected_out.append(
                        {
                            "client_order_id_seed": cloid_seed,
                            "reason": "price_band_exceeded",
                            "reduce_only": False,
                            "side": side,
                            "slippage_bp": _dec_float(slip_bp, 4),
                            "symbol": sym,
                            "venue": venue,
                        }
                    )
                    continue
                filled_abs_q = req_abs_q
                if side == "buy":
                    fill_px = mid_px * (_ONE + slip_bp / _TEN_THOUSAND)
                else:
                    fill_px = mid_px * (_ONE - slip_bp / _TEN_THOUSAND)
                    if fill_px <= _ZERO:
                        rejected_out.append(
                            {
                                "client_order_id_seed": cloid_seed,
                                "reason": "non_positive_fill_price",
                                "reduce_only": reduce_only,
                                "side": side,
                                "symbol": sym,
                                "venue": venue,
                            }
                        )
                        continue

            signed_filled_q = filled_abs_q if side == "buy" else -filled_abs_q
            # Exact per-fill costs quantized to 1e-8 USD so equity identity holds identically.
            fill_notional = _q_usd(filled_abs_q * fill_px)
            fill_slippage = _q_usd(signed_filled_q * (fill_px - mid_px))
            fill_fee = _q_usd(filled_abs_q * fill_px * fee_rate)

            # Enforce strict non-mid fill invariant (cost > 0 for every executed trade).
            if side == "buy" and fill_px <= mid_px:
                raise RuntimeError(f"invariant violation: BUY fill_px {fill_px} <= mid_px {mid_px} on {sym}")
            if side == "sell" and fill_px >= mid_px:
                raise RuntimeError(f"invariant violation: SELL fill_px {fill_px} >= mid_px {mid_px} on {sym}")

            # Update exact position quantity (exact zero on full close).
            if is_full_close and unfilled_abs_q == _ZERO:
                new_q = _ZERO
            else:
                new_q = _q_qty(cur_q + signed_filled_q)
            if new_q == _ZERO:
                positions_qty.pop(sym, None)
            else:
                positions_qty[sym] = new_q

            total_taker_fees += fill_fee
            total_slippage_impact += fill_slippage
            total_traded_notional += fill_notional

            fills_out.append(
                {
                    "client_order_id_seed": cloid_seed,
                    "execution_mode": EXECUTION_MODE,
                    "fee_bp": _clean_float(self.config.taker_fee_bp, 4),
                    "fee_usd": _dec_float(fill_fee, 8),
                    "fill_model": fill_model,
                    "fill_px": _dec_float(fill_px, 8),
                    "mid_px": _dec_float(mid_px, 8),
                    "notional_usd": _dec_float(fill_notional, 6),
                    "partial_fill": bool(unfilled_abs_q > _ZERO),
                    "qty": _dec_float(filled_abs_q, 10),
                    "reduce_only": reduce_only,
                    "side": side,
                    "signed_qty": _dec_float(signed_filled_q, 10),
                    "slippage_bp": _dec_float(slip_bp, 4),
                    "slippage_usd": _dec_float(fill_slippage, 8),
                    "source_sleeves": list(tk.get("source_sleeves") or ()),
                    "symbol": sym,
                    "venue": venue,
                }
            )

        return (
            fills_out,
            rejected_out,
            _q_usd(total_taker_fees),
            _q_usd(total_slippage_impact),
            _q_usd(total_traded_notional),
        )

    # ---- public tick pipeline

    def run_tick(
        self,
        ts_utc: Union[str, datetime, int, float],
        mids: Mapping[str, float],
        sleeve_signals: Mapping[str, Mapping[str, float]],
        funding_1h: Optional[Mapping[str, float]] = None,
        spread_bp_by_coin: Optional[Mapping[str, float]] = None,
        btc_return_history: Optional[Union[Sequence[float], pd.Series, np.ndarray]] = None,
        halt_active: bool = False,
        flatten_active: bool = False,
        *,
        books: Optional[Mapping[str, Mapping[str, Any]]] = None,
        market_data_ts_utc: Optional[Union[str, datetime, int, float]] = None,
        snapshot_age_s: Optional[float] = None,
        market_data_age_s: Optional[float] = None,
        venue_routing: Optional[Mapping[str, str]] = None,
        sleeve_budgets_override: Optional[Mapping[str, float]] = None,
        telemetry_overrides: Optional[Mapping[str, Any]] = None,
        live: bool = False,
    ) -> PaperTickResult:
        """Execute one deterministic, fail-closed paper-shadow tick and persist state + hash-chained journal."""
        _refuse_live(live, context="MultiSleevePaperRunner.run_tick")
        self._assert_journal_aligned_for_append()

        # ------------------------------------------------------------------ Stage 1: Ingest & Freshness
        ts_iso, ts_epoch, utc_day = _parse_utc_timestamp(ts_utc, "ts_utc")
        if self._last_tick_ts_epoch is not None and ts_epoch < self._last_tick_ts_epoch:
            raise ValueError(
                f"non-monotonic ts_utc: {ts_iso} ({ts_epoch}) < previous tick {self._last_tick_ts_utc} "
                f"({self._last_tick_ts_epoch})"
            )

        if not isinstance(mids, Mapping) or len(mids) == 0:
            raise ValueError("mids must be a non-empty mapping of symbol -> positive mid price")
        mids_dec: Dict[str, Decimal] = {}
        for sym_raw, px_raw in mids.items():
            sym = str(sym_raw).strip()
            if not sym:
                raise ValueError("mids contains an empty symbol key")
            px_d = _to_decimal(px_raw, f"mids[{sym!r}]")
            if px_d <= _ZERO:
                raise ValueError(f"mids[{sym!r}] must be > 0, got {px_raw!r}")
            mids_dec[sym] = px_d

        for held_sym, held_q in self._positions_qty.items():
            if held_q != _ZERO and held_sym not in mids_dec:
                raise ValueError(f"missing mid price for open position {held_sym!r}")

        funding_dec: Dict[str, Decimal] = {}
        for sym_raw, rate_raw in (funding_1h or {}).items():
            sym = str(sym_raw).strip()
            funding_dec[sym] = _to_decimal(rate_raw, f"funding_1h[{sym!r}]")

        spread_dec: Dict[str, Decimal] = {}
        spread_float: Dict[str, float] = {}
        for sym_raw, sp_raw in (spread_bp_by_coin or {}).items():
            sym = str(sym_raw).strip()
            sp_d = _to_decimal(sp_raw, f"spread_bp_by_coin[{sym!r}]")
            if sp_d < _ZERO:
                raise ValueError(f"spread_bp_by_coin[{sym!r}] must be >= 0, got {sp_raw!r}")
            spread_dec[sym] = sp_d
            spread_float[sym] = _dec_float(sp_d)

        if snapshot_age_s is not None and market_data_age_s is not None:
            age_a = _clean_float(snapshot_age_s)
            age_b = _clean_float(market_data_age_s)
            if not math.isclose(age_a, age_b, rel_tol=0.0, abs_tol=1e-9):
                raise ValueError(
                    f"conflicting snapshot_age_s ({snapshot_age_s!r}) and market_data_age_s ({market_data_age_s!r})"
                )
            explicit_age_raw: Optional[Any] = age_a
        elif snapshot_age_s is not None:
            explicit_age_raw = snapshot_age_s
        else:
            explicit_age_raw = market_data_age_s

        feed_age_s: Optional[float]
        if explicit_age_raw is not None:
            feed_age_s = _clean_float(explicit_age_raw)
            if feed_age_s < -5.0:
                freshness_ok = False
                freshness_status = "FUTURE_TIMESTAMP"
            elif feed_age_s <= self.config.max_snapshot_age_s:
                freshness_ok = True
                freshness_status = "FRESH"
            else:
                freshness_ok = False
                freshness_status = "STALE"
        elif market_data_ts_utc is not None:
            _, md_epoch, _ = _parse_utc_timestamp(market_data_ts_utc, "market_data_ts_utc")
            feed_age_s = _clean_float(ts_epoch - md_epoch)
            if feed_age_s < -5.0:
                freshness_ok = False
                freshness_status = "FUTURE_TIMESTAMP"
            elif feed_age_s <= self.config.max_snapshot_age_s:
                freshness_ok = True
                freshness_status = "FRESH"
            else:
                freshness_ok = False
                freshness_status = "STALE"
        else:
            # W3-05 fail-closed: missing quote timestamp is unverified and NEVER earns freshness_ok=True.
            feed_age_s = None
            freshness_ok = False
            freshness_status = "UNKNOWN_TIMESTAMP"

        # Elapsed hours for funding settlement
        if self._last_tick_ts_epoch is None:
            elapsed_hours = _ZERO
        elif self.config.scale_funding_by_elapsed_hours:
            dt_s = max(0.0, ts_epoch - self._last_tick_ts_epoch)
            elapsed_hours = _to_decimal(dt_s / 3600.0, "elapsed_hours")
        else:
            elapsed_hours = _ONE if ts_epoch > self._last_tick_ts_epoch else _ZERO

        # ------------------------------------------------------------------ Pre-Trade Mark-to-Market & Funding
        start_equity = self._equity_usd
        price_alpha_raw = _ZERO
        funding_carry_raw = _ZERO
        funding_emergency_coins: List[str] = []

        for sym, prev_q in sorted(self._positions_qty.items()):
            if prev_q == _ZERO:
                continue
            cur_mid = mids_dec[sym]
            prev_mid = self._last_mids.get(sym, cur_mid)
            price_alpha_raw += prev_q * (cur_mid - prev_mid)
            if elapsed_hours > _ZERO and sym in funding_dec:
                rate = funding_dec[sym]
                # GROUND_TRUTH.md §1.1: long (+q) pays positive rate (+rate); short (-q) receives.
                funding_carry_raw += (-prev_q) * cur_mid * rate * elapsed_hours
                if abs(rate) >= Decimal("0.01"):
                    funding_emergency_coins.append(sym)

        price_alpha = _q_usd(price_alpha_raw)
        funding_carry = _q_usd(funding_carry_raw)
        pre_trade_equity = _q_usd(start_equity + price_alpha + funding_carry)

        # Update UTC day anchor before checking optional intraday loss stop.
        day_start_eq = self._day_start_equity_usd if self._day_utc == utc_day else start_equity
        peak_pre = max(self._peak_equity_usd, pre_trade_equity)
        dd_pre = _ZERO if peak_pre <= _ZERO else max(_ZERO, _ONE - (pre_trade_equity / peak_pre))
        day_ret_pre = (
            _ZERO if day_start_eq <= _ZERO else (pre_trade_equity - day_start_eq) / day_start_eq
        )

        day_loss_tripped = (
            self.config.max_day_loss is not None
            and float(-day_ret_pre) >= float(self.config.max_day_loss)
        )
        dd_hard_stop_tripped = float(dd_pre) >= float(self.config.dd_hard_stop)
        insolvent = pre_trade_equity <= _ZERO

        explicit_flatten = bool(flatten_active) or day_loss_tripped or insolvent
        effective_flatten = explicit_flatten or dd_hard_stop_tripped
        effective_halt = bool(halt_active) or (not freshness_ok)

        # ------------------------------------------------------------------ Stage 2: Causal Regime + HouseMM
        (
            market_regime,
            stack_regime,
            regime_probs,
            regime_features,
            meta_gross_scale,
            updated_btc_buffer,
        ) = self._classify_regime(mids_dec, btc_return_history)

        # ------------------------------------------------------------------ Stage 3: StrategyStackOrchestrator
        eq_for_sizing = max(_ONE, pre_trade_equity)
        current_weights: Dict[str, float] = {
            sym: _dec_float((qty * mids_dec[sym]) / eq_for_sizing)
            for sym, qty in sorted(self._positions_qty.items())
            if qty != _ZERO
        }

        effective_max_gross = (
            self.config.max_gross * meta_gross_scale
            if self.config.apply_meta_regime_gross_scale
            else self.config.max_gross
        )
        limits = StackRiskLimits(
            equity_usd=_dec_float(eq_for_sizing),
            max_gross=effective_max_gross,
            max_net=self.config.max_net,
            max_coin=self.config.max_coin,
            max_venue_share=self.config.max_venue_share,
            drawdown_pct=min(1.0, max(0.0, _dec_float(dd_pre))),
            halt_active=effective_halt,
            flatten_active=explicit_flatten,
            dd_hard_stop=self.config.dd_hard_stop,
            min_order_usd=self.config.min_order_usd,
        )

        pre_tick_snapshot = self._snapshot_in_memory_state()
        try:
            cycle_out = self.orchestrator.run_cycle(
                sleeve_signals=sleeve_signals,
                current_positions=current_weights,
                regime=stack_regime,
                limits=limits,
                venue_routing=venue_routing,
                cycle_at=ts_iso,
                include_sim_sleeves=self.config.include_sim_sleeves,
                sleeve_budgets_override=sleeve_budgets_override,
                roundtrip_cost_bp=2.0 * self.config.taker_fee_bp,
            )

            extra_clips: List[Dict[str, Any]] = []
            if not freshness_ok:
                extra_clips.append(
                    {
                        "feed_age_s": feed_age_s,
                        "freshness_status": freshness_status,
                        "max_snapshot_age_s": self.config.max_snapshot_age_s,
                        "rule": (
                            "unknown_snapshot_timestamp_fail_closed_halt"
                            if freshness_status == "UNKNOWN_TIMESTAMP"
                            else "stale_snapshot_fail_closed_halt"
                        ),
                    }
                )
            if day_loss_tripped:
                extra_clips.append(
                    {
                        "day_return_pct": _dec_float(day_ret_pre, 6),
                        "max_day_loss": self.config.max_day_loss,
                        "rule": "day_loss_hard_stop_flatten",
                    }
                )
            if funding_emergency_coins:
                extra_clips.append(
                    {
                        "coins": funding_emergency_coins,
                        "rule": "emergency_funding_rate_alert",
                    }
                )
            all_risk_clips = tuple(extra_clips + list(cycle_out.get("risk_clips") or ()))

            # ------------------------------------------------------------------ Stage 4: Realistic Non-Mid Fills
            working_positions = dict(self._positions_qty)
            fills_list, rejected_list, taker_fees, slippage_impact, traded_notional = self._simulate_ticket_fills(
                tickets=cycle_out.get("tickets") or (),
                positions_qty=working_positions,
                mids_dec=mids_dec,
                spread_bp_map=spread_dec,
                books=books,
                effective_halt=effective_halt,
                effective_flatten=effective_flatten,
            )

            # Exact zero-residual equity update
            net_pnl = _q_usd(price_alpha + funding_carry - taker_fees - slippage_impact)
            end_equity = _q_usd(start_equity + net_pnl)
            peak_post = max(peak_pre, end_equity)
            dd_post = _ZERO if peak_post <= _ZERO else max(_ZERO, _ONE - (end_equity / peak_post))
            day_ret_post = _ZERO if day_start_eq <= _ZERO else (end_equity - day_start_eq) / day_start_eq

            # Post-trade positions & actual realized exposures
            eq_denom = end_equity if end_equity > _ZERO else _ONE
            pos_qty_out: Dict[str, float] = {}
            pos_usd_out: Dict[str, float] = {}
            pos_weight_out: Dict[str, float] = {}
            post_gross_dec = _ZERO
            post_net_dec = _ZERO
            max_coin_dec = _ZERO
            for sym, qty in sorted(working_positions.items()):
                if qty == _ZERO:
                    continue
                usd_val = _q_usd(qty * mids_dec[sym])
                w_val = usd_val / eq_denom
                pos_qty_out[sym] = _dec_float(qty, 10)
                pos_usd_out[sym] = _dec_float(usd_val, 6)
                pos_weight_out[sym] = _dec_float(w_val, 8)
                post_gross_dec += abs(w_val)
                post_net_dec += w_val
                if abs(w_val) > max_coin_dec:
                    max_coin_dec = abs(w_val)

            # Update IntafacedHouseMM telemetry against post-trade inventory
            house_mm_snap = self._update_house_mm_telemetry(
                mids_dec=mids_dec,
                positions_qty=working_positions,
                equity_usd=end_equity,
                realized_vol=regime_features["realized_vol"],
                stress_prob=regime_probs.get("STRESS_LIQUIDATION", 0.0),
                spread_bp_by_coin=spread_float,
                books=books,
            )

            # ------------------------------------------------------------------ Stage 5: Reconcile + Sentinel
            pnl_report = recon_mod.attribute_pnl_waterfall(
                start_equity_usd=start_equity,
                end_equity_usd=end_equity,
                components={
                    "price_alpha_usd": price_alpha,
                    "funding_carry_usd": funding_carry,
                    "spread_capture_usd": _ZERO,
                    "maker_rebates_usd": _ZERO,
                    "taker_fees_usd": taker_fees,
                    "slippage_impact_usd": slippage_impact,
                    "borrow_financing_usd": _ZERO,
                    "collateral_haircut_fx_usd": _ZERO,
                },
                external_flows_usd=_ZERO,
                residual_tol_usd=self.config.pnl_residual_tol_usd,
            )
            pnl_waterfall_dict = pnl_report.to_dict()
            pnl_residual_usd = _clean_float(pnl_report.metrics["residual_usd"])
            pnl_identity_holds = bool(pnl_report.metrics["identity_holds"])

            # Weighted average realized slippage across executed fills (bp)
            if fills_list and traded_notional > _ZERO:
                w_slip_num = sum(float(f["notional_usd"]) * float(f["slippage_bp"]) for f in fills_list)
                w_slip_den = sum(float(f["notional_usd"]) for f in fills_list)
                avg_slip_bp = w_slip_num / w_slip_den if w_slip_den > 0.0 else 0.0
            else:
                avg_slip_bp = 0.0

            margin_util = (
                _dec_float(post_gross_dec) / self.config.perp_leverage
                if self.config.perp_leverage > 0.0
                else 0.0
            )
            flatten_incomplete = bool(effective_flatten and len(working_positions) > 0)

            sentinel_tel: Dict[str, Any] = {
                "clock_skew_ms": 0.0,
                "feed_age_s": feed_age_s if feed_age_s is not None else "UNKNOWN_TIMESTAMP",
                "flatten_incomplete": flatten_incomplete,
                "live_slippage_bps": avg_slip_bp,
                "margin_utilization": margin_util,
                "rate_limit_utilization": 0.0,
                "reconciliation_drift_usd": abs(pnl_residual_usd),
                "runner": "multi_sleeve_paper_runner",
                "runner_heartbeat_age_s": 0.0,
                "scope": "paper_multi_sleeve_stack",
                "security_posture_ok": True,
                "ws_disconnects_5m": 0,
            }
            if telemetry_overrides:
                for k, v in telemetry_overrides.items():
                    sentinel_tel[str(k)] = v

            sentinel_decision = sentinel_mod.evaluate_desk_health(sentinel_tel, now_ts=ts_epoch)
            sentinel_dict = _sanitize_json(sentinel_decision.to_dict())

            # ------------------------------------------------------------------ Stage 6: Hash Chain & Atomic Persist
            next_seq = self._tick_count + 1
            prev_hash = self._last_journal_hash

            # Build result payload prior to hashing
            prelim_result = PaperTickResult(
                seq=next_seq,
                ts_utc=ts_iso,
                cycle_id=str(cycle_out["cycle_id"]),
                execution_mode=EXECUTION_MODE,
                live_orders_sent=0,
                freshness_ok=freshness_ok,
                freshness_status=freshness_status,
                feed_age_s=feed_age_s,
                market_regime=market_regime,
                stack_regime=stack_regime,
                regime_probabilities=regime_probs,
                regime_features=regime_features,
                meta_regime_gross_scale=meta_gross_scale,
                halt_active=effective_halt,
                flatten_active=effective_flatten,
                start_equity_usd=_dec_float(start_equity, 8),
                end_equity_usd=_dec_float(end_equity, 8),
                peak_equity_usd=_dec_float(peak_post, 8),
                drawdown_pct=_dec_float(dd_post, 8),
                day_return_pct=_dec_float(day_ret_post, 8),
                price_alpha_usd=_dec_float(price_alpha, 8),
                funding_carry_usd=_dec_float(funding_carry, 8),
                taker_fees_usd=_dec_float(taker_fees, 8),
                slippage_impact_usd=_dec_float(slippage_impact, 8),
                net_pnl_usd=_dec_float(net_pnl, 8),
                pnl_residual_usd=pnl_residual_usd,
                pnl_identity_holds=pnl_identity_holds,
                pre_net_gross=_clean_float(cycle_out["pre_net_gross"], 6),
                post_net_gross=_dec_float(post_gross_dec, 6),
                net_exposure=_dec_float(post_net_dec, 6),
                max_coin_exposure=_dec_float(max_coin_dec, 6),
                internalized_usd=_clean_float(cycle_out["internalized_usd"], 4),
                netting_efficiency_pct=_clean_float(cycle_out["netting_efficiency_pct"], 4),
                estimated_fee_savings_usd=_clean_float(cycle_out["estimated_fee_savings_usd"], 6),
                roundtrip_lifecycle_savings_usd=_clean_float(cycle_out["roundtrip_lifecycle_savings_usd"], 6),
                active_sleeves=tuple(cycle_out.get("active_sleeves") or ()),
                positions_qty=pos_qty_out,
                positions_usd=pos_usd_out,
                positions_weight=pos_weight_out,
                fills=tuple(fills_list),
                rejected_tickets=tuple(rejected_list),
                risk_clips=all_risk_clips,
                pnl_waterfall=pnl_waterfall_dict,
                sentinel=sentinel_dict,
                house_mm=house_mm_snap,
                prev_hash=prev_hash,
                entry_hash="",
            )

            unsigned_journal_record: Dict[str, Any] = {
                "execution_mode": EXECUTION_MODE,
                "live_orders_sent": 0,
                "payload": prelim_result.to_payload_dict(),
                "prev_hash": prev_hash,
                "schema_version": SCHEMA_VERSION,
                "seq": next_seq,
                "ts_utc": ts_iso,
            }
            entry_hash = hashlib.sha256(_canonical_json_bytes(unsigned_journal_record)).hexdigest()
            signed_journal_record = dict(unsigned_journal_record)
            signed_journal_record["entry_hash"] = entry_hash

            final_result = PaperTickResult(
                seq=prelim_result.seq,
                ts_utc=prelim_result.ts_utc,
                cycle_id=prelim_result.cycle_id,
                execution_mode=EXECUTION_MODE,
                live_orders_sent=0,
                freshness_ok=prelim_result.freshness_ok,
                freshness_status=prelim_result.freshness_status,
                feed_age_s=prelim_result.feed_age_s,
                market_regime=prelim_result.market_regime,
                stack_regime=prelim_result.stack_regime,
                regime_probabilities=prelim_result.regime_probabilities,
                regime_features=prelim_result.regime_features,
                meta_regime_gross_scale=prelim_result.meta_regime_gross_scale,
                halt_active=prelim_result.halt_active,
                flatten_active=prelim_result.flatten_active,
                start_equity_usd=prelim_result.start_equity_usd,
                end_equity_usd=prelim_result.end_equity_usd,
                peak_equity_usd=prelim_result.peak_equity_usd,
                drawdown_pct=prelim_result.drawdown_pct,
                day_return_pct=prelim_result.day_return_pct,
                price_alpha_usd=prelim_result.price_alpha_usd,
                funding_carry_usd=prelim_result.funding_carry_usd,
                taker_fees_usd=prelim_result.taker_fees_usd,
                slippage_impact_usd=prelim_result.slippage_impact_usd,
                net_pnl_usd=prelim_result.net_pnl_usd,
                pnl_residual_usd=prelim_result.pnl_residual_usd,
                pnl_identity_holds=prelim_result.pnl_identity_holds,
                pre_net_gross=prelim_result.pre_net_gross,
                post_net_gross=prelim_result.post_net_gross,
                net_exposure=prelim_result.net_exposure,
                max_coin_exposure=prelim_result.max_coin_exposure,
                internalized_usd=prelim_result.internalized_usd,
                netting_efficiency_pct=prelim_result.netting_efficiency_pct,
                estimated_fee_savings_usd=prelim_result.estimated_fee_savings_usd,
                roundtrip_lifecycle_savings_usd=prelim_result.roundtrip_lifecycle_savings_usd,
                active_sleeves=prelim_result.active_sleeves,
                positions_qty=prelim_result.positions_qty,
                positions_usd=prelim_result.positions_usd,
                positions_weight=prelim_result.positions_weight,
                fills=prelim_result.fills,
                rejected_tickets=prelim_result.rejected_tickets,
                risk_clips=prelim_result.risk_clips,
                pnl_waterfall=prelim_result.pnl_waterfall,
                sentinel=prelim_result.sentinel,
                house_mm=prelim_result.house_mm,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
            )

            # Stage in-memory state, persist checkpoint + journal durably, roll back on any failure.
            self._tick_count = next_seq
            self._last_tick_ts_utc = ts_iso
            self._last_tick_ts_epoch = ts_epoch
            self._last_journal_hash = entry_hash
            self._equity_usd = end_equity
            self._peak_equity_usd = peak_post
            self._day_utc = utc_day
            self._day_start_equity_usd = day_start_eq
            self._positions_qty = working_positions
            self._last_mids = dict(mids_dec)
            self._btc_return_buffer = updated_btc_buffer

            self._cum_price_alpha_usd = _q_usd(self._cum_price_alpha_usd + price_alpha)
            self._cum_funding_carry_usd = _q_usd(self._cum_funding_carry_usd + funding_carry)
            self._cum_taker_fees_usd = _q_usd(self._cum_taker_fees_usd + taker_fees)
            self._cum_slippage_impact_usd = _q_usd(self._cum_slippage_impact_usd + slippage_impact)
            self._cum_net_pnl_usd = _q_usd(self._cum_net_pnl_usd + net_pnl)
            self._cum_internalized_usd = _q_usd(
                self._cum_internalized_usd + _to_decimal(cycle_out["internalized_usd"], "internalized_usd")
            )
            self._cum_fee_savings_usd = _q_usd(
                self._cum_fee_savings_usd + _to_decimal(cycle_out["estimated_fee_savings_usd"], "fee_savings")
            )
            self._cum_lifecycle_savings_usd = _q_usd(
                self._cum_lifecycle_savings_usd
                + _to_decimal(cycle_out["roundtrip_lifecycle_savings_usd"], "lifecycle_savings")
            )
            self._cum_traded_notional_usd = _q_usd(self._cum_traded_notional_usd + traded_notional)
            self._cum_fills_count += len(fills_list)
            self._cum_rejected_tickets_count += len(rejected_list)

            self._last_market_regime = market_regime
            self._last_stack_regime = stack_regime
            self._last_regime_probabilities = dict(regime_probs)
            self._last_meta_regime_gross_scale = meta_gross_scale
            self._last_sentinel = sentinel_dict
            self._last_tick_summary = _sanitize_json(
                {
                    "cycle_id": final_result.cycle_id,
                    "entry_hash": entry_hash,
                    "fills_count": len(fills_list),
                    "flatten_active": effective_flatten,
                    "freshness_ok": freshness_ok,
                    "freshness_status": freshness_status,
                    "halt_active": effective_halt,
                    "internalized_usd": final_result.internalized_usd,
                    "market_regime": market_regime,
                    "net_exposure": final_result.net_exposure,
                    "net_pnl_usd": final_result.net_pnl_usd,
                    "pnl_identity_holds": pnl_identity_holds,
                    "post_net_gross": final_result.post_net_gross,
                    "rejected_tickets_count": len(rejected_list),
                    "sentinel_level": sentinel_dict["level"],
                    "seq": next_seq,
                    "stack_regime": stack_regime,
                    "ts_utc": ts_iso,
                }
            )

            self._append_journal_and_save_state(signed_journal_record)
            return final_result
        except BaseException:
            self._restore_in_memory_state(pre_tick_snapshot)
            raise

    # ---- hash-chain verifier

    def verify_journal_chain(self) -> Dict[str, Any]:
        """Verify intact SHA-256 hash chain, sequence contiguity, and paper-only contract across all journal lines."""
        errors: List[str] = []
        entries = 0
        expected_prev = GENESIS_HASH
        head_hash = GENESIS_HASH

        def _reject_non_finite_const(token: str) -> Any:
            raise ValueError(f"non-finite JSON constant encountered: {token!r}")

        if not self.journal_path.exists():
            state_matches = self._tick_count == 0 and self._last_journal_hash == GENESIS_HASH
            if not state_matches:
                errors.append(
                    f"journal file missing at {self.journal_path} while state reports tick_count={self._tick_count}"
                )
            return _sanitize_json(
                {
                    "entries": 0,
                    "errors": errors,
                    "genesis_hash": GENESIS_HASH,
                    "head_hash": GENESIS_HASH,
                    "journal_path": str(self.journal_path),
                    "state_head_matches": state_matches,
                    "valid": len(errors) == 0,
                }
            )

        try:
            raw_lines = self.journal_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            errors.append(f"failed to read journal file: {exc}")
            return _sanitize_json(
                {
                    "entries": 0,
                    "errors": errors,
                    "genesis_hash": GENESIS_HASH,
                    "head_hash": GENESIS_HASH,
                    "journal_path": str(self.journal_path),
                    "state_head_matches": False,
                    "valid": False,
                }
            )

        for line_no, raw_line in enumerate(raw_lines, start=1):
            if not raw_line.strip():
                errors.append(f"line {line_no}: unexpected blank line in append-only journal")
                continue
            try:
                rec = json.loads(raw_line, parse_constant=_reject_non_finite_const)
            except (ValueError, TypeError) as exc:
                errors.append(f"line {line_no}: corrupt JSON ({exc})")
                continue

            if not isinstance(rec, dict):
                errors.append(f"line {line_no}: journal entry is not a JSON object")
                continue

            entries += 1
            seq = rec.get("seq")
            if seq != entries or isinstance(seq, bool):
                errors.append(f"line {line_no}: expected seq={entries}, got {seq!r}")

            if rec.get("execution_mode") != EXECUTION_MODE:
                errors.append(
                    f"line {line_no}: invalid execution_mode {rec.get('execution_mode')!r} (expected {EXECUTION_MODE!r})"
                )
            if rec.get("live_orders_sent") != 0 or isinstance(rec.get("live_orders_sent"), bool):
                errors.append(f"line {line_no}: live_orders_sent must be 0, got {rec.get('live_orders_sent')!r}")

            prev_h = rec.get("prev_hash")
            if prev_h != expected_prev:
                errors.append(f"line {line_no}: prev_hash mismatch (expected {expected_prev}, got {prev_h!r})")

            recorded_hash = rec.get("entry_hash")
            if not isinstance(recorded_hash, str) or len(recorded_hash) != 64:
                errors.append(f"line {line_no}: missing or malformed entry_hash {recorded_hash!r}")
                expected_prev = str(recorded_hash or "")
                head_hash = expected_prev
                continue

            unsigned = {k: v for k, v in rec.items() if k != "entry_hash"}
            try:
                recomputed = hashlib.sha256(_canonical_json_bytes(unsigned)).hexdigest()
            except (ValueError, TypeError) as exc:
                errors.append(f"line {line_no}: canonical hash recomputation failed ({exc})")
                recomputed = ""

            if recomputed != recorded_hash:
                errors.append(
                    f"line {line_no}: SHA-256 entry_hash tamper detected (expected {recomputed}, recorded {recorded_hash})"
                )

            expected_prev = recorded_hash
            head_hash = recorded_hash

        # Verify disk state alignment when state file is present
        state_head_matches = True
        if self.state_path.exists():
            try:
                st = fsutil.read_json_safe(self.state_path, strict=True, notify=lambda _m: None)
                if st.get("last_journal_hash") != head_hash or int(st.get("tick_count", -1)) != entries:
                    state_head_matches = False
                    errors.append(
                        f"state/journal head mismatch: state(ticks={st.get('tick_count')}, "
                        f"hash={st.get('last_journal_hash')}) vs journal(ticks={entries}, hash={head_hash})"
                    )
            except Exception as exc:
                state_head_matches = False
                errors.append(f"failed to cross-check state file: {exc}")
        elif entries != self._tick_count or head_hash != self._last_journal_hash:
            state_head_matches = False
            errors.append("in-memory runner state head does not match journal head")

        return _sanitize_json(
            {
                "entries": entries,
                "errors": errors,
                "genesis_hash": GENESIS_HASH,
                "head_hash": head_hash,
                "journal_path": str(self.journal_path),
                "state_head_matches": state_head_matches,
                "valid": len(errors) == 0,
            }
        )

    # ---- APEX Terminal telemetry snapshot

    def terminal_snapshot(self) -> Dict[str, Any]:
        """Compact, strictly JSON-safe summary payload ready for APEX Terminal UI."""
        eq_denom = self._equity_usd if self._equity_usd > _ZERO else _ONE
        positions_usd: Dict[str, float] = {}
        positions_weight: Dict[str, float] = {}
        gross_w = _ZERO
        net_w = _ZERO
        max_coin_w = _ZERO

        for sym, qty in sorted(self._positions_qty.items()):
            if qty == _ZERO:
                continue
            px = self._last_mids.get(sym, _ZERO)
            usd = _q_usd(qty * px)
            w = usd / eq_denom
            positions_usd[sym] = _dec_float(usd, 4)
            positions_weight[sym] = _dec_float(w, 6)
            gross_w += abs(w)
            net_w += w
            if abs(w) > max_coin_w:
                max_coin_w = abs(w)

        total_ret_pct = (
            _dec_float((self._equity_usd - self._initial_equity_usd) / self._initial_equity_usd, 8)
            if self._initial_equity_usd > _ZERO
            else 0.0
        )
        day_ret_pct = (
            _dec_float((self._equity_usd - self._day_start_equity_usd) / self._day_start_equity_usd, 8)
            if self._day_start_equity_usd > _ZERO
            else 0.0
        )

        # Cumulative conservation verification
        cum_report = recon_mod.attribute_pnl_waterfall(
            start_equity_usd=self._initial_equity_usd,
            end_equity_usd=self._equity_usd,
            components={
                "price_alpha_usd": self._cum_price_alpha_usd,
                "funding_carry_usd": self._cum_funding_carry_usd,
                "spread_capture_usd": _ZERO,
                "maker_rebates_usd": _ZERO,
                "taker_fees_usd": self._cum_taker_fees_usd,
                "slippage_impact_usd": self._cum_slippage_impact_usd,
                "borrow_financing_usd": _ZERO,
                "collateral_haircut_fx_usd": _ZERO,
            },
            external_flows_usd=_ZERO,
            residual_tol_usd=self.config.pnl_residual_tol_usd,
        )
        chain_check = self.verify_journal_chain()

        return _sanitize_json(
            {
                "cumulative_pnl": {
                    "estimated_fee_savings_usd": _dec_float(self._cum_fee_savings_usd, 6),
                    "fills_count": int(self._cum_fills_count),
                    "funding_carry_usd": _dec_float(self._cum_funding_carry_usd, 6),
                    "identity_holds": bool(cum_report.metrics["identity_holds"]),
                    "internalized_usd": _dec_float(self._cum_internalized_usd, 4),
                    "net_pnl_usd": _dec_float(self._cum_net_pnl_usd, 6),
                    "price_alpha_usd": _dec_float(self._cum_price_alpha_usd, 6),
                    "rejected_tickets_count": int(self._cum_rejected_tickets_count),
                    "residual_usd": _clean_float(cum_report.metrics["residual_usd"], 8),
                    "roundtrip_lifecycle_savings_usd": _dec_float(self._cum_lifecycle_savings_usd, 6),
                    "slippage_impact_usd": _dec_float(self._cum_slippage_impact_usd, 6),
                    "taker_fees_usd": _dec_float(self._cum_taker_fees_usd, 6),
                    "traded_notional_usd": _dec_float(self._cum_traded_notional_usd, 4),
                },
                "equity": {
                    "day_return_pct": day_ret_pct,
                    "drawdown_pct": self._current_drawdown_pct(),
                    "equity_usd": _dec_float(self._equity_usd, 6),
                    "initial_equity_usd": _dec_float(self._initial_equity_usd, 6),
                    "peak_equity_usd": _dec_float(self._peak_equity_usd, 6),
                    "total_return_pct": total_ret_pct,
                },
                "execution_mode": EXECUTION_MODE,
                "exposure": {
                    "gross": _dec_float(gross_w, 6),
                    "max_coin": _dec_float(max_coin_w, 6),
                    "net": _dec_float(net_w, 6),
                    "open_positions_count": len(positions_usd),
                    "positions_usd": positions_usd,
                    "positions_weight": positions_weight,
                },
                "house_mm": _sanitize_json(self.house_mm.desk_snapshot()),
                "journal_integrity": {
                    "entries": chain_check["entries"],
                    "head_hash": chain_check["head_hash"],
                    "state_head_matches": chain_check["state_head_matches"],
                    "valid": chain_check["valid"],
                },
                "last_tick": self._last_tick_summary,
                "last_tick_ts_utc": self._last_tick_ts_utc,
                "live_orders_sent": 0,
                "regime": {
                    "market_regime": self._last_market_regime,
                    "meta_regime_gross_scale": self._last_meta_regime_gross_scale,
                    "probabilities": self._last_regime_probabilities,
                    "stack_regime": self._last_stack_regime,
                },
                "schema_version": SCHEMA_VERSION,
                "sentinel": {
                    "advisory_only": True,
                    "highest_severity": self._last_sentinel.get("highest_severity", "INFO"),
                    "incident_count": len(self._last_sentinel.get("incidents") or ()),
                    "level": self._last_sentinel.get("level", "NOMINAL"),
                    "mutated_live_state": False,
                    "summary": self._last_sentinel.get("summary", ""),
                },
                "stack": _sanitize_json(self.orchestrator.terminal_stack_summary()),
                "state_dir": str(self.state_dir),
                "tick_count": int(self._tick_count),
            }
        )


__all__ = [
    "DEFAULT_PAPER_STATE_DIR",
    "EXECUTION_MODE",
    "GENESIS_HASH",
    "JOURNAL_FILENAME",
    "MARKET_TO_STACK_REGIME",
    "MultiSleevePaperRunner",
    "PaperStackConfig",
    "PaperTickResult",
    "SCHEMA_VERSION",
    "STATE_FILENAME",
    "validate_paper_state_dir",
]
