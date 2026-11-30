"""Institutional dynamic cross-margin collateral & tokenized-T-bill / staked-asset yield optimizer.

Why this module exists (APEX Frontier Edge #9):
- Computes deterministic, constrained LP collateral mixes across zero-haircut liquid USDC,
  tokenized U.S. Treasury Bills (BUIDL, USDY), yield-bearing synthetic stablecoins (sUSDe),
  and strictly 1x delta-hedged staked/wrapped crypto (wstETH, WBTC) to maximize net annualized
  treasury yield without compromising crash-margin safety.
- Models exact kinked utilization borrow-rate spikes (`r_base + slope1*min(u, kink) +
  slope2*max(0, u - kink)`) across Aave / Binance / Bybit / OKX / Hyperliquid / Intafaced /
  Deribit liquidity pools so desks quantify instant funding-crunch risk.
- Pure Python stdlib + NumPy + SciPy (`scipy.optimize.linprog` HiGHS) only: zero network I/O,
  zero disk I/O, zero wall-clock reads, zero signing/keys/transfers, strictly
  `execution_mode = "DRY_RUN_PLAN_ONLY"`, and strict RFC 8259 JSON-safe outputs.
- Formal mathematical specification & venue governance caveats:
  `docs/pending/MARGIN_COLLATERAL_YIELD_SPEC.md`.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from scipy.optimize import linprog


EXECUTION_MODE_DRY_RUN = "DRY_RUN_PLAN_ONLY"
SUPPORTED_VENUES: Tuple[str, ...] = (
    "Hyperliquid",
    "Intafaced",
    "Binance",
    "Bybit",
    "OKX",
    "Deribit",
)
_DAYS_PER_YEAR = 365.0
_HOURS_PER_YEAR = 365.0 * 24.0
_BP_SCALE = 1e-4
_AUDIT_TOL = 1e-8


# ------------------------------------------------------------------------------------------------ helpers
def _is_finite(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x))


def _require_finite(name: str, value: Any) -> float:
    if not _is_finite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _require_range(
    name: str,
    value: Any,
    *,
    low: Optional[float] = None,
    high: Optional[float] = None,
    low_inclusive: bool = True,
    high_inclusive: bool = True,
) -> float:
    v = _require_finite(name, value)
    if low is not None:
        if low_inclusive and v < low:
            raise ValueError(f"{name} must be >= {low}, got {v!r}")
        if not low_inclusive and v <= low:
            raise ValueError(f"{name} must be > {low}, got {v!r}")
    if high is not None:
        if high_inclusive and v > high:
            raise ValueError(f"{name} must be <= {high}, got {v!r}")
        if not high_inclusive and v >= high:
            raise ValueError(f"{name} must be < {high}, got {v!r}")
    return v


def _json_float(value: Optional[float], ndigits: Optional[int] = None) -> Optional[float]:
    if value is None:
        return None
    v = float(value)
    if not math.isfinite(v):
        return None
    if abs(v) == 0.0:
        v = 0.0
    return round(v, ndigits) if ndigits is not None else v


# ------------------------------------------------------------------------------------------------ dataclasses
@dataclass(frozen=True)
class CollateralAsset:
    """Validated institutional cross-margin collateral specification.

    Convention (`docs/pending/MARGIN_COLLATERAL_YIELD_SPEC.md` §2):
    - `haircut_factor` in (0, 1] is the exchange collateral valuation weight (LTV factor):
      `1.00` = zero haircut discount (`USDC`), `0.95` = 5% haircut discount (`USDY`).
    - `gross_yield_apr` and `hedge_cost_apr` are annualized decimal rates (`0.045` = 4.50% APR).
    - `delta_hedged=True` indicates spot crypto collateral strictly paired with a 1x short perp.
    """

    symbol: str
    name: str
    asset_class: str
    haircut_factor: float
    gross_yield_apr: float
    hedge_cost_apr: float = 0.0
    depeg_stress_pct: float = 0.0
    crash_beta: float = 0.0
    is_liquid_usdc: bool = False
    is_yield_stablecoin: bool = False
    delta_hedged: bool = False
    max_allocation_frac: float = 1.0
    redemption_settlement_hours: float = 0.0
    eligible_venues: Tuple[str, ...] = SUPPORTED_VENUES

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError(f"symbol must be a non-empty string, got {self.symbol!r}")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError(f"{self.symbol}: name must be a non-empty string, got {self.name!r}")
        if not isinstance(self.asset_class, str) or not self.asset_class.strip():
            raise ValueError(
                f"{self.symbol}: asset_class must be a non-empty string, got {self.asset_class!r}"
            )
        h = _require_range(
            f"{self.symbol}.haircut_factor",
            self.haircut_factor,
            low=0.0,
            high=1.0,
            low_inclusive=False,
            high_inclusive=True,
        )
        _require_finite(f"{self.symbol}.gross_yield_apr", self.gross_yield_apr)
        _require_range(f"{self.symbol}.hedge_cost_apr", self.hedge_cost_apr, low=0.0)
        depeg = _require_range(
            f"{self.symbol}.depeg_stress_pct",
            self.depeg_stress_pct,
            low=0.0,
            high=1.0,
            low_inclusive=True,
            high_inclusive=False,
        )
        beta = _require_range(
            f"{self.symbol}.crash_beta",
            self.crash_beta,
            low=0.0,
            high=1.0,
            low_inclusive=True,
            high_inclusive=True,
        )
        _require_range(
            f"{self.symbol}.max_allocation_frac",
            self.max_allocation_frac,
            low=0.0,
            high=1.0,
            low_inclusive=False,
            high_inclusive=True,
        )
        _require_range(
            f"{self.symbol}.redemption_settlement_hours",
            self.redemption_settlement_hours,
            low=0.0,
        )
        if not isinstance(self.is_liquid_usdc, bool):
            raise ValueError(f"{self.symbol}.is_liquid_usdc must be bool")
        if not isinstance(self.is_yield_stablecoin, bool):
            raise ValueError(f"{self.symbol}.is_yield_stablecoin must be bool")
        if not isinstance(self.delta_hedged, bool):
            raise ValueError(f"{self.symbol}.delta_hedged must be bool")
        if self.is_liquid_usdc:
            if abs(h - 1.0) > 1e-12 or beta > 0.0 or depeg > 0.0:
                raise ValueError(
                    f"{self.symbol}: liquid USDC asset must have haircut_factor=1.0, "
                    f"crash_beta=0.0, and depeg_stress_pct=0.0"
                )
        if not self.eligible_venues or not all(
            isinstance(v, str) and v.strip() for v in self.eligible_venues
        ):
            raise ValueError(f"{self.symbol}: eligible_venues must be a non-empty tuple of venue names")

    @property
    def haircut_discount(self) -> float:
        return 1.0 - float(self.haircut_factor)

    @property
    def net_carry_apr(self) -> float:
        return float(self.gross_yield_apr) - float(self.hedge_cost_apr)

    def stressed_haircut_factor(
        self,
        stress_drop_pct: float = 0.35,
        yield_stable_depeg_pct: float = 0.03,
    ) -> float:
        """Post-shock collateral valuation factor under simultaneous crypto crash & depeg."""
        return compute_effective_stress_haircut(
            self,
            stress_drop_pct=stress_drop_pct,
            yield_stable_depeg_pct=yield_stable_depeg_pct,
        )

    def to_dict(
        self,
        stress_drop_pct: float = 0.35,
        yield_stable_depeg_pct: float = 0.03,
    ) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "asset_class": self.asset_class,
            "haircut_factor": _json_float(self.haircut_factor, 6),
            "haircut_discount": _json_float(self.haircut_discount, 6),
            "stressed_haircut_factor": _json_float(
                self.stressed_haircut_factor(stress_drop_pct, yield_stable_depeg_pct), 6
            ),
            "gross_yield_apr": _json_float(self.gross_yield_apr, 6),
            "hedge_cost_apr": _json_float(self.hedge_cost_apr, 6),
            "net_carry_apr": _json_float(self.net_carry_apr, 6),
            "depeg_stress_pct": _json_float(self.depeg_stress_pct, 6),
            "crash_beta": _json_float(self.crash_beta, 6),
            "is_liquid_usdc": self.is_liquid_usdc,
            "is_yield_stablecoin": self.is_yield_stablecoin,
            "delta_hedged": self.delta_hedged,
            "max_allocation_frac": _json_float(self.max_allocation_frac, 6),
            "redemption_settlement_hours": _json_float(self.redemption_settlement_hours, 4),
            "eligible_venues": list(self.eligible_venues),
        }


@dataclass(frozen=True)
class BorrowCurve:
    """Kinked piecewise-linear margin/lending borrow-rate curve.

    Formula (`docs/pending/MARGIN_COLLATERAL_YIELD_SPEC.md` §4):
        r_borrow(u) = base_apr + slope1 * min(u, kink) + slope2 * max(0, u - kink)
    """

    base_apr: float = 0.02
    slope1: float = 0.06
    slope2: float = 0.80
    kink: float = 0.80
    reserve_factor: float = 0.10
    venue: str = "Cross-Venue Composite"
    asset: str = "USDC"

    def __post_init__(self) -> None:
        _require_range("base_apr", self.base_apr, low=0.0)
        _require_range("slope1", self.slope1, low=0.0)
        _require_range("slope2", self.slope2, low=0.0)
        _require_range("kink", self.kink, low=0.0, high=1.0)
        _require_range(
            "reserve_factor",
            self.reserve_factor,
            low=0.0,
            high=1.0,
            low_inclusive=True,
            high_inclusive=False,
        )
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise ValueError(f"venue must be a non-empty string, got {self.venue!r}")
        if not isinstance(self.asset, str) or not self.asset.strip():
            raise ValueError(f"asset must be a non-empty string, got {self.asset!r}")

    def borrow_apr(self, utilization: float) -> float:
        return compute_kinked_borrow_apr(
            utilization=utilization,
            base_apr=self.base_apr,
            slope1=self.slope1,
            slope2=self.slope2,
            kink=self.kink,
        )

    def supply_apr(self, utilization: float) -> float:
        u = _require_range("utilization", utilization, low=0.0, high=1.0)
        return self.borrow_apr(u) * u * (1.0 - float(self.reserve_factor))

    def to_dict(self) -> Dict[str, Any]:
        jump_ratio = (float(self.slope2) / float(self.slope1)) if float(self.slope1) > 0.0 else None
        return {
            "venue": self.venue,
            "asset": self.asset,
            "base_apr": _json_float(self.base_apr, 6),
            "slope1": _json_float(self.slope1, 6),
            "slope2": _json_float(self.slope2, 6),
            "kink": _json_float(self.kink, 6),
            "reserve_factor": _json_float(self.reserve_factor, 6),
            "kink_slope_jump_ratio": _json_float(jump_ratio, 6),
        }


# ------------------------------------------------------------------------------------------------ defaults
# Parameterized institutional defaults (unverified against live exchange schedules; see spec §3).
DEFAULT_COLLATERAL_ASSETS: Tuple[CollateralAsset, ...] = (
    CollateralAsset(
        symbol="USDC",
        name="USD Coin (Instant Liquid Margin Cash)",
        asset_class="liquid_usdc",
        haircut_factor=1.00,
        gross_yield_apr=0.0000,
        hedge_cost_apr=0.0000,
        depeg_stress_pct=0.00,
        crash_beta=0.00,
        is_liquid_usdc=True,
        is_yield_stablecoin=False,
        delta_hedged=False,
        max_allocation_frac=1.00,
        redemption_settlement_hours=0.0,
        eligible_venues=("Hyperliquid", "Intafaced", "Binance", "Bybit", "OKX", "Deribit"),
    ),
    CollateralAsset(
        symbol="BUIDL",
        name="BlackRock USD Institutional Digital Liquidity Fund (Tokenized T-Bill)",
        asset_class="tokenized_tbill",
        haircut_factor=0.98,
        gross_yield_apr=0.0450,
        hedge_cost_apr=0.0000,
        depeg_stress_pct=0.01,
        crash_beta=0.00,
        is_liquid_usdc=False,
        is_yield_stablecoin=False,
        delta_hedged=False,
        max_allocation_frac=1.00,
        redemption_settlement_hours=2.0,
        eligible_venues=("Intafaced", "Binance", "OKX", "Deribit"),
    ),
    CollateralAsset(
        symbol="USDY",
        name="Ondo US Dollar Yield (Tokenized T-Bill)",
        asset_class="tokenized_tbill",
        haircut_factor=0.95,
        gross_yield_apr=0.0465,
        hedge_cost_apr=0.0000,
        depeg_stress_pct=0.02,
        crash_beta=0.00,
        is_liquid_usdc=False,
        is_yield_stablecoin=False,
        delta_hedged=False,
        max_allocation_frac=1.00,
        redemption_settlement_hours=24.0,
        eligible_venues=("Intafaced", "Bybit", "OKX", "Deribit"),
    ),
    CollateralAsset(
        symbol="sUSDe",
        name="Ethena Staked USDe (Yield-Bearing Synthetic Stablecoin)",
        asset_class="yield_stablecoin",
        haircut_factor=0.88,
        gross_yield_apr=0.0850,
        hedge_cost_apr=0.0000,
        depeg_stress_pct=0.03,
        crash_beta=0.00,
        is_liquid_usdc=False,
        is_yield_stablecoin=True,
        delta_hedged=False,
        max_allocation_frac=0.25,
        redemption_settlement_hours=168.0,
        eligible_venues=("Intafaced", "Binance", "Bybit", "OKX", "Deribit"),
    ),
    CollateralAsset(
        symbol="wstETH",
        name="Lido Wrapped Staked ETH (Strictly 1x Perp-Short Delta-Hedged)",
        asset_class="staked_crypto",
        haircut_factor=0.82,
        gross_yield_apr=0.0640,
        hedge_cost_apr=0.0080,
        depeg_stress_pct=0.05,
        crash_beta=1.00,
        is_liquid_usdc=False,
        is_yield_stablecoin=False,
        delta_hedged=True,
        max_allocation_frac=1.00,
        redemption_settlement_hours=24.0,
        eligible_venues=("Intafaced", "Binance", "Bybit", "OKX", "Deribit"),
    ),
    CollateralAsset(
        symbol="WBTC",
        name="Wrapped Bitcoin (Strictly 1x Perp-Short Delta-Hedged)",
        asset_class="wrapped_crypto",
        haircut_factor=0.85,
        gross_yield_apr=0.0560,
        hedge_cost_apr=0.0070,
        depeg_stress_pct=0.02,
        crash_beta=1.00,
        is_liquid_usdc=False,
        is_yield_stablecoin=False,
        delta_hedged=True,
        max_allocation_frac=1.00,
        redemption_settlement_hours=4.0,
        eligible_venues=("Intafaced", "Binance", "Bybit", "OKX", "Deribit"),
    ),
)


DEFAULT_VENUE_BORROW_CURVES: Dict[str, BorrowCurve] = {
    "Hyperliquid": BorrowCurve(
        base_apr=0.020, slope1=0.060, slope2=0.900, kink=0.80, reserve_factor=0.10, venue="Hyperliquid"
    ),
    "Intafaced": BorrowCurve(
        base_apr=0.018, slope1=0.055, slope2=0.800, kink=0.82, reserve_factor=0.10, venue="Intafaced"
    ),
    "Binance": BorrowCurve(
        base_apr=0.020, slope1=0.060, slope2=0.800, kink=0.80, reserve_factor=0.10, venue="Binance"
    ),
    "Bybit": BorrowCurve(
        base_apr=0.022, slope1=0.065, slope2=0.850, kink=0.80, reserve_factor=0.10, venue="Bybit"
    ),
    "OKX": BorrowCurve(
        base_apr=0.020, slope1=0.060, slope2=0.850, kink=0.80, reserve_factor=0.10, venue="OKX"
    ),
    "Deribit": BorrowCurve(
        base_apr=0.015, slope1=0.050, slope2=0.750, kink=0.85, reserve_factor=0.10, venue="Deribit"
    ),
    "Aave": BorrowCurve(
        base_apr=0.015, slope1=0.055, slope2=1.000, kink=0.90, reserve_factor=0.10, venue="Aave"
    ),
}


# ------------------------------------------------------------------------------------------------ core math
def compute_effective_stress_haircut(
    asset: CollateralAsset,
    stress_drop_pct: float = 0.35,
    yield_stable_depeg_pct: float = 0.03,
) -> float:
    """Compute post-shock effective collateral valuation factor for one asset.

    Under simultaneous crypto crash `stress_drop_pct` and yield-bearing stablecoin
    depeg `yield_stable_depeg_pct`:
        eff_depeg = max(asset.depeg_stress_pct, yield_stable_depeg_pct) if asset.is_yield_stablecoin
                    else asset.depeg_stress_pct
        h_stress = clip(asset.haircut_factor * (1 - asset.crash_beta * stress_drop_pct)
                        * (1 - eff_depeg), 0.0, asset.haircut_factor)
    """
    if not isinstance(asset, CollateralAsset):
        raise ValueError(f"asset must be a CollateralAsset, got {type(asset).__name__}")
    drop = _require_range(
        "stress_drop_pct",
        stress_drop_pct,
        low=0.0,
        high=1.0,
        low_inclusive=True,
        high_inclusive=False,
    )
    ys_depeg = _require_range(
        "yield_stable_depeg_pct",
        yield_stable_depeg_pct,
        low=0.0,
        high=1.0,
        low_inclusive=True,
        high_inclusive=False,
    )
    eff_depeg = max(asset.depeg_stress_pct, ys_depeg) if asset.is_yield_stablecoin else asset.depeg_stress_pct
    raw = float(asset.haircut_factor) * (1.0 - float(asset.crash_beta) * drop) * (1.0 - float(eff_depeg))
    return float(max(0.0, min(float(asset.haircut_factor), raw)))


def compute_kinked_borrow_apr(
    utilization: float,
    base_apr: float = 0.02,
    slope1: float = 0.06,
    slope2: float = 0.80,
    kink: float = 0.80,
) -> float:
    """Exact piecewise-linear kinked utilization borrow-rate curve.

        r_borrow(u) = base_apr + slope1 * min(u, kink) + slope2 * max(0.0, u - kink)

    Args:
        utilization: Lending/margin pool utilization in [0.0, 1.0].
        base_apr: Base annualized borrow rate at 0% utilization (>= 0).
        slope1: Pre-kink marginal APR slope per unit utilization (>= 0).
        slope2: Post-kink spike marginal APR slope per unit utilization (>= 0).
        kink: Utilization kink threshold in [0.0, 1.0].

    Returns:
        Annualized borrow rate (decimal APR).
    """
    u = _require_range("utilization", utilization, low=0.0, high=1.0)
    b = _require_range("base_apr", base_apr, low=0.0)
    s1 = _require_range("slope1", slope1, low=0.0)
    s2 = _require_range("slope2", slope2, low=0.0)
    k = _require_range("kink", kink, low=0.0, high=1.0)
    return float(b + s1 * min(u, k) + s2 * max(0.0, u - k))


def simulate_borrow_spike_stress(
    borrowed_usd: float,
    utilization_grid: Sequence[float] = (0.50, 0.70, 0.80, 0.85, 0.90, 0.95, 0.99),
    curve: Optional[BorrowCurve] = None,
) -> Dict[str, Any]:
    """Simulate annual, daily, and hourly borrow-cost shocks across a utilization kink grid.

    Returns a strictly JSON-safe report detailing the exact borrow-rate and dollar cost jump
    as lending pool utilization crosses `curve.kink`.
    """
    principal = _require_range("borrowed_usd", borrowed_usd, low=0.0)
    if not utilization_grid:
        raise ValueError("utilization_grid must be non-empty")
    grid: List[float] = [_require_range("utilization_grid item", u, low=0.0, high=1.0) for u in utilization_grid]

    active_curve = curve if curve is not None else BorrowCurve()
    if not isinstance(active_curve, BorrowCurve):
        raise ValueError(f"curve must be a BorrowCurve or None, got {type(active_curve).__name__}")

    kink_apr = active_curve.borrow_apr(active_curve.kink)
    kink_annual_cost = principal * kink_apr
    kink_daily_cost = kink_annual_cost / _DAYS_PER_YEAR

    first_apr = active_curve.borrow_apr(grid[0])
    first_annual_cost = principal * first_apr

    scenarios: List[Dict[str, Any]] = []
    max_u = grid[0]
    max_apr = -1.0
    max_annual_cost = -1.0
    max_daily_cost = -1.0

    for u in grid:
        b_apr = active_curve.borrow_apr(u)
        s_apr = active_curve.supply_apr(u)
        ann_cost = principal * b_apr
        day_cost = ann_cost / _DAYS_PER_YEAR
        hr_cost = ann_cost / _HOURS_PER_YEAR
        above_kink = bool(u > active_curve.kink)
        marginal_slope = active_curve.slope2 if above_kink else active_curve.slope1
        mult_vs_kink = (b_apr / kink_apr) if kink_apr > 0.0 else None

        if b_apr > max_apr or (b_apr == max_apr and u > max_u):
            max_u = u
            max_apr = b_apr
            max_annual_cost = ann_cost
            max_daily_cost = day_cost

        scenarios.append(
            {
                "utilization": _json_float(u, 6),
                "utilization_pct": _json_float(u * 100.0, 4),
                "above_kink": above_kink,
                "borrow_apr": _json_float(b_apr, 6),
                "borrow_apr_pct": _json_float(b_apr * 100.0, 4),
                "supply_apr": _json_float(s_apr, 6),
                "supply_apr_pct": _json_float(s_apr * 100.0, 4),
                "marginal_slope_apr_per_util": _json_float(marginal_slope, 6),
                "annual_borrow_cost_usd": _json_float(ann_cost, 2),
                "daily_borrow_cost_usd": _json_float(day_cost, 4),
                "hourly_borrow_cost_usd": _json_float(hr_cost, 6),
                "cost_shock_vs_kink_annual_usd": _json_float(ann_cost - kink_annual_cost, 2),
                "cost_shock_vs_kink_daily_usd": _json_float(day_cost - kink_daily_cost, 4),
                "cost_shock_vs_grid_start_annual_usd": _json_float(ann_cost - first_annual_cost, 2),
                "borrow_apr_multiple_vs_kink": _json_float(mult_vs_kink, 6),
            }
        )

    return {
        "execution_mode": EXECUTION_MODE_DRY_RUN,
        "borrowed_usd": _json_float(principal, 2),
        "curve": active_curve.to_dict(),
        "kink_borrow_apr": _json_float(kink_apr, 6),
        "kink_borrow_apr_pct": _json_float(kink_apr * 100.0, 4),
        "kink_annual_cost_usd": _json_float(kink_annual_cost, 2),
        "kink_daily_cost_usd": _json_float(kink_daily_cost, 4),
        "max_utilization": _json_float(max_u, 6),
        "max_borrow_apr": _json_float(max_apr, 6),
        "max_borrow_apr_pct": _json_float(max_apr * 100.0, 4),
        "max_annual_cost_usd": _json_float(max_annual_cost, 2),
        "max_daily_cost_usd": _json_float(max_daily_cost, 4),
        "shock_from_kink_to_max_annual_usd": _json_float(max_annual_cost - kink_annual_cost, 2),
        "shock_from_kink_to_max_daily_usd": _json_float(max_daily_cost - kink_daily_cost, 4),
        "scenarios": scenarios,
    }


# ------------------------------------------------------------------------------------------------ optimizer internals
def _max_achievable_weighted_metric(
    values: Sequence[float],
    upper_bounds: Sequence[float],
    usdc_indices: Sequence[int],
    min_usdc_frac: float,
) -> Optional[float]:
    """Closed-form maximum of sum(w_i * values_i) subject to budget, USDC floor, and upper bounds."""
    n = len(values)
    if n == 0:
        return None
    if min_usdc_frac > 1.0 + 1e-12:
        return None
    usdc_cap = sum(upper_bounds[i] for i in usdc_indices)
    if min_usdc_frac > usdc_cap + 1e-12:
        return None
    if sum(upper_bounds) < 1.0 - 1e-12:
        return None

    weights = [0.0] * n
    rem_usdc = min_usdc_frac
    for i in sorted(usdc_indices, key=lambda idx: values[idx], reverse=True):
        take = min(upper_bounds[i], rem_usdc)
        weights[i] += take
        rem_usdc -= take
        if rem_usdc <= 1e-15:
            break

    remaining = max(0.0, 1.0 - sum(weights))
    for i in sorted(range(n), key=lambda idx: values[idx], reverse=True):
        headroom = max(0.0, upper_bounds[i] - weights[i])
        if headroom <= 0.0:
            continue
        take = min(headroom, remaining)
        weights[i] += take
        remaining -= take
        if remaining <= 1e-15:
            break

    if remaining > 1e-9:
        return None
    return float(sum(weights[i] * values[i] for i in range(n)))


def _resolve_initial_weights(
    asset_list: Sequence[CollateralAsset],
    usdc_indices: Sequence[int],
    current_weights: Optional[Mapping[str, float]],
) -> Tuple[Optional[np.ndarray], bool]:
    """Return (w0_vector, has_existing_portfolio).

    - If `current_weights` is provided: validate symbols, non-negativity, and sum == 1.
    - If `current_weights` is None and a liquid USDC asset exists: default starting state
      is 100% idle liquid USDC (the first liquid USDC asset).
    - If `current_weights` is None and no liquid USDC asset exists: treat as fresh external
      cash deployment (`has_existing_portfolio=False`) so all allocations pay `rebalance_cost_bp`.
    """
    n = len(asset_list)
    if current_weights is not None:
        sym_to_idx = {a.symbol: idx for idx, a in enumerate(asset_list)}
        w0 = np.zeros(n, dtype=np.float64)
        for sym, val in current_weights.items():
            if sym not in sym_to_idx:
                raise ValueError(f"current_weights contains unknown asset symbol {sym!r}")
            w0[sym_to_idx[sym]] = _require_range(f"current_weights[{sym!r}]", val, low=0.0, high=1.0)
        total = float(np.sum(w0))
        if abs(total - 1.0) > 1e-5:
            raise ValueError(f"current_weights must sum to 1.0 (within 1e-5), got {total:.8f}")
        w0 /= total
        return w0, True

    if usdc_indices:
        w0 = np.zeros(n, dtype=np.float64)
        w0[usdc_indices[0]] = 1.0
        return w0, True

    return None, False


def _build_infeasible_result(
    *,
    asset_list: Sequence[CollateralAsset],
    usdc_indices: Sequence[int],
    upper_bounds: Sequence[float],
    normal_haircuts: Sequence[float],
    stressed_haircuts: Sequence[float],
    inputs_dict: Dict[str, Any],
    venue: Optional[str],
    total_treasury_usd: float,
    required_initial_margin_usd: float,
    required_maint_margin_usd: float,
    initial_margin_buffer: float,
    maint_margin_stress_buffer: float,
    min_variation_margin_usdc_usd: float,
    effective_min_usdc_frac: float,
    extra_reasons: Sequence[str],
) -> Dict[str, Any]:
    im_target = required_initial_margin_usd * initial_margin_buffer
    mm_target = required_maint_margin_usd * maint_margin_stress_buffer

    max_h_norm = _max_achievable_weighted_metric(
        normal_haircuts, upper_bounds, usdc_indices, effective_min_usdc_frac
    )
    max_h_stress = _max_achievable_weighted_metric(
        stressed_haircuts, upper_bounds, usdc_indices, effective_min_usdc_frac
    )
    if max_h_norm is None and usdc_indices:
        max_h_norm = 1.0
    if max_h_stress is None and usdc_indices:
        max_h_stress = 1.0

    max_norm_coll = (total_treasury_usd * max_h_norm) if max_h_norm is not None else 0.0
    max_stress_coll = (total_treasury_usd * max_h_stress) if max_h_stress is not None else 0.0

    shortfall_im = max(0.0, im_target - max_norm_coll)
    shortfall_mm = max(0.0, mm_target - max_stress_coll)
    shortfall_vm = max(0.0, min_variation_margin_usdc_usd - total_treasury_usd)
    min_add_equity = max(shortfall_im, shortfall_mm, shortfall_vm)

    max_supported_im = max_norm_coll / initial_margin_buffer if initial_margin_buffer > 0.0 else 0.0
    max_supported_mm = (
        max_stress_coll / maint_margin_stress_buffer if maint_margin_stress_buffer > 0.0 else 0.0
    )

    reasons: List[str] = list(extra_reasons)
    if effective_min_usdc_frac > 0.0 and not usdc_indices:
        reasons.append(
            "No zero-haircut liquid USDC asset is eligible in the asset universe to satisfy the liquid USDC floor."
        )
    if min_variation_margin_usdc_usd > total_treasury_usd + 1e-9:
        reasons.append(
            f"Required instant USDC variation-margin buffer (${min_variation_margin_usdc_usd:,.2f}) "
            f"exceeds total treasury equity (${total_treasury_usd:,.2f})."
        )
    if sum(upper_bounds) < 1.0 - 1e-9:
        reasons.append(
            f"Sum of asset allocation caps ({sum(upper_bounds):.4f}) is below 1.0000; "
            f"100% treasury budget cannot be allocated."
        )
    if shortfall_im > 1e-6:
        reasons.append(
            f"Normal initial-margin requirement ({initial_margin_buffer:.2f}x IM = ${im_target:,.2f}) "
            f"exceeds maximum achievable effective collateral (${max_norm_coll:,.2f}) by ${shortfall_im:,.2f}."
        )
    if shortfall_mm > 1e-6:
        reasons.append(
            f"Stressed crash maintenance-margin requirement ({maint_margin_stress_buffer:.2f}x MM = "
            f"${mm_target:,.2f}) exceeds maximum achievable stressed collateral (${max_stress_coll:,.2f}) "
            f"by ${shortfall_mm:,.2f}."
        )
    if not reasons:
        reasons.append(
            "Joint normal initial-margin, stressed maintenance-margin, liquid USDC floor, and issuer cap "
            "constraints have no simultaneous feasible allocation."
        )

    recommendations: List[str] = []
    if min_add_equity > 0.0:
        recommendations.append(
            f"Add at least ${min_add_equity:,.2f} of zero-haircut liquid USDC equity before deploying "
            f"any yield-bearing collateral."
        )
    if required_initial_margin_usd > max_supported_im + 1e-6:
        recommendations.append(
            f"Reduce gross leverage so required initial margin is <= ${max_supported_im:,.2f} "
            f"(cut IM by at least ${required_initial_margin_usd - max_supported_im:,.2f})."
        )
    if required_maint_margin_usd > max_supported_mm + 1e-6:
        recommendations.append(
            f"Reduce gross leverage so required maintenance margin is <= ${max_supported_mm:,.2f} "
            f"(cut MM by at least ${required_maint_margin_usd - max_supported_mm:,.2f})."
        )
    if effective_min_usdc_frac > 0.0 and not usdc_indices:
        recommendations.append(
            "Include zero-haircut liquid USDC in the eligible collateral universe."
        )
    if not recommendations:
        recommendations.append(
            "Reduce portfolio leverage or inject liquid USDC equity to restore a feasible safety buffer."
        )

    baseline_usdc_apr = asset_list[usdc_indices[0]].net_carry_apr if usdc_indices else 0.0
    return {
        "execution_mode": EXECUTION_MODE_DRY_RUN,
        "feasible": False,
        "status": "INFEASIBLE",
        "solver": "scipy.optimize.linprog(highs)",
        "venue": venue,
        "inputs": inputs_dict,
        "allocations": [],
        "allocation_usd": {a.symbol: 0.0 for a in asset_list},
        "allocation_pct": {a.symbol: 0.0 for a in asset_list},
        "allocation_weights": {a.symbol: 0.0 for a in asset_list},
        "gross_annual_yield_apr": 0.0,
        "gross_annual_yield_pct": 0.0,
        "gross_annual_yield_usd": 0.0,
        "hedge_cost_apr": 0.0,
        "hedge_cost_usd": 0.0,
        "rebalance_turnover_frac": 0.0,
        "rebalance_cost_apr": 0.0,
        "rebalance_cost_usd": 0.0,
        "net_annual_yield_apr": 0.0,
        "net_annual_yield_pct": 0.0,
        "net_annual_yield_usd": 0.0,
        "baseline_usdc_yield_apr": _json_float(baseline_usdc_apr, 6),
        "baseline_usdc_yield_usd": _json_float(total_treasury_usd * baseline_usdc_apr, 2),
        "incremental_annual_yield_apr": 0.0,
        "incremental_annual_yield_pct": 0.0,
        "incremental_annual_yield_usd": 0.0,
        "weighted_collateral_haircut": 0.0,
        "weighted_stressed_haircut": 0.0,
        "effective_collateral_usd": 0.0,
        "stressed_effective_collateral_usd": 0.0,
        "liquid_usdc_usd": 0.0,
        "liquid_usdc_frac": 0.0,
        "liquid_usdc_pct": 0.0,
        "normal_initial_margin_coverage_ratio": None,
        "stressed_margin_coverage_ratio": None,
        "total_perp_hedge_short_usd": 0.0,
        "constraints_satisfied": False,
        "constraint_checks": {
            "budget_sum_to_one": False,
            "non_negative_weights": True,
            "liquid_usdc_floor": False,
            "single_issuer_caps": True,
            "normal_initial_margin": False,
            "stressed_maint_margin": False,
        },
        "infeasibility_reasons": reasons,
        "shortfall_initial_margin_usd": _json_float(shortfall_im, 2),
        "shortfall_stressed_maint_margin_usd": _json_float(shortfall_mm, 2),
        "min_additional_equity_usd": _json_float(min_add_equity, 2),
        "max_supported_initial_margin_usd": _json_float(max_supported_im, 2),
        "max_supported_maint_margin_usd": _json_float(max_supported_mm, 2),
        "recommendations": recommendations,
    }


# ------------------------------------------------------------------------------------------------ public optimizer
def optimize_collateral_mix(
    total_treasury_usd: float,
    required_initial_margin_usd: float,
    required_maint_margin_usd: float,
    assets: Optional[Sequence[CollateralAsset]] = None,
    min_liquid_usdc_frac: float = 0.25,
    max_single_yield_asset_frac: float = 0.40,
    stress_drop_pct: float = 0.35,
    rebalance_cost_bp: float = 5.0,
    *,
    yield_stable_depeg_pct: float = 0.03,
    initial_margin_buffer: float = 1.10,
    maint_margin_stress_buffer: float = 1.25,
    min_variation_margin_usdc_usd: float = 0.0,
    current_weights: Optional[Mapping[str, float]] = None,
    venue: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministic constrained LP maximizing net annualized cross-margin collateral yield.

    Solves (`scipy.optimize.linprog`, method `"highs"`):
        maximize   sum_i (gross_yield_i - hedge_cost_i) * w_i - rebalance_cost * turnover(w, w0)
        subject to sum_i w_i == 1.0, w_i >= 0
                   sum_{i in USDC} w_i >= max(min_liquid_usdc_frac, min_variation_margin_usdc_usd / T)
                   w_i <= min(max_single_yield_asset_frac, asset_i.max_allocation_frac) for non-USDC
                   T * sum_i h_i * w_i >= initial_margin_buffer * required_initial_margin_usd
                   T * sum_i h_i_stress(stress_drop_pct, yield_stable_depeg_pct) * w_i
                       >= maint_margin_stress_buffer * required_maint_margin_usd

    Fails closed honestly (`feasible=False`, zero constraint violations) whenever margin
    demand cannot be satisfied safely, recommending exact USDC equity injection or leverage cuts.
    """
    treasury = _require_range("total_treasury_usd", total_treasury_usd, low=0.0, low_inclusive=False)
    req_im = _require_range("required_initial_margin_usd", required_initial_margin_usd, low=0.0)
    req_mm = _require_range("required_maint_margin_usd", required_maint_margin_usd, low=0.0)
    min_usdc = _require_range("min_liquid_usdc_frac", min_liquid_usdc_frac, low=0.0, high=1.0)
    max_single = _require_range(
        "max_single_yield_asset_frac",
        max_single_yield_asset_frac,
        low=0.0,
        high=1.0,
        low_inclusive=False,
        high_inclusive=True,
    )
    drop_pct = _require_range(
        "stress_drop_pct", stress_drop_pct, low=0.0, high=1.0, low_inclusive=True, high_inclusive=False
    )
    reb_bp = _require_range("rebalance_cost_bp", rebalance_cost_bp, low=0.0)
    ys_depeg = _require_range(
        "yield_stable_depeg_pct",
        yield_stable_depeg_pct,
        low=0.0,
        high=1.0,
        low_inclusive=True,
        high_inclusive=False,
    )
    im_buf = _require_range(
        "initial_margin_buffer", initial_margin_buffer, low=0.0, low_inclusive=False
    )
    mm_buf = _require_range(
        "maint_margin_stress_buffer", maint_margin_stress_buffer, low=0.0, low_inclusive=False
    )
    vm_usdc = _require_range("min_variation_margin_usdc_usd", min_variation_margin_usdc_usd, low=0.0)

    raw_assets = DEFAULT_COLLATERAL_ASSETS if assets is None else tuple(assets)
    if not raw_assets:
        raise ValueError("assets must contain at least one CollateralAsset")
    for a in raw_assets:
        if not isinstance(a, CollateralAsset):
            raise ValueError(f"Every asset must be a CollateralAsset, got {type(a).__name__}")

    seen_syms = set()
    for a in raw_assets:
        if a.symbol in seen_syms:
            raise ValueError(f"Duplicate collateral asset symbol: {a.symbol!r}")
        seen_syms.add(a.symbol)

    if venue is not None:
        if not isinstance(venue, str) or not venue.strip():
            raise ValueError(f"venue must be None or a non-empty string, got {venue!r}")
        venue_clean = venue.strip()
        asset_list = tuple(a for a in raw_assets if venue_clean in a.eligible_venues)
    else:
        venue_clean = None
        asset_list = raw_assets

    effective_min_usdc = max(min_usdc, vm_usdc / treasury)
    im_target_usd = req_im * im_buf
    mm_stress_target_usd = req_mm * mm_buf

    inputs_dict: Dict[str, Any] = {
        "total_treasury_usd": _json_float(treasury, 2),
        "required_initial_margin_usd": _json_float(req_im, 2),
        "required_maint_margin_usd": _json_float(req_mm, 2),
        "initial_margin_target_usd": _json_float(im_target_usd, 2),
        "maint_margin_stress_target_usd": _json_float(mm_stress_target_usd, 2),
        "min_liquid_usdc_frac": _json_float(min_usdc, 6),
        "min_variation_margin_usdc_usd": _json_float(vm_usdc, 2),
        "effective_min_usdc_frac": _json_float(effective_min_usdc, 6),
        "max_single_yield_asset_frac": _json_float(max_single, 6),
        "stress_drop_pct": _json_float(drop_pct, 6),
        "yield_stable_depeg_pct": _json_float(ys_depeg, 6),
        "rebalance_cost_bp": _json_float(reb_bp, 4),
        "initial_margin_buffer": _json_float(im_buf, 6),
        "maint_margin_stress_buffer": _json_float(mm_buf, 6),
    }

    if not asset_list:
        return _build_infeasible_result(
            asset_list=(),
            usdc_indices=(),
            upper_bounds=(),
            normal_haircuts=(),
            stressed_haircuts=(),
            inputs_dict=inputs_dict,
            venue=venue_clean,
            total_treasury_usd=treasury,
            required_initial_margin_usd=req_im,
            required_maint_margin_usd=req_mm,
            initial_margin_buffer=im_buf,
            maint_margin_stress_buffer=mm_buf,
            min_variation_margin_usdc_usd=vm_usdc,
            effective_min_usdc_frac=effective_min_usdc,
            extra_reasons=[f"No eligible collateral assets found for venue {venue_clean!r}."],
        )

    n = len(asset_list)
    usdc_indices = [i for i, a in enumerate(asset_list) if a.is_liquid_usdc]
    normal_haircuts = [float(a.haircut_factor) for a in asset_list]
    stressed_haircuts = [
        compute_effective_stress_haircut(a, stress_drop_pct=drop_pct, yield_stable_depeg_pct=ys_depeg)
        for a in asset_list
    ]
    net_carries = [a.net_carry_apr for a in asset_list]
    upper_bounds = [
        float(a.max_allocation_frac) if a.is_liquid_usdc else min(max_single, float(a.max_allocation_frac))
        for a in asset_list
    ]

    w0_vec, has_existing = _resolve_initial_weights(asset_list, usdc_indices, current_weights)

    # Structural pre-checks that immediately guarantee infeasibility
    if (effective_min_usdc > 1.0 + 1e-12) or (effective_min_usdc > 0.0 and not usdc_indices):
        return _build_infeasible_result(
            asset_list=asset_list,
            usdc_indices=usdc_indices,
            upper_bounds=upper_bounds,
            normal_haircuts=normal_haircuts,
            stressed_haircuts=stressed_haircuts,
            inputs_dict=inputs_dict,
            venue=venue_clean,
            total_treasury_usd=treasury,
            required_initial_margin_usd=req_im,
            required_maint_margin_usd=req_mm,
            initial_margin_buffer=im_buf,
            maint_margin_stress_buffer=mm_buf,
            min_variation_margin_usdc_usd=vm_usdc,
            effective_min_usdc_frac=effective_min_usdc,
            extra_reasons=[],
        )

    c_reb = reb_bp * _BP_SCALE
    use_l1_turnover = (c_reb > 0.0) and has_existing and (w0_vec is not None)

    num_vars = 3 * n if use_l1_turnover else n
    c = np.zeros(num_vars, dtype=np.float64)
    for i in range(n):
        if not has_existing and c_reb > 0.0:
            c[i] = -(net_carries[i] - c_reb)
        else:
            c[i] = -net_carries[i]
    if use_l1_turnover:
        c[n : 2 * n] = 0.5 * c_reb
        c[2 * n : 3 * n] = 0.5 * c_reb

    # Inequality constraints A_ub @ x <= b_ub
    ub_rows: List[np.ndarray] = []
    ub_rhs: List[float] = []

    # 1. Minimum zero-haircut liquid USDC floor: -sum_{i in USDC} w_i <= -effective_min_usdc
    if effective_min_usdc > 0.0:
        row_usdc = np.zeros(num_vars, dtype=np.float64)
        for idx in usdc_indices:
            row_usdc[idx] = -1.0
        ub_rows.append(row_usdc)
        ub_rhs.append(-effective_min_usdc)

    # 2. Normal effective haircutted collateral >= initial_margin_buffer * required_initial_margin_usd
    row_im = np.zeros(num_vars, dtype=np.float64)
    for i in range(n):
        row_im[i] = -normal_haircuts[i]
    ub_rows.append(row_im)
    ub_rhs.append(-(im_target_usd / treasury))

    # 3. Stressed crash effective collateral >= maint_margin_stress_buffer * required_maint_margin_usd
    row_mm = np.zeros(num_vars, dtype=np.float64)
    for i in range(n):
        row_mm[i] = -stressed_haircuts[i]
    ub_rows.append(row_mm)
    ub_rhs.append(-(mm_stress_target_usd / treasury))

    A_ub = np.vstack(ub_rows)
    b_ub = np.array(ub_rhs, dtype=np.float64)

    # Equality constraints A_eq @ x == b_eq
    eq_rows: List[np.ndarray] = []
    eq_rhs: List[float] = []

    # 1. Exact budget: sum_i w_i == 1.0
    row_budget = np.zeros(num_vars, dtype=np.float64)
    row_budget[:n] = 1.0
    eq_rows.append(row_budget)
    eq_rhs.append(1.0)

    # 2. Exact L1 turnover split: w_i - t_i^+ + t_i^- == w0_i
    if use_l1_turnover and w0_vec is not None:
        for i in range(n):
            row_t = np.zeros(num_vars, dtype=np.float64)
            row_t[i] = 1.0
            row_t[n + i] = -1.0
            row_t[2 * n + i] = 1.0
            eq_rows.append(row_t)
            eq_rhs.append(float(w0_vec[i]))

    A_eq = np.vstack(eq_rows)
    b_eq = np.array(eq_rhs, dtype=np.float64)

    bounds: List[Tuple[float, Optional[float]]] = [(0.0, upper_bounds[i]) for i in range(n)]
    if use_l1_turnover:
        bounds.extend([(0.0, 1.0)] * (2 * n))

    res = linprog(
        c=c,
        A_ub=A_ub,
        b_ub=b_ub,
        A_eq=A_eq,
        b_eq=b_eq,
        bounds=bounds,
        method="highs",
        options={
            "primal_feasibility_tolerance": 1e-9,
            "dual_feasibility_tolerance": 1e-9,
        },
    )

    if not res.success or res.status != 0 or res.x is None or not bool(np.all(np.isfinite(res.x))):
        return _build_infeasible_result(
            asset_list=asset_list,
            usdc_indices=usdc_indices,
            upper_bounds=upper_bounds,
            normal_haircuts=normal_haircuts,
            stressed_haircuts=stressed_haircuts,
            inputs_dict=inputs_dict,
            venue=venue_clean,
            total_treasury_usd=treasury,
            required_initial_margin_usd=req_im,
            required_maint_margin_usd=req_mm,
            initial_margin_buffer=im_buf,
            maint_margin_stress_buffer=mm_buf,
            min_variation_margin_usdc_usd=vm_usdc,
            effective_min_usdc_frac=effective_min_usdc,
            extra_reasons=[],
        )

    # Clean tiny HiGHS floating-point dust around 0 without perturbing feasible bounds.
    raw_w = np.array(res.x[:n], dtype=np.float64)
    w = np.where(np.abs(raw_w) < 1e-12, 0.0, raw_w)
    if np.any(w < -1e-9):
        return _build_infeasible_result(
            asset_list=asset_list,
            usdc_indices=usdc_indices,
            upper_bounds=upper_bounds,
            normal_haircuts=normal_haircuts,
            stressed_haircuts=stressed_haircuts,
            inputs_dict=inputs_dict,
            venue=venue_clean,
            total_treasury_usd=treasury,
            required_initial_margin_usd=req_im,
            required_maint_margin_usd=req_mm,
            initial_margin_buffer=im_buf,
            maint_margin_stress_buffer=mm_buf,
            min_variation_margin_usdc_usd=vm_usdc,
            effective_min_usdc_frac=effective_min_usdc,
            extra_reasons=["Solver returned negative weight beyond numerical tolerance."],
        )
    w = np.maximum(0.0, w)
    w_sum = float(np.sum(w))
    if w_sum > 0.0 and abs(w_sum - 1.0) <= 1e-9:
        w = w / w_sum

    # Independent post-solve constraint verification (fail closed if any check fails)
    weighted_h = float(sum(w[i] * normal_haircuts[i] for i in range(n)))
    weighted_h_stress = float(sum(w[i] * stressed_haircuts[i] for i in range(n)))
    eff_coll_usd = treasury * weighted_h
    stress_coll_usd = treasury * weighted_h_stress
    liquid_usdc_frac = float(sum(w[i] for i in usdc_indices))
    liquid_usdc_usd = treasury * liquid_usdc_frac

    checks = {
        "budget_sum_to_one": abs(float(np.sum(w)) - 1.0) <= _AUDIT_TOL,
        "non_negative_weights": bool(np.all(w >= -_AUDIT_TOL)),
        "liquid_usdc_floor": liquid_usdc_frac + _AUDIT_TOL >= effective_min_usdc,
        "single_issuer_caps": all(w[i] <= upper_bounds[i] + _AUDIT_TOL for i in range(n)),
        "normal_initial_margin": eff_coll_usd + (_AUDIT_TOL * treasury) >= im_target_usd,
        "stressed_maint_margin": stress_coll_usd + (_AUDIT_TOL * treasury) >= mm_stress_target_usd,
    }
    if not all(checks.values()):
        failed = [k for k, ok in checks.items() if not ok]
        return _build_infeasible_result(
            asset_list=asset_list,
            usdc_indices=usdc_indices,
            upper_bounds=upper_bounds,
            normal_haircuts=normal_haircuts,
            stressed_haircuts=stressed_haircuts,
            inputs_dict=inputs_dict,
            venue=venue_clean,
            total_treasury_usd=treasury,
            required_initial_margin_usd=req_im,
            required_maint_margin_usd=req_mm,
            initial_margin_buffer=im_buf,
            maint_margin_stress_buffer=mm_buf,
            min_variation_margin_usdc_usd=vm_usdc,
            effective_min_usdc_frac=effective_min_usdc,
            extra_reasons=[f"Post-solve constraint audit failed: {', '.join(failed)}."],
        )

    # Exact yield & turnover accounting
    gross_apr = float(sum(w[i] * asset_list[i].gross_yield_apr for i in range(n)))
    hedge_apr = float(sum(w[i] * asset_list[i].hedge_cost_apr for i in range(n)))
    if has_existing and w0_vec is not None:
        turnover_frac = float(0.5 * np.sum(np.abs(w - w0_vec)))
    else:
        turnover_frac = float(np.sum(w))
    rebalance_apr = c_reb * turnover_frac
    net_apr = gross_apr - hedge_apr - rebalance_apr

    baseline_usdc_apr = asset_list[usdc_indices[0]].net_carry_apr if usdc_indices else 0.0
    incremental_apr = net_apr - baseline_usdc_apr

    normal_cov = (eff_coll_usd / req_im) if req_im > 0.0 else None
    stress_cov = (stress_coll_usd / req_mm) if req_mm > 0.0 else None

    allocations: List[Dict[str, Any]] = []
    allocation_usd: Dict[str, float] = {}
    allocation_pct: Dict[str, float] = {}
    allocation_weights: Dict[str, float] = {}
    total_perp_hedge_short_usd = 0.0

    for i, a in enumerate(asset_list):
        wi = float(w[i])
        usd_i = treasury * wi
        pct_i = wi * 100.0
        eff_i = usd_i * normal_haircuts[i]
        stress_i = usd_i * stressed_haircuts[i]
        hedge_short_i = usd_i if a.delta_hedged else 0.0
        total_perp_hedge_short_usd += hedge_short_i

        allocation_usd[a.symbol] = float(_json_float(usd_i, 2) or 0.0)
        allocation_pct[a.symbol] = float(_json_float(pct_i, 4) or 0.0)
        allocation_weights[a.symbol] = float(_json_float(wi, 8) or 0.0)

        allocations.append(
            {
                "symbol": a.symbol,
                "name": a.name,
                "asset_class": a.asset_class,
                "weight_frac": _json_float(wi, 8),
                "allocation_pct": _json_float(pct_i, 4),
                "allocation_usd": _json_float(usd_i, 2),
                "haircut_factor": _json_float(normal_haircuts[i], 6),
                "stressed_haircut_factor": _json_float(stressed_haircuts[i], 6),
                "effective_collateral_usd": _json_float(eff_i, 2),
                "stressed_collateral_usd": _json_float(stress_i, 2),
                "gross_yield_apr": _json_float(a.gross_yield_apr, 6),
                "hedge_cost_apr": _json_float(a.hedge_cost_apr, 6),
                "net_carry_apr": _json_float(a.net_carry_apr, 6),
                "annual_gross_yield_usd": _json_float(usd_i * a.gross_yield_apr, 2),
                "annual_hedge_cost_usd": _json_float(usd_i * a.hedge_cost_apr, 2),
                "annual_net_carry_usd": _json_float(usd_i * a.net_carry_apr, 2),
                "delta_hedged": a.delta_hedged,
                "perp_hedge_short_notional_usd": _json_float(hedge_short_i, 2),
                "is_liquid_usdc": a.is_liquid_usdc,
                "is_yield_stablecoin": a.is_yield_stablecoin,
                "max_effective_weight_frac": _json_float(upper_bounds[i], 6),
                "redemption_settlement_hours": _json_float(a.redemption_settlement_hours, 4),
            }
        )

    max_h_norm = _max_achievable_weighted_metric(
        normal_haircuts, upper_bounds, usdc_indices, effective_min_usdc
    )
    max_h_stress = _max_achievable_weighted_metric(
        stressed_haircuts, upper_bounds, usdc_indices, effective_min_usdc
    )
    max_supported_im = (treasury * (max_h_norm or 0.0)) / im_buf
    max_supported_mm = (treasury * (max_h_stress or 0.0)) / mm_buf

    recommendations: List[str] = []
    if total_perp_hedge_short_usd > 0.0:
        recommendations.append(
            f"Pair delta-hedged crypto collateral with ${total_perp_hedge_short_usd:,.2f} matching "
            f"1x short perpetual hedges before posting."
        )
    if incremental_apr <= 1e-12:
        recommendations.append(
            "Remain in 100% liquid USDC; available net collateral yield does not exceed rebalance "
            "friction or margin-safety constraints."
        )
    else:
        recommendations.append(
            f"Dry-run optimal mix adds +${treasury * incremental_apr:,.2f}/yr "
            f"(+{incremental_apr * 100.0:.2f}% APR) over 100% idle USDC while preserving "
            f"${liquid_usdc_usd:,.2f} instant liquid USDC and crash-stressed coverage."
        )

    return {
        "execution_mode": EXECUTION_MODE_DRY_RUN,
        "feasible": True,
        "status": "OPTIMAL",
        "solver": "scipy.optimize.linprog(highs)",
        "venue": venue_clean,
        "inputs": inputs_dict,
        "allocations": allocations,
        "allocation_usd": allocation_usd,
        "allocation_pct": allocation_pct,
        "allocation_weights": allocation_weights,
        "gross_annual_yield_apr": _json_float(gross_apr, 6),
        "gross_annual_yield_pct": _json_float(gross_apr * 100.0, 4),
        "gross_annual_yield_usd": _json_float(treasury * gross_apr, 2),
        "hedge_cost_apr": _json_float(hedge_apr, 6),
        "hedge_cost_usd": _json_float(treasury * hedge_apr, 2),
        "rebalance_turnover_frac": _json_float(turnover_frac, 6),
        "rebalance_cost_apr": _json_float(rebalance_apr, 6),
        "rebalance_cost_usd": _json_float(treasury * rebalance_apr, 2),
        "net_annual_yield_apr": _json_float(net_apr, 6),
        "net_annual_yield_pct": _json_float(net_apr * 100.0, 4),
        "net_annual_yield_usd": _json_float(treasury * net_apr, 2),
        "baseline_usdc_yield_apr": _json_float(baseline_usdc_apr, 6),
        "baseline_usdc_yield_usd": _json_float(treasury * baseline_usdc_apr, 2),
        "incremental_annual_yield_apr": _json_float(incremental_apr, 6),
        "incremental_annual_yield_pct": _json_float(incremental_apr * 100.0, 4),
        "incremental_annual_yield_usd": _json_float(treasury * incremental_apr, 2),
        "weighted_collateral_haircut": _json_float(weighted_h, 6),
        "weighted_stressed_haircut": _json_float(weighted_h_stress, 6),
        "effective_collateral_usd": _json_float(eff_coll_usd, 2),
        "stressed_effective_collateral_usd": _json_float(stress_coll_usd, 2),
        "liquid_usdc_usd": _json_float(liquid_usdc_usd, 2),
        "liquid_usdc_frac": _json_float(liquid_usdc_frac, 6),
        "liquid_usdc_pct": _json_float(liquid_usdc_frac * 100.0, 4),
        "normal_initial_margin_coverage_ratio": _json_float(normal_cov, 6),
        "stressed_margin_coverage_ratio": _json_float(stress_cov, 6),
        "total_perp_hedge_short_usd": _json_float(total_perp_hedge_short_usd, 2),
        "constraints_satisfied": True,
        "constraint_checks": checks,
        "infeasibility_reasons": [],
        "shortfall_initial_margin_usd": 0.0,
        "shortfall_stressed_maint_margin_usd": 0.0,
        "min_additional_equity_usd": 0.0,
        "max_supported_initial_margin_usd": _json_float(max_supported_im, 2),
        "max_supported_maint_margin_usd": _json_float(max_supported_mm, 2),
        "recommendations": recommendations,
    }


def optimize_multi_venue_treasury(
    venue_accounts: Mapping[str, Mapping[str, float]],
    *,
    assets: Optional[Sequence[CollateralAsset]] = None,
    min_liquid_usdc_frac: float = 0.25,
    max_single_yield_asset_frac: float = 0.40,
    stress_drop_pct: float = 0.35,
    rebalance_cost_bp: float = 5.0,
    yield_stable_depeg_pct: float = 0.03,
) -> Dict[str, Any]:
    """Run independent venue-filtered collateral optimization across multi-venue accounts.

    Each entry in `venue_accounts` maps venue name -> dict with keys:
      `total_treasury_usd`, `required_initial_margin_usd`, `required_maint_margin_usd`
      (and optional `min_variation_margin_usdc_usd`).
    """
    if not venue_accounts:
        raise ValueError("venue_accounts must be a non-empty mapping")

    venue_plans: Dict[str, Dict[str, Any]] = {}
    total_treasury = 0.0
    total_net_yield_usd = 0.0
    total_inc_yield_usd = 0.0
    total_eff_coll_usd = 0.0
    total_stress_coll_usd = 0.0
    total_req_mm = 0.0
    total_liquid_usdc_usd = 0.0
    all_feasible = True

    for venue_name, acct in venue_accounts.items():
        plan = optimize_collateral_mix(
            total_treasury_usd=acct["total_treasury_usd"],
            required_initial_margin_usd=acct["required_initial_margin_usd"],
            required_maint_margin_usd=acct["required_maint_margin_usd"],
            assets=assets,
            min_liquid_usdc_frac=min_liquid_usdc_frac,
            max_single_yield_asset_frac=max_single_yield_asset_frac,
            stress_drop_pct=stress_drop_pct,
            rebalance_cost_bp=rebalance_cost_bp,
            yield_stable_depeg_pct=yield_stable_depeg_pct,
            min_variation_margin_usdc_usd=acct.get("min_variation_margin_usdc_usd", 0.0),
            venue=venue_name,
        )
        venue_plans[venue_name] = plan
        t_v = float(acct["total_treasury_usd"])
        total_treasury += t_v
        total_req_mm += float(acct["required_maint_margin_usd"])
        if not plan["feasible"]:
            all_feasible = False
        else:
            total_net_yield_usd += float(plan["net_annual_yield_usd"])
            total_inc_yield_usd += float(plan["incremental_annual_yield_usd"])
            total_eff_coll_usd += float(plan["effective_collateral_usd"])
            total_stress_coll_usd += float(plan["stressed_effective_collateral_usd"])
            total_liquid_usdc_usd += float(plan["liquid_usdc_usd"])

    agg_stress_cov = (
        (total_stress_coll_usd / total_req_mm) if (all_feasible and total_req_mm > 0.0) else None
    )
    return {
        "execution_mode": EXECUTION_MODE_DRY_RUN,
        "all_venues_feasible": all_feasible,
        "total_treasury_usd": _json_float(total_treasury, 2),
        "total_net_annual_yield_usd": _json_float(total_net_yield_usd, 2),
        "total_incremental_annual_yield_usd": _json_float(total_inc_yield_usd, 2),
        "blended_net_annual_yield_apr": _json_float(
            (total_net_yield_usd / total_treasury) if total_treasury > 0.0 else 0.0, 6
        ),
        "total_effective_collateral_usd": _json_float(total_eff_coll_usd, 2),
        "total_stressed_collateral_usd": _json_float(total_stress_coll_usd, 2),
        "total_liquid_usdc_usd": _json_float(total_liquid_usdc_usd, 2),
        "aggregate_stressed_margin_coverage_ratio": _json_float(agg_stress_cov, 6),
        "venue_plans": venue_plans,
    }


# ================================================================================================
# Wave 41-E (pure Lane A): R1 USD rate map -> idle-margin yield vs borrowing cost
# ================================================================================================
# Exact arithmetic WITHOUT importing `decimal`: this module's import allow-list is pinned by an existing AST audit
# (`tests/test_margin_yield_optimizer.py`), so the R1 optimizer uses scaled-integer fixed point (1e-9 resolution,
# Python ints, ROUND_HALF_UP on magnitude). Inputs are exact decimal strings / ints (floats are refused), outputs are
# exact decimal strings, and no float is ever produced on this path. Reading `state/usd_rate_map.json` is NOT done
# here (this module performs zero disk I/O); the caller passes the already integrity-verified R1 snapshot dict, e.g.
# from `apex.desk.intafaced_adapter.load_r1_usd_rate_map()`.
MARGIN_YIELD_R1_SCHEMA = "apex.margin_yield_r1.v1"
R1_USD_RATE_MAP_SCHEMA = "apex.usd_rate_map.v1"
LIQUIDITY_FLOOR_MIN_FRAC = "0.20"  # instant-exit reserve can never be configured below 20 % of idle margin
DEFAULT_R1_ELIGIBLE_CATEGORIES: Tuple[str, ...] = ("DEFI_LENDING", "YIELD_STABLE")
#: Conservative stress-haircut placeholders (fraction of principal lost on a depeg), NOT measured venue data.
DEFAULT_DEPEG_HAIRCUT_FRAC_BY_INSTRUMENT: Dict[str, str] = {
    "USDC": "0.0050",
    "USDT": "0.0100",
    "USDE": "0.0300",
    "SUSDE": "0.0300",
}

R1_STATUS_OK = "OK"
R1_STATUS_NO_RATE_MAP = "NO_R1_RATE_MAP"
R1_STATUS_INVALID_RATE_MAP = "INVALID_R1_RATE_MAP"
R1_STATUS_NO_ELIGIBLE_YIELD = "NO_ELIGIBLE_YIELD"
R1_STATUS_NO_BORROW_RATE = "NO_BORROW_RATE_FOR_HURDLE"

_FX_DIGITS = 9
_FX_ONE = 10 ** _FX_DIGITS
_FX_MAX_ABS = 10 ** (_FX_DIGITS + 18)  # |value| <= 1e18
_BPS_PER_UNIT = 10_000
_DIGITS = "0123456789"


def _fx_round_div(numer: int, denom: int) -> int:
    """Integer division rounding half away from zero (exact)."""
    if denom <= 0:
        raise ValueError("denominator must be positive")
    sign = -1 if numer < 0 else 1
    return sign * ((abs(numer) * 2 + denom) // (denom * 2))


def _fx_parse(value: Any, name: str) -> int:
    """Parse an exact decimal (str / int / Decimal-like) into a 1e-9 fixed-point int. Floats and bools are refused."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{name} must be an exact decimal string or int, got {value!r}")
    if isinstance(value, int):
        out = value * _FX_ONE
        if abs(out) > _FX_MAX_ABS:
            raise ValueError(f"{name} magnitude out of range")
        return out
    if isinstance(value, str) or type(value).__name__ == "Decimal":
        text = str(value).strip()
    else:
        raise ValueError(f"{name} must be an exact decimal string or int, got {type(value).__name__}")
    if not text:
        raise ValueError(f"{name} must not be empty")
    sign = 1
    if text[0] in "+-":
        sign = -1 if text[0] == "-" else 1
        text = text[1:]
    exp10 = 0
    low = text.lower()
    if "e" in low:
        mant, _, exp_text = low.partition("e")
        try:
            exp10 = int(exp_text)
        except ValueError:
            raise ValueError(f"{name} is not a finite exact decimal: {value!r}") from None
        text = mant
    whole, dot, frac = text.partition(".")
    if "." in frac or not (whole or frac) or any(ch not in _DIGITS for ch in whole + frac):
        raise ValueError(f"{name} is not a finite exact decimal: {value!r}")
    digits = int(whole + frac) if (whole + frac) else 0
    shift = exp10 - len(frac) + _FX_DIGITS
    if shift > 60 or shift < -400:
        raise ValueError(f"{name} exponent out of range")
    out = digits * (10 ** shift) if shift >= 0 else _fx_round_div(digits, 10 ** (-shift))
    out *= sign
    if abs(out) > _FX_MAX_ABS:
        raise ValueError(f"{name} magnitude out of range")
    return out


def _fx_str(value: int, places: int) -> str:
    """Exact decimal string with `places` fractional digits, ROUND_HALF_UP on magnitude (-0 normalised to 0)."""
    unit = 10 ** (_FX_DIGITS - places)
    mag = (abs(value) + unit // 2) // unit
    whole, frac = divmod(mag, 10 ** places)
    text = f"{whole}.{frac:0{places}d}" if places > 0 else str(whole)
    return ("-" + text) if (value < 0 and mag != 0) else text


def _fx_mul(a: int, b: int) -> int:
    return _fx_round_div(a * b, _FX_ONE)


def _fx_floor_cent(value: int) -> int:
    unit = _FX_ONE // 100
    return (value // unit) * unit


def _fx_ceil_cent(value: int) -> int:
    unit = _FX_ONE // 100
    return -((-value) // unit) * unit


def _fx_pct_to_bps(pct: int) -> int:
    return pct * 100  # percent -> basis points (1 % == 100 bp); both are 1e-9 fixed point


def _r1_optional_str(row: Mapping[str, Any], key: str) -> Optional[str]:
    if key not in row:
        return None
    raw = row[key]
    if raw is None:
        return None
    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
        return str(raw)
    return None


def _r1_ladder_rows(rate_map: Mapping[str, Any], key: str) -> List[Mapping[str, Any]]:
    rows = rate_map[key] if key in rate_map else None
    if not isinstance(rows, list):
        raise ValueError(f"R1 rate map ladder {key!r} must be a list")
    return [r for r in rows if isinstance(r, Mapping)]


def _r1_row_ts_ok(row: Mapping[str, Any], now_ms: Optional[int], max_age_ms: int) -> Optional[str]:
    """None when the row is fresh; otherwise the exclusion reason. Without a caller clock, age is not evaluated."""
    if now_ms is None:
        return None
    ts = row["ts_ms"] if "ts_ms" in row else None
    if isinstance(ts, bool) or not isinstance(ts, int) or ts < 0:
        return "INVALID_TS"
    if ts > now_ms:
        return "FUTURE_TIMESTAMP"
    if now_ms - ts > max_age_ms:
        return "STALE_QUOTE"
    return None


def _r1_empty_result(status: str, idle_fx: int, floor_fx: int, reserve_fx: int, notes: Sequence[str]) -> Dict[str, Any]:
    return {
        "schema": MARGIN_YIELD_R1_SCHEMA,
        "execution_mode": EXECUTION_MODE_DRY_RUN,
        "status": status,
        "idle_margin_usd": _fx_str(idle_fx, 2),
        "liquidity_floor_frac": _fx_str(floor_fx, 4),
        "instant_exit_reserve_usd": _fx_str(reserve_fx, 2),
        "deployable_usd": _fx_str(idle_fx - reserve_fx, 2),
        "allocated_usd": "0.00",
        "unallocated_instant_usd": _fx_str(idle_fx - reserve_fx, 2),
        "instant_liquid_usd": _fx_str(idle_fx, 2),
        "instant_liquid_frac": "1.0000" if idle_fx > 0 else "0.0000",
        "liquidity_floor_ok": True,
        "cheapest_borrow": None,
        "borrow_hurdle_bps": "0.0000",
        "allocations": [],
        "excluded": [],
        "blended_net_carry_bps_on_idle": "0.0000",
        "blended_net_carry_bps_on_deployed": "0.0000",
        "annual_net_carry_usd": "0.00",
        "notes": list(notes),
        "live_order_capable": False,
        "orders_submitted": 0,
    }


def optimize_idle_margin_yield_r1(
    *,
    idle_margin_usd: Any,
    usd_rate_map: Optional[Mapping[str, Any]],
    now_ms: Optional[int] = None,
    liquidity_floor_frac: Any = LIQUIDITY_FLOOR_MIN_FRAC,
    max_depeg_haircut_frac: Any = "0.025",
    depeg_haircut_frac_by_instrument: Optional[Mapping[str, Any]] = None,
    default_depeg_haircut_frac: Any = "0.020",
    depeg_amortization_years: Any = "1",
    outstanding_borrow_usd: Any = "0",
    desk_borrow_apr_pct: Any = None,
    min_edge_over_borrow_bps: Any = "0",
    max_single_venue_frac: Any = "0.50",
    eligible_categories: Sequence[str] = DEFAULT_R1_ELIGIBLE_CATEGORIES,
    max_row_age_ms: int = 3_600_000,
) -> Dict[str, Any]:
    """Allocate idle MM margin across R1 lend rows by exact net annualised bps carry (dry-run plan only).

    Model (all arithmetic exact fixed point, no floats):
      * Instant-exit floor: `reserve = ceil_cent(idle * floor)` stays instantly withdrawable; `floor >= 0.20` or ValueError.
      * Per row: `net_yield_bps = lend_apr_bps - (depeg_haircut_frac * 10000) / depeg_amortization_years`.
        A row whose haircut exceeds `max_depeg_haircut_frac` is gated out (`DEPEG_HAIRCUT_GATE`).
      * Borrow hurdle: when `outstanding_borrow_usd > 0`, a row must beat the desk borrow rate (explicit
        `desk_borrow_apr_pct`, else the cheapest FRESH R1 borrow) by `min_edge_over_borrow_bps`; with no borrow the
        hurdle is zero and rows only need a positive net yield.
      * Greedy fill by net yield (deterministic ties: venue, instrument), capped per row by its R1 available liquidity
        and per venue by `max_single_venue_frac * deployable`, never beyond the deployable amount.
    The result never claims a yield it did not compute: no rate map -> `NO_R1_RATE_MAP` with zero allocations.
    """
    idle_fx = _fx_parse(idle_margin_usd, "idle_margin_usd")
    if idle_fx < 0:
        raise ValueError("idle_margin_usd must be >= 0")
    floor_fx = _fx_parse(liquidity_floor_frac, "liquidity_floor_frac")
    if floor_fx < _fx_parse(LIQUIDITY_FLOOR_MIN_FRAC, "floor_min"):
        raise ValueError("liquidity_floor_frac must be >= 0.20: the instant-exit floor cannot be lowered below 20%")
    if floor_fx > _FX_ONE:
        raise ValueError("liquidity_floor_frac must be <= 1")
    if isinstance(max_row_age_ms, bool) or not isinstance(max_row_age_ms, int) or max_row_age_ms < 0:
        raise ValueError("max_row_age_ms must be a non-negative int")
    if now_ms is not None and (isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0):
        raise ValueError("now_ms must be a non-negative int or None")
    max_depeg_fx = _fx_parse(max_depeg_haircut_frac, "max_depeg_haircut_frac")
    default_haircut_fx = _fx_parse(default_depeg_haircut_frac, "default_depeg_haircut_frac")
    years_fx = _fx_parse(depeg_amortization_years, "depeg_amortization_years")
    if years_fx <= 0:
        raise ValueError("depeg_amortization_years must be > 0")
    borrow_usd_fx = _fx_parse(outstanding_borrow_usd, "outstanding_borrow_usd")
    if borrow_usd_fx < 0:
        raise ValueError("outstanding_borrow_usd must be >= 0")
    min_edge_fx = _fx_parse(min_edge_over_borrow_bps, "min_edge_over_borrow_bps")
    venue_cap_frac_fx = _fx_parse(max_single_venue_frac, "max_single_venue_frac")
    if venue_cap_frac_fx <= 0 or venue_cap_frac_fx > _FX_ONE:
        raise ValueError("max_single_venue_frac must be in (0, 1]")
    haircut_table: Dict[str, int] = {
        k: _fx_parse(v, f"depeg_haircut[{k}]") for k, v in DEFAULT_DEPEG_HAIRCUT_FRAC_BY_INSTRUMENT.items()
    }
    if depeg_haircut_frac_by_instrument is not None:
        for k, v in depeg_haircut_frac_by_instrument.items():
            haircut_table[str(k).strip().upper()] = _fx_parse(v, f"depeg_haircut[{k}]")
    for k, v in haircut_table.items():
        if v < 0 or v >= _FX_ONE:
            raise ValueError(f"depeg haircut for {k} must be in [0, 1)")
    if default_haircut_fx < 0 or default_haircut_fx >= _FX_ONE:
        raise ValueError("default_depeg_haircut_frac must be in [0, 1)")
    categories = tuple(str(c) for c in eligible_categories)

    reserve_fx = min(idle_fx, _fx_ceil_cent(_fx_mul(idle_fx, floor_fx)))
    deployable_fx = idle_fx - reserve_fx

    if usd_rate_map is None:
        return _r1_empty_result(R1_STATUS_NO_RATE_MAP, idle_fx, floor_fx, reserve_fx,
                                ["no R1 USD rate map supplied: no yield is claimed"])
    try:
        if not isinstance(usd_rate_map, Mapping) or "schema" not in usd_rate_map \
                or usd_rate_map["schema"] != R1_USD_RATE_MAP_SCHEMA:
            raise ValueError("R1 rate map schema mismatch")
        lend_rows = _r1_ladder_rows(usd_rate_map, "lend_carry_ladder")
        borrow_rows = _r1_ladder_rows(usd_rate_map, "borrow_ladder")
    except ValueError as exc:
        return _r1_empty_result(R1_STATUS_INVALID_RATE_MAP, idle_fx, floor_fx, reserve_fx, [str(exc)])

    excluded: List[Dict[str, str]] = []

    # Cheapest FRESH borrow in the R1 map (do not trust ladder ordering).
    borrow_cands: List[Tuple[int, str, str, str]] = []  # (apr_bps, venue, instrument, category)
    for row in borrow_rows:
        apr_text = _r1_optional_str(row, "effective_borrow_apr_pct")
        if apr_text is None or _r1_row_ts_ok(row, now_ms, max_row_age_ms) is not None:
            continue
        try:
            apr_bps = _fx_pct_to_bps(_fx_parse(apr_text, "effective_borrow_apr_pct"))
        except ValueError:
            continue
        borrow_cands.append((
            apr_bps,
            str(row["venue"]) if "venue" in row else "",
            str(row["instrument"]) if "instrument" in row else "",
            str(row["category"]) if "category" in row else "",
        ))
    cheapest: Optional[Tuple[int, str, str, str]] = min(borrow_cands) if borrow_cands else None
    cheapest_block: Optional[Dict[str, Any]] = None
    if cheapest is not None:
        cheapest_block = {
            "venue": cheapest[1],
            "instrument": cheapest[2],
            "category": cheapest[3],
            "effective_borrow_apr_bps": _fx_str(cheapest[0], 4),
        }

    hurdle_bps = 0
    if borrow_usd_fx > 0:
        if desk_borrow_apr_pct is not None:
            hurdle_bps = _fx_pct_to_bps(_fx_parse(desk_borrow_apr_pct, "desk_borrow_apr_pct"))
        elif cheapest is not None:
            hurdle_bps = cheapest[0]
        else:
            out = _r1_empty_result(R1_STATUS_NO_BORROW_RATE, idle_fx, floor_fx, reserve_fx,
                                   ["outstanding borrow exists but no fresh borrow rate: fail closed, nothing deployed"])
            out["unallocated_instant_usd"] = _fx_str(deployable_fx, 2)
            return out

    candidates: List[Dict[str, Any]] = []
    for row in lend_rows:
        venue = str(row["venue"]) if "venue" in row else ""
        instrument = str(row["instrument"]) if "instrument" in row else ""
        category = str(row["category"]) if "category" in row else ""
        label = {"venue": venue, "instrument": instrument, "category": category}
        if category not in categories:
            excluded.append({**label, "reason": "CATEGORY_NOT_IDLE_MARGIN_ELIGIBLE"})
            continue
        stale = _r1_row_ts_ok(row, now_ms, max_row_age_ms)
        if stale is not None:
            excluded.append({**label, "reason": stale})
            continue
        lend_text = _r1_optional_str(row, "effective_lend_carry_apr_pct")
        avail_text = _r1_optional_str(row, "available_liquidity_usd")
        if lend_text is None or avail_text is None:
            excluded.append({**label, "reason": "MISSING_LEND_RATE_OR_LIQUIDITY"})
            continue
        try:
            lend_bps = _fx_pct_to_bps(_fx_parse(lend_text, "effective_lend_carry_apr_pct"))
            avail_fx = _fx_parse(avail_text, "available_liquidity_usd")
        except ValueError:
            excluded.append({**label, "reason": "UNPARSEABLE_RATE_OR_LIQUIDITY"})
            continue
        hkey = instrument.strip().upper()
        haircut_fx = haircut_table[hkey] if hkey in haircut_table else default_haircut_fx
        if haircut_fx > max_depeg_fx:
            excluded.append({**label, "reason": "DEPEG_HAIRCUT_GATE", "depeg_haircut_frac": _fx_str(haircut_fx, 4)})
            continue
        haircut_charge_bps = _fx_round_div(haircut_fx * _BPS_PER_UNIT * _FX_ONE, years_fx)
        net_bps = lend_bps - haircut_charge_bps
        if net_bps <= 0:
            excluded.append({**label, "reason": "NET_CARRY_NON_POSITIVE", "net_carry_bps": _fx_str(net_bps, 4)})
            continue
        if borrow_usd_fx > 0 and net_bps - hurdle_bps < min_edge_fx:
            excluded.append({**label, "reason": "BELOW_BORROW_HURDLE", "net_carry_bps": _fx_str(net_bps, 4)})
            continue
        if avail_fx <= 0:
            excluded.append({**label, "reason": "NO_AVAILABLE_LIQUIDITY"})
            continue
        candidates.append({
            **label, "net_bps": net_bps, "lend_bps": lend_bps, "haircut_fx": haircut_fx,
            "haircut_charge_bps": haircut_charge_bps, "avail_fx": avail_fx,
            "exit_class": "REDEEMABLE_SAME_DAY" if category == "DEFI_LENDING" else "REDEMPTION_LAG",
            "tenor_label": str(row["tenor_label"]) if "tenor_label" in row else "",
        })

    candidates.sort(key=lambda c: (-c["net_bps"], c["venue"], c["instrument"]))
    venue_cap_fx = _fx_floor_cent(_fx_mul(deployable_fx, venue_cap_frac_fx))
    remaining_fx = deployable_fx
    venue_used: Dict[str, int] = {}
    allocations: List[Dict[str, Any]] = []
    total_alloc_fx = 0
    annual_fx = 0
    for cand in candidates:
        if remaining_fx <= 0:
            break
        used = venue_used[cand["venue"]] if cand["venue"] in venue_used else 0
        take = min(remaining_fx, _fx_floor_cent(cand["avail_fx"]), venue_cap_fx - used)
        take = _fx_floor_cent(take)
        if take <= 0:
            continue
        venue_used[cand["venue"]] = used + take
        remaining_fx -= take
        total_alloc_fx += take
        annual = _fx_round_div(take * cand["net_bps"], _BPS_PER_UNIT * _FX_ONE)
        annual_fx += annual
        row_out: Dict[str, Any] = {
            "venue": cand["venue"],
            "instrument": cand["instrument"],
            "category": cand["category"],
            "tenor_label": cand["tenor_label"],
            "allocation_usd": _fx_str(take, 2),
            "gross_lend_apr_bps": _fx_str(cand["lend_bps"], 4),
            "depeg_haircut_frac": _fx_str(cand["haircut_fx"], 4),
            "depeg_haircut_charge_bps": _fx_str(cand["haircut_charge_bps"], 4),
            "net_annualized_carry_bps": _fx_str(cand["net_bps"], 4),
            "annual_net_carry_usd": _fx_str(annual, 2),
            "exit_class": cand["exit_class"],
            "dry_run_only": True,
        }
        if cheapest is not None:
            row_out["carry_over_cheapest_borrow_bps"] = _fx_str(cand["net_bps"] - cheapest[0], 4)
        allocations.append(row_out)

    instant_fx = idle_fx - total_alloc_fx
    instant_frac_fx = _fx_round_div(instant_fx * _FX_ONE, idle_fx) if idle_fx > 0 else 0
    blended_idle = _fx_round_div(annual_fx * _BPS_PER_UNIT * _FX_ONE, idle_fx) if idle_fx > 0 else 0
    blended_deployed = _fx_round_div(annual_fx * _BPS_PER_UNIT * _FX_ONE, total_alloc_fx) if total_alloc_fx > 0 else 0

    status = R1_STATUS_OK if allocations else R1_STATUS_NO_ELIGIBLE_YIELD
    notes: List[str] = []
    if now_ms is None:
        notes.append("no caller clock: R1 row freshness was NOT evaluated")
    if not allocations:
        notes.append("no row passed the depeg, net-carry, borrow-hurdle and liquidity gates")
    return {
        "schema": MARGIN_YIELD_R1_SCHEMA,
        "execution_mode": EXECUTION_MODE_DRY_RUN,
        "status": status,
        "idle_margin_usd": _fx_str(idle_fx, 2),
        "liquidity_floor_frac": _fx_str(floor_fx, 4),
        "instant_exit_reserve_usd": _fx_str(reserve_fx, 2),
        "deployable_usd": _fx_str(deployable_fx, 2),
        "allocated_usd": _fx_str(total_alloc_fx, 2),
        "unallocated_instant_usd": _fx_str(remaining_fx, 2),
        "instant_liquid_usd": _fx_str(instant_fx, 2),
        "instant_liquid_frac": _fx_str(instant_frac_fx, 4),
        "liquidity_floor_ok": instant_fx >= reserve_fx and (idle_fx == 0 or instant_frac_fx >= floor_fx),
        "cheapest_borrow": cheapest_block,
        "borrow_hurdle_bps": _fx_str(hurdle_bps, 4),
        "allocations": allocations,
        "excluded": excluded,
        "blended_net_carry_bps_on_idle": _fx_str(blended_idle, 4),
        "blended_net_carry_bps_on_deployed": _fx_str(blended_deployed, 4),
        "annual_net_carry_usd": _fx_str(annual_fx, 2),
        "notes": notes,
        "live_order_capable": False,
        "orders_submitted": 0,
    }
