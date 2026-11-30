"""HyperEVM <-> HyperCore Cross-Domain Arbitrage Simulator.

Pure causal offline simulation engine (Python stdlib + numpy only).
Zero network I/O, zero key/account handling, zero live order paths.

Mathematical specification and venue constants are documented in
`docs/pending/HYPEREVM_HYPERCORE_ARB_SPEC.md` and anchored to
`docs/GROUND_TRUTH.md` sections 1.1, 5, and 6:
  - HyperCore perp base tier: 4.5 bp taker / 1.5 bp maker.
  - HyperCore spot base tier: 7.0 bp taker / 4.0 bp maker.
  - HIP-3 builder markets: 0.9 bp taker / 0.3 bp maker (growth mode) vs
    9.0 bp taker / 3.0 bp maker (standard mode).
  - Minimum order notional: $10.0 USD (`MIN_ORDER_USD`).
  - L2 orderbook realism: hedges always walk discrete L2 depth (never mid fills).
  - Non-atomic settlement lag: CoreWriter async delay (`delay_ms`) induces
    adverse-selection mid-drift drag `sigma_ann * sqrt(delay_s / T_yr) * z_adverse`
    and non-atomic unwind risk on partial fills or dropped legs.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True

HYPEREVM_CHAIN_ID: int = 999
HYPEREVM_READ_PRECOMPILE_ADDR: str = "0x0000000000000000000000000000000000000800"
HYPEREVM_COREWRITER_ADDR: str = "0x3333333333333333333333333333333333333333"
HYPEREVM_SMALL_BLOCK_SAFE_GAS: int = 2_700_000
MAX_COREWRITER_DELAY_MS: int = 10_000
MIN_COREWRITER_DELAY_MS: int = 100

# ---------------------------------------------------------------------------
# Hyperliquid venue constants (docs/GROUND_TRUTH.md section 1.1)
# ---------------------------------------------------------------------------
HL_PERP_TAKER_BP: float = 4.5
HL_PERP_MAKER_BP: float = 1.5
HL_SPOT_TAKER_BP: float = 7.0
HL_SPOT_MAKER_BP: float = 4.0
HIP3_GROWTH_TAKER_BP: float = 0.9
HIP3_GROWTH_MAKER_BP: float = 0.3
HIP3_STANDARD_TAKER_BP: float = 9.0
HIP3_STANDARD_MAKER_BP: float = 3.0

MIN_ORDER_USD: float = 10.0
HL_IOC_MAX_SLIPPAGE_BP: float = 50.0
HL_PRICE_BAND_BP: float = 100.0
SECONDS_PER_YEAR: float = 365.0 * 86_400.0
DEFAULT_MAX_QUOTE_AGE_MS: int = 5_000

FEE_TIERS_BP: Dict[str, float] = {
    "perp_taker": HL_PERP_TAKER_BP,
    "perp_maker": HL_PERP_MAKER_BP,
    "spot_taker": HL_SPOT_TAKER_BP,
    "spot_maker": HL_SPOT_MAKER_BP,
    "hip3_growth_taker": HIP3_GROWTH_TAKER_BP,
    "hip3_growth_maker": HIP3_GROWTH_MAKER_BP,
    "hip3_standard_taker": HIP3_STANDARD_TAKER_BP,
    "hip3_standard_maker": HIP3_STANDARD_MAKER_BP,
}

VALID_SIDES: Tuple[str, str] = ("buy_evm_sell_core", "sell_evm_buy_core")
_SIDE_ALIASES: Dict[str, str] = {
    "buy_evm_sell_core": "buy_evm_sell_core",
    "buy_evm": "buy_evm_sell_core",
    "sell_evm_buy_core": "sell_evm_buy_core",
    "sell_evm": "sell_evm_buy_core",
}

_STRUCTURAL_REJECTIONS = frozenset(
    {
        "below_min_order",
        "thin_core_book",
        "thin_evm_pool",
        "stale_quote",
        "future_quote",
        "missing_timestamp",
        "out_of_order",
        "core_slippage_cap",
        "cooldown_active",
        "unwind_unresolved",
        "not_executable",
        "exceeds_max_notional",
    }
)

_GOLDEN_INV_PHI: float = (math.sqrt(5.0) - 1.0) / 2.0


def hl_tick_size(price: float) -> float:
    """Hyperliquid 5-significant-figure tick rule: 10^(floor(log10(px)) - 4)."""
    if not (math.isfinite(price) and price > 0.0):
        raise ValueError(f"price must be finite and positive, got {price!r}")
    return float(10.0 ** (math.floor(math.log10(price)) - 4))


def latency_adverse_drag_fraction(
    delay_ms: float,
    ann_vol: float,
    z_adverse: float,
) -> float:
    """Expected dimensionless adverse mid-drift during async CoreWriter lag.

    Formula: `ann_vol * sqrt((delay_ms / 1000) / (365 * 86400)) * z_adverse`.
    """
    if not (math.isfinite(delay_ms) and delay_ms >= 0.0):
        raise ValueError(f"delay_ms must be finite and >= 0, got {delay_ms!r}")
    if not (math.isfinite(ann_vol) and ann_vol >= 0.0):
        raise ValueError(f"ann_vol must be finite and >= 0, got {ann_vol!r}")
    if not (math.isfinite(z_adverse) and z_adverse >= 0.0):
        raise ValueError(f"z_adverse must be finite and >= 0, got {z_adverse!r}")
    if delay_ms == 0.0 or ann_vol == 0.0 or z_adverse == 0.0:
        return 0.0
    delay_s = delay_ms / 1_000.0
    return float(ann_vol * math.sqrt(delay_s / SECONDS_PER_YEAR) * z_adverse)


def _normalize_side(side: str) -> str:
    if not isinstance(side, str) or side not in _SIDE_ALIASES:
        raise ValueError(
            f"Unsupported side {side!r}; expected one of {VALID_SIDES}"
        )
    return _SIDE_ALIASES[side]


# ---------------------------------------------------------------------------
# L2 Orderbook & AMM Pool Data Models
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class L2Level:
    """Single discrete price level on a HyperCore L2 orderbook."""

    px: float
    sz: float
    n: int = 1

    def __post_init__(self) -> None:
        if not (math.isfinite(self.px) and self.px > 0.0):
            raise ValueError(f"L2Level.px must be finite and > 0, got {self.px!r}")
        if not (math.isfinite(self.sz) and self.sz >= 0.0):
            raise ValueError(f"L2Level.sz must be finite and >= 0, got {self.sz!r}")


LevelInput = Union[L2Level, Tuple[float, float], Sequence[float], Mapping[str, Any]]


@dataclass(frozen=True)
class CoreL2Book:
    """Two-sided HyperCore L2 orderbook snapshot."""

    bids: Tuple[Tuple[float, float], ...]
    asks: Tuple[Tuple[float, float], ...]
    timestamp_ms: Optional[int] = None

    @property
    def best_bid(self) -> float:
        return float(max(px for px, sz in self.bids if sz > 0.0)) if any(
            sz > 0.0 for _, sz in self.bids
        ) else math.nan

    @property
    def best_ask(self) -> float:
        return float(min(px for px, sz in self.asks if sz > 0.0)) if any(
            sz > 0.0 for _, sz in self.asks
        ) else math.nan

    @property
    def mid(self) -> float:
        b, a = self.best_bid, self.best_ask
        if math.isfinite(b) and math.isfinite(a):
            return 0.5 * (b + a)
        return math.nan

    @property
    def spread_bp(self) -> float:
        b, a, m = self.best_bid, self.best_ask, self.mid
        if math.isfinite(m) and m > 0.0:
            return float(10_000.0 * (a - b) / m)
        return math.nan


@dataclass(frozen=True)
class BookWalkResult:
    """Exact result of walking a discrete HyperCore L2 orderbook."""

    vwap: float
    filled_qty: float
    unfilled_qty: float
    worst_px: float
    notional_usd: float
    top_px: float
    levels_consumed: int
    is_full_fill: bool


def _parse_l2_levels(levels: Sequence[LevelInput]) -> List[Tuple[float, float]]:
    parsed: List[Tuple[float, float]] = []
    for item in levels:
        if isinstance(item, L2Level):
            px, sz = float(item.px), float(item.sz)
        elif isinstance(item, Mapping):
            px, sz = float(item["px"]), float(item["sz"])
        else:
            if len(item) < 2:
                raise ValueError(f"L2 level must contain (px, sz), got {item!r}")
            px, sz = float(item[0]), float(item[1])
        if not (math.isfinite(px) and px > 0.0):
            raise ValueError(f"L2 level price must be finite and > 0, got {px!r}")
        if not (math.isfinite(sz) and sz >= 0.0):
            raise ValueError(f"L2 level size must be finite and >= 0, got {sz!r}")
        if sz > 0.0:
            parsed.append((px, sz))
    return parsed


def walk_core_book(
    levels: Sequence[LevelInput],
    qty: float,
) -> BookWalkResult:
    """Walk discrete HyperCore L2 orderbook levels in supplied top-first order.

    Never synthesizes a mid fill. Computes exact VWAP, filled_qty, unfilled_qty,
    and worst_px across consumed levels.
    """
    if not (math.isfinite(qty) and qty >= 0.0):
        raise ValueError(f"qty must be finite and >= 0, got {qty!r}")

    parsed = _parse_l2_levels(levels)
    top_px = parsed[0][0] if parsed else math.nan

    if qty == 0.0:
        return BookWalkResult(
            vwap=top_px if math.isfinite(top_px) else 0.0,
            filled_qty=0.0,
            unfilled_qty=0.0,
            worst_px=top_px if math.isfinite(top_px) else 0.0,
            notional_usd=0.0,
            top_px=top_px,
            levels_consumed=0,
            is_full_fill=True,
        )

    if not parsed:
        return BookWalkResult(
            vwap=math.nan,
            filled_qty=0.0,
            unfilled_qty=float(qty),
            worst_px=math.nan,
            notional_usd=0.0,
            top_px=math.nan,
            levels_consumed=0,
            is_full_fill=False,
        )

    tol = 1e-12 * qty
    remaining = float(qty)
    filled = 0.0
    notional = 0.0
    worst_px = math.nan
    levels_consumed = 0

    for px, sz in parsed:
        if remaining <= tol:
            remaining = 0.0
            break
        if sz >= remaining - tol:
            take = remaining
            filled += take
            notional += take * px
            worst_px = px
            levels_consumed += 1
            remaining = 0.0
            break
        filled += sz
        notional += sz * px
        worst_px = px
        levels_consumed += 1
        remaining -= sz

    if remaining <= tol:
        remaining = 0.0
        is_full_fill = True
        filled_out = float(qty)
    else:
        is_full_fill = False
        filled_out = float(filled)

    vwap = float(notional / filled) if filled > 0.0 else math.nan
    return BookWalkResult(
        vwap=vwap,
        filled_qty=filled_out,
        unfilled_qty=float(remaining),
        worst_px=float(worst_px),
        notional_usd=float(notional),
        top_px=float(top_px),
        levels_consumed=levels_consumed,
        is_full_fill=is_full_fill,
    )


def walk_core_book_by_notional(
    levels: Sequence[LevelInput],
    notional_usd: float,
) -> BookWalkResult:
    """Walk discrete HyperCore L2 levels spending at most `notional_usd` in quote USD.

    Ensures buy-side Core walks enforce a real walked-cost USD budget rather than
    approximating quantity via top-of-book price.
    """
    if not (math.isfinite(notional_usd) and notional_usd >= 0.0):
        raise ValueError(f"notional_usd must be finite and >= 0, got {notional_usd!r}")

    parsed = _parse_l2_levels(levels)
    top_px = parsed[0][0] if parsed else math.nan

    if notional_usd == 0.0:
        return BookWalkResult(
            vwap=top_px if math.isfinite(top_px) else 0.0,
            filled_qty=0.0,
            unfilled_qty=0.0,
            worst_px=top_px if math.isfinite(top_px) else 0.0,
            notional_usd=0.0,
            top_px=top_px,
            levels_consumed=0,
            is_full_fill=True,
        )

    if not parsed:
        return BookWalkResult(
            vwap=math.nan,
            filled_qty=0.0,
            unfilled_qty=math.nan,
            worst_px=math.nan,
            notional_usd=0.0,
            top_px=math.nan,
            levels_consumed=0,
            is_full_fill=False,
        )

    tol = 1e-12 * max(1.0, float(notional_usd))
    rem_usd = float(notional_usd)
    filled_qty = 0.0
    spent_usd = 0.0
    worst_px = math.nan
    levels_consumed = 0

    for px, sz in parsed:
        if rem_usd <= tol:
            rem_usd = 0.0
            break
        lvl_usd = px * sz
        if lvl_usd >= rem_usd - tol:
            spend = min(rem_usd, lvl_usd)
            take = spend / px
            filled_qty += take
            spent_usd += spend
            worst_px = px
            levels_consumed += 1
            rem_usd = 0.0
            break
        filled_qty += sz
        spent_usd += lvl_usd
        worst_px = px
        levels_consumed += 1
        rem_usd -= lvl_usd

    if rem_usd <= tol:
        is_full_fill = True
        unfilled_qty = 0.0
        spent_out = float(notional_usd)
    else:
        is_full_fill = False
        unfilled_qty = float(rem_usd / worst_px) if (math.isfinite(worst_px) and worst_px > 0.0) else math.nan
        spent_out = float(spent_usd)

    vwap = float(spent_out / filled_qty) if filled_qty > 0.0 else math.nan
    return BookWalkResult(
        vwap=vwap,
        filled_qty=float(filled_qty),
        unfilled_qty=float(unfilled_qty),
        worst_px=float(worst_px),
        notional_usd=spent_out,
        top_px=float(top_px),
        levels_consumed=levels_consumed,
        is_full_fill=is_full_fill,
    )


@dataclass(frozen=True)
class EvmSwapQuote:
    """Exact deterministic quote for a HyperEVM AMM leg."""

    base_qty: float
    quote_usd: float
    spot_px: float
    effective_px: float
    fee_usd: float
    impact_usd: float
    post_pool: Optional["EvmPool"]
    exhausted: bool


@dataclass(frozen=True)
class EvmPool:
    """HyperEVM AMM pool supporting constant-product and active-tick concentrated liquidity."""

    coin: str
    reserve_base: float
    reserve_quote: float
    pool_type: str = "constant_product"
    liquidity: Optional[float] = None
    spot_price: Optional[float] = None
    price_lower: Optional[float] = None
    price_upper: Optional[float] = None
    timestamp_ms: Optional[int] = None

    def __post_init__(self) -> None:
        if self.pool_type not in ("constant_product", "concentrated_liquidity"):
            raise ValueError(
                f"pool_type must be 'constant_product' or 'concentrated_liquidity', got {self.pool_type!r}"
            )
        if self.pool_type == "constant_product":
            if not (math.isfinite(self.reserve_base) and self.reserve_base > 0.0):
                raise ValueError(
                    f"reserve_base must be finite and > 0, got {self.reserve_base!r}"
                )
            if not (math.isfinite(self.reserve_quote) and self.reserve_quote > 0.0):
                raise ValueError(
                    f"reserve_quote must be finite and > 0, got {self.reserve_quote!r}"
                )
        else:
            if self.liquidity is None or not (
                math.isfinite(self.liquidity) and self.liquidity > 0.0
            ):
                raise ValueError(
                    "concentrated_liquidity pool requires finite liquidity > 0"
                )
            p0 = self.spot_price
            if p0 is None or not (math.isfinite(p0) and p0 > 0.0):
                raise ValueError(
                    "concentrated_liquidity pool requires finite spot_price > 0"
                )
            pa, pb = self.price_lower, self.price_upper
            if pa is None or pb is None or not (
                math.isfinite(pa) and math.isfinite(pb) and 0.0 < pa < p0 < pb
            ):
                raise ValueError(
                    "concentrated_liquidity pool requires 0 < price_lower < spot_price < price_upper"
                )
            if not (math.isfinite(self.reserve_base) and self.reserve_base >= 0.0):
                raise ValueError(
                    f"reserve_base must be finite and >= 0, got {self.reserve_base!r}"
                )
            if not (math.isfinite(self.reserve_quote) and self.reserve_quote >= 0.0):
                raise ValueError(
                    f"reserve_quote must be finite and >= 0, got {self.reserve_quote!r}"
                )

    @classmethod
    def from_concentrated_liquidity(
        cls,
        coin: str,
        spot_price: float,
        liquidity: float,
        price_lower: float,
        price_upper: float,
        timestamp_ms: Optional[int] = None,
    ) -> "EvmPool":
        """Construct an active-tick concentrated-liquidity pool from (P0, L, Pa, Pb)."""
        if not (
            math.isfinite(spot_price)
            and math.isfinite(liquidity)
            and math.isfinite(price_lower)
            and math.isfinite(price_upper)
            and liquidity > 0.0
            and 0.0 < price_lower < spot_price < price_upper
        ):
            raise ValueError(
                "Requires liquidity > 0 and 0 < price_lower < spot_price < price_upper"
            )
        sqrt_p0 = math.sqrt(spot_price)
        sqrt_pa = math.sqrt(price_lower)
        sqrt_pb = math.sqrt(price_upper)
        real_base = liquidity * (1.0 / sqrt_p0 - 1.0 / sqrt_pb)
        real_quote = liquidity * (sqrt_p0 - sqrt_pa)
        return cls(
            coin=coin,
            reserve_base=float(real_base),
            reserve_quote=float(real_quote),
            pool_type="concentrated_liquidity",
            liquidity=float(liquidity),
            spot_price=float(spot_price),
            price_lower=float(price_lower),
            price_upper=float(price_upper),
            timestamp_ms=timestamp_ms,
        )

    @property
    def spot_px(self) -> float:
        if self.pool_type == "concentrated_liquidity":
            assert self.spot_price is not None
            return float(self.spot_price)
        return float(self.reserve_quote / self.reserve_base)

    @property
    def virtual_reserves(self) -> Tuple[float, float]:
        if self.pool_type == "concentrated_liquidity":
            assert self.liquidity is not None and self.spot_price is not None
            sqrt_p = math.sqrt(self.spot_price)
            return (float(self.liquidity / sqrt_p), float(self.liquidity * sqrt_p))
        return (float(self.reserve_base), float(self.reserve_quote))

    @property
    def max_buy_quote_net_usd(self) -> float:
        """Maximum net-of-fee quote USD accepted when buying base within pool bounds."""
        if self.pool_type == "concentrated_liquidity":
            assert (
                self.liquidity is not None
                and self.spot_price is not None
                and self.price_upper is not None
            )
            return float(
                self.liquidity * (math.sqrt(self.price_upper) - math.sqrt(self.spot_price))
            )
        return math.inf

    @property
    def max_sell_base_net_qty(self) -> float:
        """Maximum net-of-fee base units accepted when selling base within pool bounds."""
        if self.pool_type == "concentrated_liquidity":
            assert (
                self.liquidity is not None
                and self.spot_price is not None
                and self.price_lower is not None
            )
            return float(
                self.liquidity
                * (1.0 / math.sqrt(self.price_lower) - 1.0 / math.sqrt(self.spot_price))
            )
        return math.inf

    def quote_buy_base(self, quote_in_usd: float, evm_fee_bp: float) -> EvmSwapQuote:
        """Spend `quote_in_usd` on HyperEVM to buy base units."""
        if not (math.isfinite(quote_in_usd) and quote_in_usd >= 0.0):
            raise ValueError(f"quote_in_usd must be finite and >= 0, got {quote_in_usd!r}")
        f = evm_fee_bp * 1e-4
        if not (math.isfinite(f) and 0.0 <= f < 1.0):
            raise ValueError(f"evm_fee_bp must be in [0, 10000), got {evm_fee_bp!r}")

        p0 = self.spot_px
        if quote_in_usd == 0.0:
            return EvmSwapQuote(0.0, 0.0, p0, p0, 0.0, 0.0, self, False)

        fee_usd = quote_in_usd * f
        y_net = quote_in_usd - fee_usd

        if self.pool_type == "concentrated_liquidity":
            if y_net > self.max_buy_quote_net_usd * (1.0 + 1e-12):
                return EvmSwapQuote(0.0, quote_in_usd, p0, math.nan, fee_usd, math.nan, None, True)
            y_net_clamped = min(y_net, self.max_buy_quote_net_usd)
            vx, vy = self.virtual_reserves
            dx = (vx * y_net_clamped) / (vy + y_net_clamped)
            impact_usd = y_net_clamped - dx * p0
            assert self.liquidity is not None and self.spot_price is not None
            assert self.price_lower is not None and self.price_upper is not None
            sqrt_p_new = math.sqrt(self.spot_price) + y_net_clamped / self.liquidity
            p_new = min(sqrt_p_new * sqrt_p_new, self.price_upper * (1.0 - 1e-12))
            post = (
                EvmPool.from_concentrated_liquidity(
                    coin=self.coin,
                    spot_price=p_new,
                    liquidity=self.liquidity,
                    price_lower=self.price_lower,
                    price_upper=self.price_upper,
                    timestamp_ms=self.timestamp_ms,
                )
                if self.price_lower < p_new < self.price_upper
                else None
            )
            eff_px = quote_in_usd / dx if dx > 0.0 else math.nan
            return EvmSwapQuote(dx, quote_in_usd, p0, eff_px, fee_usd, max(0.0, impact_usd), post, False)

        rx, ry = self.reserve_base, self.reserve_quote
        dx = (rx * y_net) / (ry + y_net)
        impact_usd = y_net - dx * p0
        eff_px = quote_in_usd / dx if dx > 0.0 else math.nan
        post = EvmPool(
            coin=self.coin,
            reserve_base=rx - dx,
            reserve_quote=ry + y_net,
            pool_type="constant_product",
            timestamp_ms=self.timestamp_ms,
        )
        return EvmSwapQuote(dx, quote_in_usd, p0, eff_px, fee_usd, max(0.0, impact_usd), post, False)

    def quote_sell_base(self, base_in_qty: float, evm_fee_bp: float) -> EvmSwapQuote:
        """Sell `base_in_qty` base units into HyperEVM to receive quote USD."""
        if not (math.isfinite(base_in_qty) and base_in_qty >= 0.0):
            raise ValueError(f"base_in_qty must be finite and >= 0, got {base_in_qty!r}")
        f = evm_fee_bp * 1e-4
        if not (math.isfinite(f) and 0.0 <= f < 1.0):
            raise ValueError(f"evm_fee_bp must be in [0, 10000), got {evm_fee_bp!r}")

        p0 = self.spot_px
        if base_in_qty == 0.0:
            return EvmSwapQuote(0.0, 0.0, p0, p0, 0.0, 0.0, self, False)

        x_net = base_in_qty * (1.0 - f)
        fee_usd = base_in_qty * f * p0

        if self.pool_type == "concentrated_liquidity":
            if x_net > self.max_sell_base_net_qty * (1.0 + 1e-12):
                return EvmSwapQuote(base_in_qty, 0.0, p0, math.nan, fee_usd, math.nan, None, True)
            x_net_clamped = min(x_net, self.max_sell_base_net_qty)
            vx, vy = self.virtual_reserves
            dy = (vy * x_net_clamped) / (vx + x_net_clamped)
            impact_usd = x_net_clamped * p0 - dy
            assert self.liquidity is not None and self.spot_price is not None
            assert self.price_lower is not None and self.price_upper is not None
            inv_sqrt_p_new = (1.0 / math.sqrt(self.spot_price)) + x_net_clamped / self.liquidity
            p_new = max(1.0 / (inv_sqrt_p_new * inv_sqrt_p_new), self.price_lower * (1.0 + 1e-12))
            post = (
                EvmPool.from_concentrated_liquidity(
                    coin=self.coin,
                    spot_price=p_new,
                    liquidity=self.liquidity,
                    price_lower=self.price_lower,
                    price_upper=self.price_upper,
                    timestamp_ms=self.timestamp_ms,
                )
                if self.price_lower < p_new < self.price_upper
                else None
            )
            eff_px = dy / base_in_qty if base_in_qty > 0.0 else math.nan
            return EvmSwapQuote(base_in_qty, dy, p0, eff_px, fee_usd, max(0.0, impact_usd), post, False)

        rx, ry = self.reserve_base, self.reserve_quote
        dy = (ry * x_net) / (rx + x_net)
        impact_usd = x_net * p0 - dy
        eff_px = dy / base_in_qty if base_in_qty > 0.0 else math.nan
        post = EvmPool(
            coin=self.coin,
            reserve_base=rx + x_net,
            reserve_quote=ry - dy,
            pool_type="constant_product",
            timestamp_ms=self.timestamp_ms,
        )
        return EvmSwapQuote(base_in_qty, dy, p0, eff_px, fee_usd, max(0.0, impact_usd), post, False)


# ---------------------------------------------------------------------------
# Cross-Domain Arbitrage Evaluation
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CrossDomainArbResult:
    """Complete deterministic breakdown of one HyperEVM <-> HyperCore arb candidate."""

    coin: str
    side: str
    size_usd: float
    base_qty: float
    evm_spot_px: float
    evm_effective_px: float
    core_top_px: float
    core_vwap: float
    core_worst_px: float
    core_filled_qty: float
    core_unfilled_qty: float
    core_notional_usd: float
    gross_edge_usd: float
    gross_edge_bp: float
    evm_impact_usd: float
    evm_impact_bp: float
    evm_fee_usd: float
    core_impact_usd: float
    core_impact_bp: float
    core_fee_usd: float
    flash_fee_usd: float
    gas_usd: float
    latency_drag_usd: float
    latency_drag_bp: float
    unwind_cost_usd: float
    leg_risk_usd: float
    net_usd: float
    net_bp: float
    quote_age_ms: float
    accepted: bool
    rejection_reasons: Tuple[str, ...]
    unwind_unresolved: bool = False
    residual_unhedged_qty: float = 0.0
    raw_unwind_cost_usd: float = 0.0
    success_cashflow_usd: float = 0.0
    failure_cashflow_usd: float = 0.0

    @property
    def rejection_reason(self) -> Optional[str]:
        return self.rejection_reasons[0] if self.rejection_reasons else None


def _extract_side_levels(
    core_l2_levels: Union[Sequence[LevelInput], CoreL2Book],
    canonical_side: str,
) -> Tuple[List[Tuple[float, float]], Optional[int]]:
    book_ts: Optional[int] = None
    if isinstance(core_l2_levels, CoreL2Book):
        book_ts = core_l2_levels.timestamp_ms
        raw = (
            core_l2_levels.bids
            if canonical_side == "buy_evm_sell_core"
            else core_l2_levels.asks
        )
    else:
        raw = core_l2_levels

    parsed = _parse_l2_levels(raw)
    # Enforce CLOB price priority: highest bid first when selling Core, lowest ask first when buying Core
    if canonical_side == "buy_evm_sell_core":
        parsed.sort(key=lambda lv: lv[0], reverse=True)
    else:
        parsed.sort(key=lambda lv: lv[0])
    return parsed, book_ts


def _compute_unwind_cost_usd(
    canonical_side: str,
    evm_swap: EvmSwapQuote,
    qty_to_unwind: float,
    evm_fee_bp: float,
    gas_usd: float,
    d_lat: float,
) -> Tuple[float, bool, float]:
    """Cost to flatten an unhedged base residual back through the post-trade EVM pool.

    Returns ``(unwind_cost_usd, unwind_unresolved, residual_unhedged_qty)``.
    When the reverse unwind trade cannot be priced against executable pool depth
    (e.g., concentrated-liquidity band exhaustion or missing post-trade pool),
    NEVER fabricates a finite fallback exit price: returns
    ``(math.nan, True, float(qty_to_unwind))``.
    """
    if qty_to_unwind <= 0.0 or evm_swap.base_qty <= 0.0:
        return (0.0, False, 0.0)

    frac = min(1.0, qty_to_unwind / evm_swap.base_qty)
    drift_usd = qty_to_unwind * evm_swap.spot_px * d_lat
    post = evm_swap.post_pool
    f_evm = evm_fee_bp * 1e-4

    if canonical_side == "buy_evm_sell_core":
        # Unhedged long base -> sell qty_to_unwind back into post-trade EVM pool
        pro_rata_entry = evm_swap.quote_usd * frac
        if post is not None:
            rev = post.quote_sell_base(qty_to_unwind, evm_fee_bp)
            if not rev.exhausted and math.isfinite(rev.quote_usd):
                roundtrip_loss = max(0.0, pro_rata_entry - rev.quote_usd)
                return (float(roundtrip_loss + gas_usd + drift_usd), False, 0.0)
        return (math.nan, True, float(qty_to_unwind))

    # sell_evm_buy_core: unhedged short base -> buy back qty_to_unwind from post-trade EVM pool
    pro_rata_proceeds = evm_swap.quote_usd * frac
    if post is not None:
        vx, vy = post.virtual_reserves
        if qty_to_unwind < vx * (1.0 - 1e-9):
            y_net_needed = (vy * qty_to_unwind) / (vx - qty_to_unwind)
            if post.pool_type == "constant_product" or y_net_needed <= post.max_buy_quote_net_usd:
                y_buyback = y_net_needed / (1.0 - f_evm)
                roundtrip_loss = max(0.0, y_buyback - pro_rata_proceeds)
                return (float(roundtrip_loss + gas_usd + drift_usd), False, 0.0)
    return (math.nan, True, float(qty_to_unwind))


def evaluate_cross_domain_arb(
    coin: str,
    evm_pool: EvmPool,
    core_l2_levels: Union[Sequence[LevelInput], CoreL2Book],
    side: str,
    size_usd: float,
    evm_fee_bp: float,
    core_fee_bp: float,
    gas_usd: float,
    delay_ms: float,
    ann_vol: float,
    z_adverse: float,
    flash_fee_bp: float = 0.0,
    min_order_usd: float = MIN_ORDER_USD,
    *,
    quote_age_ms: Optional[float] = 0.0,
    max_quote_age_ms: float = DEFAULT_MAX_QUOTE_AGE_MS,
    max_skew_ms: float = 0.0,
    now_ms: Optional[int] = None,
    evm_quote_ms: Optional[int] = None,
    core_quote_ms: Optional[int] = None,
    leg_fail_prob: float = 0.0,
    max_core_slippage_bp: Optional[float] = None,
    max_notional_usd: Optional[float] = None,
) -> CrossDomainArbResult:
    """Evaluate a single HyperEVM <-> HyperCore cross-domain arbitrage candidate.

    Computes exact EVM AMM impact + fee, HyperCore L2 walked VWAP impact + fee
    (never mid fills), flash accounting fee, gas, CoreWriter latency adverse-selection
    drag, blended non-atomic leg-failure expectation
    ``(1 - leg_fail_prob) * success_cashflow + leg_fail_prob * failure_cashflow``,
    honest unresolved-unwind detection (never fabricating finite fallback exit prices),
    walked-cost USD budget enforcement in both directions, and strict clock freshness /
    future-skew rejection.
    """
    canonical_side = _normalize_side(side)

    if not (math.isfinite(size_usd) and size_usd >= 0.0):
        raise ValueError(f"size_usd must be finite and >= 0, got {size_usd!r}")
    if not (math.isfinite(evm_fee_bp) and 0.0 <= evm_fee_bp < 10_000.0):
        raise ValueError(f"evm_fee_bp must be in [0, 10000), got {evm_fee_bp!r}")
    if not (math.isfinite(core_fee_bp) and 0.0 <= core_fee_bp < 10_000.0):
        raise ValueError(f"core_fee_bp must be in [0, 10000), got {core_fee_bp!r}")
    if not (math.isfinite(flash_fee_bp) and 0.0 <= flash_fee_bp < 10_000.0):
        raise ValueError(f"flash_fee_bp must be in [0, 10000), got {flash_fee_bp!r}")
    if not (math.isfinite(gas_usd) and gas_usd >= 0.0):
        raise ValueError(f"gas_usd must be finite and >= 0, got {gas_usd!r}")
    if not (math.isfinite(min_order_usd) and min_order_usd >= 0.0):
        raise ValueError(f"min_order_usd must be finite and >= 0, got {min_order_usd!r}")
    if not (math.isfinite(max_quote_age_ms) and max_quote_age_ms >= 0.0):
        raise ValueError(
            f"max_quote_age_ms must be finite and >= 0, got {max_quote_age_ms!r}"
        )
    if not (math.isfinite(max_skew_ms) and max_skew_ms >= 0.0):
        raise ValueError(
            f"max_skew_ms must be finite and >= 0, got {max_skew_ms!r}"
        )
    if not (math.isfinite(leg_fail_prob) and 0.0 <= leg_fail_prob <= 1.0):
        raise ValueError(
            f"leg_fail_prob must be in [0, 1], got {leg_fail_prob!r}"
        )
    if max_core_slippage_bp is not None and not (
        math.isfinite(max_core_slippage_bp) and max_core_slippage_bp >= 0.0
    ):
        raise ValueError(
            f"max_core_slippage_bp must be finite and >= 0, got {max_core_slippage_bp!r}"
        )
    if max_notional_usd is not None and not (
        math.isfinite(max_notional_usd) and max_notional_usd >= 0.0
    ):
        raise ValueError(
            f"max_notional_usd must be finite and >= 0, got {max_notional_usd!r}"
        )

    d_lat = latency_adverse_drag_fraction(delay_ms, ann_vol, z_adverse)
    levels, book_ts = _extract_side_levels(core_l2_levels, canonical_side)

    reasons: List[str] = []

    # Check quote freshness, missing source timestamps, and causal future-skew bounds
    missing_ts = False
    future_quote = False
    if quote_age_ms is None or not math.isfinite(float(quote_age_ms)):
        missing_ts = True
        eff_age_ms = math.nan
    else:
        eff_age_ms = float(quote_age_ms)
        if eff_age_ms < -max_skew_ms:
            future_quote = True

    if now_ms is not None:
        eff_evm_ts = evm_quote_ms if evm_quote_ms is not None else evm_pool.timestamp_ms
        eff_core_ts = core_quote_ms if core_quote_ms is not None else book_ts
        if eff_evm_ts is None or eff_core_ts is None:
            missing_ts = True
            eff_age_ms = math.nan
        else:
            evm_age = float(now_ms - eff_evm_ts)
            core_age = float(now_ms - eff_core_ts)
            if evm_age < -max_skew_ms or core_age < -max_skew_ms:
                future_quote = True
                eff_age_ms = min(evm_age, core_age)
            elif math.isfinite(eff_age_ms):
                eff_age_ms = max(eff_age_ms, evm_age, core_age)

    if missing_ts:
        reasons.append("missing_timestamp")
        reasons.append("stale_quote")
    elif future_quote:
        reasons.append("future_quote")
        reasons.append("stale_quote")
    elif not math.isfinite(eff_age_ms) or eff_age_ms > max_quote_age_ms:
        reasons.append("stale_quote")

    if size_usd < min_order_usd or size_usd == 0.0:
        reasons.append("below_min_order")
    if max_notional_usd is not None and size_usd > max_notional_usd + 1e-9:
        reasons.append("exceeds_max_notional")

    evm_spot_px = evm_pool.spot_px
    f_core = core_fee_bp * 1e-4
    f_flash = flash_fee_bp * 1e-4
    flash_fee_usd = size_usd * f_flash

    if size_usd == 0.0:
        top_px = levels[0][0] if levels else math.nan
        if not levels:
            reasons.append("thin_core_book")
        reasons.append("negative_net_edge")
        return CrossDomainArbResult(
            coin=coin,
            side=canonical_side,
            size_usd=0.0,
            base_qty=0.0,
            evm_spot_px=evm_spot_px,
            evm_effective_px=evm_spot_px,
            core_top_px=top_px,
            core_vwap=math.nan,
            core_worst_px=math.nan,
            core_filled_qty=0.0,
            core_unfilled_qty=0.0,
            core_notional_usd=0.0,
            gross_edge_usd=0.0,
            gross_edge_bp=0.0,
            evm_impact_usd=0.0,
            evm_impact_bp=0.0,
            evm_fee_usd=0.0,
            core_impact_usd=0.0,
            core_impact_bp=0.0,
            core_fee_usd=0.0,
            flash_fee_usd=0.0,
            gas_usd=float(gas_usd),
            latency_drag_usd=0.0,
            latency_drag_bp=0.0,
            unwind_cost_usd=0.0,
            leg_risk_usd=0.0,
            net_usd=-float(gas_usd),
            net_bp=0.0,
            quote_age_ms=eff_age_ms,
            accepted=False,
            rejection_reasons=tuple(dict.fromkeys(reasons)),
        )

    if canonical_side == "buy_evm_sell_core":
        evm_swap = evm_pool.quote_buy_base(size_usd, evm_fee_bp)
        if evm_swap.exhausted:
            reasons.append("thin_evm_pool")
            top_px = levels[0][0] if levels else math.nan
            if not levels:
                reasons.append("thin_core_book")
            reasons.append("negative_net_edge")
            return CrossDomainArbResult(
                coin=coin,
                side=canonical_side,
                size_usd=float(size_usd),
                base_qty=0.0,
                evm_spot_px=evm_spot_px,
                evm_effective_px=math.nan,
                core_top_px=top_px,
                core_vwap=math.nan,
                core_worst_px=math.nan,
                core_filled_qty=0.0,
                core_unfilled_qty=0.0,
                core_notional_usd=0.0,
                gross_edge_usd=0.0,
                gross_edge_bp=0.0,
                evm_impact_usd=math.nan,
                evm_impact_bp=math.nan,
                evm_fee_usd=evm_swap.fee_usd,
                core_impact_usd=0.0,
                core_impact_bp=0.0,
                core_fee_usd=0.0,
                flash_fee_usd=flash_fee_usd,
                gas_usd=float(gas_usd),
                latency_drag_usd=0.0,
                latency_drag_bp=0.0,
                unwind_cost_usd=0.0,
                leg_risk_usd=0.0,
                net_usd=-float(gas_usd + flash_fee_usd),
                net_bp=-10_000.0 * (gas_usd + flash_fee_usd) / size_usd,
                quote_age_ms=eff_age_ms,
                accepted=False,
                rejection_reasons=tuple(dict.fromkeys(reasons)),
            )

        base_qty = evm_swap.base_qty
        walk = walk_core_book(levels, base_qty)
    else:
        # sell_evm_buy_core: walk Core asks strictly within USD budget `size_usd`,
        # then sell the acquired base quantity into HyperEVM
        if not levels:
            base_qty = size_usd / evm_spot_px
            evm_swap = evm_pool.quote_sell_base(base_qty, evm_fee_bp)
            reasons.append("thin_core_book")
            if evm_swap.exhausted:
                reasons.append("thin_evm_pool")
            reasons.append("negative_net_edge")
            return CrossDomainArbResult(
                coin=coin,
                side=canonical_side,
                size_usd=float(size_usd),
                base_qty=float(base_qty),
                evm_spot_px=evm_spot_px,
                evm_effective_px=evm_swap.effective_px,
                core_top_px=math.nan,
                core_vwap=math.nan,
                core_worst_px=math.nan,
                core_filled_qty=0.0,
                core_unfilled_qty=float(base_qty),
                core_notional_usd=0.0,
                gross_edge_usd=0.0,
                gross_edge_bp=0.0,
                evm_impact_usd=evm_swap.impact_usd,
                evm_impact_bp=(
                    10_000.0 * evm_swap.impact_usd / size_usd
                    if math.isfinite(evm_swap.impact_usd)
                    else math.nan
                ),
                evm_fee_usd=evm_swap.fee_usd,
                core_impact_usd=0.0,
                core_impact_bp=0.0,
                core_fee_usd=0.0,
                flash_fee_usd=flash_fee_usd,
                gas_usd=float(gas_usd),
                latency_drag_usd=0.0,
                latency_drag_bp=0.0,
                unwind_cost_usd=0.0,
                leg_risk_usd=0.0,
                net_usd=-float(gas_usd + flash_fee_usd),
                net_bp=-10_000.0 * (gas_usd + flash_fee_usd) / size_usd,
                quote_age_ms=eff_age_ms,
                accepted=False,
                rejection_reasons=tuple(dict.fromkeys(reasons)),
            )

        walk = walk_core_book_by_notional(levels, size_usd)
        base_qty = walk.filled_qty if walk.is_full_fill else (walk.filled_qty + walk.unfilled_qty)
        evm_swap = evm_pool.quote_sell_base(base_qty, evm_fee_bp)
        if evm_swap.exhausted:
            reasons.append("thin_evm_pool")
            if not walk.is_full_fill:
                reasons.append("thin_core_book")
            reasons.append("negative_net_edge")
            return CrossDomainArbResult(
                coin=coin,
                side=canonical_side,
                size_usd=float(size_usd),
                base_qty=float(base_qty),
                evm_spot_px=evm_spot_px,
                evm_effective_px=math.nan,
                core_top_px=walk.top_px,
                core_vwap=walk.vwap,
                core_worst_px=walk.worst_px,
                core_filled_qty=walk.filled_qty,
                core_unfilled_qty=walk.unfilled_qty,
                core_notional_usd=walk.notional_usd,
                gross_edge_usd=0.0,
                gross_edge_bp=0.0,
                evm_impact_usd=math.nan,
                evm_impact_bp=math.nan,
                evm_fee_usd=evm_swap.fee_usd,
                core_impact_usd=0.0,
                core_impact_bp=0.0,
                core_fee_usd=walk.notional_usd * f_core,
                flash_fee_usd=flash_fee_usd,
                gas_usd=float(gas_usd),
                latency_drag_usd=0.0,
                latency_drag_bp=0.0,
                unwind_cost_usd=0.0,
                leg_risk_usd=0.0,
                net_usd=-float(gas_usd + flash_fee_usd),
                net_bp=-10_000.0 * (gas_usd + flash_fee_usd) / size_usd,
                quote_age_ms=eff_age_ms,
                accepted=False,
                rejection_reasons=tuple(dict.fromkeys(reasons)),
            )

    # Check Core book depth, minimum Core notional, and real walked cost cap
    if not walk.is_full_fill or walk.filled_qty <= 0.0:
        reasons.append("thin_core_book")
    elif walk.notional_usd < min_order_usd:
        reasons.append("below_min_order")

    if (
        max_notional_usd is not None
        and canonical_side == "sell_evm_buy_core"
        and walk.notional_usd > max_notional_usd + 1e-9
    ):
        reasons.append("exceeds_max_notional")

    # Optional IOC slippage cap (e.g. Hyperliquid's 50 bp IOC band)
    if (
        max_core_slippage_bp is not None
        and math.isfinite(walk.top_px)
        and math.isfinite(walk.worst_px)
        and walk.top_px > 0.0
    ):
        slip_bp = 10_000.0 * abs(walk.worst_px - walk.top_px) / walk.top_px
        if slip_bp > max_core_slippage_bp + 1e-12:
            reasons.append("core_slippage_cap")

    core_notional_usd = walk.notional_usd
    core_fee_usd = core_notional_usd * f_core
    latency_drag_usd = core_notional_usd * d_lat
    unwind_unresolved = False
    residual_unhedged_qty = 0.0
    raw_unwind_cost_usd = 0.0
    success_cashflow = 0.0
    failure_cashflow = 0.0

    if walk.is_full_fill:
        if canonical_side == "buy_evm_sell_core":
            gross_edge_usd = base_qty * (walk.top_px - evm_spot_px)
            core_impact_usd = max(0.0, base_qty * (walk.top_px - walk.vwap))
        else:
            gross_edge_usd = base_qty * (evm_spot_px - walk.top_px)
            core_impact_usd = max(0.0, base_qty * (walk.vwap - walk.top_px))

        success_cashflow = (
            gross_edge_usd
            - evm_swap.impact_usd
            - evm_swap.fee_usd
            - core_impact_usd
            - core_fee_usd
            - flash_fee_usd
            - gas_usd
            - latency_drag_usd
        )
        raw_unwind_cost_usd, unwind_unresolved, raw_residual_qty = _compute_unwind_cost_usd(
            canonical_side=canonical_side,
            evm_swap=evm_swap,
            qty_to_unwind=base_qty,
            evm_fee_bp=evm_fee_bp,
            gas_usd=gas_usd,
            d_lat=d_lat,
        )
        if unwind_unresolved:
            residual_unhedged_qty = float(raw_residual_qty)
            unwind_cost_usd = math.nan
            failure_cashflow = math.nan
            leg_risk_usd = math.nan
            net_usd = math.nan
            reasons.append("unwind_unresolved")
            reasons.append("not_executable")
        else:
            failure_cashflow = -(raw_unwind_cost_usd + flash_fee_usd + gas_usd)
            net_usd = (1.0 - leg_fail_prob) * success_cashflow + leg_fail_prob * failure_cashflow
            unwind_cost_usd = float(success_cashflow - failure_cashflow)
            leg_risk_usd = float(leg_fail_prob * unwind_cost_usd)
    else:
        # Partial or empty Core fill: compute hedged portion + mandatory unwind of unhedged residual
        fill_frac = walk.filled_qty / base_qty if base_qty > 0.0 else 0.0
        if walk.filled_qty > 0.0 and math.isfinite(walk.top_px):
            if canonical_side == "buy_evm_sell_core":
                gross_edge_usd = walk.filled_qty * (walk.top_px - evm_spot_px)
                core_impact_usd = max(0.0, walk.filled_qty * (walk.top_px - walk.vwap))
            else:
                gross_edge_usd = walk.filled_qty * (evm_spot_px - walk.top_px)
                core_impact_usd = max(0.0, walk.filled_qty * (walk.vwap - walk.top_px))
        else:
            gross_edge_usd = 0.0
            core_impact_usd = 0.0

        raw_unwind_cost_usd, unwind_unresolved, raw_residual_qty = _compute_unwind_cost_usd(
            canonical_side=canonical_side,
            evm_swap=evm_swap,
            qty_to_unwind=walk.unfilled_qty,
            evm_fee_bp=evm_fee_bp,
            gas_usd=gas_usd,
            d_lat=d_lat,
        )
        if unwind_unresolved:
            residual_unhedged_qty = float(raw_residual_qty)
            unwind_cost_usd = math.nan
            leg_risk_usd = math.nan
            net_usd = math.nan
            success_cashflow = math.nan
            failure_cashflow = math.nan
            reasons.append("unwind_unresolved")
            reasons.append("not_executable")
        else:
            unwind_cost_usd = raw_unwind_cost_usd
            leg_risk_usd = raw_unwind_cost_usd
            net_usd = (
                gross_edge_usd
                - fill_frac * (evm_swap.impact_usd + evm_swap.fee_usd)
                - core_impact_usd
                - core_fee_usd
                - flash_fee_usd
                - gas_usd
                - latency_drag_usd
                - raw_unwind_cost_usd
            )
            success_cashflow = net_usd
            failure_cashflow = -(raw_unwind_cost_usd + flash_fee_usd + gas_usd)

    if not unwind_unresolved and (not math.isfinite(net_usd) or net_usd <= 0.0):
        reasons.append("negative_net_edge")

    deduped_reasons = tuple(dict.fromkeys(reasons))
    inv_bp = 10_000.0 / size_usd

    return CrossDomainArbResult(
        coin=coin,
        side=canonical_side,
        size_usd=float(size_usd),
        base_qty=float(base_qty),
        evm_spot_px=float(evm_spot_px),
        evm_effective_px=float(evm_swap.effective_px),
        core_top_px=float(walk.top_px),
        core_vwap=float(walk.vwap),
        core_worst_px=float(walk.worst_px),
        core_filled_qty=float(walk.filled_qty),
        core_unfilled_qty=float(walk.unfilled_qty),
        core_notional_usd=float(core_notional_usd),
        gross_edge_usd=float(gross_edge_usd),
        gross_edge_bp=float(gross_edge_usd * inv_bp),
        evm_impact_usd=float(evm_swap.impact_usd),
        evm_impact_bp=float(evm_swap.impact_usd * inv_bp),
        evm_fee_usd=float(evm_swap.fee_usd),
        core_impact_usd=float(core_impact_usd),
        core_impact_bp=float(core_impact_usd * inv_bp),
        core_fee_usd=float(core_fee_usd),
        flash_fee_usd=float(flash_fee_usd),
        gas_usd=float(gas_usd),
        latency_drag_usd=float(latency_drag_usd),
        latency_drag_bp=float(latency_drag_usd * inv_bp),
        unwind_cost_usd=float(unwind_cost_usd),
        leg_risk_usd=float(leg_risk_usd),
        net_usd=float(net_usd),
        net_bp=float(net_usd * inv_bp) if math.isfinite(net_usd) else math.nan,
        quote_age_ms=float(eff_age_ms),
        accepted=(len(deduped_reasons) == 0),
        rejection_reasons=deduped_reasons,
        unwind_unresolved=unwind_unresolved,
        residual_unhedged_qty=float(residual_unhedged_qty),
        raw_unwind_cost_usd=float(raw_unwind_cost_usd),
        success_cashflow_usd=float(success_cashflow),
        failure_cashflow_usd=float(failure_cashflow),
    )


# ---------------------------------------------------------------------------
# Deterministic Optimal Size Optimizer
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OptimalSizeResult:
    """Result of deterministic cross-domain optimal sizing."""

    coin: str
    side: str
    optimal_size_usd: float
    net_usd: float
    net_bp: float
    pool_cap_usd: float
    core_depth_cap_usd: float
    effective_cap_usd: float
    evaluation: CrossDomainArbResult
    n_evaluations: int


def _walk_cost_for_base_qty(
    levels: Sequence[Tuple[float, float]],
    target_base_qty: float,
) -> float:
    """Exact walked USD notional to buy `target_base_qty` against sorted ask levels."""
    if target_base_qty <= 0.0 or not levels:
        return 0.0
    rem = float(target_base_qty)
    cost = 0.0
    tol = 1e-12 * max(1.0, target_base_qty)
    for px, sz in levels:
        if rem <= tol:
            break
        take = min(rem, sz)
        cost += px * take
        rem -= take
    if rem > tol:
        return math.inf
    return float(cost)


def _size_usd_for_core_base_qty(
    evm_pool: EvmPool,
    canonical_side: str,
    core_top_px: float,
    evm_fee_bp: float,
    target_base_qty: float,
    levels: Optional[Sequence[Tuple[float, float]]] = None,
) -> float:
    """Map a Core base quantity to the corresponding `size_usd` parameter."""
    if target_base_qty <= 0.0:
        return 0.0
    if canonical_side == "sell_evm_buy_core":
        if levels is not None:
            return _walk_cost_for_base_qty(levels, target_base_qty)
        return float(target_base_qty * core_top_px)

    f_evm = evm_fee_bp * 1e-4
    vx, vy = evm_pool.virtual_reserves
    if target_base_qty >= vx * (1.0 - 1e-9):
        return math.inf
    y_net = (vy * target_base_qty) / (vx - target_base_qty)
    if (
        evm_pool.pool_type == "concentrated_liquidity"
        and y_net > evm_pool.max_buy_quote_net_usd
    ):
        y_net = evm_pool.max_buy_quote_net_usd
    return float(y_net / (1.0 - f_evm))


def _compute_caps(
    evm_pool: EvmPool,
    levels: Sequence[Tuple[float, float]],
    canonical_side: str,
    evm_fee_bp: float,
    max_notional_usd: float,
    max_pool_fraction: float,
) -> Tuple[float, float, float]:
    f_evm = evm_fee_bp * 1e-4
    if not levels:
        return (0.0, 0.0, 0.0)

    core_top_px = levels[0][0]
    total_core_qty = float(sum(sz for _, sz in levels))
    total_core_notional = float(sum(px * sz for px, sz in levels))

    # Pool cap
    if evm_pool.pool_type == "concentrated_liquidity":
        if canonical_side == "buy_evm_sell_core":
            raw_pool_cap = evm_pool.max_buy_quote_net_usd / (1.0 - f_evm)
            pool_cap_usd = max_pool_fraction * raw_pool_cap * (1.0 - 1e-9)
        else:
            max_base = max_pool_fraction * (evm_pool.max_sell_base_net_qty / (1.0 - f_evm)) * (1.0 - 1e-9)
            walked = _walk_cost_for_base_qty(levels, max_base)
            pool_cap_usd = walked if math.isfinite(walked) else max(total_core_notional, max_base * core_top_px)
    else:
        if canonical_side == "sell_evm_buy_core":
            max_base = max_pool_fraction * evm_pool.reserve_base
            walked = _walk_cost_for_base_qty(levels, max_base)
            base_cap_usd = walked if math.isfinite(walked) else (max_base * core_top_px)
            pool_cap_usd = min(max_pool_fraction * evm_pool.reserve_quote, base_cap_usd)
        else:
            pool_cap_usd = max_pool_fraction * evm_pool.reserve_quote

    # Core depth cap (exact maximum size_usd achieving a full Core L2 fill)
    if canonical_side == "sell_evm_buy_core":
        core_depth_cap_usd = total_core_notional * (1.0 - 1e-9)
    else:
        core_depth_cap_usd = (
            _size_usd_for_core_base_qty(
                evm_pool, canonical_side, core_top_px, evm_fee_bp, total_core_qty, levels=levels
            )
            * (1.0 - 1e-9)
        )

    effective_cap = max(
        0.0, min(float(max_notional_usd), float(pool_cap_usd), float(core_depth_cap_usd))
    )
    return (float(pool_cap_usd), float(core_depth_cap_usd), float(effective_cap))


def _is_structurally_feasible(res: CrossDomainArbResult) -> bool:
    return not any(r in _STRUCTURAL_REJECTIONS for r in res.rejection_reasons)


def optimal_cross_domain_size(
    coin: str,
    evm_pool: EvmPool,
    core_l2_levels: Union[Sequence[LevelInput], CoreL2Book],
    side: str,
    evm_fee_bp: float,
    core_fee_bp: float,
    gas_usd: float,
    delay_ms: float,
    ann_vol: float,
    z_adverse: float,
    flash_fee_bp: float = 0.0,
    min_order_usd: float = MIN_ORDER_USD,
    max_notional_usd: float = 100_000.0,
    max_pool_fraction: float = 0.25,
    *,
    quote_age_ms: Optional[float] = 0.0,
    max_quote_age_ms: float = DEFAULT_MAX_QUOTE_AGE_MS,
    max_skew_ms: float = 0.0,
    now_ms: Optional[int] = None,
    evm_quote_ms: Optional[int] = None,
    core_quote_ms: Optional[int] = None,
    leg_fail_prob: float = 0.0,
    max_core_slippage_bp: Optional[float] = None,
    grid_points: int = 64,
    golden_iters: int = 40,
) -> OptimalSizeResult:
    """Deterministically maximize net expected USD profit over feasible trade sizes.

    Uses a breakpoint-aware coarse grid (log-spaced + linear + exact L2 level
    cumulative depth kinks) followed by two-sided golden-section refinement,
    strictly respecting `min_order_usd`, `max_notional_usd` (as a real walked-cost
    USD cap in both directions), `max_pool_fraction`, and HyperCore L2 book depth caps.
    """
    canonical_side = _normalize_side(side)
    if not (math.isfinite(max_notional_usd) and max_notional_usd >= 0.0):
        raise ValueError(
            f"max_notional_usd must be finite and >= 0, got {max_notional_usd!r}"
        )
    if not (math.isfinite(max_pool_fraction) and 0.0 < max_pool_fraction <= 1.0):
        raise ValueError(
            f"max_pool_fraction must be in (0, 1], got {max_pool_fraction!r}"
        )
    if grid_points < 4:
        raise ValueError(f"grid_points must be >= 4, got {grid_points!r}")
    if golden_iters < 1:
        raise ValueError(f"golden_iters must be >= 1, got {golden_iters!r}")

    levels, _ = _extract_side_levels(core_l2_levels, canonical_side)
    pool_cap_usd, core_depth_cap_usd, upper = _compute_caps(
        evm_pool, levels, canonical_side, evm_fee_bp, max_notional_usd, max_pool_fraction
    )

    n_evals = 0

    def _eval(sz: float) -> CrossDomainArbResult:
        nonlocal n_evals
        n_evals += 1
        return evaluate_cross_domain_arb(
            coin=coin,
            evm_pool=evm_pool,
            core_l2_levels=core_l2_levels,
            side=canonical_side,
            size_usd=sz,
            evm_fee_bp=evm_fee_bp,
            core_fee_bp=core_fee_bp,
            gas_usd=gas_usd,
            delay_ms=delay_ms,
            ann_vol=ann_vol,
            z_adverse=z_adverse,
            flash_fee_bp=flash_fee_bp,
            min_order_usd=min_order_usd,
            quote_age_ms=quote_age_ms,
            max_quote_age_ms=max_quote_age_ms,
            max_skew_ms=max_skew_ms,
            now_ms=now_ms,
            evm_quote_ms=evm_quote_ms,
            core_quote_ms=core_quote_ms,
            leg_fail_prob=leg_fail_prob,
            max_core_slippage_bp=max_core_slippage_bp,
            max_notional_usd=max_notional_usd,
        )

    lower = float(min_order_usd)
    if upper < lower or not levels:
        probe_sz = min(lower, max_notional_usd) if max_notional_usd > 0.0 else 0.0
        probe = _eval(probe_sz)
        return OptimalSizeResult(
            coin=coin,
            side=canonical_side,
            optimal_size_usd=0.0,
            net_usd=0.0,
            net_bp=0.0,
            pool_cap_usd=pool_cap_usd,
            core_depth_cap_usd=core_depth_cap_usd,
            effective_cap_usd=upper,
            evaluation=probe,
            n_evaluations=n_evals,
        )

    # Build deterministic candidate set: boundaries + log grid + linear grid + exact L2 kinks
    cand_set: List[float] = [lower, upper]
    if upper > lower:
        n_log = max(2, grid_points // 2)
        n_lin = max(2, grid_points - n_log)
        if lower > 0.0:
            cand_set.extend(
                float(x) for x in np.geomspace(lower, upper, num=n_log)
            )
        cand_set.extend(float(x) for x in np.linspace(lower, upper, num=n_lin))

        # Add exact L2 cumulative depth breakpoints mapped to size_usd
        core_top_px = levels[0][0]
        cum_qty = 0.0
        cum_usd = 0.0
        for px, sz in levels:
            cum_qty += sz
            cum_usd += px * sz
            if canonical_side == "sell_evm_buy_core":
                kink_sz = cum_usd
            else:
                kink_sz = _size_usd_for_core_base_qty(
                    evm_pool, canonical_side, core_top_px, evm_fee_bp, cum_qty, levels=levels
                )
            if math.isfinite(kink_sz) and lower <= kink_sz <= upper:
                cand_set.append(kink_sz * (1.0 - 1e-9))

    # Deduplicate and sort strictly ascending within [lower, upper]
    sorted_raw = sorted(min(upper, max(lower, x)) for x in cand_set if math.isfinite(x))
    candidates: List[float] = []
    for x in sorted_raw:
        if not candidates or (x - candidates[-1]) > 1e-9 * max(1.0, x):
            candidates.append(x)

    evals = [_eval(x) for x in candidates]

    def _score(r: CrossDomainArbResult) -> float:
        if not _is_structurally_feasible(r) or not math.isfinite(r.net_usd):
            return -math.inf
        return r.net_usd

    scores = [_score(r) for r in evals]
    best_idx = int(np.argmax(scores))
    best_eval = evals[best_idx]
    best_score = scores[best_idx]

    # If the entire search range is structurally infeasible (e.g., stale quote), return cleanly
    if not math.isfinite(best_score):
        return OptimalSizeResult(
            coin=coin,
            side=canonical_side,
            optimal_size_usd=0.0,
            net_usd=0.0,
            net_bp=0.0,
            pool_cap_usd=pool_cap_usd,
            core_depth_cap_usd=core_depth_cap_usd,
            effective_cap_usd=upper,
            evaluation=best_eval,
            n_evaluations=n_evals,
        )

    def _golden_refine(a: float, b: float) -> CrossDomainArbResult:
        left, right = a, b
        x1 = right - _GOLDEN_INV_PHI * (right - left)
        x2 = left + _GOLDEN_INV_PHI * (right - left)
        r1 = _eval(x1)
        r2 = _eval(x2)
        s1 = _score(r1)
        s2 = _score(r2)
        best_local = r1 if s1 >= s2 else r2
        best_local_s = max(s1, s2)

        for _ in range(golden_iters):
            if (right - left) <= 1e-8 * max(1.0, right):
                break
            if s1 >= s2:
                right = x2
                x2, r2, s2 = x1, r1, s1
                x1 = right - _GOLDEN_INV_PHI * (right - left)
                r1 = _eval(x1)
                s1 = _score(r1)
                if s1 > best_local_s:
                    best_local, best_local_s = r1, s1
            else:
                left = x1
                x1, r1, s1 = x2, r2, s2
                x2 = left + _GOLDEN_INV_PHI * (right - left)
                r2 = _eval(x2)
                s2 = _score(r2)
                if s2 > best_local_s:
                    best_local, best_local_s = r2, s2

        mid_r = _eval(0.5 * (left + right))
        if _score(mid_r) > best_local_s:
            best_local = mid_r
        return best_local

    # Refine both intervals adjacent to best grid/kink point (captures interior & kink-side maxima)
    brackets: List[Tuple[float, float]] = []
    if best_idx > 0:
        brackets.append((candidates[best_idx - 1], candidates[best_idx]))
    if best_idx + 1 < len(candidates):
        brackets.append((candidates[best_idx], candidates[best_idx + 1]))

    for a, b in brackets:
        if b > a:
            cand_r = _golden_refine(a, b)
            cand_s = _score(cand_r)
            if cand_s > best_score:
                best_eval = cand_r
                best_score = cand_s

    if not best_eval.accepted:
        return OptimalSizeResult(
            coin=coin,
            side=canonical_side,
            optimal_size_usd=0.0,
            net_usd=0.0,
            net_bp=0.0,
            pool_cap_usd=pool_cap_usd,
            core_depth_cap_usd=core_depth_cap_usd,
            effective_cap_usd=upper,
            evaluation=best_eval,
            n_evaluations=n_evals,
        )

    return OptimalSizeResult(
        coin=coin,
        side=canonical_side,
        optimal_size_usd=float(best_eval.size_usd),
        net_usd=float(best_eval.net_usd),
        net_bp=float(best_eval.net_bp),
        pool_cap_usd=pool_cap_usd,
        core_depth_cap_usd=core_depth_cap_usd,
        effective_cap_usd=upper,
        evaluation=best_eval,
        n_evaluations=n_evals,
    )


# ---------------------------------------------------------------------------
# Strict Chronological Causal Stream Simulator
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CrossDomainEvent:
    """Single chronological market-state observation for cross-domain simulation."""

    timestamp_ms: int
    coin: str
    evm_pool: EvmPool
    core_bids: Tuple[Tuple[float, float], ...]
    core_asks: Tuple[Tuple[float, float], ...]
    evm_quote_ms: Optional[int] = None
    core_quote_ms: Optional[int] = None
    evm_fee_bp: Optional[float] = None
    core_fee_bp: Optional[float] = None
    gas_usd: Optional[float] = None
    delay_ms: Optional[float] = None
    ann_vol: Optional[float] = None
    z_adverse: Optional[float] = None
    flash_fee_bp: Optional[float] = None


@dataclass(frozen=True)
class SimulationStep:
    """Per-event causal simulator decision and accounting record."""

    index: int
    timestamp_ms: int
    coin: str
    side: Optional[str]
    size_usd: float
    net_usd: float
    net_bp: float
    gross_edge_usd: float
    total_cost_usd: float
    latency_drag_usd: float
    ann_vol_used: float
    quote_age_ms: float
    cumulative_net_usd: float
    accepted: bool
    rejection_reasons: Tuple[str, ...]
    evaluation: Optional[CrossDomainArbResult]


@dataclass(frozen=True)
class SimulationSummary:
    """Aggregate causal simulation report."""

    steps: Tuple[SimulationStep, ...]
    n_events: int
    n_trades: int
    n_rejected: int
    total_notional_usd: float
    total_gross_edge_usd: float
    total_evm_impact_usd: float
    total_core_impact_usd: float
    total_fees_usd: float
    total_gas_usd: float
    total_latency_drag_usd: float
    total_leg_risk_usd: float
    total_net_usd: float
    mean_net_bp: float
    max_drawdown_usd: float
    profit_factor: float
    rejection_counts: Dict[str, int]


class _CausalVolTracker:
    """Strictly causal per-coin annualized EWMA volatility tracker."""

    def __init__(self, alpha: float, min_obs: int, default_vol: float) -> None:
        self._alpha = float(alpha)
        self._min_obs = int(min_obs)
        self._default_vol = float(default_vol)
        self._last_mid: Dict[str, float] = {}
        self._last_ts: Dict[str, int] = {}
        self._ewma_var: Dict[str, float] = {}
        self._obs_count: Dict[str, int] = {}

    def update_and_get(self, coin: str, mid_px: float, ts_ms: int) -> float:
        if math.isfinite(mid_px) and mid_px > 0.0:
            if coin in self._last_mid:
                dt_ms = ts_ms - self._last_ts[coin]
                if dt_ms > 0:
                    prev_mid = self._last_mid[coin]
                    log_r = math.log(mid_px / prev_mid)
                    dt_s = dt_ms / 1_000.0
                    ann_var = (log_r * log_r) * (SECONDS_PER_YEAR / dt_s)
                    # Clamp instantaneous variance to plausible [5%, 500%]^2 band
                    ann_var = min(25.0, max(0.0025, ann_var))
                    if coin in self._ewma_var:
                        self._ewma_var[coin] = (
                            self._alpha * ann_var
                            + (1.0 - self._alpha) * self._ewma_var[coin]
                        )
                    else:
                        self._ewma_var[coin] = ann_var
                    self._obs_count[coin] = self._obs_count.get(coin, 0) + 1
            self._last_mid[coin] = mid_px
            self._last_ts[coin] = ts_ms

        if self._obs_count.get(coin, 0) >= self._min_obs and coin in self._ewma_var:
            return float(math.sqrt(self._ewma_var[coin]))
        return self._default_vol


def simulate_cross_domain_stream(
    events: Sequence[CrossDomainEvent],
    *,
    evm_fee_bp: float = 30.0,
    core_fee_bp: float = HL_PERP_TAKER_BP,
    gas_usd: float = 0.25,
    delay_ms: float = 2_000.0,
    default_ann_vol: float = 0.80,
    z_adverse: float = 1.0,
    flash_fee_bp: float = 0.0,
    min_order_usd: float = MIN_ORDER_USD,
    max_notional_usd: float = 100_000.0,
    max_pool_fraction: float = 0.25,
    max_quote_age_ms: float = DEFAULT_MAX_QUOTE_AGE_MS,
    max_skew_ms: float = 0.0,
    fixed_size_usd: Optional[float] = None,
    leg_fail_prob: float = 0.0,
    max_core_slippage_bp: Optional[float] = None,
    cooldown_ms: float = 0.0,
    vol_ewma_alpha: float = 0.15,
    vol_min_obs: int = 5,
) -> SimulationSummary:
    """Strictly chronological causal simulator over a stream of cross-domain events.

    Enforces:
      - No future peek (event `i` depends solely on `events[:i+1]`).
      - Missing source timestamps (`evm_quote_ms` / `evm_pool.timestamp_ms` or
        `core_quote_ms`) are strictly rejected (`missing_timestamp`, `stale_quote`)
        and NEVER substituted with decision time.
      - Out-of-order stream or per-coin quote timestamps are rejected (`out_of_order`)
        without mutating causal state or sorting ahead.
      - Quotes older than `max_quote_age_ms` or future-dated beyond `max_skew_ms`
        relative to decision time are rejected (`stale_quote` / `future_quote`)
        BEFORE caching.
      - `max_notional_usd` is enforced as a real walked-cost USD cap in both
        optimized and fixed-size stream replays.
    """
    if not (math.isfinite(max_quote_age_ms) and max_quote_age_ms >= 0.0):
        raise ValueError(
            f"max_quote_age_ms must be finite and >= 0, got {max_quote_age_ms!r}"
        )
    if not (math.isfinite(max_skew_ms) and max_skew_ms >= 0.0):
        raise ValueError(f"max_skew_ms must be finite and >= 0, got {max_skew_ms!r}")
    if not (math.isfinite(max_notional_usd) and max_notional_usd >= 0.0):
        raise ValueError(
            f"max_notional_usd must be finite and >= 0, got {max_notional_usd!r}"
        )
    if fixed_size_usd is not None and not (
        math.isfinite(fixed_size_usd) and fixed_size_usd >= 0.0
    ):
        raise ValueError(
            f"fixed_size_usd must be finite and >= 0, got {fixed_size_usd!r}"
        )
    if not (math.isfinite(cooldown_ms) and cooldown_ms >= 0.0):
        raise ValueError(f"cooldown_ms must be finite and >= 0, got {cooldown_ms!r}")
    if not (math.isfinite(vol_ewma_alpha) and 0.0 < vol_ewma_alpha <= 1.0):
        raise ValueError(
            f"vol_ewma_alpha must be in (0, 1], got {vol_ewma_alpha!r}"
        )

    vol_tracker = _CausalVolTracker(
        alpha=vol_ewma_alpha, min_obs=vol_min_obs, default_vol=default_ann_vol
    )

    last_stream_ts: Optional[int] = None
    last_evm_ts: Dict[str, int] = {}
    last_core_ts: Dict[str, int] = {}
    last_trade_ts: Dict[str, int] = {}

    steps: List[SimulationStep] = []
    rejection_counts: Dict[str, int] = {}

    cum_net = 0.0
    peak_net = 0.0
    max_dd = 0.0
    n_trades = 0
    total_notional = 0.0
    total_gross = 0.0
    total_evm_imp = 0.0
    total_core_imp = 0.0
    total_fees = 0.0
    total_gas = 0.0
    total_lat = 0.0
    total_leg_risk = 0.0
    gross_wins = 0.0
    gross_losses = 0.0
    net_bps_list: List[float] = []

    def _record_rejection(
        idx: int,
        ev: CrossDomainEvent,
        reasons: Tuple[str, ...],
        *,
        quote_age: float,
        ann_vol_used: float,
        side: Optional[str] = None,
        evaluation: Optional[CrossDomainArbResult] = None,
    ) -> None:
        for r in reasons:
            rejection_counts[r] = rejection_counts.get(r, 0) + 1
        steps.append(
            SimulationStep(
                index=idx,
                timestamp_ms=ev.timestamp_ms if ev.timestamp_ms is not None else -1,
                coin=ev.coin,
                side=side,
                size_usd=0.0,
                net_usd=0.0,
                net_bp=0.0,
                gross_edge_usd=0.0,
                total_cost_usd=0.0,
                latency_drag_usd=0.0,
                ann_vol_used=ann_vol_used,
                quote_age_ms=quote_age,
                cumulative_net_usd=cum_net,
                accepted=False,
                rejection_reasons=reasons,
                evaluation=evaluation,
            )
        )

    for idx, ev in enumerate(events):
        # 1. Strict stream timestamp presence and chronological ordering (never sort ahead)
        if ev.timestamp_ms is None:
            _record_rejection(
                idx,
                ev,
                ("missing_timestamp", "stale_quote"),
                quote_age=math.nan,
                ann_vol_used=float(ev.ann_vol if ev.ann_vol is not None else default_ann_vol),
            )
            continue
        if last_stream_ts is not None and ev.timestamp_ms < last_stream_ts:
            _record_rejection(
                idx,
                ev,
                ("out_of_order",),
                quote_age=math.nan,
                ann_vol_used=float(ev.ann_vol if ev.ann_vol is not None else default_ann_vol),
            )
            continue
        last_stream_ts = ev.timestamp_ms

        evm_ts = ev.evm_quote_ms if ev.evm_quote_ms is not None else ev.evm_pool.timestamp_ms
        core_ts = ev.core_quote_ms

        # Never silently substitute decision time (`ev.timestamp_ms`) for missing source timestamps
        if evm_ts is None or core_ts is None:
            _record_rejection(
                idx,
                ev,
                ("missing_timestamp", "stale_quote"),
                quote_age=math.nan,
                ann_vol_used=float(ev.ann_vol if ev.ann_vol is not None else default_ann_vol),
            )
            continue

        # 2. Per-coin quote timestamp monotonicity
        if (ev.coin in last_evm_ts and evm_ts < last_evm_ts[ev.coin]) or (
            ev.coin in last_core_ts and core_ts < last_core_ts[ev.coin]
        ):
            _record_rejection(
                idx,
                ev,
                ("out_of_order",),
                quote_age=float(max(ev.timestamp_ms - evm_ts, ev.timestamp_ms - core_ts)),
                ann_vol_used=float(ev.ann_vol if ev.ann_vol is not None else default_ann_vol),
            )
            continue

        evm_age = float(ev.timestamp_ms - evm_ts)
        core_age = float(ev.timestamp_ms - core_ts)
        quote_age = max(evm_age, core_age)

        # 3. Future-dated quotes violate causality (reject BEFORE caching timestamps)
        if evm_age < -max_skew_ms or core_age < -max_skew_ms:
            _record_rejection(
                idx,
                ev,
                ("future_quote", "stale_quote"),
                quote_age=min(evm_age, core_age),
                ann_vol_used=float(ev.ann_vol if ev.ann_vol is not None else default_ann_vol),
            )
            continue

        last_evm_ts[ev.coin] = evm_ts
        last_core_ts[ev.coin] = core_ts

        # 4. Quote freshness check
        if quote_age > max_quote_age_ms:
            _record_rejection(
                idx,
                ev,
                ("stale_quote",),
                quote_age=quote_age,
                ann_vol_used=float(ev.ann_vol if ev.ann_vol is not None else default_ann_vol),
            )
            continue

        # 5. Strictly causal Core mid & volatility update
        core_book = CoreL2Book(
            bids=tuple((float(p), float(s)) for p, s in ev.core_bids),
            asks=tuple((float(p), float(s)) for p, s in ev.core_asks),
            timestamp_ms=core_ts,
        )
        causal_vol = vol_tracker.update_and_get(ev.coin, core_book.mid, core_ts)
        eff_vol = float(ev.ann_vol) if ev.ann_vol is not None else causal_vol

        # 6. Per-coin cooldown gate (optional non-atomic in-flight guard)
        if (
            cooldown_ms > 0.0
            and ev.coin in last_trade_ts
            and (ev.timestamp_ms - last_trade_ts[ev.coin]) < cooldown_ms
        ):
            _record_rejection(
                idx,
                ev,
                ("cooldown_active",),
                quote_age=quote_age,
                ann_vol_used=eff_vol,
            )
            continue

        eff_evm_fee = float(ev.evm_fee_bp if ev.evm_fee_bp is not None else evm_fee_bp)
        eff_core_fee = float(ev.core_fee_bp if ev.core_fee_bp is not None else core_fee_bp)
        eff_gas = float(ev.gas_usd if ev.gas_usd is not None else gas_usd)
        eff_delay = float(ev.delay_ms if ev.delay_ms is not None else delay_ms)
        eff_z = float(ev.z_adverse if ev.z_adverse is not None else z_adverse)
        eff_flash = float(ev.flash_fee_bp if ev.flash_fee_bp is not None else flash_fee_bp)

        # 7. Evaluate both cross-domain directions causally
        side_evals: List[CrossDomainArbResult] = []
        for s_name in VALID_SIDES:
            if fixed_size_usd is not None:
                res = evaluate_cross_domain_arb(
                    coin=ev.coin,
                    evm_pool=ev.evm_pool,
                    core_l2_levels=core_book,
                    side=s_name,
                    size_usd=fixed_size_usd,
                    evm_fee_bp=eff_evm_fee,
                    core_fee_bp=eff_core_fee,
                    gas_usd=eff_gas,
                    delay_ms=eff_delay,
                    ann_vol=eff_vol,
                    z_adverse=eff_z,
                    flash_fee_bp=eff_flash,
                    min_order_usd=min_order_usd,
                    quote_age_ms=quote_age,
                    max_quote_age_ms=max_quote_age_ms,
                    max_skew_ms=max_skew_ms,
                    leg_fail_prob=leg_fail_prob,
                    max_core_slippage_bp=max_core_slippage_bp,
                    max_notional_usd=max_notional_usd,
                )
            else:
                opt = optimal_cross_domain_size(
                    coin=ev.coin,
                    evm_pool=ev.evm_pool,
                    core_l2_levels=core_book,
                    side=s_name,
                    evm_fee_bp=eff_evm_fee,
                    core_fee_bp=eff_core_fee,
                    gas_usd=eff_gas,
                    delay_ms=eff_delay,
                    ann_vol=eff_vol,
                    z_adverse=eff_z,
                    flash_fee_bp=eff_flash,
                    min_order_usd=min_order_usd,
                    max_notional_usd=max_notional_usd,
                    max_pool_fraction=max_pool_fraction,
                    quote_age_ms=quote_age,
                    max_quote_age_ms=max_quote_age_ms,
                    max_skew_ms=max_skew_ms,
                    leg_fail_prob=leg_fail_prob,
                    max_core_slippage_bp=max_core_slippage_bp,
                )
                res = opt.evaluation
            side_evals.append(res)

        # Deterministic selection: accepted beats rejected; among rejected sides surface
        # unresolved unwind diagnostics first, then higher net_usd, then buy_evm_sell_core on tie
        def _rank_key(r: CrossDomainArbResult) -> Tuple[int, int, float, int]:
            val = r.net_usd if math.isfinite(r.net_usd) else -math.inf
            tie = 1 if r.side == "buy_evm_sell_core" else 0
            return (1 if r.accepted else 0, 1 if r.unwind_unresolved else 0, val, tie)

        chosen = max(side_evals, key=_rank_key)

        if not chosen.accepted:
            _record_rejection(
                idx,
                ev,
                chosen.rejection_reasons,
                quote_age=quote_age,
                ann_vol_used=eff_vol,
                side=chosen.side,
                evaluation=chosen,
            )
            continue

        # 8. Book accepted causal trade
        n_trades += 1
        last_trade_ts[ev.coin] = ev.timestamp_ms
        cum_net += chosen.net_usd
        if cum_net > peak_net:
            peak_net = cum_net
        dd = peak_net - cum_net
        if dd > max_dd:
            max_dd = dd

        if chosen.net_usd > 0.0:
            gross_wins += chosen.net_usd
        else:
            gross_losses += -chosen.net_usd

        total_notional += chosen.size_usd
        total_gross += chosen.gross_edge_usd
        total_evm_imp += chosen.evm_impact_usd
        total_core_imp += chosen.core_impact_usd
        total_fees += chosen.evm_fee_usd + chosen.core_fee_usd + chosen.flash_fee_usd
        total_gas += chosen.gas_usd
        total_lat += chosen.latency_drag_usd
        total_leg_risk += chosen.leg_risk_usd
        net_bps_list.append(chosen.net_bp)

        total_cost = (
            chosen.evm_impact_usd
            + chosen.evm_fee_usd
            + chosen.core_impact_usd
            + chosen.core_fee_usd
            + chosen.flash_fee_usd
            + chosen.gas_usd
            + chosen.latency_drag_usd
            + chosen.leg_risk_usd
        )
        steps.append(
            SimulationStep(
                index=idx,
                timestamp_ms=ev.timestamp_ms,
                coin=ev.coin,
                side=chosen.side,
                size_usd=chosen.size_usd,
                net_usd=chosen.net_usd,
                net_bp=chosen.net_bp,
                gross_edge_usd=chosen.gross_edge_usd,
                total_cost_usd=float(total_cost),
                latency_drag_usd=chosen.latency_drag_usd,
                ann_vol_used=eff_vol,
                quote_age_ms=quote_age,
                cumulative_net_usd=float(cum_net),
                accepted=True,
                rejection_reasons=(),
                evaluation=chosen,
            )
        )

    if gross_losses > 0.0:
        pf = float(gross_wins / gross_losses)
    elif gross_wins > 0.0:
        pf = math.inf
    else:
        pf = 0.0

    mean_bp = float(np.mean(net_bps_list)) if net_bps_list else 0.0

    return SimulationSummary(
        steps=tuple(steps),
        n_events=len(events),
        n_trades=n_trades,
        n_rejected=len(events) - n_trades,
        total_notional_usd=float(total_notional),
        total_gross_edge_usd=float(total_gross),
        total_evm_impact_usd=float(total_evm_imp),
        total_core_impact_usd=float(total_core_imp),
        total_fees_usd=float(total_fees),
        total_gas_usd=float(total_gas),
        total_latency_drag_usd=float(total_lat),
        total_leg_risk_usd=float(total_leg_risk),
        total_net_usd=float(cum_net),
        mean_net_bp=mean_bp,
        max_drawdown_usd=float(max_dd),
        profit_factor=pf,
        rejection_counts=rejection_counts,
    )


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   HyperEVM Read-Precompile 0x...0800 + CoreWriter 0x3333...3333
#   Delayed-Execution Volatility-Buffer Pricing + Drift Hard-Block
# ---------------------------------------------------------------------------

_W33_PRECOMPILE_ALLOWLIST = frozenset(
    f"0x000000000000000000000000000000000000080{h}" for h in "0123456789abcde"
)
_W33_SECONDS_PER_YEAR_MS: int = 365 * 86_400 * 1_000
_W33_DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_BLOCKED_DRIFT_TOKENS = frozenset({
    "drift",
    "drift_v2",
    "driftv2",
    "drift-v2",
    "drift_protocol",
    "driftprotocol",
    _W33_DRIFT_PROGRAM_ID.lower(),
})
_W33_RISK_REDUCTION_INTENTS = frozenset({
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
    "EMERGENCY_CLOSE",
    "STOP_EXIT",
    "CLOSE",
    "DELEVER",
    "RISK_REDUCTION",
})


def _w33_is_drift_blocked(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in _W33_BLOCKED_DRIFT_TOKENS or _W33_DRIFT_PROGRAM_ID.lower() in norm:
        return True
    tokens: List[str] = []
    buf: List[str] = []
    for ch in norm:
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            tokens.append("".join(buf))
            buf.clear()
    if buf:
        tokens.append("".join(buf))
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in tokens)


def _w33_rat_norm(num: int, den: int) -> Tuple[int, int]:
    if den == 0:
        raise ValueError("Zero denominator in exact rational arithmetic")
    if den < 0:
        num, den = -num, -den
    if num == 0:
        return 0, 1
    g = math.gcd(abs(num), den)
    return num // g, den // g


def _w33_parse_dec_str(raw: str, name: str) -> Tuple[int, int]:
    s = raw.strip()
    if not s:
        raise ValueError(f"{name} cannot be empty")
    if s.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        raise ValueError(f"{name} must be finite, got {raw!r}")
    sign = -1 if s[0] == "-" else 1
    if s[0] in "+-":
        s = s[1:]
    if not s:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    exp = 0
    if "e" in s or "E" in s:
        idx = s.lower().find("e")
        mant, exp_s = s[:idx], s[idx + 1 :]
        try:
            exp = int(exp_s)
        except ValueError as exc:
            raise ValueError(f"{name} has invalid exponent: {raw!r}") from exc
    else:
        mant = s
    if mant.count(".") > 1:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    int_p, frac_p = mant.split(".", 1) if "." in mant else (mant, "")
    digits = int_p + frac_p
    if not digits or not digits.isdigit():
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    scale_exp = exp - len(frac_p)
    num = sign * int(digits)
    if scale_exp >= 0:
        return _w33_rat_norm(num * (10**scale_exp), 1)
    return _w33_rat_norm(num, 10 ** (-scale_exp))


def _w33_parse_rat(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
) -> Tuple[int, int]:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, (int, np.integer)):
        num, den = int(value), 1
    elif hasattr(value, "is_finite") and hasattr(value, "as_integer_ratio"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = value.as_integer_ratio()
    elif isinstance(value, str):
        num, den = _w33_parse_dec_str(value, name)
    elif isinstance(value, (float, np.floating)):
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = _w33_parse_dec_str(repr(fv), name)
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")
    num, den = _w33_rat_norm(num, den)
    if not allow_negative and num < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if not allow_zero and num == 0:
        raise ValueError(f"{name} must be non-zero, got {value!r}")
    return num, den


def _w33_rat_add(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[1] + b[0] * a[1], a[1] * b[1])


def _w33_rat_sub(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[1] - b[0] * a[1], a[1] * b[1])


def _w33_rat_mul(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[0], a[1] * b[1])


def _w33_rat_cmp(a: Tuple[int, int], b: Tuple[int, int]) -> int:
    lhs = a[0] * b[1]
    rhs = b[0] * a[1]
    return -1 if lhs < rhs else (1 if lhs > rhs else 0)


def _w33_rat_sqrt_ceil(num: int, den: int, scale_exp: int = 12) -> Tuple[int, int]:
    """Exact conservative ceiling square root of non-negative num/den at 10^-scale_exp precision."""
    if num < 0 or den <= 0:
        raise ValueError("sqrt_ceil requires num >= 0 and den > 0")
    if num == 0:
        return 0, 1
    scale = 10**scale_exp
    rad = -(-(num * scale * scale) // den)
    root = math.isqrt(rad)
    if root * root < rad:
        root += 1
    return _w33_rat_norm(root, scale)


def _w33_rat_str(r: Tuple[int, int], places: int = 4, *, round_ceil: bool = False) -> str:
    num, den = r
    neg = num < 0
    abs_n = abs(num)
    scale = 10**places
    scaled = abs_n * scale
    if round_ceil and not neg:
        q = 0 if scaled == 0 else -((-scaled) // den)
    else:
        q, rem = divmod(scaled, den)
        if 2 * rem > den or (2 * rem == den and (q % 2 == 1)):
            q += 1
    if q == 0:
        return "0"
    whole, frac = divmod(q, scale)
    prefix = "-" if neg else ""
    if places == 0 or frac == 0:
        return f"{prefix}{whole}"
    return f"{prefix}{whole}.{str(frac).rjust(places, '0').rstrip('0')}"


def _w33_check_clock(
    telemetry_ts_ms: Optional[int],
    now_ms: Optional[int],
    max_age_ms: int,
) -> Tuple[bool, Optional[int], str]:
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be non-negative int, got {max_age_ms!r}")
    if telemetry_ts_ms is None and now_ms is None:
        return True, None, "CLOCK_NOT_SUPPLIED"
    if telemetry_ts_ms is None or now_ms is None:
        return False, None, "INCOMPLETE_TELEMETRY_CLOCK"
    if isinstance(telemetry_ts_ms, bool) or not isinstance(telemetry_ts_ms, int) or telemetry_ts_ms < 0:
        raise ValueError(f"telemetry_ts_ms must be non-negative int, got {telemetry_ts_ms!r}")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError(f"now_ms must be non-negative int, got {now_ms!r}")
    age_ms = now_ms - telemetry_ts_ms
    if age_ms < 0:
        return False, age_ms, "FUTURE_TELEMETRY_FAIL_CLOSED"
    if age_ms > max_age_ms:
        return False, age_ms, "STALE_TELEMETRY_FAIL_CLOSED"
    return True, age_ms, "FRESH"


def apply_wave33_infra_overlay(
    *,
    gross_spread_bps: Any,
    notional_usd: Any = "10000",
    read_precompile_addr: str = HYPEREVM_READ_PRECOMPILE_ADDR,
    corewriter_addr: str = HYPEREVM_COREWRITER_ADDR,
    corewriter_delay_ms: int = 2_000,
    ann_vol_frac: Any = "0.85",
    z_adverse: Any = "1.645",
    evm_amm_fee_bps: Any = "5.0",
    hl_core_fee_bps: Any = "4.5",
    l2_walk_slippage_bps: Any = "2.0",
    flash_fee_bps: Any = "0.0",
    gas_cost_bps: Any = "0.5",
    tx_gas_units: int = 420_000,
    flash_provider: str = "morpho_blue",
    counterparty_venue: str = "hyperliquid",
    dex_venue: str = "hyperswap",
    min_net_bps: Any = "3.0",
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `hyperevm_arb`.

    Enforces:
      - Verified HyperEVM L1 Read-Precompile (`0x...0800..080e`) & CoreWriter (`0x3333...3333`) addresses
      - Exact conservative ceiling volatility-buffer pricing across CoreWriter async delay
      - HyperEVM 2.7M small-block safe gas limit & 100ms..10s CoreWriter delay bounds
      - Drift Protocol permanent hard-block & unconditional risk-reduction immunity
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: hyperevm_arb refuses live=True")
    if not isinstance(reduce_only, bool):
        raise ValueError(f"reduce_only must be bool, got {reduce_only!r}")
    if isinstance(corewriter_delay_ms, bool) or not isinstance(corewriter_delay_ms, int) or corewriter_delay_ms < 0:
        raise ValueError(f"corewriter_delay_ms must be non-negative int, got {corewriter_delay_ms!r}")
    if isinstance(tx_gas_units, bool) or not isinstance(tx_gas_units, int) or tx_gas_units < 21_000:
        raise ValueError(f"tx_gas_units must be int >= 21000, got {tx_gas_units!r}")

    gross_r = _w33_parse_rat(gross_spread_bps, "gross_spread_bps", allow_negative=False)
    notional_r = _w33_parse_rat(notional_usd, "notional_usd", allow_negative=False)
    vol_r = _w33_parse_rat(ann_vol_frac, "ann_vol_frac", allow_negative=False)
    z_r = _w33_parse_rat(z_adverse, "z_adverse", allow_negative=False)
    amm_r = _w33_parse_rat(evm_amm_fee_bps, "evm_amm_fee_bps", allow_negative=False)
    core_r = _w33_parse_rat(hl_core_fee_bps, "hl_core_fee_bps", allow_negative=False)
    slip_r = _w33_parse_rat(l2_walk_slippage_bps, "l2_walk_slippage_bps", allow_negative=False)
    fl_r = _w33_parse_rat(flash_fee_bps, "flash_fee_bps", allow_negative=False)
    gas_r = _w33_parse_rat(gas_cost_bps, "gas_cost_bps", allow_negative=False)
    hurdle_r = _w33_parse_rat(min_net_bps, "min_net_bps", allow_negative=False)

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    pre_norm = str(read_precompile_addr or "").strip().lower()
    cw_norm = str(corewriter_addr or "").strip().lower()
    drift_blocked = any(_w33_is_drift_blocked(x) for x in (flash_provider, counterparty_venue, dex_venue))

    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)
    if drift_blocked:
        raw_vetoes.append("DRIFT_PROTOCOL_BLOCKED")
    if pre_norm not in _W33_PRECOMPILE_ALLOWLIST:
        raw_vetoes.append("INVALID_HYPEREVM_READ_PRECOMPILE")
    if cw_norm != HYPEREVM_COREWRITER_ADDR.lower():
        raw_vetoes.append("INVALID_HYPEREVM_COREWRITER_ADDR")
    if corewriter_delay_ms < MIN_COREWRITER_DELAY_MS:
        raw_vetoes.append("COREWRITER_ZERO_DELAY_UNREALISTIC")
    if corewriter_delay_ms > MAX_COREWRITER_DELAY_MS:
        raw_vetoes.append("COREWRITER_DELAY_EXCEEDS_CAP")
    if tx_gas_units > HYPEREVM_SMALL_BLOCK_SAFE_GAS:
        raw_vetoes.append("HYPEREVM_SMALL_BLOCK_GAS_EXCEEDED")

    # Exact ceiling volatility buffer: z * sigma * sqrt_ceil(delay_ms / (365 * 86400 * 1000)) * 10000
    sqrt_t_r = _w33_rat_sqrt_ceil(corewriter_delay_ms, _W33_SECONDS_PER_YEAR_MS, scale_exp=12)
    delay_buf_r = _w33_rat_mul(_w33_rat_mul(_w33_rat_mul(z_r, vol_r), sqrt_t_r), (10_000, 1))

    pre_delay_cost_r = amm_r
    for c in (core_r, slip_r, fl_r, gas_r):
        pre_delay_cost_r = _w33_rat_add(pre_delay_cost_r, c)
    pre_delay_net_r = _w33_rat_sub(gross_r, pre_delay_cost_r)
    all_in_cost_r = _w33_rat_add(pre_delay_cost_r, delay_buf_r)
    net_edge_r = _w33_rat_sub(gross_r, all_in_cost_r)

    if _w33_rat_cmp(gross_r, delay_buf_r) <= 0:
        raw_vetoes.append("COREWRITER_DELAY_BUFFER_EXCEEDS_GROSS_SPREAD")
    if pre_delay_net_r[0] > 0 and net_edge_r[0] <= 0:
        raw_vetoes.append("THIN_ARB_ABSORBED_BY_COREWRITER_DELAY")
    if _w33_rat_cmp(net_edge_r, hurdle_r) < 0:
        raw_vetoes.append("NET_EDGE_BELOW_HURDLE")

    if risk_red:
        allowed = True
        eff_mult_r = (1, 1)
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult_r = (1, 1) if allowed else (0, 1)
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "ALLOW_COREWRITER_DELAY_BUFFERED_ARB" if allowed else "BLOCKED_ENTRY"

    eff_notional_r = _w33_rat_mul(notional_r, eff_mult_r)

    return {
        "strategy": "hyperevm_arb",
        "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "chain_id": HYPEREVM_CHAIN_ID,
        "order_intent": intent,
        "reduce_only": risk_red,
        "risk_reduction_bypass": risk_red,
        "allowed": allowed,
        "action": action,
        "read_precompile_verified": pre_norm in _W33_PRECOMPILE_ALLOWLIST,
        "corewriter_verified": cw_norm == HYPEREVM_COREWRITER_ADDR.lower(),
        "corewriter_delay_ms": int(corewriter_delay_ms),
        "tx_gas_units": int(tx_gas_units),
        "gross_spread_bps": _w33_rat_str(gross_r, 4),
        "pre_delay_net_bps": _w33_rat_str(pre_delay_net_r, 4),
        "corewriter_delay_buffer_bps": _w33_rat_str(delay_buf_r, 4, round_ceil=True),
        "all_in_cost_bps": _w33_rat_str(all_in_cost_r, 4, round_ceil=True),
        "net_edge_bps": _w33_rat_str(net_edge_r, 4),
        "drift_blocked": drift_blocked,
        "effective_size_mult": _w33_rat_str(eff_mult_r, 4),
        "base_notional_usd": _w33_rat_str(notional_r, 4),
        "effective_notional_usd": _w33_rat_str(eff_notional_r, 4),
        "telemetry_fresh": is_fresh,
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "veto_reasons": veto_reasons,
        "bypassed_vetoes": bypassed_vetoes,
    }
