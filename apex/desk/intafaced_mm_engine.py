"""Institutional multi-asset house market-making brain for Intafaced Exchange.

Why this module exists:
- Implements APEX's multi-asset Avellaneda-Stoikov / Guéant-Lehalle-Tapia quoting engine,
  causal external-lead + VPIN toxicity shield, cross-asset beta hedge signal, hard risk
  circuit breakers, exchange MM SLA compliance tracker, and deterministic offline replay.
- Pure Python stdlib + NumPy only: zero network I/O, zero disk I/O, zero wall-clock reads,
  strictly offline/paper (`order_path = "paper"`), JSON-safe outputs.
- Integrates cleanly with `apex/desk/intafaced_adapter.py` (`IntafacedVenueAdapter` and
  `FakeIntafacedExchange`) without modifying any existing files.
- Formal math, invariants, and accounting specification:
  `docs/pending/INTAFACED_HOUSE_MM_ENGINE_SPEC.md`.
- Wave 41-E (pure Lane A, `PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE = False`) adds, at the end of this file: exact-`Decimal`
  toxic-flow / cascade-aware two-sided quoting (`compute_adaptive_mm_quotes`), the locked Intafaced fee economics per
  million traded (`model_intafaced_fee_economics`), the fail-closed three-plane isolation check
  (`verify_three_plane_isolation`), and the sealed `apex.intafaced_mm_desk.v1` snapshot builder/verifier.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from decimal import Context, Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, localcontext
from enum import Enum
import hashlib
import hmac
import json
import math
from pathlib import Path
from typing import Any, Deque, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

from . import intafaced_adapter as ia
from . import venue_spine as vs


# ------------------------------------------------------------------------------------------------ helpers
def _is_finite_pos(x: float) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(float(x)) and float(x) > 0.0


def _snapshot_price(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return math.nan


def _invalid_bbo(bid: Optional[float], ask: Optional[float]) -> bool:
    return (
        (bid is not None and not _is_finite_pos(bid))
        or (ask is not None and not _is_finite_pos(ask))
        or (bid is not None and ask is not None and bid >= ask)
    )


def _is_finite_nonneg(x: float) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(float(x)) and float(x) >= 0.0


def _json_float(x: Optional[float], ndigits: Optional[int] = None) -> Optional[float]:
    if x is None:
        return None
    v = float(x)
    if not math.isfinite(v):
        return None
    return round(v, ndigits) if ndigits is not None else v


def _dec(x: Union[int, float, str, Decimal]) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


def _ticks_floor(value: float, tick_size: float) -> int:
    q = _dec(value) / _dec(tick_size)
    return int(q.to_integral_value(rounding=ROUND_FLOOR))


def _ticks_ceil(value: float, tick_size: float) -> int:
    q = _dec(value) / _dec(tick_size)
    return int(q.to_integral_value(rounding=ROUND_CEILING))


def _tick_price(ticks: int, tick_size: float) -> float:
    return float(Decimal(int(ticks)) * _dec(tick_size))


# ------------------------------------------------------------------------------------------------ enums & configs
class KillGateMode(str, Enum):
    NORMAL = "NORMAL"
    REDUCE_ONLY = "REDUCE_ONLY"
    FLATTEN = "FLATTEN"


@dataclass(frozen=True)
class AssetConfig:
    """Validated per-asset quoting, precision, fee, and inventory risk configuration."""

    symbol: str
    tick_size: float
    lot_size: float
    min_notional: float = 10.0
    max_inventory_units: float = 10.0
    max_inventory_usd: float = 50_000.0
    base_quote_notional_usd: float = 10_000.0
    kappa: float = 1.5
    min_half_spread_bp: float = 2.0
    maker_fee_bp: float = 0.0
    default_vol_rel: float = 0.002
    direct_hedge_band_usd: float = 25_000.0

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError(f"symbol must be a non-empty string, got {self.symbol!r}")
        if not _is_finite_pos(self.tick_size):
            raise ValueError(f"{self.symbol}: tick_size must be finite > 0, got {self.tick_size!r}")
        if not _is_finite_pos(self.lot_size):
            raise ValueError(f"{self.symbol}: lot_size must be finite > 0, got {self.lot_size!r}")
        if not _is_finite_nonneg(self.min_notional):
            raise ValueError(f"{self.symbol}: min_notional must be finite >= 0, got {self.min_notional!r}")
        if not _is_finite_pos(self.max_inventory_units):
            raise ValueError(f"{self.symbol}: max_inventory_units must be finite > 0, got {self.max_inventory_units!r}")
        if not _is_finite_pos(self.max_inventory_usd):
            raise ValueError(f"{self.symbol}: max_inventory_usd must be finite > 0, got {self.max_inventory_usd!r}")
        if not _is_finite_pos(self.base_quote_notional_usd):
            raise ValueError(
                f"{self.symbol}: base_quote_notional_usd must be finite > 0, got {self.base_quote_notional_usd!r}"
            )
        if not _is_finite_pos(self.kappa):
            raise ValueError(f"{self.symbol}: kappa must be finite > 0, got {self.kappa!r}")
        if not _is_finite_nonneg(self.min_half_spread_bp):
            raise ValueError(f"{self.symbol}: min_half_spread_bp must be finite >= 0, got {self.min_half_spread_bp!r}")
        if not (isinstance(self.maker_fee_bp, (int, float)) and math.isfinite(float(self.maker_fee_bp))):
            raise ValueError(f"{self.symbol}: maker_fee_bp must be finite, got {self.maker_fee_bp!r}")
        if not _is_finite_nonneg(self.default_vol_rel):
            raise ValueError(f"{self.symbol}: default_vol_rel must be finite >= 0, got {self.default_vol_rel!r}")
        if not _is_finite_nonneg(self.direct_hedge_band_usd):
            raise ValueError(
                f"{self.symbol}: direct_hedge_band_usd must be finite >= 0, got {self.direct_hedge_band_usd!r}"
            )

    def to_instrument_spec(self, venue: str = ia.INTAFACED_VENUE_NAME) -> vs.InstrumentSpec:
        return vs.InstrumentSpec(
            venue=venue,
            symbol=self.symbol,
            tick_size=float(self.tick_size),
            lot_size=float(self.lot_size),
            min_notional=float(self.min_notional),
        )


@dataclass(frozen=True)
class RebateTier:
    """Volume-based exchange maker rebate tier."""

    min_volume_usd: float
    rebate_bp: float
    name: str = ""

    def __post_init__(self) -> None:
        if not _is_finite_nonneg(self.min_volume_usd):
            raise ValueError(f"min_volume_usd must be finite >= 0, got {self.min_volume_usd!r}")
        if not _is_finite_nonneg(self.rebate_bp):
            raise ValueError(f"rebate_bp must be finite >= 0, got {self.rebate_bp!r}")


@dataclass(frozen=True)
class SLATarget:
    """Exchange Market-Maker Service Level Agreement thresholds and maker rebate schedule."""

    min_two_sided_uptime_pct: float = 90.0
    max_spread_bp: float = 25.0
    min_top_depth_usd: float = 5_000.0
    maker_rebate_tiers: Tuple[RebateTier, ...] = (
        RebateTier(min_volume_usd=0.0, rebate_bp=0.5, name="Tier1"),
        RebateTier(min_volume_usd=1_000_000.0, rebate_bp=1.0, name="Tier2"),
        RebateTier(min_volume_usd=10_000_000.0, rebate_bp=1.5, name="Tier3"),
    )
    sla_miss_rebate_bp: float = 0.0
    projection_window_days: float = 30.0

    def __post_init__(self) -> None:
        if not (
            isinstance(self.min_two_sided_uptime_pct, (int, float))
            and math.isfinite(float(self.min_two_sided_uptime_pct))
            and 0.0 < float(self.min_two_sided_uptime_pct) <= 100.0
        ):
            raise ValueError(
                f"min_two_sided_uptime_pct must be in (0, 100], got {self.min_two_sided_uptime_pct!r}"
            )
        if not _is_finite_pos(self.max_spread_bp):
            raise ValueError(f"max_spread_bp must be finite > 0, got {self.max_spread_bp!r}")
        if not _is_finite_nonneg(self.min_top_depth_usd):
            raise ValueError(f"min_top_depth_usd must be finite >= 0, got {self.min_top_depth_usd!r}")
        if not _is_finite_nonneg(self.sla_miss_rebate_bp):
            raise ValueError(f"sla_miss_rebate_bp must be finite >= 0, got {self.sla_miss_rebate_bp!r}")
        if not _is_finite_pos(self.projection_window_days):
            raise ValueError(f"projection_window_days must be finite > 0, got {self.projection_window_days!r}")
        if not self.maker_rebate_tiers:
            raise ValueError("maker_rebate_tiers must be non-empty")
        for tier in self.maker_rebate_tiers:
            if not isinstance(tier, RebateTier):
                raise TypeError(f"maker_rebate_tiers entries must be RebateTier, got {type(tier).__name__}")

    def tier_for_volume(self, volume_usd: float) -> RebateTier:
        ordered = sorted(self.maker_rebate_tiers, key=lambda t: (t.min_volume_usd, t.rebate_bp))
        chosen = ordered[0]
        for tier in ordered:
            if float(volume_usd) >= tier.min_volume_usd:
                chosen = tier
        return chosen


@dataclass(frozen=True)
class ToxicityConfig:
    """Configuration for the causal lead-lag & VPIN toxicity shield."""

    enabled: bool = True
    window_size: int = 20
    min_vpin_volume: float = 1.0
    lead_lag_weight: float = 0.60
    vpin_weight: float = 0.40
    lead_lag_pull_bp: float = 10.0
    lead_lag_full_halt_bp: float = 35.0
    vpin_pull_threshold: float = 0.70
    ofi_pull_threshold: float = 0.60
    full_halt_toxicity: float = 0.85
    spread_widen_coeff: float = 3.0
    spread_widen_power: float = 1.0

    def __post_init__(self) -> None:
        if not isinstance(self.window_size, int) or self.window_size < 1:
            raise ValueError(f"window_size must be int >= 1, got {self.window_size!r}")
        if not _is_finite_pos(self.min_vpin_volume):
            raise ValueError(f"min_vpin_volume must be finite > 0, got {self.min_vpin_volume!r}")
        if not _is_finite_nonneg(self.lead_lag_weight) or self.lead_lag_weight > 1.0:
            raise ValueError(f"lead_lag_weight must be in [0, 1], got {self.lead_lag_weight!r}")
        if not _is_finite_nonneg(self.vpin_weight) or self.vpin_weight > 1.0:
            raise ValueError(f"vpin_weight must be in [0, 1], got {self.vpin_weight!r}")
        if (self.lead_lag_weight + self.vpin_weight) <= 0.0:
            raise ValueError("lead_lag_weight + vpin_weight must be > 0")
        if not _is_finite_pos(self.lead_lag_pull_bp):
            raise ValueError(f"lead_lag_pull_bp must be finite > 0, got {self.lead_lag_pull_bp!r}")
        if not _is_finite_pos(self.lead_lag_full_halt_bp) or self.lead_lag_full_halt_bp <= self.lead_lag_pull_bp:
            raise ValueError(
                f"lead_lag_full_halt_bp ({self.lead_lag_full_halt_bp!r}) must exceed lead_lag_pull_bp ({self.lead_lag_pull_bp!r})"
            )
        if not (_is_finite_pos(self.vpin_pull_threshold) and self.vpin_pull_threshold <= 1.0):
            raise ValueError(f"vpin_pull_threshold must be in (0, 1], got {self.vpin_pull_threshold!r}")
        if not (_is_finite_pos(self.ofi_pull_threshold) and self.ofi_pull_threshold <= 1.0):
            raise ValueError(f"ofi_pull_threshold must be in (0, 1], got {self.ofi_pull_threshold!r}")
        if not (_is_finite_pos(self.full_halt_toxicity) and self.full_halt_toxicity <= 1.0):
            raise ValueError(f"full_halt_toxicity must be in (0, 1], got {self.full_halt_toxicity!r}")
        if not _is_finite_nonneg(self.spread_widen_coeff):
            raise ValueError(f"spread_widen_coeff must be finite >= 0, got {self.spread_widen_coeff!r}")
        if not _is_finite_pos(self.spread_widen_power):
            raise ValueError(f"spread_widen_power must be finite > 0, got {self.spread_widen_power!r}")


def _default_assets() -> Tuple[AssetConfig, ...]:
    return (
        AssetConfig(
            symbol="BTC",
            tick_size=0.1,
            lot_size=0.001,
            min_notional=10.0,
            max_inventory_units=1.0,
            max_inventory_usd=100_000.0,
            base_quote_notional_usd=10_000.0,
            kappa=0.05,
            min_half_spread_bp=2.0,
            maker_fee_bp=0.0,
            default_vol_rel=0.0015,
            direct_hedge_band_usd=40_000.0,
        ),
        AssetConfig(
            symbol="ETH",
            tick_size=0.01,
            lot_size=0.01,
            min_notional=10.0,
            max_inventory_units=25.0,
            max_inventory_usd=75_000.0,
            base_quote_notional_usd=10_000.0,
            kappa=1.5,
            min_half_spread_bp=2.5,
            maker_fee_bp=0.0,
            default_vol_rel=0.0020,
            direct_hedge_band_usd=30_000.0,
        ),
        AssetConfig(
            symbol="SOL",
            tick_size=0.01,
            lot_size=0.1,
            min_notional=10.0,
            max_inventory_units=300.0,
            max_inventory_usd=50_000.0,
            base_quote_notional_usd=8_000.0,
            kappa=25.0,
            min_half_spread_bp=3.0,
            maker_fee_bp=0.0,
            default_vol_rel=0.0030,
            direct_hedge_band_usd=20_000.0,
        ),
    )


@dataclass(frozen=True)
class MarketMakerConfig:
    """Strictly validated configuration for the multi-asset Intafaced House MM Engine."""

    assets: Tuple[AssetConfig, ...] = field(default_factory=_default_assets)
    order_path: str = "paper"
    gamma: float = 1e-4
    tau: float = 1.0
    beta_matrix: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    hedge_asset: Optional[str] = None
    portfolio_beta_hedge_band_usd: float = 20_000.0
    max_hedge_notional_usd: float = 100_000.0
    external_hedge_fee_bp: float = 4.5
    external_hedge_slippage_bp: float = 2.0
    ladder_levels: int = 3
    level_spread_multipliers: Tuple[float, ...] = (1.0, 1.75, 2.75)
    level_size_multipliers: Tuple[float, ...] = (1.0, 1.5, 2.0)
    max_skew_frac: float = 0.05
    external_mid_weight: float = 0.0
    basis_widen_mult: float = 0.25
    max_portfolio_net_delta_usd: float = 75_000.0
    max_portfolio_gross_usd: float = 150_000.0
    initial_equity_usd: float = 250_000.0
    max_session_drawdown_usd: float = 10_000.0
    max_session_drawdown_pct: float = 0.05
    vol_ewma_alpha: float = 0.15
    markout_horizon_steps: int = 1
    toxicity: ToxicityConfig = field(default_factory=ToxicityConfig)

    def __post_init__(self) -> None:
        if self.order_path == "live":
            raise PermissionError(
                "MarketMakerConfig is strictly offline/paper; live order_path is prohibited in intafaced_mm_engine"
            )
        if self.order_path not in ("paper", "sim"):
            raise ValueError(f"order_path must be 'paper' or 'sim', got {self.order_path!r}")
        if not self.assets:
            raise ValueError("assets must be non-empty")
        seen: set[str] = set()
        for ac in self.assets:
            if not isinstance(ac, AssetConfig):
                raise TypeError(f"assets entries must be AssetConfig, got {type(ac).__name__}")
            if ac.symbol in seen:
                raise ValueError(f"duplicate asset symbol {ac.symbol!r}")
            seen.add(ac.symbol)

        if self.hedge_asset is not None and self.hedge_asset not in seen:
            raise ValueError(f"hedge_asset {self.hedge_asset!r} not in configured assets {sorted(seen)}")
        if not _is_finite_pos(self.gamma):
            raise ValueError(f"gamma must be finite > 0, got {self.gamma!r}")
        if not _is_finite_pos(self.tau):
            raise ValueError(f"tau must be finite > 0, got {self.tau!r}")
        if not _is_finite_nonneg(self.portfolio_beta_hedge_band_usd):
            raise ValueError(
                f"portfolio_beta_hedge_band_usd must be finite >= 0, got {self.portfolio_beta_hedge_band_usd!r}"
            )
        if not _is_finite_nonneg(self.max_hedge_notional_usd):
            raise ValueError(f"max_hedge_notional_usd must be finite >= 0, got {self.max_hedge_notional_usd!r}")
        if not _is_finite_nonneg(self.external_hedge_fee_bp):
            raise ValueError(f"external_hedge_fee_bp must be finite >= 0, got {self.external_hedge_fee_bp!r}")
        if not _is_finite_nonneg(self.external_hedge_slippage_bp):
            raise ValueError(
                f"external_hedge_slippage_bp must be finite >= 0, got {self.external_hedge_slippage_bp!r}"
            )

        if not isinstance(self.ladder_levels, int) or self.ladder_levels < 1:
            raise ValueError(f"ladder_levels must be int >= 1, got {self.ladder_levels!r}")
        if len(self.level_spread_multipliers) < self.ladder_levels:
            raise ValueError(
                f"level_spread_multipliers length ({len(self.level_spread_multipliers)}) < ladder_levels ({self.ladder_levels})"
            )
        if len(self.level_size_multipliers) < self.ladder_levels:
            raise ValueError(
                f"level_size_multipliers length ({len(self.level_size_multipliers)}) < ladder_levels ({self.ladder_levels})"
            )
        sp_slice = self.level_spread_multipliers[: self.ladder_levels]
        if not _is_finite_pos(sp_slice[0]) or float(sp_slice[0]) < 1.0:
            raise ValueError(f"level_spread_multipliers[0] must be >= 1.0, got {sp_slice[0]!r}")
        for idx in range(1, len(sp_slice)):
            if not _is_finite_pos(sp_slice[idx]) or float(sp_slice[idx]) <= float(sp_slice[idx - 1]):
                raise ValueError(f"level_spread_multipliers must be strictly increasing, got {sp_slice!r}")
        for sz_m in self.level_size_multipliers[: self.ladder_levels]:
            if not _is_finite_pos(sz_m):
                raise ValueError(f"level_size_multipliers must all be finite > 0, got {sz_m!r}")

        if not (_is_finite_pos(self.max_skew_frac) and float(self.max_skew_frac) <= 0.5):
            raise ValueError(f"max_skew_frac must be in (0, 0.5], got {self.max_skew_frac!r}")
        if not (_is_finite_nonneg(self.external_mid_weight) and float(self.external_mid_weight) <= 1.0):
            raise ValueError(f"external_mid_weight must be in [0, 1], got {self.external_mid_weight!r}")
        if not _is_finite_nonneg(self.basis_widen_mult):
            raise ValueError(f"basis_widen_mult must be finite >= 0, got {self.basis_widen_mult!r}")
        if not _is_finite_pos(self.max_portfolio_net_delta_usd):
            raise ValueError(
                f"max_portfolio_net_delta_usd must be finite > 0, got {self.max_portfolio_net_delta_usd!r}"
            )
        if not _is_finite_pos(self.max_portfolio_gross_usd):
            raise ValueError(f"max_portfolio_gross_usd must be finite > 0, got {self.max_portfolio_gross_usd!r}")
        if not _is_finite_pos(self.initial_equity_usd):
            raise ValueError(f"initial_equity_usd must be finite > 0, got {self.initial_equity_usd!r}")
        if not _is_finite_pos(self.max_session_drawdown_usd):
            raise ValueError(f"max_session_drawdown_usd must be finite > 0, got {self.max_session_drawdown_usd!r}")
        if not (_is_finite_pos(self.max_session_drawdown_pct) and float(self.max_session_drawdown_pct) <= 1.0):
            raise ValueError(f"max_session_drawdown_pct must be in (0, 1], got {self.max_session_drawdown_pct!r}")
        if not (_is_finite_pos(self.vol_ewma_alpha) and float(self.vol_ewma_alpha) <= 1.0):
            raise ValueError(f"vol_ewma_alpha must be in (0, 1], got {self.vol_ewma_alpha!r}")
        if not isinstance(self.markout_horizon_steps, int) or self.markout_horizon_steps < 1:
            raise ValueError(f"markout_horizon_steps must be int >= 1, got {self.markout_horizon_steps!r}")
        if not isinstance(self.toxicity, ToxicityConfig):
            raise TypeError(f"toxicity must be ToxicityConfig, got {type(self.toxicity).__name__}")

        # Validate beta_matrix entries
        for sym_i, row in self.beta_matrix.items():
            if not isinstance(row, Mapping):
                raise TypeError(f"beta_matrix[{sym_i!r}] must be a mapping")
            for sym_j, val in row.items():
                if not (isinstance(val, (int, float)) and math.isfinite(float(val)) and -1.0 <= float(val) <= 1.0):
                    raise ValueError(f"beta_matrix[{sym_i!r}][{sym_j!r}] must be in [-1, 1], got {val!r}")
                if sym_i == sym_j and abs(float(val) - 1.0) > 1e-9:
                    raise ValueError(f"beta_matrix diagonal [{sym_i!r}][{sym_i!r}] must be 1.0, got {val!r}")

    @property
    def symbols(self) -> Tuple[str, ...]:
        return tuple(a.symbol for a in self.assets)

    @property
    def asset_map(self) -> Dict[str, AssetConfig]:
        return {a.symbol: a for a in self.assets}

    @property
    def primary_hedge_asset(self) -> str:
        return self.hedge_asset if self.hedge_asset is not None else self.assets[0].symbol

    def beta(self, sym_i: str, sym_j: str) -> float:
        if sym_i == sym_j:
            return 1.0
        row = self.beta_matrix.get(sym_i)
        if row is not None and sym_j in row:
            return float(row[sym_j])
        rev = self.beta_matrix.get(sym_j)
        if rev is not None and sym_i in rev:
            return float(rev[sym_i])
        return 0.0

    def beta_ndarray(self, symbols: Optional[Sequence[str]] = None) -> np.ndarray:
        syms = tuple(symbols) if symbols is not None else self.symbols
        n = len(syms)
        mat = np.eye(n, dtype=np.float64)
        for i, si in enumerate(syms):
            for j, sj in enumerate(syms):
                if i != j:
                    mat[i, j] = self.beta(si, sj)
        return mat


# ------------------------------------------------------------------------------------------------ ToxicityShield
@dataclass(frozen=True)
class ToxicityReading:
    """Causal toxicity and adverse-selection output for one symbol at step t."""

    symbol: str
    toxicity_score: float
    lead_lag_bp: float
    spread_multiplier: float
    pull_bid: bool
    pull_ask: bool
    halt_reason: Optional[str]
    vpin: float = 0.0
    signed_imbalance: float = 0.0
    ext_jump_bp: float = 0.0
    side_pull_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "toxicity_score": _json_float(self.toxicity_score, 6),
            "lead_lag_bp": _json_float(self.lead_lag_bp, 4),
            "spread_multiplier": _json_float(self.spread_multiplier, 6),
            "pull_bid": bool(self.pull_bid),
            "pull_ask": bool(self.pull_ask),
            "halt_reason": self.halt_reason,
            "vpin": _json_float(self.vpin, 6),
            "signed_imbalance": _json_float(self.signed_imbalance, 6),
            "ext_jump_bp": _json_float(self.ext_jump_bp, 4),
            "side_pull_reason": self.side_pull_reason,
        }


class ToxicityShield:
    """Pure causal toxicity shield combining external lead-venue dislocation and rolling VPIN flow imbalance."""

    def __init__(self, config: Optional[ToxicityConfig] = None):
        self.config = config or ToxicityConfig()
        self._flow_windows: Dict[str, Deque[Tuple[float, float]]] = {}
        self._prev_ext_mid: Dict[str, float] = {}
        self._latest: Dict[str, ToxicityReading] = {}

    def _window(self, symbol: str) -> Deque[Tuple[float, float]]:
        win = self._flow_windows.get(symbol)
        if win is None:
            win = deque(maxlen=self.config.window_size)
            self._flow_windows[symbol] = win
        return win

    def record_flow_only(self, symbol: str, buy_volume: float = 0.0, sell_volume: float = 0.0) -> None:
        """Append realized post-quote trade flow to the causal rolling window for subsequent steps."""
        bv = max(0.0, float(buy_volume)) if math.isfinite(float(buy_volume)) else 0.0
        sv = max(0.0, float(sell_volume)) if math.isfinite(float(sell_volume)) else 0.0
        if bv > 0.0 or sv > 0.0:
            self._window(symbol).append((bv, sv))

    def update(
        self,
        symbol: str,
        internal_mid: float,
        external_mid: Optional[float] = None,
        buy_volume: float = 0.0,
        sell_volume: float = 0.0,
        trades: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> ToxicityReading:
        """Causal state update from current Intafaced mid, external lead mid, and trade flow (<= t)."""
        sym = str(symbol)
        cfg = self.config

        # Fail closed on corrupted market prices
        if not _is_finite_pos(internal_mid):
            reading = ToxicityReading(
                symbol=sym,
                toxicity_score=1.0,
                lead_lag_bp=0.0,
                spread_multiplier=1.0 + cfg.spread_widen_coeff,
                pull_bid=True,
                pull_ask=True,
                halt_reason="invalid_internal_mid",
                side_pull_reason="invalid_internal_mid",
            )
            self._latest[sym] = reading
            return reading

        ext = float(internal_mid) if external_mid is None else float(external_mid)
        if not _is_finite_pos(ext):
            reading = ToxicityReading(
                symbol=sym,
                toxicity_score=1.0,
                lead_lag_bp=0.0,
                spread_multiplier=1.0 + cfg.spread_widen_coeff,
                pull_bid=True,
                pull_ask=True,
                halt_reason="invalid_external_mid",
                side_pull_reason="invalid_external_mid",
            )
            self._latest[sym] = reading
            return reading

        s_int = float(internal_mid)
        lead_lag_bp = ((ext - s_int) / s_int) * 1e4

        prev_ext = self._prev_ext_mid.get(sym)
        ext_jump_bp = (((ext - prev_ext) / prev_ext) * 1e4) if (prev_ext is not None and prev_ext > 0.0) else 0.0
        self._prev_ext_mid[sym] = ext

        bv = max(0.0, float(buy_volume)) if math.isfinite(float(buy_volume)) else 0.0
        sv = max(0.0, float(sell_volume)) if math.isfinite(float(sell_volume)) else 0.0
        if trades:
            for tr in trades:
                side = str(tr.get("side", "")).lower()
                qty = float(tr.get("qty", 0.0))
                if not (math.isfinite(qty) and qty > 0.0):
                    continue
                if side == "buy":
                    bv += qty
                elif side == "sell":
                    sv += qty

        win = self._window(sym)
        if bv > 0.0 or sv > 0.0:
            win.append((bv, sv))

        tot_vol = 0.0
        abs_imb_sum = 0.0
        signed_imb_sum = 0.0
        for b_k, s_k in win:
            tot_vol += b_k + s_k
            abs_imb_sum += abs(b_k - s_k)
            signed_imb_sum += b_k - s_k

        if tot_vol > 1e-12:
            raw_vpin = abs_imb_sum / tot_vol
            signed_imbalance = signed_imb_sum / tot_vol
        else:
            raw_vpin = 0.0
            signed_imbalance = 0.0

        vol_conf = min(1.0, tot_vol / cfg.min_vpin_volume)
        u_vpin = max(0.0, min(1.0, raw_vpin * vol_conf))
        u_ll = max(0.0, min(1.0, abs(lead_lag_bp) / cfg.lead_lag_full_halt_bp))

        w_sum = cfg.lead_lag_weight + cfg.vpin_weight
        blended = (cfg.lead_lag_weight * u_ll + cfg.vpin_weight * u_vpin) / w_sum
        tox_score = max(0.0, min(1.0, max(blended, u_ll)))

        if not cfg.enabled:
            reading = ToxicityReading(
                symbol=sym,
                toxicity_score=tox_score,
                lead_lag_bp=lead_lag_bp,
                spread_multiplier=1.0,
                pull_bid=False,
                pull_ask=False,
                halt_reason=None,
                vpin=raw_vpin,
                signed_imbalance=signed_imbalance,
                ext_jump_bp=ext_jump_bp,
                side_pull_reason=None,
            )
            self._latest[sym] = reading
            return reading

        spread_mult = 1.0 + cfg.spread_widen_coeff * (tox_score ** cfg.spread_widen_power)

        pull_bid = False
        pull_ask = False
        halt_reason: Optional[str] = None
        side_pull_reason: Optional[str] = None

        if abs(lead_lag_bp) >= cfg.lead_lag_full_halt_bp:
            pull_bid = True
            pull_ask = True
            halt_reason = "lead_lag_extreme_jump"
            side_pull_reason = halt_reason
        elif tox_score >= cfg.full_halt_toxicity:
            pull_bid = True
            pull_ask = True
            halt_reason = "toxicity_cutoff_breach"
            side_pull_reason = halt_reason
        else:
            reasons: List[str] = []
            # Lead-lag directional protection: positive lead_lag -> external higher -> ask is stale
            if lead_lag_bp >= cfg.lead_lag_pull_bp:
                pull_ask = True
                reasons.append("lead_lag_ask_stale")
            elif lead_lag_bp <= -cfg.lead_lag_pull_bp:
                pull_bid = True
                reasons.append("lead_lag_bid_stale")

            # Rolling VPIN + directional OFI sweep protection
            if u_vpin >= cfg.vpin_pull_threshold:
                if signed_imbalance >= cfg.ofi_pull_threshold:
                    pull_ask = True
                    reasons.append("vpin_buy_sweep")
                elif signed_imbalance <= -cfg.ofi_pull_threshold:
                    pull_bid = True
                    reasons.append("vpin_sell_sweep")

            if pull_bid and pull_ask:
                halt_reason = "bidirectional_toxicity_pull"
            if reasons:
                side_pull_reason = ",".join(reasons)

        reading = ToxicityReading(
            symbol=sym,
            toxicity_score=tox_score,
            lead_lag_bp=lead_lag_bp,
            spread_multiplier=spread_mult,
            pull_bid=pull_bid,
            pull_ask=pull_ask,
            halt_reason=halt_reason,
            vpin=raw_vpin,
            signed_imbalance=signed_imbalance,
            ext_jump_bp=ext_jump_bp,
            side_pull_reason=side_pull_reason,
        )
        self._latest[sym] = reading
        return reading

    def latest(self, symbol: str) -> Optional[ToxicityReading]:
        return self._latest.get(str(symbol))

    def reset(self, symbol: Optional[str] = None) -> None:
        if symbol is None:
            self._flow_windows.clear()
            self._prev_ext_mid.clear()
            self._latest.clear()
        else:
            sym = str(symbol)
            self._flow_windows.pop(sym, None)
            self._prev_ext_mid.pop(sym, None)
            self._latest.pop(sym, None)


# ------------------------------------------------------------------------------------------------ MultiAssetQuoter
@dataclass(frozen=True)
class QuoteLevel:
    level: int
    side: str  # "buy" or "sell"
    price: float
    qty: float
    notional_usd: float
    reduce_only: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "level": int(self.level),
            "side": self.side,
            "price": _json_float(self.price),
            "qty": _json_float(self.qty),
            "notional_usd": _json_float(self.notional_usd, 4),
            "reduce_only": bool(self.reduce_only),
        }


@dataclass(frozen=True)
class AssetQuoteLadder:
    symbol: str
    mid: float
    external_mid: float
    reservation_price: float
    self_skew: float
    cross_skew: float
    total_skew: float
    skew_clamped: bool
    half_spread: float
    bids: Tuple[QuoteLevel, ...]
    asks: Tuple[QuoteLevel, ...]
    allow_bid: bool
    allow_ask: bool
    kill_mode: KillGateMode
    toxicity: ToxicityReading
    reasons: Tuple[str, ...] = ()

    @property
    def best_bid(self) -> Optional[float]:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Optional[float]:
        return self.asks[0].price if self.asks else None

    @property
    def quoted_spread_bp(self) -> Optional[float]:
        if self.best_bid is None or self.best_ask is None or self.mid <= 0.0:
            return None
        return ((self.best_ask - self.best_bid) / self.mid) * 1e4

    @property
    def top_bid_depth_usd(self) -> float:
        return self.bids[0].notional_usd if self.bids else 0.0

    @property
    def top_ask_depth_usd(self) -> float:
        return self.asks[0].notional_usd if self.asks else 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "mid": _json_float(self.mid),
            "external_mid": _json_float(self.external_mid),
            "reservation_price": _json_float(self.reservation_price, 6),
            "self_skew": _json_float(self.self_skew, 6),
            "cross_skew": _json_float(self.cross_skew, 6),
            "total_skew": _json_float(self.total_skew, 6),
            "skew_clamped": bool(self.skew_clamped),
            "half_spread": _json_float(self.half_spread, 6),
            "best_bid": _json_float(self.best_bid),
            "best_ask": _json_float(self.best_ask),
            "quoted_spread_bp": _json_float(self.quoted_spread_bp, 4),
            "top_bid_depth_usd": _json_float(self.top_bid_depth_usd, 4),
            "top_ask_depth_usd": _json_float(self.top_ask_depth_usd, 4),
            "bids": [lvl.to_dict() for lvl in self.bids],
            "asks": [lvl.to_dict() for lvl in self.asks],
            "allow_bid": bool(self.allow_bid),
            "allow_ask": bool(self.allow_ask),
            "kill_mode": self.kill_mode.value,
            "toxicity": self.toxicity.to_dict(),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class BetaHedgeOrder:
    symbol: str
    side: str  # "buy" or "sell"
    qty: float
    notional_usd: Optional[float]
    hedge_type: str  # "cross_asset_beta" | "direct_inventory" | "flatten"
    reason: str
    reduce_only: bool = False
    requires_manual_or_fallback_mark: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "qty": _json_float(self.qty, 8),
            "notional_usd": _json_float(self.notional_usd, 4),
            "hedge_type": self.hedge_type,
            "reason": self.reason,
            "reduce_only": self.reduce_only,
            "requires_manual_or_fallback_mark": self.requires_manual_or_fallback_mark,
        }


@dataclass(frozen=True)
class CrossAssetHedgeSignal:
    hedge_asset: str
    portfolio_beta_delta_usd: float
    portfolio_net_delta_usd: float
    portfolio_gross_usd: float
    per_asset_beta_equiv_usd: Dict[str, float]
    orders: Tuple[BetaHedgeOrder, ...]
    breached: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hedge_asset": self.hedge_asset,
            "portfolio_beta_delta_usd": _json_float(self.portfolio_beta_delta_usd, 4),
            "portfolio_net_delta_usd": _json_float(self.portfolio_net_delta_usd, 4),
            "portfolio_gross_usd": _json_float(self.portfolio_gross_usd, 4),
            "per_asset_beta_equiv_usd": {
                k: _json_float(v, 4) for k, v in sorted(self.per_asset_beta_equiv_usd.items())
            },
            "orders": [o.to_dict() for o in self.orders],
            "breached": bool(self.breached),
        }


@dataclass(frozen=True)
class MultiAssetQuoteBatch:
    ladders: Dict[str, AssetQuoteLadder]
    hedge_signal: CrossAssetHedgeSignal
    kill_mode: KillGateMode
    drawdown_usd: float
    drawdown_pct: float
    peak_equity_usd: float
    current_equity_usd: float
    halt_reasons: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ladders": {k: v.to_dict() for k, v in sorted(self.ladders.items())},
            "hedge_signal": self.hedge_signal.to_dict(),
            "kill_mode": self.kill_mode.value,
            "drawdown_usd": _json_float(self.drawdown_usd, 4),
            "drawdown_pct": _json_float(self.drawdown_pct, 6),
            "peak_equity_usd": _json_float(self.peak_equity_usd, 4),
            "current_equity_usd": _json_float(self.current_equity_usd, 4),
            "halt_reasons": list(self.halt_reasons),
        }


class _FillBudget:
    """Reserve USD risk for any subset of fills in one batch.

    Per symbol, the extrema are inventory minus all sells and inventory plus all buys.
    Worst gross sums the largest absolute endpoint of each symbol. Worst net uses the
    sum of the low/high endpoints across symbols. No pending fill offsets another.
    """

    def __init__(self, config: MarketMakerConfig, notionals: Mapping[str, Decimal]):
        self.low = dict(notionals)
        self.high = self.low.copy()
        self.worst_gross = sum(map(abs, self.low.values()), Decimal(0))
        self.net_low = self.net_high = sum(self.low.values(), Decimal(0))
        self.gross_limit = max(_dec(config.max_portfolio_gross_usd), self.worst_gross)
        net_limit = _dec(config.max_portfolio_net_delta_usd)
        self.net_floor = min(-net_limit, self.net_low)
        self.net_ceiling = max(net_limit, self.net_high)

    def qty_available(self, symbol: str, side: str, price: float, lot: float) -> float:
        others = self.worst_gross - max(abs(self.low[symbol]), abs(self.high[symbol]))
        gross_room = self.gross_limit - others
        if side == "buy":
            room = min(gross_room - self.high[symbol], self.net_ceiling - self.net_high)
        else:
            room = min(gross_room + self.low[symbol], self.net_low - self.net_floor)
        lot_size = _dec(lot)
        lots = (max(Decimal(0), room) / (_dec(price) * lot_size)).to_integral_value(rounding=ROUND_FLOOR)
        return float(lots * lot_size)

    def reserve(self, symbol: str, side: str, qty: float, price: float) -> None:
        self.worst_gross -= max(abs(self.low[symbol]), abs(self.high[symbol]))
        usd = _dec(qty) * _dec(price)
        if side == "buy":
            self.high[symbol] += usd
            self.net_high += usd
        else:
            self.low[symbol] -= usd
            self.net_low -= usd
        self.worst_gross += max(abs(self.low[symbol]), abs(self.high[symbol]))


class MultiAssetQuoter:
    """Multi-asset Avellaneda-Stoikov / GLT house market-making quoter with beta hedging and hard risk gates."""

    def __init__(self, config: MarketMakerConfig, shield: Optional[ToxicityShield] = None):
        self.config = config
        self.shield = shield if shield is not None else ToxicityShield(config.toxicity)
        self._assets = config.asset_map
        self._symbols = config.symbols
        self._beta_mat = config.beta_ndarray(self._symbols)

        # Rolling session drawdown watermark (sticky halt on breach per GROUND_TRUTH.md §4)
        self._peak_equity_usd: float = float(config.initial_equity_usd)
        self._drawdown_halted: bool = False
        self._drawdown_halt_reason: Optional[str] = None

    @property
    def drawdown_halted(self) -> bool:
        return self._drawdown_halted

    @property
    def peak_equity_usd(self) -> float:
        return self._peak_equity_usd

    def reset_drawdown_halt(self, new_peak_equity_usd: Optional[float] = None) -> None:
        """Explicit operator reset of sticky drawdown halt."""
        if new_peak_equity_usd is not None:
            if not _is_finite_pos(new_peak_equity_usd):
                raise ValueError(f"new_peak_equity_usd must be finite > 0, got {new_peak_equity_usd!r}")
            self._peak_equity_usd = float(new_peak_equity_usd)
        self._drawdown_halted = False
        self._drawdown_halt_reason = None

    def compute_reservation_prices(
        self,
        mids: Mapping[str, float],
        sigmas: Mapping[str, float],
        inventories: Mapping[str, float],
        external_mids: Optional[Mapping[str, float]] = None,
    ) -> Dict[str, Dict[str, float]]:
        """Exact multi-asset reservation prices via covariance vectorization:
        r_i = s_{i,0} - q_i * gamma * sigma_i^2 * tau - sum_{j != i} beta_{ij} * q_j * gamma * sigma_i * sigma_j * tau.
        """
        syms = [s for s in self._symbols if s in mids]
        n = len(syms)
        if n == 0:
            return {}

        s_vec = np.array([float(mids[s]) for s in syms], dtype=np.float64)
        ext_vec = np.array(
            [
                float(external_mids[s])
                if (external_mids is not None and s in external_mids and external_mids[s] is not None)
                else float(mids[s])
                for s in syms
            ],
            dtype=np.float64,
        )
        sig_vec = np.array([max(0.0, float(sigmas.get(s, 0.0))) for s in syms], dtype=np.float64)
        q_vec = np.array([float(inventories.get(s, 0.0)) for s in syms], dtype=np.float64)

        anchor_vec = s_vec + float(self.config.external_mid_weight) * (ext_vec - s_vec)
        beta_sub = self.config.beta_ndarray(syms)
        cov_mat = beta_sub * np.outer(sig_vec, sig_vec)

        gt = float(self.config.gamma) * float(self.config.tau)
        total_raw_vec = gt * (cov_mat @ q_vec)
        self_skew_vec = gt * (sig_vec ** 2) * q_vec
        cross_skew_vec = total_raw_vec - self_skew_vec

        out: Dict[str, Dict[str, float]] = {}
        for idx, sym in enumerate(syms):
            ac = self._assets[sym]
            anchor = float(anchor_vec[idx])
            raw_sk = float(total_raw_vec[idx])
            max_sk = max(float(ac.tick_size), float(self.config.max_skew_frac) * anchor)
            clamped_sk = max(-max_sk, min(max_sk, raw_sk))
            res_px = anchor - clamped_sk
            out[sym] = {
                "anchor": anchor,
                "reservation_price": res_px,
                "self_skew": float(self_skew_vec[idx]),
                "cross_skew": float(cross_skew_vec[idx]),
                "raw_skew": raw_sk,
                "total_skew": clamped_sk,
                "skew_clamped": abs(raw_sk) > max_sk + 1e-12,
            }
        return out

    def compute_beta_hedge_signal(
        self,
        mids: Mapping[str, float],
        sigmas: Mapping[str, float],
        inventories: Mapping[str, float],
        *,
        force_flatten: bool = False,
        _fill_budget: Optional[_FillBudget] = None,
    ) -> CrossAssetHedgeSignal:
        """Compute portfolio cross-asset beta hedge targets and direct idiosyncratic excess hedges."""
        syms = [s for s in self._symbols if s in mids and _is_finite_pos(float(mids[s]))]
        hedge_sym = self.config.primary_hedge_asset
        if hedge_sym not in syms and syms:
            hedge_sym = syms[0]

        h_mid = float(mids[hedge_sym]) if hedge_sym in syms else 1.0
        h_ac = self._assets.get(hedge_sym)
        h_sig = float(sigmas.get(hedge_sym, (h_ac.default_vol_rel * h_mid) if h_ac else 0.0))
        h_vol_rel = (h_sig / h_mid) if (h_mid > 0.0 and h_sig > 0.0) else (h_ac.default_vol_rel if h_ac else 1e-4)

        per_asset_beta_equiv: Dict[str, float] = {}
        net_delta = 0.0
        gross_usd = 0.0
        beta_delta_total = 0.0

        for sym in syms:
            s_px = float(mids[sym])
            q_i = float(inventories.get(sym, 0.0))
            ntl_i = q_i * s_px
            net_delta += ntl_i
            gross_usd += abs(ntl_i)

            if sym == hedge_sym:
                b_equiv = ntl_i
            else:
                ac_i = self._assets[sym]
                sig_i = float(sigmas.get(sym, ac_i.default_vol_rel * s_px))
                vol_rel_i = (sig_i / s_px) if (s_px > 0.0 and sig_i > 0.0) else ac_i.default_vol_rel
                ret_beta = self.config.beta(sym, hedge_sym) * (vol_rel_i / max(h_vol_rel, 1e-12))
                b_equiv = ret_beta * ntl_i
            per_asset_beta_equiv[sym] = b_equiv
            beta_delta_total += b_equiv

        orders: List[BetaHedgeOrder] = []

        if force_flatten:
            for sym, qty in sorted(inventories.items()):
                q_i = float(qty)
                if q_i == 0.0:
                    continue
                asset = self._assets.get(sym)
                mark = float(mids[sym]) if sym in syms else None
                qty_flat = ia.round_qty_to_lot(abs(q_i), asset.lot_size) if asset is not None else 0.0
                requires_fallback = mark is None or asset is None
                if requires_fallback:
                    reason = "drawdown_flatten_requires_manual_or_fallback_mark"
                elif qty_flat == 0.0:
                    reason = "drawdown_flatten_requires_lot_resolution"
                else:
                    reason = "drawdown_flatten_close"
                close_qty = abs(q_i) if requires_fallback or qty_flat == 0.0 else qty_flat
                orders.append(BetaHedgeOrder(
                    symbol=sym,
                    side="sell" if q_i > 0.0 else "buy",
                    qty=close_qty,
                    notional_usd=close_qty * mark if mark is not None else None,
                    hedge_type="flatten",
                    reason=reason,
                    reduce_only=True,
                    requires_manual_or_fallback_mark=requires_fallback,
                ))
            return CrossAssetHedgeSignal(
                hedge_asset=hedge_sym,
                portfolio_beta_delta_usd=beta_delta_total,
                portfolio_net_delta_usd=net_delta,
                portfolio_gross_usd=gross_usd,
                per_asset_beta_equiv_usd=per_asset_beta_equiv,
                orders=tuple(orders),
                breached=len(orders) > 0,
            )

        remaining_cap = float(self.config.max_hedge_notional_usd)
        beta_band = float(self.config.portfolio_beta_hedge_band_usd)
        breached = False

        # Size direct reductions first. A reduction by fraction f removes f of its USD beta delta.
        residual_beta = beta_delta_total
        for sym in syms:
            ac_i = self._assets[sym]
            s_px = float(mids[sym])
            q_i = float(inventories.get(sym, 0.0))
            ntl_i = q_i * s_px
            if abs(ntl_i) <= ac_i.direct_hedge_band_usd or remaining_cap <= 0.0:
                continue
            breached = True
            side = "sell" if ntl_i > 0.0 else "buy"
            excess = min(abs(ntl_i) - ac_i.direct_hedge_band_usd, remaining_cap)
            qty = ia.round_qty_to_lot(excess / s_px, ac_i.lot_size)
            if _fill_budget is not None:
                qty = min(qty, _fill_budget.qty_available(sym, side, s_px, ac_i.lot_size))
            executed = qty * s_px
            if qty > 0.0 and executed >= ac_i.min_notional:
                orders.append(BetaHedgeOrder(
                    sym, side, qty, executed, "direct_inventory", f"direct_inventory_band_breach_{side}",
                    reduce_only=True,
                ))
                remaining_cap = max(0.0, remaining_cap - executed)
                residual_beta -= per_asset_beta_equiv[sym] * (qty / abs(q_i))
                if _fill_budget is not None:
                    _fill_budget.reserve(sym, side, qty, s_px)

        if hedge_sym in syms and abs(residual_beta) > beta_band and remaining_cap > 0.0:
            breached = True
            side = "sell" if residual_beta > 0.0 else "buy"
            excess = min(abs(residual_beta) - beta_band, remaining_cap)
            qty = ia.round_qty_to_lot(excess / h_mid, h_ac.lot_size)
            if _fill_budget is not None:
                qty = min(qty, _fill_budget.qty_available(hedge_sym, side, h_mid, h_ac.lot_size))
            notional = qty * h_mid
            if qty > 0.0 and notional >= h_ac.min_notional:
                orders.append(BetaHedgeOrder(
                    hedge_sym, side, qty, notional, "cross_asset_beta", f"portfolio_beta_delta_breach_{side}",
                ))
                if _fill_budget is not None:
                    _fill_budget.reserve(hedge_sym, side, qty, h_mid)

        return CrossAssetHedgeSignal(
            hedge_asset=hedge_sym,
            portfolio_beta_delta_usd=beta_delta_total,
            portfolio_net_delta_usd=net_delta,
            portfolio_gross_usd=gross_usd,
            per_asset_beta_equiv_usd=per_asset_beta_equiv,
            orders=tuple(orders),
            breached=breached,
        )

    def quote_all(
        self,
        market_state: Mapping[str, Mapping[str, Any]],
        inventories: Mapping[str, float],
        *,
        current_equity_usd: Optional[float] = None,
        toxicity_overrides: Optional[Mapping[str, ToxicityReading]] = None,
        update_shield: bool = True,
    ) -> MultiAssetQuoteBatch:
        """Compute multi-asset quote ladders, toxicity protection, beta hedges, and risk gates causally."""
        eq = float(self._peak_equity_usd if current_equity_usd is None else current_equity_usd)
        if not math.isfinite(eq):
            self._drawdown_halted = True
            self._drawdown_halt_reason = "non_finite_equity"
            eq = 0.0

        if eq > self._peak_equity_usd:
            self._peak_equity_usd = eq
        dd_usd = max(0.0, self._peak_equity_usd - eq)
        dd_pct = (dd_usd / self._peak_equity_usd) if self._peak_equity_usd > 0.0 else 1.0

        halt_reasons: List[str] = []
        if dd_usd >= float(self.config.max_session_drawdown_usd):
            self._drawdown_halted = True
            self._drawdown_halt_reason = "session_drawdown_usd_breach"
        elif dd_pct >= float(self.config.max_session_drawdown_pct):
            self._drawdown_halted = True
            self._drawdown_halt_reason = "session_drawdown_pct_breach"

        if self._drawdown_halted:
            halt_reasons.append(self._drawdown_halt_reason or "session_drawdown_halt")

        # Extract per-asset state & evaluate ToxicityShield causally
        mids: Dict[str, float] = {}
        ext_mids: Dict[str, float] = {}
        sigmas: Dict[str, float] = {}
        best_bids: Dict[str, Optional[float]] = {}
        best_asks: Dict[str, Optional[float]] = {}
        tox_readings: Dict[str, ToxicityReading] = {}

        active_syms = [s for s in self._symbols if s in market_state]
        for sym in active_syms:
            st = market_state[sym]
            ac = self._assets[sym]
            mid = _snapshot_price(st.get("mid"))
            ext_raw = st.get("external_mid", mid)
            ext = mid if ext_raw is None else _snapshot_price(ext_raw)

            mids[sym] = mid
            ext_mids[sym] = ext

            raw_sig = st.get("sigma")
            if raw_sig is not None:
                sigmas[sym] = max(0.0, float(raw_sig))
            elif st.get("vol_rel") is not None:
                sigmas[sym] = max(0.0, float(st["vol_rel"])) * max(0.0, mid)
            else:
                sigmas[sym] = float(ac.default_vol_rel) * max(0.0, mid)

            bb = st.get("best_bid")
            ba = st.get("best_ask")
            best_bids[sym] = None if bb is None else _snapshot_price(bb)
            best_asks[sym] = None if ba is None else _snapshot_price(ba)

            if toxicity_overrides is not None and sym in toxicity_overrides:
                tox_readings[sym] = toxicity_overrides[sym]
            elif update_shield:
                tox_readings[sym] = self.shield.update(
                    symbol=sym,
                    internal_mid=mid,
                    external_mid=ext,
                    buy_volume=float(st.get("buy_volume", 0.0)),
                    sell_volume=float(st.get("sell_volume", 0.0)),
                    trades=st.get("trades"),
                )
            else:
                prev = self.shield.latest(sym)
                if prev is not None:
                    tox_readings[sym] = prev
                else:
                    tox_readings[sym] = ToxicityReading(
                        symbol=sym,
                        toxicity_score=0.0,
                        lead_lag_bp=0.0,
                        spread_multiplier=1.0,
                        pull_bid=False,
                        pull_ask=False,
                        halt_reason=None,
                    )

        # Portfolio-level risk gate checks
        valid_mids = {s: m for s, m in mids.items() if _is_finite_pos(m)}
        notionals = {sym: _dec(inventories.get(sym, 0.0)) * _dec(mark) for sym, mark in valid_mids.items()}
        net_delta_usd = sum(notionals.values())
        gross_usd = sum(map(abs, notionals.values()))
        unmarked = sorted(sym for sym, qty in inventories.items() if float(qty) != 0.0 and sym not in valid_mids)

        portfolio_gross_breach = gross_usd >= _dec(self.config.max_portfolio_gross_usd)
        portfolio_long_delta_breach = net_delta_usd >= _dec(self.config.max_portfolio_net_delta_usd)
        portfolio_short_delta_breach = net_delta_usd <= -_dec(self.config.max_portfolio_net_delta_usd)

        if self._drawdown_halted:
            portfolio_mode = KillGateMode.FLATTEN
        elif unmarked or portfolio_gross_breach or portfolio_long_delta_breach or portfolio_short_delta_breach:
            portfolio_mode = KillGateMode.REDUCE_ONLY
            if unmarked:
                halt_reasons.append("unmarked_inventory:" + ",".join(unmarked))
            if portfolio_gross_breach:
                halt_reasons.append("portfolio_gross_cap_breach")
            if portfolio_long_delta_breach:
                halt_reasons.append("portfolio_net_long_delta_cap_breach")
            if portfolio_short_delta_breach:
                halt_reasons.append("portfolio_net_short_delta_cap_breach")
        else:
            portfolio_mode = KillGateMode.NORMAL

        res_map = self.compute_reservation_prices(valid_mids, sigmas, inventories, ext_mids)
        fill_budget = _FillBudget(self.config, notionals)
        hedge_mids = valid_mids
        if self._drawdown_halted:
            hedge_mids = {
                sym: mid for sym, mid in valid_mids.items()
                if not _invalid_bbo(best_bids[sym], best_asks[sym])
            }
        elif unmarked:
            hedge_mids = {}
        hedge_signal = self.compute_beta_hedge_signal(
            hedge_mids, sigmas, inventories, force_flatten=self._drawdown_halted, _fill_budget=fill_budget,
        )

        ladders: Dict[str, AssetQuoteLadder] = {}
        for sym in active_syms:
            ac = self._assets[sym]
            mid = mids[sym]
            ext = ext_mids[sym]
            tox = tox_readings[sym]
            q_i = float(inventories.get(sym, 0.0))
            bb = best_bids[sym]
            ba = best_asks[sym]

            # Invalid market or crossed BBO -> fail-closed empty ladder
            if not _is_finite_pos(mid) or _invalid_bbo(bb, ba):
                ladders[sym] = AssetQuoteLadder(
                    symbol=sym,
                    mid=mid if math.isfinite(mid) else 0.0,
                    external_mid=ext if math.isfinite(ext) else 0.0,
                    reservation_price=mid if _is_finite_pos(mid) else 0.0,
                    self_skew=0.0,
                    cross_skew=0.0,
                    total_skew=0.0,
                    skew_clamped=False,
                    half_spread=0.0,
                    bids=(),
                    asks=(),
                    allow_bid=False,
                    allow_ask=False,
                    kill_mode=portfolio_mode,
                    toxicity=tox,
                    reasons=("invalid_or_crossed_book",),
                )
                continue

            rm = res_map[sym]
            anchor = rm["anchor"]
            res_px = rm["reservation_price"]
            sig_i = sigmas[sym]
            reasons: List[str] = []

            # Drawdown FLATTEN pulls ALL quotes immediately
            if self._drawdown_halted:
                ladders[sym] = AssetQuoteLadder(
                    symbol=sym,
                    mid=mid,
                    external_mid=ext,
                    reservation_price=res_px,
                    self_skew=rm["self_skew"],
                    cross_skew=rm["cross_skew"],
                    total_skew=rm["total_skew"],
                    skew_clamped=bool(rm["skew_clamped"]),
                    half_spread=0.0,
                    bids=(),
                    asks=(),
                    allow_bid=False,
                    allow_ask=False,
                    kill_mode=KillGateMode.FLATTEN,
                    toxicity=tox,
                    reasons=(self._drawdown_halt_reason or "session_drawdown_halt",),
                )
                continue

            # Per-asset inventory & portfolio cap gating
            max_units_eff = min(float(ac.max_inventory_units), float(ac.max_inventory_usd) / mid)
            long_cap_hit = q_i >= max_units_eff - 1e-12
            short_cap_hit = q_i <= -max_units_eff + 1e-12

            allow_bid = not tox.pull_bid
            allow_ask = not tox.pull_ask
            bid_reduce_only = False
            ask_reduce_only = False
            asset_mode = portfolio_mode

            if tox.halt_reason is not None:
                reasons.append(tox.halt_reason)
            elif tox.side_pull_reason is not None:
                reasons.append(tox.side_pull_reason)

            if long_cap_hit:
                allow_bid = False
                ask_reduce_only = True
                asset_mode = KillGateMode.REDUCE_ONLY
                reasons.append("asset_long_inventory_cap")
            if short_cap_hit:
                allow_ask = False
                bid_reduce_only = True
                asset_mode = KillGateMode.REDUCE_ONLY
                reasons.append("asset_short_inventory_cap")

            if portfolio_gross_breach:
                if q_i > 0.0:
                    allow_bid = False
                    ask_reduce_only = True
                elif q_i < 0.0:
                    allow_ask = False
                    bid_reduce_only = True
                else:
                    allow_bid = False
                    allow_ask = False
                reasons.append("portfolio_gross_reduce_only")

            if portfolio_long_delta_breach:
                allow_bid = False
                if q_i > 0.0:
                    ask_reduce_only = True
                reasons.append("portfolio_net_long_block_bids")

            if portfolio_short_delta_breach:
                allow_ask = False
                if q_i < 0.0:
                    bid_reduce_only = True
                reasons.append("portfolio_net_short_block_asks")

            # Reduce-only side can only quote if inventory actually exists on the opposite side
            if bid_reduce_only and q_i >= 0.0:
                allow_bid = False
            if ask_reduce_only and q_i <= 0.0:
                allow_ask = False

            # Optimal Guéant-Lehalle-Tapia / Avellaneda-Stoikov half-spread with tick/fee floor
            gamma = float(self.config.gamma)
            tau = float(self.config.tau)
            as_half = 0.5 * gamma * (sig_i ** 2) * tau + (1.0 / gamma) * math.log(1.0 + gamma / float(ac.kappa))
            fee_px = float(ac.maker_fee_bp) * 1e-4 * anchor
            floor_px = max(
                float(ac.tick_size),
                (float(ac.min_half_spread_bp) + max(0.0, float(ac.maker_fee_bp))) * 1e-4 * anchor,
            )
            basis_pad = float(self.config.basis_widen_mult) * abs(ext - mid)
            half_spread = max(floor_px, max(0.0, as_half + fee_px) * float(tox.spread_multiplier) + basis_pad)

            if unmarked:
                allow_bid = allow_ask = False
                reasons.append("unmarked_portfolio_inventory")

            if not allow_bid and not allow_ask:
                ladders[sym] = AssetQuoteLadder(
                    symbol=sym,
                    mid=mid,
                    external_mid=ext,
                    reservation_price=res_px,
                    self_skew=rm["self_skew"],
                    cross_skew=rm["cross_skew"],
                    total_skew=rm["total_skew"],
                    skew_clamped=bool(rm["skew_clamped"]),
                    half_spread=half_spread,
                    bids=(),
                    asks=(),
                    allow_bid=False,
                    allow_ask=False,
                    kill_mode=asset_mode,
                    toxicity=tox,
                    reasons=tuple(reasons) if reasons else ("both_sides_pulled",),
                )
                continue

            # Touch-safe ALO tick bounds (exact Decimal integer ticks)
            tk = float(ac.tick_size)
            d_tk = _dec(tk)
            if ba is not None:
                max_bid_ticks = _ticks_floor(ba, tk) - 1
            else:
                max_bid_ticks = int(
                    ((_dec(mid) - Decimal("0.5") * d_tk) / d_tk).to_integral_value(rounding=ROUND_FLOOR)
                )

            if bb is not None:
                min_ask_ticks = _ticks_ceil(bb, tk) + 1
            else:
                min_ask_ticks = int(
                    ((_dec(mid) + Decimal("0.5") * d_tk) / d_tk).to_integral_value(rounding=ROUND_CEILING)
                )

            l1_bid_ticks = max(1, min(_ticks_floor(res_px - half_spread, tk), max(1, max_bid_ticks)))
            l1_ask_ticks = max(2, max(_ticks_ceil(res_px + half_spread, tk), min_ask_ticks))

            if l1_bid_ticks >= l1_ask_ticks:
                if q_i > 0.0:
                    l1_bid_ticks = max(1, l1_ask_ticks - 1)
                else:
                    l1_ask_ticks = l1_bid_ticks + 1

            # Build multi-level L1/L2/L3 bid and ask ladders
            n_lvls = self.config.ladder_levels
            sp_mults = self.config.level_spread_multipliers[:n_lvls]
            sz_mults = self.config.level_size_multipliers[:n_lvls]

            bid_levels: List[QuoteLevel] = []
            ask_levels: List[QuoteLevel] = []

            if allow_bid:
                # Cap total bid quantity by remaining headroom to long cap (or |q_i| if reduce-only)
                bid_qty_budget = (
                    ia.round_qty_to_lot(abs(q_i), ac.lot_size)
                    if bid_reduce_only
                    else ia.round_qty_to_lot(max(0.0, max_units_eff - q_i), ac.lot_size)
                )
                prev_b_ticks: Optional[int] = None
                for k in range(n_lvls):
                    if bid_qty_budget <= 0.0:
                        break
                    if k == 0:
                        bt = l1_bid_ticks
                    else:
                        raw_bt = _ticks_floor(res_px - float(sp_mults[k]) * half_spread, tk)
                        bt = min(raw_bt, (prev_b_ticks - 1) if prev_b_ticks is not None else l1_bid_ticks - 1)
                    if bt < 1:
                        break
                    px_b = _tick_price(bt, tk)
                    # Post-only touch guard verification
                    if ba is not None and px_b >= ba:
                        continue
                    target_ntl = float(ac.base_quote_notional_usd) * float(sz_mults[k])
                    risk_px = mid if bid_reduce_only else max(mid, px_b)
                    risk_qty = fill_budget.qty_available(sym, "buy", risk_px, ac.lot_size)
                    raw_qty = min(target_ntl / px_b, bid_qty_budget, risk_qty)
                    qty_b = ia.round_qty_to_lot(raw_qty, ac.lot_size)
                    if qty_b <= 0.0:
                        continue
                    ntl_b = qty_b * px_b
                    if not bid_reduce_only and ntl_b < float(ac.min_notional):
                        continue
                    fill_budget.reserve(sym, "buy", qty_b, risk_px)
                    bid_levels.append(
                        QuoteLevel(
                            level=k + 1,
                            side="buy",
                            price=px_b,
                            qty=qty_b,
                            notional_usd=ntl_b,
                            reduce_only=bid_reduce_only,
                        )
                    )
                    bid_qty_budget = ia.round_qty_to_lot(max(0.0, bid_qty_budget - qty_b), ac.lot_size)
                    prev_b_ticks = bt

            if allow_ask:
                ask_qty_budget = (
                    ia.round_qty_to_lot(abs(q_i), ac.lot_size)
                    if ask_reduce_only
                    else ia.round_qty_to_lot(max(0.0, max_units_eff + q_i), ac.lot_size)
                )
                prev_a_ticks: Optional[int] = None
                for k in range(n_lvls):
                    if ask_qty_budget <= 0.0:
                        break
                    if k == 0:
                        at = l1_ask_ticks
                    else:
                        raw_at = _ticks_ceil(res_px + float(sp_mults[k]) * half_spread, tk)
                        at = max(raw_at, (prev_a_ticks + 1) if prev_a_ticks is not None else l1_ask_ticks + 1)
                    px_a = _tick_price(at, tk)
                    if bb is not None and px_a <= bb:
                        continue
                    target_ntl = float(ac.base_quote_notional_usd) * float(sz_mults[k])
                    risk_px = mid if ask_reduce_only else max(mid, px_a)
                    risk_qty = fill_budget.qty_available(sym, "sell", risk_px, ac.lot_size)
                    raw_qty = min(target_ntl / px_a, ask_qty_budget, risk_qty)
                    qty_a = ia.round_qty_to_lot(raw_qty, ac.lot_size)
                    if qty_a <= 0.0:
                        continue
                    ntl_a = qty_a * px_a
                    if not ask_reduce_only and ntl_a < float(ac.min_notional):
                        continue
                    fill_budget.reserve(sym, "sell", qty_a, risk_px)
                    ask_levels.append(
                        QuoteLevel(
                            level=k + 1,
                            side="sell",
                            price=px_a,
                            qty=qty_a,
                            notional_usd=ntl_a,
                            reduce_only=ask_reduce_only,
                        )
                    )
                    ask_qty_budget = ia.round_qty_to_lot(max(0.0, ask_qty_budget - qty_a), ac.lot_size)
                    prev_a_ticks = at

            # Final strict self-cross guard
            if bid_levels and ask_levels and bid_levels[0].price >= ask_levels[0].price:
                if q_i > 0.0:
                    bid_levels = []
                else:
                    ask_levels = []

            if not reasons:
                reasons.append("ok")

            ladders[sym] = AssetQuoteLadder(
                symbol=sym,
                mid=mid,
                external_mid=ext,
                reservation_price=res_px,
                self_skew=rm["self_skew"],
                cross_skew=rm["cross_skew"],
                total_skew=rm["total_skew"],
                skew_clamped=bool(rm["skew_clamped"]),
                half_spread=half_spread,
                bids=tuple(bid_levels),
                asks=tuple(ask_levels),
                allow_bid=bool(bid_levels),
                allow_ask=bool(ask_levels),
                kill_mode=asset_mode,
                toxicity=tox,
                reasons=tuple(reasons),
            )

        return MultiAssetQuoteBatch(
            ladders=ladders,
            hedge_signal=hedge_signal,
            kill_mode=portfolio_mode,
            drawdown_usd=dd_usd,
            drawdown_pct=dd_pct,
            peak_equity_usd=self._peak_equity_usd,
            current_equity_usd=eq,
            halt_reasons=tuple(halt_reasons),
        )


# ------------------------------------------------------------------------------------------------ SLAComplianceTracker
@dataclass
class _SymbolSLAState:
    total_steps: int = 0
    two_sided_steps: int = 0
    qualifying_steps: int = 0
    total_duration_s: float = 0.0
    two_sided_duration_s: float = 0.0
    qualifying_duration_s: float = 0.0
    spread_bp_duration_sum: float = 0.0
    min_depth_duration_sum: float = 0.0
    bid_depth_duration_sum: float = 0.0
    ask_depth_duration_sum: float = 0.0
    maker_volume_usd: float = 0.0


class SLAComplianceTracker:
    """Step-by-step exact audit of exchange MM SLA uptime, spreads, depth, pass/fail, and maker rebate projection."""

    def __init__(self, target: SLATarget):
        if not isinstance(target, SLATarget):
            raise TypeError(f"target must be SLATarget, got {type(target).__name__}")
        self.target = target
        self._by_symbol: Dict[str, _SymbolSLAState] = {}

    def _state(self, symbol: str) -> _SymbolSLAState:
        sym = str(symbol)
        st = self._by_symbol.get(sym)
        if st is None:
            st = _SymbolSLAState()
            self._by_symbol[sym] = st
        return st

    def record_step(
        self,
        symbol: str,
        *,
        mid_px: float,
        bid_px: Optional[float],
        ask_px: Optional[float],
        bid_depth_usd: float = 0.0,
        ask_depth_usd: float = 0.0,
        maker_volume_usd: float = 0.0,
        step_duration_s: float = 1.0,
    ) -> Dict[str, Any]:
        """Record a single quoting step observation for SLA compliance audit."""
        if not _is_finite_pos(step_duration_s):
            raise ValueError(f"step_duration_s must be finite > 0, got {step_duration_s!r}")
        if not _is_finite_nonneg(maker_volume_usd):
            raise ValueError(f"maker_volume_usd must be finite >= 0, got {maker_volume_usd!r}")

        st = self._state(symbol)
        dt = float(step_duration_s)
        b_dep = max(0.0, float(bid_depth_usd)) if (bid_px is not None and math.isfinite(float(bid_depth_usd))) else 0.0
        a_dep = max(0.0, float(ask_depth_usd)) if (ask_px is not None and math.isfinite(float(ask_depth_usd))) else 0.0

        is_two_sided = (
            bid_px is not None
            and ask_px is not None
            and _is_finite_pos(bid_px)
            and _is_finite_pos(ask_px)
            and float(bid_px) < float(ask_px)
            and _is_finite_pos(mid_px)
        )
        spread_bp: Optional[float] = (
            ((float(ask_px) - float(bid_px)) / float(mid_px)) * 1e4 if is_two_sided else None
        )
        min_depth = min(b_dep, a_dep) if is_two_sided else 0.0
        is_qualifying = (
            is_two_sided
            and spread_bp is not None
            and spread_bp <= float(self.target.max_spread_bp) + 1e-12
            and min_depth >= float(self.target.min_top_depth_usd) - 1e-12
        )

        st.total_steps += 1
        st.total_duration_s += dt
        st.bid_depth_duration_sum += b_dep * dt
        st.ask_depth_duration_sum += a_dep * dt
        st.min_depth_duration_sum += min_depth * dt
        st.maker_volume_usd += float(maker_volume_usd)

        if is_two_sided and spread_bp is not None:
            st.two_sided_steps += 1
            st.two_sided_duration_s += dt
            st.spread_bp_duration_sum += spread_bp * dt
        if is_qualifying:
            st.qualifying_steps += 1
            st.qualifying_duration_s += dt

        return {
            "symbol": str(symbol),
            "is_two_sided": is_two_sided,
            "is_qualifying": is_qualifying,
            "quoted_spread_bp": _json_float(spread_bp, 4),
            "min_side_depth_usd": _json_float(min_depth, 4),
        }

    def record_ladder(
        self,
        ladder: AssetQuoteLadder,
        *,
        maker_volume_usd: float = 0.0,
        step_duration_s: float = 1.0,
    ) -> Dict[str, Any]:
        return self.record_step(
            ladder.symbol,
            mid_px=ladder.mid,
            bid_px=ladder.best_bid,
            ask_px=ladder.best_ask,
            bid_depth_usd=ladder.top_bid_depth_usd,
            ask_depth_usd=ladder.top_ask_depth_usd,
            maker_volume_usd=maker_volume_usd,
            step_duration_s=step_duration_s,
        )

    def record_maker_volume(self, symbol: str, volume_usd: float) -> None:
        if not _is_finite_nonneg(volume_usd):
            raise ValueError(f"volume_usd must be finite >= 0, got {volume_usd!r}")
        self._state(symbol).maker_volume_usd += float(volume_usd)

    def symbol_report(self, symbol: str, *, total_portfolio_maker_volume_usd: Optional[float] = None) -> Dict[str, Any]:
        sym = str(symbol)
        st = self._by_symbol.get(sym, _SymbolSLAState())
        tot_dt = st.total_duration_s

        uptime_pct = (100.0 * st.two_sided_duration_s / tot_dt) if tot_dt > 0.0 else 0.0
        qual_uptime_pct = (100.0 * st.qualifying_duration_s / tot_dt) if tot_dt > 0.0 else 0.0
        avg_spread_bp: Optional[float] = (
            (st.spread_bp_duration_sum / st.two_sided_duration_s) if st.two_sided_duration_s > 0.0 else None
        )
        avg_depth_usd = (st.min_depth_duration_sum / tot_dt) if tot_dt > 0.0 else 0.0
        avg_bid_depth_usd = (st.bid_depth_duration_sum / tot_dt) if tot_dt > 0.0 else 0.0
        avg_ask_depth_usd = (st.ask_depth_duration_sum / tot_dt) if tot_dt > 0.0 else 0.0

        fail_reasons: List[str] = []
        if st.total_steps == 0:
            fail_reasons.append("no_observations")
        if uptime_pct + 1e-12 < float(self.target.min_two_sided_uptime_pct):
            fail_reasons.append(
                f"uptime_below_target:{uptime_pct:.2f}%<{self.target.min_two_sided_uptime_pct:.2f}%"
            )
        if avg_spread_bp is None or avg_spread_bp > float(self.target.max_spread_bp) + 1e-12:
            fail_reasons.append(
                f"spread_above_target:{'none' if avg_spread_bp is None else f'{avg_spread_bp:.2f}'}bp>{self.target.max_spread_bp:.2f}bp"
            )
        if avg_depth_usd + 1e-12 < float(self.target.min_top_depth_usd):
            fail_reasons.append(
                f"depth_below_target:${avg_depth_usd:.2f}<${self.target.min_top_depth_usd:.2f}"
            )

        sla_passed = len(fail_reasons) == 0
        tier_vol = (
            float(total_portfolio_maker_volume_usd)
            if total_portfolio_maker_volume_usd is not None
            else st.maker_volume_usd
        )
        tier = self.target.tier_for_volume(tier_vol)
        achieved_rebate_bp = float(tier.rebate_bp) if sla_passed else float(self.target.sla_miss_rebate_bp)
        realized_rebate_usd = st.maker_volume_usd * achieved_rebate_bp * 1e-4

        proj_scale = ((float(self.target.projection_window_days) * 86_400.0) / tot_dt) if tot_dt > 0.0 else 0.0
        projected_window_volume_usd = st.maker_volume_usd * proj_scale
        proj_tier = self.target.tier_for_volume(tier_vol * proj_scale if tot_dt > 0.0 else 0.0)
        proj_rebate_bp = float(proj_tier.rebate_bp) if sla_passed else float(self.target.sla_miss_rebate_bp)
        projected_window_rebate_usd = projected_window_volume_usd * proj_rebate_bp * 1e-4

        return {
            "symbol": sym,
            "total_steps": st.total_steps,
            "two_sided_steps": st.two_sided_steps,
            "qualifying_steps": st.qualifying_steps,
            "two_sided_uptime_pct": _json_float(uptime_pct, 4),
            "qualifying_uptime_pct": _json_float(qual_uptime_pct, 4),
            "avg_quoted_spread_bp": _json_float(avg_spread_bp, 4),
            "avg_depth_usd": _json_float(avg_depth_usd, 4),
            "avg_bid_depth_usd": _json_float(avg_bid_depth_usd, 4),
            "avg_ask_depth_usd": _json_float(avg_ask_depth_usd, 4),
            "maker_volume_usd": _json_float(st.maker_volume_usd, 4),
            "sla_passed": sla_passed,
            "fail_reasons": fail_reasons,
            "tier_name": tier.name if sla_passed else "SLA_MISS",
            "achieved_rebate_bp": _json_float(achieved_rebate_bp, 4),
            "realized_rebate_usd": _json_float(realized_rebate_usd, 6),
            "projected_window_days": _json_float(self.target.projection_window_days, 2),
            "projected_window_volume_usd": _json_float(projected_window_volume_usd, 4),
            "projected_window_rebate_usd": _json_float(projected_window_rebate_usd, 4),
        }

    def scorecard(self) -> Dict[str, Any]:
        total_vol = sum(st.maker_volume_usd for st in self._by_symbol.values())
        per_sym = {
            sym: self.symbol_report(sym, total_portfolio_maker_volume_usd=total_vol)
            for sym in sorted(self._by_symbol.keys())
        }
        all_passed = bool(per_sym) and all(r["sla_passed"] for r in per_sym.values())
        total_realized_rebate = sum(float(r["realized_rebate_usd"] or 0.0) for r in per_sym.values())
        total_projected_rebate = sum(float(r["projected_window_rebate_usd"] or 0.0) for r in per_sym.values())
        mean_uptime = (
            sum(float(r["two_sided_uptime_pct"] or 0.0) for r in per_sym.values()) / len(per_sym)
            if per_sym
            else 0.0
        )
        valid_spreads = [float(r["avg_quoted_spread_bp"]) for r in per_sym.values() if r["avg_quoted_spread_bp"] is not None]
        mean_spread = (sum(valid_spreads) / len(valid_spreads)) if valid_spreads else None
        mean_depth = (
            sum(float(r["avg_depth_usd"] or 0.0) for r in per_sym.values()) / len(per_sym)
            if per_sym
            else 0.0
        )

        return {
            "target": {
                "min_two_sided_uptime_pct": float(self.target.min_two_sided_uptime_pct),
                "max_spread_bp": float(self.target.max_spread_bp),
                "min_top_depth_usd": float(self.target.min_top_depth_usd),
                "sla_miss_rebate_bp": float(self.target.sla_miss_rebate_bp),
                "projection_window_days": float(self.target.projection_window_days),
            },
            "all_symbols_passed": all_passed,
            "portfolio_maker_volume_usd": _json_float(total_vol, 4),
            "portfolio_realized_rebate_usd": _json_float(total_realized_rebate, 6),
            "portfolio_projected_rebate_usd": _json_float(total_projected_rebate, 4),
            "mean_two_sided_uptime_pct": _json_float(mean_uptime, 4),
            "mean_quoted_spread_bp": _json_float(mean_spread, 4),
            "mean_depth_usd": _json_float(mean_depth, 4),
            "by_symbol": per_sym,
        }


# ------------------------------------------------------------------------------------------------ zero-disk-I/O simulated adapter bridge
class InMemorySentJournal(ia.IntafacedSentJournal):
    """Zero-disk-I/O SentJournal implementing identical V02 lookup-before-resend semantics strictly in RAM."""

    def __init__(self) -> None:
        self.path = Path(":memory:")
        self._records: List[Dict[str, Any]] = []

    def _append(self, rec: Dict[str, Any]) -> None:
        self._records.append(dict(rec))

    def latest_by_id(self) -> Dict[Tuple[str, str], Dict[str, Any]]:
        out: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for rec in self._records:
            if rec.get("venue") and rec.get("client_id"):
                out[(str(rec["venue"]), str(rec["client_id"]))] = dict(rec)
        return out


class SimulatedIntafacedAdapter(ia.IntafacedVenueAdapter):
    """Zero-disk-I/O paper IntafacedVenueAdapter backed by FakeIntafacedExchange + InMemorySentJournal.

    Provides clean multi-asset integration between `intafaced_mm_engine.py` and `intafaced_adapter.py`
    while keeping `order_path = "paper"` and zero filesystem side effects.
    """

    def __init__(
        self,
        *,
        instruments: Optional[Sequence[vs.InstrumentSpec]] = None,
        config: Optional[MarketMakerConfig] = None,
        initial_mids: Optional[Mapping[str, float]] = None,
        half_spread_ticks: int = 1,
        level_qty: float = 50.0,
        levels: int = 10,
        maker_bp: float = 0.0,
        taker_bp: float = 4.5,
        seed: int = 42,
        start_ms: int = 1_700_000_000_000,
        max_book_age_ms: int = 5_000,
    ):
        specs = instruments
        if specs is None and config is not None:
            specs = tuple(ac.to_instrument_spec() for ac in config.assets)
        exchange = ia.FakeIntafacedExchange(
            instruments=specs,
            initial_mids=initial_mids,
            half_spread_ticks=half_spread_ticks,
            level_qty=level_qty,
            levels=levels,
            maker_bp=maker_bp,
            taker_bp=taker_bp,
            seed=seed,
            start_ms=start_ms,
        )
        journal = InMemorySentJournal()
        super().__init__(
            transport=exchange,
            journal=journal,
            order_path="paper",
            allow_live=False,
            max_book_age_ms=max_book_age_ms,
        )
        self.exchange: ia.FakeIntafacedExchange = exchange

    def sync_market_snapshot(
        self,
        symbol: str,
        *,
        best_bid: float,
        best_ask: float,
        now_ms: Optional[int] = None,
    ) -> ia.OrderBookSnapshot:
        """Advance simulated exchange clock and book touch atomically for deterministic multi-asset replay."""
        if now_ms is not None and int(now_ms) > self.exchange.now_ms:
            self.exchange.advance_time(int(now_ms) - self.exchange.now_ms)
        snap = self.exchange.set_book_touch(symbol, best_bid, best_ask)
        # Keep sequence tracking synchronized across multi-symbol book updates without masking HALTED state
        if self._last_seq is None or snap.seq > self._last_seq:
            self._last_seq = snap.seq
        return snap


# ------------------------------------------------------------------------------------------------ simulation engine
def _normalize_tape_step(step_idx: int, raw: Mapping[str, Any], default_symbols: Tuple[str, ...]) -> Dict[str, Any]:
    """Normalize a tape step dict into canonical {'timestamp_ms', 'duration_s', 'assets'} format."""
    ts_ms = int(raw.get("timestamp_ms", 1_700_000_000_000 + step_idx * 1_000))
    dur_s = float(raw.get("duration_s", 1.0))

    if "assets" in raw and isinstance(raw["assets"], Mapping):
        assets_dict = {str(k): dict(v) for k, v in raw["assets"].items()}
    else:
        # Convenience single-asset or symbol-keyed shorthand
        if "symbol" in raw and "mid" in raw:
            sym = str(raw["symbol"])
            assets_dict = {sym: dict(raw)}
        else:
            assets_dict = {
                sym: dict(raw[sym]) for sym in default_symbols if sym in raw and isinstance(raw[sym], Mapping)
            }
    return {"timestamp_ms": ts_ms, "duration_s": dur_s, "assets": assets_dict}


def _derive_default_bbo(mid: float, tick_size: float) -> Tuple[float, float]:
    tk = float(tick_size)
    d_tk = _dec(tk)
    bb_t = max(1, int(((_dec(mid) - Decimal("0.5") * d_tk) / d_tk).to_integral_value(rounding=ROUND_FLOOR)))
    ba_t = int(((_dec(mid) + Decimal("0.5") * d_tk) / d_tk).to_integral_value(rounding=ROUND_CEILING))
    if ba_t <= bb_t:
        ba_t = bb_t + 1
    return _tick_price(bb_t, tk), _tick_price(ba_t, tk)


def _match_standalone_taker_flow(
    ladder: AssetQuoteLadder,
    taker_flow: Sequence[Mapping[str, Any]],
    lot_size: float,
) -> List[Dict[str, Any]]:
    """Deterministic price-time matching against resting L1/L2/L3 quote ladder (zero mid fills)."""
    if not taker_flow:
        return []

    # Mutable remaining quantities per resting level
    bid_rem = [float(lvl.qty) for lvl in ladder.bids]
    ask_rem = [float(lvl.qty) for lvl in ladder.asks]
    fills: List[Dict[str, Any]] = []

    for flow in taker_flow:
        t_side = str(flow.get("side", "")).lower()
        t_qty = float(flow.get("qty", 0.0))
        if t_side not in ("buy", "sell") or not (math.isfinite(t_qty) and t_qty > 0.0):
            continue
        lim_raw = flow.get("limit_px")
        lim_px = None if lim_raw is None else float(lim_raw)
        rem = t_qty

        if t_side == "buy":
            # Incoming buyer lifts our resting asks (ascending price priority)
            for idx, lvl in enumerate(ladder.asks):
                if rem <= 1e-12:
                    break
                if ask_rem[idx] <= 1e-12:
                    continue
                if lim_px is not None and lvl.price > lim_px + 1e-12:
                    break
                take = ia.round_qty_to_lot(min(rem, ask_rem[idx]), lot_size)
                if take <= 0.0:
                    continue
                ask_rem[idx] = max(0.0, ask_rem[idx] - take)
                rem = max(0.0, rem - take)
                fills.append(
                    {
                        "symbol": ladder.symbol,
                        "side": "sell",
                        "qty": take,
                        "px": lvl.price,
                        "level": lvl.level,
                        "liquidity": "maker",
                    }
                )
        else:
            # Incoming seller hits our resting bids (descending price priority)
            for idx, lvl in enumerate(ladder.bids):
                if rem <= 1e-12:
                    break
                if bid_rem[idx] <= 1e-12:
                    continue
                if lim_px is not None and lvl.price < lim_px - 1e-12:
                    break
                take = ia.round_qty_to_lot(min(rem, bid_rem[idx]), lot_size)
                if take <= 0.0:
                    continue
                bid_rem[idx] = max(0.0, bid_rem[idx] - take)
                rem = max(0.0, rem - take)
                fills.append(
                    {
                        "symbol": ladder.symbol,
                        "side": "buy",
                        "qty": take,
                        "px": lvl.price,
                        "level": lvl.level,
                        "liquidity": "maker",
                    }
                )
    return fills


def run_house_mm_simulation(
    market_tape: Sequence[Mapping[str, Any]],
    config: MarketMakerConfig,
    sla_target: SLATarget,
    adapter: Optional[Union[ia.IntafacedVenueAdapter, ia.FakeIntafacedExchange]] = None,
) -> Dict[str, Any]:
    """Deterministic offline end-to-end replay for the multi-asset Intafaced House MM Engine.

    Strictly causal: step t quoting uses only data available at <= t; incoming client taker flow
    at step t matches resting quotes posted at step t, and its flow feeds the toxicity shield for t+1.

    Integrates cleanly with:
    - `SimulatedIntafacedAdapter` or any `IntafacedVenueAdapter` (posts ALO orders, cancels, fills, flatten)
    - `FakeIntafacedExchange` (wrapped automatically in paper mode with InMemorySentJournal)
    - `adapter=None` (standalone deterministic multi-level matching model)
    """
    if not isinstance(config, MarketMakerConfig):
        raise TypeError(f"config must be MarketMakerConfig, got {type(config).__name__}")
    if not isinstance(sla_target, SLATarget):
        raise TypeError(f"sla_target must be SLATarget, got {type(sla_target).__name__}")

    # Resolve optional adapter cleanly (always paper-only)
    venue_adapter: Optional[ia.IntafacedVenueAdapter] = None
    sim_exchange: Optional[ia.FakeIntafacedExchange] = None
    if adapter is not None:
        if isinstance(adapter, ia.IntafacedVenueAdapter):
            if adapter.order_path != "paper":
                raise PermissionError("run_house_mm_simulation only accepts paper-mode adapters")
            venue_adapter = adapter
            if isinstance(adapter.transport, ia.FakeIntafacedExchange):
                sim_exchange = adapter.transport
        elif isinstance(adapter, ia.FakeIntafacedExchange):
            venue_adapter = ia.IntafacedVenueAdapter(
                transport=adapter,
                journal=InMemorySentJournal(),
                order_path="paper",
                allow_live=False,
            )
            sim_exchange = adapter
        else:
            raise TypeError(
                f"adapter must be None, IntafacedVenueAdapter, or FakeIntafacedExchange, got {type(adapter).__name__}"
            )

    shield = ToxicityShield(config.toxicity)
    quoter = MultiAssetQuoter(config, shield=shield)
    sla_tracker = SLAComplianceTracker(sla_target)

    asset_map = config.asset_map
    symbols = config.symbols

    # Causal state across replay
    positions: Dict[str, float] = {s: 0.0 for s in symbols}
    prev_mids: Dict[str, float] = {}
    ewma_var_rel: Dict[str, float] = {s: float(asset_map[s].default_vol_rel) ** 2 for s in symbols}

    cash_usd: float = float(config.initial_equity_usd)
    spread_capture_usd: float = 0.0
    inventory_mtm_usd: float = 0.0
    maker_fees_usd: float = 0.0
    hedge_costs_usd: float = 0.0

    max_abs_inv_units: Dict[str, float] = {s: 0.0 for s in symbols}
    max_abs_inv_usd: Dict[str, float] = {s: 0.0 for s in symbols}
    max_gross_usd: float = 0.0
    max_net_delta_usd: float = 0.0
    max_dd_usd: float = 0.0
    max_dd_pct: float = 0.0
    drawdown_halt_step: Optional[int] = None

    total_maker_fills: int = 0
    total_maker_volume_usd: float = 0.0
    total_hedge_orders: int = 0
    total_hedge_volume_usd: float = 0.0
    rejected_orders: int = 0

    toxicity_trigger_log: List[Dict[str, Any]] = []
    kill_gate_events: List[Dict[str, Any]] = []
    step_trace: List[Dict[str, Any]] = []

    # Record fills + mid series for strictly post-hoc adverse-selection markout attribution
    maker_fill_ledger: List[Dict[str, Any]] = []
    mid_history: List[Dict[str, float]] = []

    open_adapter_cloids: List[str] = []
    alpha = float(config.vol_ewma_alpha)

    for step_idx, raw_step in enumerate(market_tape):
        step = _normalize_tape_step(step_idx, raw_step, symbols)
        ts_ms = int(step["timestamp_ms"])
        dur_s = float(step["duration_s"])
        raw_assets = step["assets"]

        # 1) Causal observation phase: update EWMA return vol & mark-to-market existing inventory
        step_mids: Dict[str, float] = {}
        step_ext_mids: Dict[str, float] = {}
        quoter_market_state: Dict[str, Dict[str, Any]] = {}

        for sym in symbols:
            if sym not in raw_assets:
                continue
            a_raw = raw_assets[sym]
            ac = asset_map[sym]
            mid = float(a_raw["mid"])
            ext_raw = a_raw.get("external_mid", mid)
            ext = mid if ext_raw is None else float(ext_raw)
            step_mids[sym] = mid
            step_ext_mids[sym] = ext

            # Mark-to-market change of prior position on mid move (exact accounting)
            if sym in prev_mids and _is_finite_pos(mid) and _is_finite_pos(prev_mids[sym]):
                inventory_mtm_usd += positions[sym] * (mid - prev_mids[sym])
                ret = (mid - prev_mids[sym]) / prev_mids[sym]
                ewma_var_rel[sym] = (1.0 - alpha) * ewma_var_rel[sym] + alpha * (ret * ret)

            bb_raw = a_raw.get("best_bid")
            ba_raw = a_raw.get("best_ask")
            if bb_raw is None or ba_raw is None:
                d_bb, d_ba = _derive_default_bbo(mid, ac.tick_size)
                bb = d_bb if bb_raw is None else float(bb_raw)
                ba = d_ba if ba_raw is None else float(ba_raw)
            else:
                bb = float(bb_raw)
                ba = float(ba_raw)

            # Sync simulated exchange clock & book BEFORE quoting if attached
            if sim_exchange is not None:
                if isinstance(venue_adapter, SimulatedIntafacedAdapter):
                    venue_adapter.sync_market_snapshot(sym, best_bid=bb, best_ask=ba, now_ms=ts_ms)
                else:
                    if ts_ms > sim_exchange.now_ms:
                        sim_exchange.advance_time(ts_ms - sim_exchange.now_ms)
                    snap = sim_exchange.set_book_touch(sym, bb, ba)
                    if venue_adapter is not None and (
                        venue_adapter._last_seq is None or snap.seq > venue_adapter._last_seq
                    ):
                        venue_adapter._last_seq = snap.seq

            # Causal price volatility: explicit tape sigma > explicit vol_rel > causal EWMA vol
            if a_raw.get("sigma") is not None:
                sig_px = max(0.0, float(a_raw["sigma"]))
            elif a_raw.get("vol_rel") is not None:
                sig_px = max(0.0, float(a_raw["vol_rel"])) * mid
            else:
                sig_px = math.sqrt(max(0.0, ewma_var_rel[sym])) * mid

            quoter_market_state[sym] = {
                "mid": mid,
                "external_mid": ext,
                "best_bid": bb,
                "best_ask": ba,
                "sigma": sig_px,
                "buy_volume": float(a_raw.get("buy_volume", 0.0)),
                "sell_volume": float(a_raw.get("sell_volume", 0.0)),
                "trades": a_raw.get("trades"),
            }
            prev_mids[sym] = mid

        mid_history.append(dict(step_mids))

        # Equity BEFORE step t quotes (exact cash + MTM value of positions)
        current_equity = cash_usd + sum(positions[s] * step_mids.get(s, prev_mids.get(s, 0.0)) for s in symbols)

        # Track exposure watermarks
        gross_now = sum(abs(positions[s] * step_mids.get(s, prev_mids.get(s, 0.0))) for s in symbols)
        net_now = sum(positions[s] * step_mids.get(s, prev_mids.get(s, 0.0)) for s in symbols)
        max_gross_usd = max(max_gross_usd, gross_now)
        max_net_delta_usd = max(max_net_delta_usd, abs(net_now))
        for s in symbols:
            s_px = step_mids.get(s, prev_mids.get(s, 0.0))
            max_abs_inv_units[s] = max(max_abs_inv_units[s], abs(positions[s]))
            max_abs_inv_usd[s] = max(max_abs_inv_usd[s], abs(positions[s] * s_px))

        # 2) Quoting & risk phase (strictly causal <= t)
        was_dd_halted = quoter.drawdown_halted
        batch = quoter.quote_all(
            quoter_market_state,
            positions,
            current_equity_usd=current_equity,
            update_shield=True,
        )

        max_dd_usd = max(max_dd_usd, batch.drawdown_usd)
        max_dd_pct = max(max_dd_pct, batch.drawdown_pct)
        if quoter.drawdown_halted and not was_dd_halted:
            drawdown_halt_step = step_idx
            kill_gate_events.append(
                {
                    "step": step_idx,
                    "timestamp_ms": ts_ms,
                    "mode": batch.kill_mode.value,
                    "reasons": list(batch.halt_reasons),
                    "drawdown_usd": _json_float(batch.drawdown_usd, 4),
                    "drawdown_pct": _json_float(batch.drawdown_pct, 6),
                }
            )
        elif batch.kill_mode == KillGateMode.REDUCE_ONLY and batch.halt_reasons:
            kill_gate_events.append(
                {
                    "step": step_idx,
                    "timestamp_ms": ts_ms,
                    "mode": batch.kill_mode.value,
                    "reasons": list(batch.halt_reasons),
                    "drawdown_usd": _json_float(batch.drawdown_usd, 4),
                    "drawdown_pct": _json_float(batch.drawdown_pct, 6),
                }
            )

        # Log toxicity triggers & record SLA observations
        for sym, ladder in batch.ladders.items():
            tox = ladder.toxicity
            if tox.pull_bid or tox.pull_ask or tox.halt_reason is not None or tox.spread_multiplier > 1.25:
                toxicity_trigger_log.append(
                    {
                        "step": step_idx,
                        "timestamp_ms": ts_ms,
                        "symbol": sym,
                        "toxicity_score": _json_float(tox.toxicity_score, 6),
                        "lead_lag_bp": _json_float(tox.lead_lag_bp, 4),
                        "spread_multiplier": _json_float(tox.spread_multiplier, 4),
                        "pull_bid": bool(tox.pull_bid),
                        "pull_ask": bool(tox.pull_ask),
                        "halt_reason": tox.halt_reason,
                        "side_pull_reason": tox.side_pull_reason,
                    }
                )
            sla_tracker.record_ladder(ladder, maker_volume_usd=0.0, step_duration_s=dur_s)

        # 3) Order placement / cancel-replace + taker execution phase
        step_maker_fills: List[Dict[str, Any]] = []

        if venue_adapter is not None:
            # Cancel prior resting quotes before posting new ladder
            for old_cid in open_adapter_cloids:
                venue_adapter.cancel(old_cid)
            open_adapter_cloids = []

            if batch.kill_mode == KillGateMode.FLATTEN:
                if venue_adapter.health() != vs.VenueHealth.HALTED:
                    venue_adapter.halt("session_drawdown_halt")
            else:
                cycle_id = f"mm-{step_idx}-{ts_ms}"
                venue_positions = sim_exchange.get_positions() if sim_exchange is not None else positions
                for sym, ladder in batch.ladders.items():
                    v_pos = float(venue_positions.get(sym, 0.0))
                    for lvl in ladder.bids:
                        # Venue-level reduce_only only valid when this venue itself holds an opposite short position
                        v_ro = bool(lvl.reduce_only and v_pos < -1e-12)
                        ok, _st, lk = venue_adapter.submit_order(
                            cycle_id=cycle_id,
                            coin=sym,
                            side="buy",
                            qty=lvl.qty,
                            limit_px=lvl.price,
                            reduce_only=v_ro,
                            post_only=True,
                            tif="ALO",
                            leg=f"b-L{lvl.level}",
                        )
                        if ok and lk is not None:
                            open_adapter_cloids.append(lk.client_id)
                        else:
                            rejected_orders += 1
                    for lvl in ladder.asks:
                        # Venue-level reduce_only only valid when this venue itself holds an opposite long position
                        v_ro = bool(lvl.reduce_only and v_pos > 1e-12)
                        ok, _st, lk = venue_adapter.submit_order(
                            cycle_id=cycle_id,
                            coin=sym,
                            side="sell",
                            qty=lvl.qty,
                            limit_px=lvl.price,
                            reduce_only=v_ro,
                            post_only=True,
                            tif="ALO",
                            leg=f"a-L{lvl.level}",
                        )
                        if ok and lk is not None:
                            open_adapter_cloids.append(lk.client_id)
                        else:
                            rejected_orders += 1

            # Apply incoming client taker flow on FakeIntafacedExchange
            if sim_exchange is not None:
                for sym in symbols:
                    a_raw = raw_assets.get(sym)
                    if not a_raw:
                        continue
                    t_flows = a_raw.get("taker_flow") or ()
                    for flow in t_flows:
                        t_side = str(flow.get("side", "")).lower()
                        t_qty = float(flow.get("qty", 0.0))
                        lim = flow.get("limit_px")
                        if t_side in ("buy", "sell") and math.isfinite(t_qty) and t_qty > 0.0:
                            sim_exchange.apply_taker_flow(
                                sym,
                                taker_side=t_side,
                                qty=t_qty,
                                limit_px=None if lim is None else float(lim),
                            )
                # Collect new deduplicated fills from adapter
                for f in venue_adapter.fills(since_ms=0):
                    step_maker_fills.append(f)
        else:
            # Standalone deterministic multi-level fill model
            for sym, ladder in batch.ladders.items():
                a_raw = raw_assets.get(sym)
                if not a_raw:
                    continue
                t_flows = a_raw.get("taker_flow") or ()
                if not t_flows:
                    continue
                matched = _match_standalone_taker_flow(ladder, t_flows, asset_map[sym].lot_size)
                for f in matched:
                    ntl = float(f["qty"]) * float(f["px"])
                    fee_usd = ntl * float(asset_map[sym].maker_fee_bp) * 1e-4
                    f["fee_usd"] = fee_usd
                    step_maker_fills.append(f)

        # Book maker fills into exact cash/inventory/spread-capture accounting + causal flow for step t+1
        post_quote_buy_vol: Dict[str, float] = {s: 0.0 for s in symbols}
        post_quote_sell_vol: Dict[str, float] = {s: 0.0 for s in symbols}

        for f in step_maker_fills:
            sym = str(f["symbol"])
            side = str(f["side"]).lower()
            qty = float(f["qty"])
            px = float(f["px"])
            fee_usd = float(f.get("fee_usd", 0.0))
            ref_mid = step_mids.get(sym, px)
            signed_q = qty if side == "buy" else -qty
            ntl = qty * px

            positions[sym] = positions.get(sym, 0.0) + signed_q
            cash_usd += (-signed_q * px) - fee_usd
            spread_capture_usd += signed_q * (ref_mid - px)
            maker_fees_usd += fee_usd
            total_maker_fills += 1
            total_maker_volume_usd += ntl
            sla_tracker.record_maker_volume(sym, ntl)

            # Maker sold -> taker bought (aggressor buy flow); maker bought -> taker sold (aggressor sell flow)
            if side == "sell":
                post_quote_buy_vol[sym] = post_quote_buy_vol.get(sym, 0.0) + qty
            else:
                post_quote_sell_vol[sym] = post_quote_sell_vol.get(sym, 0.0) + qty

            maker_fill_ledger.append(
                {
                    "step": step_idx,
                    "symbol": sym,
                    "side": side,
                    "signed_qty": signed_q,
                    "qty": qty,
                    "px": px,
                    "ref_mid": ref_mid,
                    "notional_usd": ntl,
                }
            )

        # Feed realized taker fills strictly AFTER step t quoting (informs step t+1 causally)
        for sym in symbols:
            if post_quote_buy_vol[sym] > 0.0 or post_quote_sell_vol[sym] > 0.0:
                shield.record_flow_only(sym, buy_volume=post_quote_buy_vol[sym], sell_volume=post_quote_sell_vol[sym])

        # 4) Execute cross-asset beta / direct / flatten hedge orders deterministically on external venue
        if batch.hedge_signal.orders:
            slip_frac = float(config.external_hedge_slippage_bp) * 1e-4
            fee_frac = float(config.external_hedge_fee_bp) * 1e-4
            for ho in batch.hedge_signal.orders:
                sym = ho.symbol
                ref_mid = step_mids.get(sym, prev_mids.get(sym, 0.0))
                if not _is_finite_pos(ref_mid):
                    continue
                qty_h = float(ho.qty)
                if ho.reduce_only:
                    if sym not in asset_map:
                        continue
                    # Maker fills may have changed the reducible amount since planning.
                    cur_q = positions.get(sym, 0.0)
                    if (ho.side == "sell" and cur_q <= 0.0) or (ho.side == "buy" and cur_q >= 0.0):
                        continue
                    qty_h = ia.round_qty_to_lot(min(qty_h, abs(cur_q)), asset_map[sym].lot_size)
                    if qty_h <= 0.0:
                        continue

                signed_h = qty_h if ho.side == "buy" else -qty_h
                exec_px = ref_mid * (1.0 + slip_frac) if ho.side == "buy" else ref_mid * (1.0 - slip_frac)
                ntl_h = qty_h * exec_px
                fee_h = ntl_h * fee_frac

                positions[sym] = positions.get(sym, 0.0) + signed_h
                cash_usd += (-signed_h * exec_px) - fee_h
                # Exact wealth cost relative to ref_mid: -signed_h*(ref_mid - exec_px) + fee_h >= 0
                cost_this = (-signed_h * (ref_mid - exec_px)) + fee_h
                hedge_costs_usd += cost_this
                total_hedge_orders += 1
                total_hedge_volume_usd += ntl_h

                # Keep FakeIntafacedExchange net house position synchronized if flattening on venue
                if sim_exchange is not None and ho.hedge_type == "flatten":
                    sim_exchange.set_position(sym, positions[sym])

        # Recompute post-step exposure watermarks and equity
        end_equity = cash_usd + sum(positions[s] * step_mids.get(s, prev_mids.get(s, 0.0)) for s in symbols)
        gross_after = sum(abs(positions[s] * step_mids.get(s, prev_mids.get(s, 0.0))) for s in symbols)
        net_after = sum(positions[s] * step_mids.get(s, prev_mids.get(s, 0.0)) for s in symbols)
        max_gross_usd = max(max_gross_usd, gross_after)
        max_net_delta_usd = max(max_net_delta_usd, abs(net_after))
        for s in symbols:
            s_px = step_mids.get(s, prev_mids.get(s, 0.0))
            max_abs_inv_units[s] = max(max_abs_inv_units[s], abs(positions[s]))
            max_abs_inv_usd[s] = max(max_abs_inv_usd[s], abs(positions[s] * s_px))

        step_trace.append(
            {
                "step": step_idx,
                "timestamp_ms": ts_ms,
                "kill_mode": batch.kill_mode.value,
                "equity_usd": _json_float(end_equity, 4),
                "drawdown_usd": _json_float(batch.drawdown_usd, 4),
                "positions": {s: _json_float(positions[s], 8) for s in symbols},
                "quotes": {
                    sym: {
                        "reservation_price": _json_float(ld.reservation_price, 6),
                        "best_bid": _json_float(ld.best_bid),
                        "best_ask": _json_float(ld.best_ask),
                        "half_spread": _json_float(ld.half_spread, 6),
                        "bids": [lvl.to_dict() for lvl in ld.bids],
                        "asks": [lvl.to_dict() for lvl in ld.asks],
                        "toxicity_score": _json_float(ld.toxicity.toxicity_score, 6),
                        "lead_lag_bp": _json_float(ld.toxicity.lead_lag_bp, 4),
                        "spread_multiplier": _json_float(ld.toxicity.spread_multiplier, 6),
                        "pull_bid": bool(ld.toxicity.pull_bid),
                        "pull_ask": bool(ld.toxicity.pull_ask),
                    }
                    for sym, ld in sorted(batch.ladders.items())
                },
                "hedge_orders": [o.to_dict() for o in batch.hedge_signal.orders],
                "maker_fills_count": len(step_maker_fills),
            }
        )

    # Cancel any remaining resting adapter orders at end of replay cleanly
    if venue_adapter is not None:
        for old_cid in open_adapter_cloids:
            venue_adapter.cancel(old_cid)

    # 5) Post-hoc adverse-selection markout attribution (strictly post-simulation diagnostic)
    horizon = int(config.markout_horizon_steps)
    n_steps = len(mid_history)
    adverse_markout_usd = 0.0
    markout_notional_sum = 0.0
    for fl in maker_fill_ledger:
        t_idx = int(fl["step"])
        sym = str(fl["symbol"])
        fut_idx = min(t_idx + horizon, n_steps - 1) if n_steps > 0 else t_idx
        fut_mid = mid_history[fut_idx].get(sym, float(fl["ref_mid"]))
        adverse_markout_usd += float(fl["signed_qty"]) * (fut_mid - float(fl["ref_mid"]))
        markout_notional_sum += float(fl["notional_usd"])

    adverse_markout_bp = (adverse_markout_usd / markout_notional_sum * 1e4) if markout_notional_sum > 0.0 else 0.0

    # Exact accounting identity check
    final_equity_usd = cash_usd + sum(positions[s] * prev_mids.get(s, 0.0) for s in symbols)
    direct_total_pnl_usd = final_equity_usd - float(config.initial_equity_usd)
    attributed_pnl_ex_rebates = spread_capture_usd + inventory_mtm_usd - maker_fees_usd - hedge_costs_usd
    reconciliation_error_usd = abs(direct_total_pnl_usd - attributed_pnl_ex_rebates)

    sla_scorecard = sla_tracker.scorecard()
    maker_rebates_usd = float(sla_scorecard["portfolio_realized_rebate_usd"] or 0.0)
    total_pnl_incl_rebates = direct_total_pnl_usd + maker_rebates_usd

    return {
        "order_path": config.order_path,
        "adapter_mode": type(venue_adapter).__name__ if venue_adapter is not None else "standalone",
        "pnl_attribution": {
            "spread_capture_usd": _json_float(spread_capture_usd, 6),
            "inventory_mtm_usd": _json_float(inventory_mtm_usd, 6),
            "maker_fees_usd": _json_float(maker_fees_usd, 6),
            "maker_rebates_usd": _json_float(maker_rebates_usd, 6),
            "hedge_costs_usd": _json_float(hedge_costs_usd, 6),
            "adverse_selection_markout_usd": _json_float(adverse_markout_usd, 6),
            "adverse_selection_markout_bp": _json_float(adverse_markout_bp, 4),
            "realized_edge_after_markout_usd": _json_float(spread_capture_usd + adverse_markout_usd, 6),
            "total_pnl_ex_rebates_usd": _json_float(direct_total_pnl_usd, 6),
            "total_pnl_incl_rebates_usd": _json_float(total_pnl_incl_rebates, 6),
            "reconciliation_error_usd": _json_float(reconciliation_error_usd, 10),
        },
        "sla_scorecard": sla_scorecard,
        "toxicity_trigger_log": toxicity_trigger_log,
        "risk_stats": {
            "max_abs_inventory_units": {s: _json_float(max_abs_inv_units[s], 8) for s in symbols},
            "max_abs_inventory_usd": {s: _json_float(max_abs_inv_usd[s], 4) for s in symbols},
            "max_portfolio_gross_usd": _json_float(max_gross_usd, 4),
            "max_portfolio_net_delta_usd": _json_float(max_net_delta_usd, 4),
            "max_drawdown_usd": _json_float(max_dd_usd, 4),
            "max_drawdown_pct": _json_float(max_dd_pct, 6),
            "drawdown_halted": bool(quoter.drawdown_halted),
            "drawdown_halt_step": drawdown_halt_step,
            "kill_gate_events": kill_gate_events,
        },
        "execution_stats": {
            "total_steps": len(market_tape),
            "total_maker_fills": total_maker_fills,
            "total_maker_volume_usd": _json_float(total_maker_volume_usd, 4),
            "total_hedge_orders": total_hedge_orders,
            "total_hedge_volume_usd": _json_float(total_hedge_volume_usd, 4),
            "rejected_orders": rejected_orders,
            "final_positions": {s: _json_float(positions[s], 8) for s in symbols},
            "initial_equity_usd": _json_float(config.initial_equity_usd, 4),
            "final_equity_usd": _json_float(final_equity_usd, 4),
        },
        "step_trace": step_trace,
    }


__all__ = [
    "KillGateMode",
    "AssetConfig",
    "RebateTier",
    "SLATarget",
    "ToxicityConfig",
    "MarketMakerConfig",
    "ToxicityReading",
    "ToxicityShield",
    "QuoteLevel",
    "AssetQuoteLadder",
    "BetaHedgeOrder",
    "CrossAssetHedgeSignal",
    "MultiAssetQuoteBatch",
    "MultiAssetQuoter",
    "SLAComplianceTracker",
    "InMemorySentJournal",
    "SimulatedIntafacedAdapter",
    "run_house_mm_simulation",
]


# ================================================================================================
# Wave 41-E (pure Lane A): toxic-flow adaptive quoting, three-plane isolation, canonical desk snapshot
# ================================================================================================
# Everything below is offline / PAPER_SHADOW_ONLY: exact `Decimal` arithmetic, no float on the wire, no disk or network
# access in THIS module (the optional R1 state file is read by the adapter's strict read-only loader), no wall clock.
# Three-plane isolation (AGENTS.md): APEX's unified-mode MM account is a different plane from Intafaced's standard-mode
# builder-fee address; APEX never reads individual customer orders and never holds customer funds.
MM_DESK_SCHEMA = "apex.intafaced_mm_desk.v1"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
# W65 R-101: this paper desk never reads Hyperliquid entity links (userRole / subAccounts / extraAgents / approvedBuilders),
# so it cannot claim isolation. The snapshot says three_plane_isolated=False with status NOT_CHECKED; only the Stage 2 C04
# arm-time linkage read (apex/live_funding_readiness_verifier.py) can see whether two addresses are one entity.
THREE_PLANE_ISOLATED = False
THREE_PLANE_ISOLATION_STATUS = "NOT_CHECKED"
EXECUTION_MODE_PAPER_SHADOW = "PAPER_SHADOW_ONLY"
DEFAULT_SNAPSHOT_AS_OF_MS = 1_795_996_800_000  # 2026-11-30T00:00:00Z, fixture clock used when no clock is supplied

_WCTX = Context(prec=50)
_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_BPS = Decimal("10000")

#: Toxic-flow thresholds. Every value is a named constant so the snapshot and the tests pin the same numbers.
O2_WIDEN_THRESHOLD = Decimal("0.50")      # liquidation-cascade pressure at which spreads start widening
O2_PULL_THRESHOLD = Decimal("0.80")       # ...and at which the run-over side is pulled
O2_WIDEN_SLOPE = Decimal("2")             # multiplier = 1 + slope * pressure
H1_WIDEN_THRESHOLD = Decimal("0.40")      # wash-volume score at which spreads start widening
H1_PULL_THRESHOLD = Decimal("0.80")       # ...and at which both sides are pulled (never quote into fake volume)
H1_WIDEN_SLOPE = Decimal("3")
MARKOUT_TOXIC_BP = Decimal("-5")          # 30 s markout below this is adverse selection
MARKOUT_SEVERE_BP = Decimal("-15")        # at or below this the side is pulled
MARKOUT_WIDEN_STEP_BP = Decimal("5")      # each further 5 bp of adverse markout adds 1.0x to the multiplier
O4_WATCH_MULT = Decimal("1.5")
O4_ALERT_MULT = Decimal("2.5")
MAX_WIDEN_MULTIPLIER = Decimal("8")
REDUCE_ONLY_SKEW_BP = Decimal("3")        # extra reservation shift toward flat while reduce-only
DEFAULT_MAKER_FEE_BP = Decimal("1.5")     # base-tier maker fee, UNVERIFIED (venue_profiles / GROUND_TRUTH 1.1)
_MAX_SKEW_FRAC = Decimal("0.05")

_CUSTOMER_ORDER_KEY_TOKENS: Tuple[str, ...] = (
    "customer", "enduser", "userorder", "traderorder", "retailorder", "builderuser",
)
_CUSTOMER_ORDER_VALUE_TOKENS: Tuple[str, ...] = ("customerorder", "customerfill", "customerfund", "customerposition")

# W62 A10 (I-3): the isolation guard is an ALLOWLIST. Every mapping key in an MM input payload, at any depth, must be one of
# these: APEX's own quoting state and fills, public market data (book, tape, marks, VPIN) and the hedge-plan parameters. An
# unknown key is refused, so a new customer-derived field cannot slip in under a name the denylist above does not know.
PERMITTED_ISOLATION_INPUT_KEYS: frozenset = frozenset({
    # compute_adaptive_mm_quotes / compute_as_quotes inputs (APEX's own state + public data)
    "symbol", "mid", "sigma", "inventory_units", "max_inventory_units", "gamma", "kappa", "tau", "tick_size", "best_bid",
    "best_ask", "o2_cascade_pressure", "o2_cascade_direction", "o4_manipulation_alert", "h1_wash_volume_score",
    "markout_30s_bp", "bid_markout_30s_bp", "ask_markout_30s_bp", "maker_fee_bp", "min_half_spread_bp", "lot_size",
    "quote_notional_usd", "external_mid", "fee_bp", "toxic_score", "inventory", "max_inventory",
    # APEX's own orders and fills (its own idempotent ids; never a customer's)
    "cloid", "client_order_id", "own_fills", "own_inventory", "order_id", "side", "qty", "price", "fill_px", "ref_mid",
    "fee", "ts_ms", "recv_ms",
    # public tape / book / marks / toxicity from public data
    "public_trades", "aggressor_side", "book", "bids", "asks", "levels", "size", "mark_prices", "mid_series", "vpin",
    "vpin_bucket_usd", "markout_bp",
    # hedge plan parameters
    "hedge_band", "external_venues", "max_hedge_notional", "pending_external_hedges", "venue", "priority",
    "max_notional_usd", "health", "default_symbol",
})


# Values keyed by market symbol (not by field name): their keys are symbols, so only the denylist applies inside them.
_SYMBOL_KEYED_INPUTS: frozenset = frozenset({"mark_prices", "pending_external_hedges", "own_inventory", "vpin", "mid_series"})


def _find_unlisted_input_key(payload: Any, path: str = "$") -> Optional[str]:
    """Path of the first mapping key not in PERMITTED_ISOLATION_INPUT_KEYS, else None."""
    if isinstance(payload, Mapping):
        for k, v in payload.items():
            child = f"{path}.{k}"
            if not isinstance(k, str) or k not in PERMITTED_ISOLATION_INPUT_KEYS:
                return child
            if k in _SYMBOL_KEYED_INPUTS and isinstance(v, Mapping):
                if any(not isinstance(sym, str) for sym in v):
                    return child
                continue
            hit = _find_unlisted_input_key(v, child)
            if hit is not None:
                return hit
    elif isinstance(payload, (list, tuple, set, frozenset)):
        for i, item in enumerate(payload):
            hit = _find_unlisted_input_key(item, f"{path}[{i}]")
            if hit is not None:
                return hit
    return None


def _xd(value: Any, name: str) -> Decimal:
    """Strict exact decimal: Decimal / int / str only. Floats, bools, None, NaN and Inf are refused."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{name} must be an exact decimal (Decimal/int/str), got {value!r}")
    if isinstance(value, Decimal):
        out = value
    elif isinstance(value, int):
        out = Decimal(value)
    elif isinstance(value, str):
        try:
            out = Decimal(value.strip())
        except InvalidOperation:
            raise ValueError(f"{name} is not a decimal number: {value!r}") from None
    else:
        raise ValueError(f"{name} must be an exact decimal (Decimal/int/str; floats are refused), got {type(value).__name__}")
    if not out.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _xd_range(value: Any, name: str, *, lo: Optional[Decimal] = None, hi: Optional[Decimal] = None,
              lo_excl: bool = False) -> Decimal:
    d = _xd(value, name)
    if lo is not None and (d <= lo if lo_excl else d < lo):
        raise ValueError(f"{name} must be {'>' if lo_excl else '>='} {lo}, got {d}")
    if hi is not None and d > hi:
        raise ValueError(f"{name} must be <= {hi}, got {d}")
    return d


def _w(value: Decimal) -> str:
    """Exact float-free wire string for a Decimal (no exponent, no trailing zeros)."""
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _w_opt(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else _w(value)


def _canon_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _ct_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("ascii", "replace"), b.encode("ascii", "replace"))


# ------------------------------------------------------------------------------------------------ three-plane isolation
_NOT_CHECKED = "NOT_CHECKED"


class ThreePlaneIsolationError(ValueError):
    """Raised (fail closed) when the APEX MM plane and Intafaced's builder-fee plane are not provably separate."""


def _norm_plane_address(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ThreePlaneIsolationError(f"{name} must be a non-empty identifier string")
    text = value.strip()
    if not text or len(text) > 128 or any(not (ch.isalnum() or ch in "_.:-") for ch in text):
        raise ThreePlaneIsolationError(f"{name} must be 1-128 chars of letters, digits, '_', '.', ':' or '-'")
    low = text.lower()
    return low[2:] if low.startswith("0x") else low


def _find_customer_order_input(payload: Any, path: str = "$") -> Optional[str]:
    """Return the path of the first customer-order-looking key or value in `payload`, else None."""
    if isinstance(payload, Mapping):
        for k, v in payload.items():
            child = f"{path}.{k}"
            compact = "".join(ch for ch in str(k).lower() if ch.isalnum())
            if any(tok in compact for tok in _CUSTOMER_ORDER_KEY_TOKENS):
                return child
            hit = _find_customer_order_input(v, child)
            if hit is not None:
                return hit
    elif isinstance(payload, (list, tuple, set, frozenset)):
        for i, item in enumerate(payload):
            hit = _find_customer_order_input(item, f"{path}[{i}]")
            if hit is not None:
                return hit
    elif isinstance(payload, str):
        compact = "".join(ch for ch in payload.lower() if ch.isalnum())
        if any(tok in compact for tok in _CUSTOMER_ORDER_VALUE_TOKENS):
            return path
    return None


def verify_three_plane_isolation(
    apex_mm_addr: Any,
    intafaced_builder_addr: Any,
    apex_mode: Any = "unified",
    builder_mode: Any = "standard",
    *,
    payload: Optional[Any] = None,
) -> Dict[str, Any]:
    """Fail-closed three-plane isolation check; returns an evidence dict or raises `ThreePlaneIsolationError`.

    Passes only when ALL hold: the APEX MM address and the Intafaced builder-fee address are both well-formed and
    DIFFERENT (case-insensitive, `0x` prefix ignored); the APEX account mode is `unified`; the builder address mode is
    `standard`; and `payload` (any extra inputs the caller is about to use) carries no customer-order field or value
    (denylist, checked first) AND uses only PERMITTED_ISOLATION_INPUT_KEYS at every depth (allowlist, W62 A10 I-3).
    The identifiers are never echoed back, only compared.

    W65 R-101: passing is NOT isolation. The evidence reports what was compared (`checks`, PASS or NOT_CHECKED) and keeps
    `isolated=False`, `status="NOT_CHECKED"`: two distinct strings can still be one Hyperliquid entity (master and
    sub-account, agent, approved builder), allowlisted key names can carry customer-derived values, and builder-fee
    receipt and customer-fund custody are never observed here. `customer_order_inputs` is a count only when a payload
    was screened.
    """
    apex_id = _norm_plane_address(apex_mm_addr, "apex_mm_addr")
    builder_id = _norm_plane_address(intafaced_builder_addr, "intafaced_builder_addr")
    if apex_id == builder_id:
        raise ThreePlaneIsolationError("APEX MM account and Intafaced builder-fee address are identical")
    if not isinstance(apex_mode, str) or apex_mode.strip().lower() != ia.APEX_PLANE_MODE:
        raise ThreePlaneIsolationError(f"APEX MM account must be in {ia.APEX_PLANE_MODE!r} mode")
    if not isinstance(builder_mode, str) or builder_mode.strip().lower() != ia.BUILDER_PLANE_MODE:
        raise ThreePlaneIsolationError(f"Intafaced builder address must be in {ia.BUILDER_PLANE_MODE!r} mode")
    if payload is not None:
        hit = _find_customer_order_input(payload)
        if hit is not None:
            raise ThreePlaneIsolationError(f"customer-order input rejected at {hit}: APEX never reads customer orders")
        unlisted = _find_unlisted_input_key(payload)
        if unlisted is not None:
            raise ThreePlaneIsolationError(f"input key not on the isolation allowlist at {unlisted}: refused")
    screened = payload is not None
    return {
        "isolated": False,
        "status": THREE_PLANE_ISOLATION_STATUS,
        "distinct_planes": _NOT_CHECKED,                  # distinct identifiers are not distinct entities
        "apex_mode": ia.APEX_PLANE_MODE,
        "builder_mode": ia.BUILDER_PLANE_MODE,
        "customer_order_inputs": 0 if screened else _NOT_CHECKED,
        "apex_receives_builder_fee": _NOT_CHECKED,
        "apex_holds_customer_funds": _NOT_CHECKED,
        "input_guard": "ALLOWLIST",
        "checks": {
            "identifiers_distinct": "PASS",
            "declared_account_modes": "PASS",
            "account_modes_on_venue": _NOT_CHECKED,
            "venue_entity_linkage": _NOT_CHECKED,
            "payload_key_allowlist": "PASS" if screened else _NOT_CHECKED,
            "payload_value_provenance": _NOT_CHECKED,
            "builder_fee_receipt": _NOT_CHECKED,
            "customer_funds_custody": _NOT_CHECKED,
        },
    }


# ------------------------------------------------------------------------------------------------ adaptive quoting
class AdaptiveAction(str, Enum):
    NONE = "NONE"
    WIDEN = "WIDEN"
    REDUCE_ONLY_SKEW = "REDUCE_ONLY_SKEW"
    PULL_BID = "PULL_BID"
    PULL_ASK = "PULL_ASK"
    PULL_BOTH = "PULL_BOTH"


_ACTION_RANK: Dict[AdaptiveAction, int] = {
    AdaptiveAction.NONE: 0,
    AdaptiveAction.WIDEN: 1,
    AdaptiveAction.REDUCE_ONLY_SKEW: 2,
    AdaptiveAction.PULL_BID: 3,
    AdaptiveAction.PULL_ASK: 3,
    AdaptiveAction.PULL_BOTH: 4,
}

_O2_DOWN = frozenset({"DOWN", "LONG_LIQ", "LONG_LIQUIDATIONS"})
_O2_UP = frozenset({"UP", "SHORT_LIQ", "SHORT_LIQUIDATIONS"})


@dataclass(frozen=True)
class AdaptiveMMQuote:
    """Two-sided quote decision. A pulled side has `None` price and quantity."""

    symbol: str
    mid: Decimal
    reservation: Decimal
    as_half_spread: Decimal
    bid: Optional[Decimal]
    ask: Optional[Decimal]
    bid_qty: Optional[Decimal]
    ask_qty: Optional[Decimal]
    bid_distance_bp: Optional[Decimal]
    ask_distance_bp: Optional[Decimal]
    bid_widen_multiplier: Decimal
    ask_widen_multiplier: Decimal
    action: AdaptiveAction
    actions: Tuple[str, ...]
    triggers: Tuple[str, ...]
    pulled_sides: Tuple[str, ...]
    reduce_only: bool

    def to_wire(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "mid": _w(self.mid),
            "reservation": _w(self.reservation),
            "as_half_spread": _w(self.as_half_spread),
            "bid": _w_opt(self.bid),
            "ask": _w_opt(self.ask),
            "bid_qty": _w_opt(self.bid_qty),
            "ask_qty": _w_opt(self.ask_qty),
            "bid_distance_bp": _w_opt(self.bid_distance_bp),
            "ask_distance_bp": _w_opt(self.ask_distance_bp),
            "bid_widen_multiplier": _w(self.bid_widen_multiplier),
            "ask_widen_multiplier": _w(self.ask_widen_multiplier),
            "action": self.action.value,
            "actions": list(self.actions),
            "triggers": list(self.triggers),
            "pulled_sides": list(self.pulled_sides),
            "reduce_only": self.reduce_only,
            "order_path": "paper",
            "live_order_capable": False,
        }


def _o4_level(value: Any) -> str:
    if value is None or value is False:
        return "NONE"
    if value is True:
        return "ALERT"
    if isinstance(value, str) and value.strip().upper() in ("NONE", "WATCH", "ALERT", "CRITICAL"):
        return value.strip().upper()
    raise ValueError(f"o4_manipulation_alert must be a bool or one of NONE/WATCH/ALERT/CRITICAL, got {value!r}")


def _markout_multiplier(markout_bp: Decimal) -> Decimal:
    if markout_bp >= MARKOUT_TOXIC_BP:
        return _ONE
    return min(MAX_WIDEN_MULTIPLIER, _ONE + (MARKOUT_TOXIC_BP - markout_bp) / MARKOUT_WIDEN_STEP_BP)


def compute_adaptive_mm_quotes(
    *,
    symbol: str,
    mid: Any,
    sigma: Any,
    inventory_units: Any,
    max_inventory_units: Any,
    gamma: Any,
    tick_size: Any,
    kappa: Any = "1.5",
    tau: Any = "1",
    best_bid: Any = None,
    best_ask: Any = None,
    o2_cascade_pressure: Any = "0",
    o2_cascade_direction: Optional[str] = None,
    o4_manipulation_alert: Any = "NONE",
    h1_wash_volume_score: Any = "0",
    markout_30s_bp: Any = "0",
    bid_markout_30s_bp: Any = None,
    ask_markout_30s_bp: Any = None,
    maker_fee_bp: Any = DEFAULT_MAKER_FEE_BP,
    min_half_spread_bp: Any = "2",
    lot_size: Any = None,
    quote_notional_usd: Any = None,
) -> AdaptiveMMQuote:
    """Exact-`Decimal` Avellaneda-Stoikov two-sided quote with toxic-flow and cascade-aware overlays.

    Base model (price units, same convention as `compute_as_quotes`): reservation `r = mid - q*gamma*sigma^2*tau`
    (skew clamped to 5 % of mid) and half-spread `0.5*gamma*sigma^2*tau + (1/gamma)*ln(1 + gamma/kappa)`; each side is
    floored at `max(min_half_spread_bp, tick)` and carries the maker fee. Overlays, each recorded in `triggers`:

      * `O2` liquidation-cascade pressure `p`: `p >= 0.50` widens by `1 + 2p`; `p >= 0.80` also pulls the run-over side
        (`PULL_BID` for a down-cascade, `PULL_ASK` for an up-cascade; direction unknown -> the inventory-increasing
        side, both sides when flat).
      * `O4` oracle-manipulation alert: `WATCH` x1.5; `ALERT`/True x2.5 and `REDUCE_ONLY_SKEW` (only the inventory
        reducing side is quoted, skewed 3 bp toward flat; flat -> both pulled); `CRITICAL` -> `PULL_BOTH`.
      * `H1` wash-volume score `s`: `s >= 0.40` widens by `1 + 3s`; `s >= 0.80` -> `PULL_BOTH`.
      * 30 s markout (bp, negative = adverse): below -5 bp widens by `1 + (-5 - m)/5` (-6 bp -> x1.2); at or below -15 bp
        the side is pulled. Per-side markouts override the aggregate for that side only.
      * Inventory at or past `max_inventory_units` pulls the inventory-increasing side.
    The combined multiplier is capped at 8x. Prices are tick-rounded away from mid (bid floored, ask ceiled), never
    cross the supplied book, and an invalid or crossed book pulls both sides (fail closed).
    """
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string")
    with localcontext(_WCTX):
        mid_d = _xd_range(mid, "mid", lo=_ZERO, lo_excl=True)
        sigma_d = _xd_range(sigma, "sigma", lo=_ZERO)
        inv = _xd(inventory_units, "inventory_units")
        max_inv = _xd_range(max_inventory_units, "max_inventory_units", lo=_ZERO, lo_excl=True)
        gamma_d = _xd_range(gamma, "gamma", lo=_ZERO, lo_excl=True)
        kappa_d = _xd_range(kappa, "kappa", lo=_ZERO, lo_excl=True)
        tau_d = _xd_range(tau, "tau", lo=_ZERO, lo_excl=True)
        tick = _xd_range(tick_size, "tick_size", lo=_ZERO, lo_excl=True)
        p_o2 = _xd_range(o2_cascade_pressure, "o2_cascade_pressure", lo=_ZERO, hi=_ONE)
        s_h1 = _xd_range(h1_wash_volume_score, "h1_wash_volume_score", lo=_ZERO, hi=_ONE)
        m_all = _xd(markout_30s_bp, "markout_30s_bp")
        m_bid = m_all if bid_markout_30s_bp is None else _xd(bid_markout_30s_bp, "bid_markout_30s_bp")
        m_ask = m_all if ask_markout_30s_bp is None else _xd(ask_markout_30s_bp, "ask_markout_30s_bp")
        fee_bp = _xd(maker_fee_bp, "maker_fee_bp")
        floor_bp = _xd_range(min_half_spread_bp, "min_half_spread_bp", lo=_ZERO)
        o4 = _o4_level(o4_manipulation_alert)
        bb = None if best_bid is None else _xd(best_bid, "best_bid")
        ba = None if best_ask is None else _xd(best_ask, "best_ask")
        lot = None if lot_size is None else _xd_range(lot_size, "lot_size", lo=_ZERO, lo_excl=True)
        notional = None if quote_notional_usd is None else _xd_range(quote_notional_usd, "quote_notional_usd", lo=_ZERO)
        direction = None
        if o2_cascade_direction is not None:
            tag = str(o2_cascade_direction).strip().upper()
            if tag in _O2_DOWN:
                direction = "DOWN"
            elif tag in _O2_UP:
                direction = "UP"
            else:
                raise ValueError(f"o2_cascade_direction must be one of {sorted(_O2_DOWN | _O2_UP)} or None")

        triggers: List[str] = []
        hard_bid = False  # side pulled by a toxicity / book trigger
        hard_ask = False
        ro_bid = False  # side pulled only because the quoter is reduce-only (inventory-increasing side)
        ro_ask = False
        reduce_only = False
        widen = False
        mult = _ONE
        inv_sign = 1 if inv > 0 else (-1 if inv < 0 else 0)

        book_bad = (
            (bb is not None and bb <= 0) or (ba is not None and ba <= 0) or (bb is not None and ba is not None and bb >= ba)
        )
        if book_bad:
            hard_bid = hard_ask = True
            triggers.append("INVALID_OR_CROSSED_BOOK")

        if inv >= max_inv:
            ro_bid = True
            reduce_only = True
            triggers.append("INVENTORY_CAP_LONG")
        if inv <= -max_inv:
            ro_ask = True
            reduce_only = True
            triggers.append("INVENTORY_CAP_SHORT")

        if p_o2 >= O2_WIDEN_THRESHOLD:
            widen = True
            mult *= _ONE + O2_WIDEN_SLOPE * p_o2
            if p_o2 >= O2_PULL_THRESHOLD:
                triggers.append("O2_CASCADE_PULL")
                if direction == "DOWN":
                    hard_bid = True
                elif direction == "UP":
                    hard_ask = True
                elif inv_sign > 0:
                    hard_bid = True
                elif inv_sign < 0:
                    hard_ask = True
                else:
                    hard_bid = hard_ask = True
            else:
                triggers.append("O2_CASCADE_WIDEN")

        if o4 == "WATCH":
            widen = True
            mult *= O4_WATCH_MULT
            triggers.append("O4_MANIPULATION_WATCH")
        elif o4 == "ALERT":
            widen = True
            mult *= O4_ALERT_MULT
            triggers.append("O4_MANIPULATION_ALERT")
            reduce_only = True
            if inv_sign > 0:
                ro_bid = True
            elif inv_sign < 0:
                ro_ask = True
            else:  # flat: there is no reducing side to quote, so nothing is quoted
                hard_bid = hard_ask = True
        elif o4 == "CRITICAL":
            triggers.append("O4_MANIPULATION_CRITICAL")
            hard_bid = hard_ask = True

        if s_h1 >= H1_PULL_THRESHOLD:
            triggers.append("H1_WASH_PULL")
            hard_bid = hard_ask = True
        elif s_h1 >= H1_WIDEN_THRESHOLD:
            widen = True
            mult *= _ONE + H1_WIDEN_SLOPE * s_h1
            triggers.append("H1_WASH_WIDEN")

        if m_bid < MARKOUT_TOXIC_BP or m_ask < MARKOUT_TOXIC_BP:
            widen = True
            triggers.append("MARKOUT_30S_TOXIC")
        if m_bid <= MARKOUT_SEVERE_BP:
            hard_bid = True
            triggers.append("MARKOUT_30S_SEVERE_PULL_BID")
        if m_ask <= MARKOUT_SEVERE_BP:
            hard_ask = True
            triggers.append("MARKOUT_30S_SEVERE_PULL_ASK")

        pull_bid = hard_bid or ro_bid
        pull_ask = hard_ask or ro_ask

        bid_mult = min(MAX_WIDEN_MULTIPLIER, mult * _markout_multiplier(m_bid))
        ask_mult = min(MAX_WIDEN_MULTIPLIER, mult * _markout_multiplier(m_ask))

        q_clamped = max(-max_inv, min(max_inv, inv))
        raw_skew = q_clamped * gamma_d * sigma_d * sigma_d * tau_d
        max_skew = max(tick, _MAX_SKEW_FRAC * mid_d)
        skew = max(-max_skew, min(max_skew, raw_skew))
        reservation = mid_d - skew
        if reduce_only and inv_sign != 0:
            reservation -= Decimal(inv_sign) * REDUCE_ONLY_SKEW_BP / _BPS * mid_d

        as_half = gamma_d * sigma_d * sigma_d * tau_d / _TWO + (_ONE / gamma_d) * (_ONE + gamma_d / kappa_d).ln()
        fee_px = max(_ZERO, fee_bp) / _BPS * mid_d
        min_half_px = max(tick, floor_bp / _BPS * mid_d)
        bid_half = max(min_half_px, as_half * bid_mult + fee_px)
        ask_half = max(min_half_px, as_half * ask_mult + fee_px)

        def _floor_ticks(x: Decimal) -> int:
            return int((x / tick).to_integral_value(rounding=ROUND_FLOOR))

        def _ceil_ticks(x: Decimal) -> int:
            return int((x / tick).to_integral_value(rounding=ROUND_CEILING))

        bid_ticks = _floor_ticks(reservation - bid_half)
        ask_ticks = _ceil_ticks(reservation + ask_half)
        max_bid_ticks = (_floor_ticks(ba) - 1) if ba is not None else _floor_ticks(mid_d - tick / _TWO)
        min_ask_ticks = (_ceil_ticks(bb) + 1) if bb is not None else _ceil_ticks(mid_d + tick / _TWO)
        bid_ticks = max(1, min(bid_ticks, max(1, max_bid_ticks)))
        ask_ticks = max(2, ask_ticks, min_ask_ticks)
        if not (pull_bid or pull_ask) and bid_ticks >= ask_ticks:
            hard_bid = hard_ask = pull_bid = pull_ask = True
            triggers.append("CROSSED_AFTER_ROUNDING")

        bid_px: Optional[Decimal] = None if pull_bid else Decimal(bid_ticks) * tick
        ask_px: Optional[Decimal] = None if pull_ask else Decimal(ask_ticks) * tick

        def _qty(px: Optional[Decimal], cap_units: Optional[Decimal]) -> Optional[Decimal]:
            if px is None or lot is None or notional is None:
                return None
            units = notional / px
            if cap_units is not None:
                units = min(units, cap_units)
            return Decimal(int((units / lot).to_integral_value(rounding=ROUND_FLOOR))) * lot

        reducing_cap = abs(inv) if reduce_only else None
        bid_qty = _qty(bid_px, reducing_cap if (reduce_only and inv_sign < 0) else None)
        ask_qty = _qty(ask_px, reducing_cap if (reduce_only and inv_sign > 0) else None)

        if pull_bid and pull_ask:
            action = AdaptiveAction.PULL_BOTH
        elif hard_bid:
            action = AdaptiveAction.PULL_BID
        elif hard_ask:
            action = AdaptiveAction.PULL_ASK
        elif reduce_only:
            action = AdaptiveAction.REDUCE_ONLY_SKEW
        elif widen:
            action = AdaptiveAction.WIDEN
        else:
            action = AdaptiveAction.NONE
        actions: List[str] = []
        if widen:
            actions.append(AdaptiveAction.WIDEN.value)
        if reduce_only:
            actions.append(AdaptiveAction.REDUCE_ONLY_SKEW.value)
        if pull_bid and pull_ask:
            actions.append(AdaptiveAction.PULL_BOTH.value)
        elif hard_bid:
            actions.append(AdaptiveAction.PULL_BID.value)
        elif hard_ask:
            actions.append(AdaptiveAction.PULL_ASK.value)
        if not actions:
            actions.append(AdaptiveAction.NONE.value)
        pulled = tuple(s for s, flag in (("BID", pull_bid), ("ASK", pull_ask)) if flag)

        return AdaptiveMMQuote(
            symbol=symbol.strip(),
            mid=mid_d,
            reservation=reservation,
            as_half_spread=as_half,
            bid=bid_px,
            ask=ask_px,
            bid_qty=bid_qty,
            ask_qty=ask_qty,
            bid_distance_bp=None if bid_px is None else ((mid_d - bid_px) / mid_d * _BPS).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            ask_distance_bp=None if ask_px is None else ((ask_px - mid_d) / mid_d * _BPS).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            bid_widen_multiplier=bid_mult,
            ask_widen_multiplier=ask_mult,
            action=action,
            actions=tuple(actions),
            triggers=tuple(triggers),
            pulled_sides=pulled,
            reduce_only=reduce_only,
        )


# ------------------------------------------------------------------------------------------------ fee economics
def model_intafaced_fee_economics(
    *,
    half_spread_bp: Any,
    markout_30s_bp: Any,
    maker_fee_bp: Any = DEFAULT_MAKER_FEE_BP,
    market_type: str = "perp",
    traded_notional_usd: Any = "1000000",
) -> Dict[str, Any]:
    """Maker P&L per `traded_notional_usd` (default one million) under the locked 2026-11-23 Intafaced fee schedule.

    `gross_spread_capture = N * half_spread_bp`, `maker_fee = N * maker_fee_bp` (negative = rebate) and
    `adverse_selection_pnl = N * markout_30s_bp` (negative = loss), so
    `net_pnl = spread_capture - maker_fee + adverse_selection_pnl` and the break-even half-spread is
    `maker_fee_bp - markout_30s_bp`. The Intafaced builder fee (0.025 % perp / 0.10 % spot) and the 0.070 % all-in perp
    taker fee are charged to customer flow and accrue to the standard-mode builder address: they are reported as
    `builder_fee_excluded_from_apex_pnl_usd` and are NEVER part of APEX's P&L (three-plane isolation). APEX's own
    taker flatten cost is the venue component only (`apex_taker_flatten_cost_bp`), because APEX never pays a builder fee.
    """
    if market_type not in ("perp", "spot"):
        raise ValueError("market_type must be 'perp' or 'spot'")
    spec = ia.INTAFACED_LOCKED_SPEC
    with localcontext(_WCTX):
        half = _xd_range(half_spread_bp, "half_spread_bp", lo=_ZERO)
        mk = _xd(markout_30s_bp, "markout_30s_bp")
        fee = _xd(maker_fee_bp, "maker_fee_bp")
        n = _xd_range(traded_notional_usd, "traded_notional_usd", lo=_ZERO)
        builder_bp = spec["perp_builder_fee_bp"] if market_type == "perp" else spec["spot_builder_fee_bp"]
        gross = n * half / _BPS
        fee_usd = n * fee / _BPS
        adverse = n * mk / _BPS
        net = gross - fee_usd + adverse
        net_edge_bp = (net / n * _BPS) if n > 0 else _ZERO
        return {
            "market_type": market_type,
            "traded_notional_usd": _w(n),
            "locked_fee_schedule": {
                "builder_fee_bp": _w(builder_bp),
                "all_in_taker_bp": _w(spec["all_in_taker_bp"]) if market_type == "perp" else None,
                "venue_taker_component_bp": _w(spec["venue_taker_component_bp"]) if market_type == "perp" else None,
                "builder_fee_accrues_to_apex": False,
            },
            "maker_fee_bp": _w(fee),
            "half_spread_bp": _w(half),
            "markout_30s_bp": _w(mk),
            "gross_spread_capture_usd": _w(gross),
            "maker_fee_usd": _w(fee_usd),
            "maker_rebate_usd": _w(max(_ZERO, -fee_usd)),
            "adverse_selection_pnl_usd": _w(adverse),
            "rebate_net_of_adverse_selection_usd": _w(-fee_usd + adverse),
            "net_pnl_usd": _w(net),
            "net_edge_bp": _w(net_edge_bp),
            "breakeven_half_spread_bp": _w(fee - mk),
            "profitable": bool(net > 0),
            "apex_taker_flatten_cost_bp": _w(spec["venue_taker_component_bp"]) if market_type == "perp" else None,
            "builder_fee_excluded_from_apex_pnl_usd": _w(n * builder_bp / _BPS),
            "fee_schedule_verified": False,
        }


# ------------------------------------------------------------------------------------------------ canonical desk snapshot
_SNAPSHOT_APEX_PLANE_ID = "apex-unified-mm-plane"
_SNAPSHOT_BUILDER_PLANE_ID = "intafaced-standard-builder-plane"
_FIXTURE_IDLE_MARGIN_USD = "250000"
_FIXTURE_MM_BOOK: Tuple[Tuple[str, str, str, str, str, str, str, str, str], ...] = (
    # symbol, mid, sigma, inventory, max_inventory, gamma, kappa, tick, lot  (offline fixtures, NOT live data;
    # sigma and kappa are in price units, chosen so the calm half-spread is a few bp)
    ("BTC", "91500", "55", "1.2", "5", "0.01", "0.065", "0.1", "0.001"),
    ("ETH", "3450", "3.5", "-12", "80", "0.01", "1", "0.01", "0.01"),
    ("SOL", "165", "0.2", "300", "1500", "0.01", "20", "0.01", "0.1"),
    ("HYPE", "28.5", "0.03", "700", "3000", "0.01", "100", "0.001", "0.1"),
)
_FIXTURE_SCENARIOS: Dict[str, Dict[str, Any]] = {
    "BTC": {"scenario": "CALM"},
    "ETH": {"scenario": "O2_CASCADE_DOWN", "o2_cascade_pressure": "0.90", "o2_cascade_direction": "DOWN"},
    "SOL": {"scenario": "H1_WASH_WIDEN", "h1_wash_volume_score": "0.55"},
    "HYPE": {"scenario": "MARKOUT_TOXIC", "markout_30s_bp": "-6"},
}


def _assert_no_float(obj: Any, path: str = "$") -> None:
    if isinstance(obj, float):
        raise TypeError(f"float on the wire at {path}")
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            _assert_no_float(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _assert_no_float(v, f"{path}[{i}]")


def _contains_float(obj: Any) -> bool:
    try:
        _assert_no_float(obj)
    except TypeError:
        return True
    return False


def build_intafaced_mm_desk_snapshot(*, state_dir: Optional[Any] = None, now_ms: Optional[int] = None) -> Dict[str, Any]:
    """Build the canonical, sealed `apex.intafaced_mm_desk.v1` snapshot (offline, paper-shadow, float-free).

    Contents: the locked 2026-11-23 spec, the three-plane isolation evidence, the 14-venue + 2-guard hedge routing
    descriptor, per-asset toxic-flow quote scenarios built from offline FIXTURE inventory (not live data), the fee
    economics per million traded, a dry-run cross-venue hedge plan for the fixture inventory, and the R1-driven idle
    margin yield plan. `state_dir` (or `APEX_STATE_DIR`, or the main checkout's `state/` via the `.git` pointer)
    supplies `usd_rate_map.json` through the adapter's strict read-only loader; without it the yield section reports
    `NO_R1_RATE_MAP` and claims nothing. `now_ms=None` uses the R1 map's `as_of_ms`, else a fixed fixture clock; the
    snapshot records which (`clock_source`) and that R1 row freshness is only evaluated against a caller-supplied clock.
    """
    if now_ms is not None and (isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0):
        raise ValueError("now_ms must be a non-negative int or None")
    from . import cross_venue_margin_rebalancer as cvmr  # local: keeps module import light for existing consumers
    from . import margin_yield_optimizer as myo  # local: pulls in numpy/scipy only when a snapshot is built

    isolation = verify_three_plane_isolation(_SNAPSHOT_APEX_PLANE_ID, _SNAPSHOT_BUILDER_PLANE_ID, "unified", "standard")
    isolation["basis"] = "SYMBOLIC_PLANE_IDENTIFIERS"
    isolation["real_addresses_verified"] = False

    r1_doc, r1_status = ia.load_r1_usd_rate_map(state_dir)
    r1_as_of: Optional[int] = None
    if r1_doc is not None and "as_of_ms" in r1_doc and isinstance(r1_doc["as_of_ms"], int)             and not isinstance(r1_doc["as_of_ms"], bool):
        r1_as_of = r1_doc["as_of_ms"]
    if now_ms is not None:
        as_of, clock = now_ms, "CALLER"
    elif r1_as_of is not None:
        as_of, clock = r1_as_of, "R1_AS_OF"
    else:
        as_of, clock = DEFAULT_SNAPSHOT_AS_OF_MS, "FIXTURE_CONSTANT"

    quotes: List[Dict[str, Any]] = []
    inventory_delta: Dict[str, str] = {}
    for symbol, mid_s, sigma_s, inv_s, max_inv_s, gamma_s, kappa_s, tick_s, lot_s in _FIXTURE_MM_BOOK:
        scenario = dict(_FIXTURE_SCENARIOS[symbol])
        label = scenario.pop("scenario")
        q = compute_adaptive_mm_quotes(
            symbol=symbol, mid=mid_s, sigma=sigma_s, inventory_units=inv_s, max_inventory_units=max_inv_s,
            gamma=gamma_s, kappa=kappa_s, tick_size=tick_s, lot_size=lot_s, quote_notional_usd="10000", **scenario,
        )
        wire = q.to_wire()
        wire["scenario"] = label
        wire["inventory_units"] = _w(Decimal(inv_s))
        quotes.append(wire)
        inventory_delta[symbol] = _w(Decimal(inv_s) * Decimal(mid_s))

    economics = {
        "perp_calm": model_intafaced_fee_economics(half_spread_bp="3.5", markout_30s_bp="-1"),
        "perp_toxic": model_intafaced_fee_economics(half_spread_bp="3.5", markout_30s_bp="-6"),
        "spot_calm": model_intafaced_fee_economics(half_spread_bp="6", markout_30s_bp="-1", market_type="spot"),
    }

    venue_books = {a: {"depth_usd": "400000"} for a in ("BTC", "ETH", "SOL", "HYPE")}
    hedge_states = [
        {"venue": v, "equity_usd": "500000", "used_margin_usd": used, "event_ts_ms": as_of - 1000,
         "arrival_ts_ms": as_of - 900, "books": venue_books}
        for v, used in (("hyperliquid", "150000"), ("bybit", "100000"), ("okx", "120000"),
                        ("binance", "395000"), ("coinbase", "50000"))
    ]
    hedge_states.append({"venue": "drift", "equity_usd": "999999999", "used_margin_usd": "0", "event_ts_ms": as_of - 1000,
                         "arrival_ts_ms": as_of - 900, "books": venue_books})
    hedge_states.append({"venue": "icmarkets_mt5", "equity_usd": "999999999", "used_margin_usd": "0",
                         "event_ts_ms": as_of - 1000, "arrival_ts_ms": as_of - 900, "books": venue_books})
    hedge_plan = cvmr.plan_cross_venue_inventory_hedge(
        inventory_delta, hedge_states, decision_ts_ms=as_of,
        center_book_opposite_delta_usd={"BTC": "40000.00"},
    )

    yield_plan = myo.optimize_idle_margin_yield_r1(
        idle_margin_usd=_FIXTURE_IDLE_MARGIN_USD, usd_rate_map=r1_doc, now_ms=now_ms,
    )

    body: Dict[str, Any] = {
        "schema": MM_DESK_SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "execution_mode": EXECUTION_MODE_PAPER_SHADOW,
        "is_live_data": False,
        "data_origin": "OFFLINE_DETERMINISTIC_FIXTURE_PLUS_READ_ONLY_R1_STATE",
        "as_of_ms": as_of,
        "clock_source": clock,
        "locked_spec": ia.intafaced_locked_spec_wire(),
        "locked_spec_sha256": ia.INTAFACED_LOCKED_SPEC_SHA256,
        "isolation": isolation,
        "hedge_routing": ia.build_hedge_routing_descriptor(),
        "hedge_routing_sha256": ia.HEDGE_ROUTING_SHA256,
        "adaptive_quotes": quotes,
        "fee_economics_per_million": economics,
        "hedge_plan": hedge_plan,
        "r1_rate_map": {
            "status": r1_status,
            "as_of_ms": r1_as_of,
            "snapshot_sha256": r1_doc["snapshot_sha256"] if r1_doc is not None else None,
        },
        "margin_yield": yield_plan,
    }
    _assert_no_float(body)
    body["snapshot_sha256"] = _canon_sha256(body)
    return body


def verify_intafaced_mm_desk_snapshot(doc: Any) -> bool:
    """True only for an untampered `apex.intafaced_mm_desk.v1` snapshot; never raises.

    Checks the schema, the four constitutional flags, absence of any float, the embedded locked spec and routing
    descriptor against the canonical constants (so a re-sealed forgery of Drift or the fee schedule still fails), and
    the `snapshot_sha256` over the body in constant time.
    """
    try:
        if not isinstance(doc, Mapping) or doc["schema"] != MM_DESK_SCHEMA:
            return False
        if (doc["paper_shadow_only"] is not True or doc["live_order_capable"] is not False
                or doc["three_plane_isolated"] is not False or doc["execution_mode"] != EXECUTION_MODE_PAPER_SHADOW):
            return False
        # W65 R-101: the desk never verifies isolation, so a snapshot whose evidence claims it is a forgery.
        iso = doc["isolation"]
        if (not isinstance(iso, Mapping) or iso.get("isolated") is not False
                or iso.get("status") != THREE_PLANE_ISOLATION_STATUS or iso.get("real_addresses_verified") is not False):
            return False
        if _contains_float(doc):
            return False
        if doc["locked_spec"] != ia.intafaced_locked_spec_wire() or doc["locked_spec_sha256"] != ia.INTAFACED_LOCKED_SPEC_SHA256:
            return False
        routing = doc["hedge_routing"]
        if (not isinstance(routing, Mapping) or routing["routing_sha256"] != ia.HEDGE_ROUTING_SHA256
                or doc["hedge_routing_sha256"] != ia.HEDGE_ROUTING_SHA256
                or routing != ia.build_hedge_routing_descriptor()):
            return False
        stored = doc["snapshot_sha256"]
        if not isinstance(stored, str) or len(stored) != 64:
            return False
        body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        return _ct_equal(stored, _canon_sha256(body))
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


__all__ += [
    "MM_DESK_SCHEMA",
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "THREE_PLANE_ISOLATED",
    "THREE_PLANE_ISOLATION_STATUS",
    "ThreePlaneIsolationError",
    "verify_three_plane_isolation",
    "AdaptiveAction",
    "AdaptiveMMQuote",
    "compute_adaptive_mm_quotes",
    "model_intafaced_fee_economics",
    "build_intafaced_mm_desk_snapshot",
    "verify_intafaced_mm_desk_snapshot",
]
