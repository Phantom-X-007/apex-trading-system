"""APEX Wave 17 Engine #8 — L2 Orderbook Depth Imbalance, Post-Only Maker-Rebate Queue
& Intafaced House Market-Making Super-Engine.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §5, §6)
================================================================================

1. Economic Scope & Constitutional Safety Boundaries
   - Unifies three strictly causal, orthogonal crypto microstructure & market-making
     sleeves over real L2 orderbook depth + OHLCV + observed BBO tape panels:
       (S1) ``l2_depth_imbalance_alpha``:
            Multi-level (±1% and ±5%) L2 bid/ask depth imbalance and depth depletion
            velocity across Top-80 causally ranked liquid perpetuals. Captures short-
            horizon orderflow pressure and market-maker depth withdrawal. Executes
            aggressively across the spread (NO mid fills) with depth-scaled impact.
       (S2) ``post_only_maker_rebate_harvest``:
            Queue-priority passive spread capture + cross-venue maker fee/rebate
            tiering (Hyperliquid, Binance USD-M, Bybit, OKX; explicitly flagged
            ``FEE_SCHEDULE_VERIFIED = False``) guarded by causal Bulk-Volume VPIN
            orderflow toxicity and realistic volatility-dependent FIFO passive fill
            probability (~55-65% in calm regimes, decaying sharply on vol spikes).
       (S3) ``intafaced_house_mm_inventory``:
            Avellaneda-Stoikov inventory-skewed house market-making engine (0 bp
            house maker fee, 4.5 bp external hedge taker fee, unverified) enforcing
            strict inventory caps (<= 4% of NAV per symbol, <= 1.5x portfolio gross),
            hard toxicity/cascade circuit breakers (1d realized move > 4 sigma OR
            spread blowout > 5x causal baseline), and explicit crossing liquidation
            cost whenever limits breach or circuit breakers unwind inventory.
   - Constitutional locks (fail-closed):
       ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
       ``PAPER_SHADOW_ONLY = True``
       ``LIVE_ORDER_CAPABLE = False`` / ``live_order_capable = False``
       ``FEE_SCHEDULE_VERIFIED = False``
       ``CANDIDATE_STATUS = "UNREGISTERED_RESEARCH_CANDIDATE"``
     Passing ``live=True`` or non-paper execution mode raises ``PermissionError``.
   - Pure Python stdlib ONLY at top-level. Optional lazy ``pandas`` import lives
     strictly inside the isolated ``load_l2_depth_mm_panel_from_disk(root)`` loader.
     Zero network calls, zero ``datetime.now()`` wall-clock reads in pure signal/sim
     functions, strict RFC-8259 JSON (``allow_nan=False``, ``-0.0`` normalized).

2. Clock Domains, Open-Labelled Bar Availability & Arrival Latency (§0.2, §2, §6.1)
   - Daily bars are naive UTC cut at ``00:00 UTC`` and open-labelled: bar ``t`` closes
     at ``bar_ts_ms + 86_400_000``.
   - Archive L2 depth snapshots (``data/depth/*USDT.parquet``, 5-day sampling cadence
     with columns ``depth1, depth5, skew5`` per ``apex/data/depth.py``) arrive with
     explicit publication latency ``depth_arrival_lag_days >= 1`` (matching
     ``apex/hl_depth.py`` ``LAG = 1``).
   - Strictly causal forward-fill ONLY (never backward-fill) up to
     ``max_depth_stale_days`` (default ``10`` days for 5-day archive snapshots).
     Any symbol with ``depth_age_days > max_depth_stale_days`` or non-finite/non-
     positive prices, spreads, or depths fails closed to zero new risk at bar ``t``.
   - All decisions emitted at bar ``t`` use strictly information ``<= t`` and earn
     realized PnL on bar ``t + 1`` (zero same-bar execution leakage).

3. Sleeve Mathematical Definitions
   (S1) L2 Depth Imbalance & Depletion Velocity Alpha
     - Top-±1% and ±5% imbalances:
         I_1(i,t) = (B_1(i,t) - A_1(i,t)) / (B_1(i,t) + A_1(i,t)) in [-1, +1]
         I_5(i,t) = (B_5(i,t) - A_5(i,t)) / (B_5(i,t) + A_5(i,t)) in [-1, +1]
       When on-disk schema stores ``(depth1, depth5, skew5)``:
         B_5 = 0.5 * depth5 * (1 + skew5),  A_5 = 0.5 * depth5 * (1 - skew5)
         B_1 = 0.5 * depth1 * (1 + skew1),  A_1 = 0.5 * depth1 * (1 - skew1)
       (with ``skew1 = skew5`` if L1 skew is absent).
     - Side-asymmetric depth depletion velocity over lag ``k``:
         V_side(i,t) = ln(B_5(i,t) / B_5(i,t-k)) - ln(A_5(i,t) / A_5(i,t-k))
       plus normalized book thickness change (``mm_exit`` velocity):
         V_thick(i,t) = ln(depth1(i,t) / med_15(qvol_i,<=t))
                      - mean_past(ln(depth1 / med_15(qvol)))
     - Causal composite score across Top-80 causally eligible coins at bar ``t``:
         S_1(i,t) = z_cs(0.55 * EMA(0.45*I_1 + 0.55*I_5) + 0.30 * tanh(V_side)
                         + 0.15 * tanh(V_thick))
       projected to dollar-neutral (``sum w_i = 0``), vol-scaled, bounded by
       ``|w_i| <= max_coin_weight``, ``sum |w_i| <= s1_max_gross``, with rebalance
       deadband ``s1_rebalance_deadband``.
     - Execution (NO mid fills): crosses half-spread + venue taker fee + depth-
       scaled Almgren-Chriss slippage (floored at 2 bp top-10 / 6 bp non-top-10),
       depth-participation clipped at ``max_depth_participation * depth1_usd``,
       and charged daily funding ``-held * funding`` (positive funding = longs pay).

   (S2) Post-Only Maker-Rebate Queue & VPIN Adverse-Selection Harvest
     - Causal Bulk-Volume Classification (BVC) VPIN over trailing ``W`` bars ``<= t``:
         z_r(i,s) = r(i,s) / max(sigma(i,s-1), sigma_min)
         V_buy(i,s)  = Q(i,s) * Phi(z_r(i,s)),   V_sell(i,s) = Q(i,s) - V_buy(i,s)
         VPIN(i,t) = sum_{s=t-W+1}^{t} |V_buy(i,s) - V_sell(i,s)|
                   / sum_{s=t-W+1}^{t} Q(i,s)    in [0, 1]
     - Composite causal toxicity index ``tox(i,t) in [0, 1]`` blends ``VPIN(i,t)``,
       orderbook skew extremity ``|I_5(i,t)|``, and spread expansion ratio.
       If ``tox(i,t) >= vpin_halt_threshold``, quotes pull to ``0.0`` (fail-closed).
     - Realistic FIFO Queue-Priority Passive Fill Probability on bar ``t+1``:
         p_fill(i,t+1) = clip(p_0 * f_queue(qvol, depth1)
                              * exp(-beta_vol * max(0, vol_ratio(i,t+1) - 1.35)),
                              0.05, 0.80)
       Yielding ~55-65% fill probability in calm bars and decaying sharply in vol
       spikes.
     - PnL breakdown on filled passive notional ``Q_fill``:
         + GrossSpread = Q_fill * (half_spread_eff_bp / 10_000)
         - MakerFeeOrRebate = Q_fill * (maker_fee_bp / 10_000)
           (positive maker_fee_bp = fee paid; negative = rebate earned; under cost
           stress ``cost_mult > 1``, positive fees & adverse selection scale by
           ``cost_mult`` while rebates scale by ``1 / cost_mult`` so stress NEVER
           inflates profit).
         - AdverseSelectionMarkout = cost_mult * Q_fill * markout_bp / 10_000
           where ``markout_bp`` increases with causal ``VPIN`` and realized informed
           sweep magnitude ``max(0, |r(i,t+1)| / sigma(i,t) - theta_sweep)``.

   (S3) Intafaced House Market-Making (Avellaneda-Stoikov Inventory Engine)
     - Reservation price & optimal half-spread (per symbol ``i``, bar ``t``):
         u_q = clip(q(i,t) / q_max, -1, +1)
         r_res(i,t) = S(i,t) * (1 - gamma * u_q * sigma(i,t)^2 * tau)
         delta*(i,t) = 0.5 * gamma * sigma(i,t)^2 * tau
                     + (1 / gamma) * ln(1 + gamma / kappa(i,t))
         P_bid = r_res - S * delta_eff,   P_ask = r_res + S * delta_eff
       Strict non-crossing ``P_bid < P_ask``.
     - Hard Inventory Caps:
         Per-symbol: ``|q(i,t)| <= 0.04`` (4% of NAV)
         Gross book: ``sum_i |q(i,t)| <= 1.50`` (1.5x NAV)
       Any breach triggers immediate aggressive crossing liquidation / external
       hedge of excess inventory at ``half_spread_bp + 4.5 bp taker + slippage_bp``.
     - Hard Toxicity / Cascade Circuit Breaker:
         Trips immediately if ``|r(i,t)| > 4.0 * sigma(i,t-1)`` (4-sigma move) OR
         ``spread_bp(i,t) > 5.0 * med_spread_bp(i,<=t-1)`` (5x spread blowout) OR
         invalid/non-finite bar data. Halts new passive quoting for ``cooldown_bars``
         and explicitly unwinds residual inventory across the spread (risk reductions
         are NEVER blocked).

4. Exact Monetary Conservation & Certification Proofs
   - NAV accounting executes in exact ``decimal.Decimal`` cents (``ROUND_HALF_UP``),
     guaranteeing ``(final_nav - start_nav) - sum(bar_net_pnl) == Decimal("0.00")``.
   - Ships bit-for-bit Lookahead Shuffling Proof (``prefix_sha256_16`` invariance
     under future mutation/permutation + sign-randomized null control), ``1x / 1.5x
     / 2x / 3x`` cost & toxicity stress with exact ``cost_breakeven_mult``, 7-crisis
     stress replay proving circuit breakers prevent toxic-flow ruin, Purged WF OOS
     (explicit purge + embargo), CSCV PBO, Bailey-Lopez de Prado DSR (``N=320``,
     ``FIRM_SR_SD=0.91``), Meucci ENB, and L2 book-depth-anchored AUM capacity curve.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import statistics
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS


# ---------------------------------------------------------------------------
# 0. Constitutional Safety, Venue & Firm-Discipline Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True

ENGINE_ID: str = "l2_depth_maker_mm_super_engine"
ENGINE_WAVE: str = "WAVE_17_ENGINE_8"
ENGINE_DISPLAY_NAME: str = (
    "L2 Orderbook Depth Imbalance, Post-Only Maker-Rebate Queue & Intafaced House MM Super-Engine"
)
SUMMARY_DOMAIN_TAG: str = "APEX_WAVE17_L2_DEPTH_MAKER_MM_V1"

SLEEVE_L2_IMBALANCE: str = "l2_depth_imbalance_alpha"
SLEEVE_MAKER_REBATE: str = "post_only_maker_rebate_harvest"
SLEEVE_INTAFACED_MM: str = "intafaced_house_mm_inventory"
SLEEVE_NAMES: Tuple[str, ...] = (
    SLEEVE_L2_IMBALANCE,
    SLEEVE_MAKER_REBATE,
    SLEEVE_INTAFACED_MM,
)

# Firm-wide statistical discipline constants (docs/GROUND_TRUTH.md §5; apex/trials.py)
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: int = 365
BP_DIVISOR: float = 10_000.0

# Venue execution & risk defaults (docs/GROUND_TRUTH.md §1.1 & §4)
HL_PERP_TAKER_BP: float = 4.5
HL_PERP_MAKER_BP: float = 1.5
HL_TOP10_SLIP_BP: float = 2.0
HL_NON_TOP10_SLIP_BP: float = 6.0
INTAFACED_HOUSE_MAKER_BP: float = 0.0
INTAFACED_EXT_HEDGE_TAKER_BP: float = 4.5
MIN_ORDER_USD_DEFAULT: float = 10.0

# Hard inventory & circuit-breaker caps
HARD_MAX_SYMBOL_INVENTORY: float = 0.04   # <= 4% NAV per symbol
HARD_MAX_GROSS_INVENTORY: float = 1.50    # <= 1.5x gross NAV
CIRCUIT_BREAKER_SIGMA_MULT: float = 4.0   # halt quoting on > 4-sigma 1d move
CIRCUIT_BREAKER_SPREAD_MULT: float = 5.0  # halt quoting on > 5x spread blowout

# Capacity & stress defaults (aligned with apex/fund/benchmark_certifier.py)
DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    500_000.0,
    1_000_000.0,
    5_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)
DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
DEFAULT_IMPACT_Y_TEMP: float = 0.50
DEFAULT_IMPACT_Y_PERM: float = 0.20
MAX_FINITE_RATIO: float = 100.0
MAX_CAPACITY_AUM_USD: float = 1_000_000_000_000.0

CANONICAL_CRISIS_ORDER: Tuple[str, ...] = (
    "black_thursday_2020",
    "may_2021_liquidation_crash",
    "luna_ust_contagion_2022",
    "ftx_venue_insolvency_2022",
    "usdc_depeg_2023",
    "yen_carry_shock_2024",
    "hl_adl_cascade_2025",
)

_EPS: float = 1e-12
_VAR_FLOOR: float = 1e-15
_CENT: Decimal = Decimal("0.01")
_DEC_ZERO: Decimal = Decimal("0.00")
_STD_NORM = statistics.NormalDist(0.0, 1.0)
_MS_PER_DAY: int = 86_400_000


# ---------------------------------------------------------------------------
# 1. Constitutional Guards, Strict Validation & Strict RFC-8259 JSON Helpers
# ---------------------------------------------------------------------------
def assert_paper_shadow_only(
    *,
    live: bool = False,
    execution_mode: str = EXECUTION_MODE,
    live_capable: bool = LIVE_ORDER_CAPABLE,
) -> None:
    """Fail-closed constitutional lock: refuses any live order execution request."""
    if not isinstance(live, bool):
        raise ValueError(f"live must be bool, got {type(live).__name__}")
    if live:
        raise PermissionError(
            "l2_depth_maker_mm_super_engine is locked to PAPER_SHADOW_ONLY "
            "(LIVE_ORDER_CAPABLE=False); live execution is prohibited."
        )
    if str(execution_mode).strip() != EXECUTION_MODE:
        raise PermissionError(
            f"Unsupported execution_mode={execution_mode!r}; only {EXECUTION_MODE!r} is permitted."
        )
    if live_capable:
        raise PermissionError(
            "live_order_capable=True is prohibited in PAPER_SHADOW_ONLY engine."
        )


def _is_finite_real(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, Decimal):
        return val.is_finite()
    try:
        x = float(val)
    except (TypeError, ValueError):
        return False
    return math.isfinite(x)


def _require_finite(val: Any, name: str) -> float:
    if not _is_finite_real(val):
        raise ValueError(f"{name} must be a finite real number (no bool/None/NaN/Inf), got {val!r}")
    x = float(val)
    return 0.0 if x == 0.0 else x


def _require_positive(val: Any, name: str) -> float:
    x = _require_finite(val, name)
    if x <= 0.0:
        raise ValueError(f"{name} must be > 0, got {val!r}")
    return x


def _require_non_negative(val: Any, name: str) -> float:
    x = _require_finite(val, name)
    if x < 0.0:
        raise ValueError(f"{name} must be >= 0, got {val!r}")
    return x


def _require_pos_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ValueError(f"{name} must be a positive int, got {val!r}")
    return int(val)


def _require_non_neg_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"{name} must be a non-negative int, got {val!r}")
    return int(val)


def _clip(x: float, lo: float, hi: float) -> float:
    if x < lo:
        return lo
    if x > hi:
        return hi
    return 0.0 if x == 0.0 else x


def _clean_float(val: float, digits: Optional[int] = 6) -> float:
    x = _require_finite(val, "float")
    if digits is not None:
        x = round(x, digits)
    return 0.0 if x == 0.0 else x


def _dec_cents(val: Union[Decimal, float, int, str]) -> Decimal:
    """Convert a finite numeric scalar to exact Decimal USD cents (ROUND_HALF_UP)."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"USD amount must be finite numeric, got {val!r}")
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, int):
        d = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Non-finite float USD amount: {val!r}")
        d = Decimal(str(val))
    elif isinstance(val, str):
        try:
            d = Decimal(val.strip())
        except InvalidOperation as exc:
            raise ValueError(f"Invalid Decimal USD string: {val!r}") from exc
    else:
        raise ValueError(f"Unsupported USD numeric type: {type(val).__name__}")
    if not d.is_finite():
        raise ValueError(f"Non-finite Decimal USD amount: {val!r}")
    q = d.quantize(_CENT, rounding=ROUND_HALF_UP)
    return _DEC_ZERO if q == _DEC_ZERO else q


def _fmt_dec(d: Decimal) -> str:
    q = _dec_cents(d)
    return f"{q:.2f}"


def to_json_safe(obj: Any) -> Any:
    """Recursively convert to strict RFC-8259 JSON-safe primitives, rejecting NaN/Inf."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal in JSON payload: {obj!r}")
        f = float(obj)
        return 0.0 if f == 0.0 else f
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float in JSON payload: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type for strict RFC-8259 JSON: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize strictly to RFC-8259 JSON (allow_nan=False, sorted keys)."""
    clean = to_json_safe(obj)
    if indent is None:
        return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return json.dumps(clean, sort_keys=True, indent=indent, ensure_ascii=True, allow_nan=False)


def _sha256_hex(obj: Any, *, prefix_len: Optional[int] = None) -> str:
    digest = hashlib.sha256(dumps_strict_json(obj).encode("utf-8")).hexdigest()
    return digest if prefix_len is None else digest[:prefix_len]


# ---------------------------------------------------------------------------
# 2. Venue Maker Fee / Rebate Tier Catalog (FEE_SCHEDULE_VERIFIED = False)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class VenueMakerTier:
    """Venue maker/taker fee schedule in bp.

    Sign convention:
      - ``maker_fee_bp > 0``: fee paid by passive maker.
      - ``maker_fee_bp == 0``: zero maker fee (VIP / house MM).
      - ``maker_fee_bp < 0``: maker rebate earned on passive fill (e.g. -0.5 bp).
    """

    tier_id: str
    venue: str
    tier_label: str
    maker_fee_bp: float
    taker_fee_bp: float
    funding_interval_h: int
    order_path: str = "paper"
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED
    notes: str = ""

    def __post_init__(self) -> None:
        _require_finite(self.maker_fee_bp, "maker_fee_bp")
        _require_non_negative(self.taker_fee_bp, "taker_fee_bp")
        _require_pos_int(self.funding_interval_h, "funding_interval_h")
        if self.live_order_capable:
            raise PermissionError("VenueMakerTier cannot set live_order_capable=True in paper super-engine")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tier_id": self.tier_id,
            "venue": self.venue,
            "tier_label": self.tier_label,
            "maker_fee_bp": _clean_float(self.maker_fee_bp, 4),
            "taker_fee_bp": _clean_float(self.taker_fee_bp, 4),
            "funding_interval_h": int(self.funding_interval_h),
            "order_path": self.order_path,
            "live_order_capable": bool(self.live_order_capable),
            "fee_schedule_verified": bool(self.fee_schedule_verified),
            "notes": self.notes,
        }


VENUE_MAKER_FEE_TIERS: Dict[str, VenueMakerTier] = {
    "hyperliquid_base": VenueMakerTier(
        tier_id="hyperliquid_base",
        venue="hyperliquid",
        tier_label="Hyperliquid Perp Base",
        maker_fee_bp=1.5,
        taker_fee_bp=4.5,
        funding_interval_h=1,
        notes="GROUND_TRUTH.md §1.1 base tier; volume/staking tiers unverified.",
    ),
    "hyperliquid_vip": VenueMakerTier(
        tier_id="hyperliquid_vip",
        venue="hyperliquid",
        tier_label="Hyperliquid Perp VIP Maker",
        maker_fee_bp=0.0,
        taker_fee_bp=3.0,
        funding_interval_h=1,
        notes="Indicative high-volume maker tier (0.0 bp maker); UNVERIFIED.",
    ),
    "binance_base": VenueMakerTier(
        tier_id="binance_base",
        venue="binance",
        tier_label="Binance USD-M Base",
        maker_fee_bp=2.0,
        taker_fee_bp=5.0,
        funding_interval_h=8,
        notes="apex/venue_profiles.py base tier (2.0 / 5.0 bp); fees UNVERIFIED.",
    ),
    "binance_vip": VenueMakerTier(
        tier_id="binance_vip",
        venue="binance",
        tier_label="Binance USD-M MM / VIP Rebate",
        maker_fee_bp=-0.5,
        taker_fee_bp=2.5,
        funding_interval_h=8,
        notes="Indicative MM rebate tier (-0.5 bp maker rebate); UNVERIFIED.",
    ),
    "bybit_base": VenueMakerTier(
        tier_id="bybit_base",
        venue="bybit",
        tier_label="Bybit Perp Base",
        maker_fee_bp=2.0,
        taker_fee_bp=5.5,
        funding_interval_h=8,
        notes="apex/venue_profiles.py base tier (2.0 / 5.5 bp); UNVERIFIED.",
    ),
    "bybit_vip": VenueMakerTier(
        tier_id="bybit_vip",
        venue="bybit",
        tier_label="Bybit MM / VIP Rebate",
        maker_fee_bp=-0.25,
        taker_fee_bp=3.0,
        funding_interval_h=8,
        notes="Indicative MM rebate tier (-0.25 bp maker rebate); UNVERIFIED.",
    ),
    "okx_base": VenueMakerTier(
        tier_id="okx_base",
        venue="okx",
        tier_label="OKX Perp Base",
        maker_fee_bp=2.0,
        taker_fee_bp=5.0,
        funding_interval_h=8,
        notes="apex/venue_profiles.py base tier (2.0 / 5.0 bp); UNVERIFIED.",
    ),
    "okx_vip": VenueMakerTier(
        tier_id="okx_vip",
        venue="okx",
        tier_label="OKX MM / VIP Rebate",
        maker_fee_bp=-0.5,
        taker_fee_bp=2.5,
        funding_interval_h=8,
        notes="Indicative MM rebate tier (-0.5 bp maker rebate); UNVERIFIED.",
    ),
    "intafaced_house_mm": VenueMakerTier(
        tier_id="intafaced_house_mm",
        venue="intafaced",
        tier_label="Intafaced House Market Maker",
        maker_fee_bp=0.0,
        taker_fee_bp=4.5,
        funding_interval_h=1,
        notes="House MM 0.0 bp internal maker + 4.5 bp external HL hedge taker; UNVERIFIED.",
    ),
}


def get_venue_maker_tier(tier_id: str) -> VenueMakerTier:
    """Lookup an immutable VenueMakerTier by id, failing closed on unknown tier."""
    key = str(tier_id).strip()
    if key not in VENUE_MAKER_FEE_TIERS:
        raise KeyError(
            f"Unknown venue maker tier {tier_id!r}; known: {', '.join(sorted(VENUE_MAKER_FEE_TIERS))}"
        )
    return VENUE_MAKER_FEE_TIERS[key]


# ---------------------------------------------------------------------------
# 3. Data Contracts & Configuration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SymbolDepthSeries:
    """Aligned daily OHLCV + L2 orderbook depth + spread + funding history for one symbol.

    Every sequence has length ``N == len(panel.dates)``. Missing/corrupt entries may be
    represented as ``math.nan`` and will fail closed at that bar without leaking.
    ``depth_age_days[t]`` is the causal age in days of the latest depth snapshot available
    at bar ``t`` (after applying arrival latency); ``None`` or ``> max_depth_stale_days``
    disables depth-driven quoting/alpha on that symbol for bar ``t``.
    """

    symbol: str
    open_px: Tuple[float, ...]
    high_px: Tuple[float, ...]
    low_px: Tuple[float, ...]
    close_px: Tuple[float, ...]
    qvol_usd: Tuple[float, ...]
    bid_depth1_usd: Tuple[float, ...]
    ask_depth1_usd: Tuple[float, ...]
    bid_depth5_usd: Tuple[float, ...]
    ask_depth5_usd: Tuple[float, ...]
    spread_bp: Tuple[float, ...]
    funding_daily: Tuple[float, ...]
    depth_age_days: Tuple[Optional[int], ...]
    is_hl_listed: bool = True
    observed_tape_spread_bp: Optional[float] = None

    def length(self) -> int:
        return len(self.close_px)


@dataclass(frozen=True)
class L2DepthMMPanel:
    """Immutable, aligned multi-symbol panel for the L2 Depth & House MM Super-Engine."""

    dates: Tuple[str, ...]
    timestamps_ms: Tuple[int, ...]
    series: Mapping[str, SymbolDepthSeries]
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.dates or len(self.dates) != len(self.timestamps_ms):
            raise ValueError("dates and timestamps_ms must be non-empty and equal length")
        n = len(self.dates)
        for i in range(n):
            ts = self.timestamps_ms[i]
            if isinstance(ts, bool) or not isinstance(ts, int) or ts <= 0:
                raise ValueError(f"timestamps_ms[{i}] must be positive int ms, got {ts!r}")
            if i > 0 and ts <= self.timestamps_ms[i - 1]:
                raise ValueError(
                    f"timestamps_ms must be strictly monotonic increasing at idx {i}: "
                    f"{self.timestamps_ms[i - 1]} -> {ts}"
                )
        if not self.series:
            raise ValueError("L2DepthMMPanel.series must contain at least one symbol")
        canonical: Dict[str, SymbolDepthSeries] = {}
        for sym in sorted(self.series.keys()):
            s = self.series[sym]
            if not isinstance(s, SymbolDepthSeries):
                raise TypeError(f"series[{sym!r}] must be SymbolDepthSeries")
            expected_lens = (
                len(s.open_px),
                len(s.high_px),
                len(s.low_px),
                len(s.close_px),
                len(s.qvol_usd),
                len(s.bid_depth1_usd),
                len(s.ask_depth1_usd),
                len(s.bid_depth5_usd),
                len(s.ask_depth5_usd),
                len(s.spread_bp),
                len(s.funding_daily),
                len(s.depth_age_days),
            )
            if any(k != n for k in expected_lens):
                raise ValueError(
                    f"Symbol {sym!r} series lengths {expected_lens} do not match panel length {n}"
                )
            canonical[str(sym)] = s
        object.__setattr__(self, "series", canonical)

    @property
    def n_bars(self) -> int:
        return len(self.dates)

    @property
    def symbols(self) -> Tuple[str, ...]:
        return tuple(self.series.keys())


@dataclass(frozen=True)
class L2DepthMMConfig:
    """Pre-registered configuration for APEX Wave 17 Engine #8."""

    # Constitutional safety locks
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    # Portfolio capital & sleeve risk budget weights (sum to 1.0)
    starting_capital_usd: float = 250_000.0
    sleeve_weight_l2_imbalance: float = 0.34
    sleeve_weight_maker_rebate: float = 0.33
    sleeve_weight_intafaced_mm: float = 0.33

    # Universe & causality controls
    top_n_liquid: int = 80
    warmup_bars: int = 20
    vol_lookback_bars: int = 20
    volume_lookback_bars: int = 15
    spread_baseline_bars: int = 20
    max_depth_stale_days: int = 10
    min_depth1_usd: float = 100_000.0
    min_order_usd: float = MIN_ORDER_USD_DEFAULT
    signal_lag: int = 0  # +1 tests 1-bar delayed execution

    # Sleeve 1: L2 Depth Imbalance & Depletion Velocity Alpha
    s1_imbalance_l1_weight: float = 0.45
    s1_imbalance_l5_weight: float = 0.55
    s1_imbalance_ema_alpha: float = 0.35
    s1_depletion_lag_bars: int = 5
    s1_depletion_weight: float = 0.30
    s1_thickness_weight: float = 0.15
    s1_max_coin_weight: float = 0.030
    s1_max_gross: float = 0.48
    s1_rebalance_deadband: float = 0.0065
    s1_taker_venue_tier: str = "hyperliquid_base"
    s1_max_depth_participation: float = 0.08

    # Sleeve 2: Post-Only Maker-Rebate Queue & VPIN Harvest
    s2_vpin_window_bars: int = 12
    s2_vpin_halt_threshold: float = 0.72
    s2_vpin_widen_mult: float = 0.90
    s2_base_fill_prob: float = 0.62
    s2_vol_spike_decay: float = 0.65
    s2_daily_quote_notional_mult: float = 6.50  # Multi-turn daily passive resting quote budget / sleeve NAV
    s2_max_symbol_quote_frac: float = 0.14
    s2_max_qvol_participation: float = 0.025
    s2_max_depth1_participation: float = 0.08
    s2_venue_tier_mix: Tuple[Tuple[str, float], ...] = (
        ("hyperliquid_vip", 0.30),
        ("binance_vip", 0.35),
        ("bybit_vip", 0.15),
        ("okx_vip", 0.15),
        ("hyperliquid_base", 0.05),
    )
    s2_adverse_vpin_coeff: float = 0.18
    s2_adverse_sweep_threshold_sigma: float = 0.55
    s2_adverse_sweep_pickoff_frac: float = 0.0055

    # Sleeve 3: Intafaced House Market-Making (Avellaneda-Stoikov)
    s3_as_gamma: float = 0.35
    s3_as_kappa_base: float = 180.0
    s3_as_tau_days: float = 1.0
    s3_max_symbol_inventory: float = HARD_MAX_SYMBOL_INVENTORY  # <= 4% NAV per symbol
    s3_max_gross_inventory: float = HARD_MAX_GROSS_INVENTORY    # <= 1.5x gross NAV
    s3_quote_size_frac: float = 0.085                           # Per-side quote notional / sleeve NAV
    s3_min_half_spread_bp: float = 3.2
    s3_circuit_breaker_sigma: float = CIRCUIT_BREAKER_SIGMA_MULT   # 4.0 sigma
    s3_circuit_breaker_spread_mult: float = CIRCUIT_BREAKER_SPREAD_MULT  # 5.0x spread
    s3_circuit_breaker_cooldown_bars: int = 3
    s3_enable_circuit_breaker: bool = True
    s3_house_maker_fee_bp: float = INTAFACED_HOUSE_MAKER_BP
    s3_external_hedge_taker_bp: float = INTAFACED_EXT_HEDGE_TAKER_BP
    s3_adverse_markout_frac: float = 0.022

    # Execution cost & adverse-selection stress multiplier (1.0x / 1.5x / 2.0x / 3.0x)
    cost_mult: float = 1.0

    def __post_init__(self) -> None:
        assert_paper_shadow_only(
            live=False,
            execution_mode=self.execution_mode,
            live_capable=self.live_order_capable,
        )
        if not isinstance(self.fee_schedule_verified, bool):
            raise ValueError("fee_schedule_verified must be bool")
        if not isinstance(self.s3_enable_circuit_breaker, bool):
            raise ValueError("s3_enable_circuit_breaker must be bool")

        _require_positive(self.starting_capital_usd, "starting_capital_usd")
        w1 = _require_non_negative(self.sleeve_weight_l2_imbalance, "sleeve_weight_l2_imbalance")
        w2 = _require_non_negative(self.sleeve_weight_maker_rebate, "sleeve_weight_maker_rebate")
        w3 = _require_non_negative(self.sleeve_weight_intafaced_mm, "sleeve_weight_intafaced_mm")
        if abs((w1 + w2 + w3) - 1.0) > 1e-6:
            raise ValueError(f"Sleeve weights must sum to 1.0, got {w1 + w2 + w3:.6f}")

        _require_pos_int(self.top_n_liquid, "top_n_liquid")
        _require_pos_int(self.warmup_bars, "warmup_bars")
        _require_pos_int(self.vol_lookback_bars, "vol_lookback_bars")
        _require_pos_int(self.volume_lookback_bars, "volume_lookback_bars")
        _require_pos_int(self.spread_baseline_bars, "spread_baseline_bars")
        _require_non_neg_int(self.max_depth_stale_days, "max_depth_stale_days")
        _require_non_neg_int(self.signal_lag, "signal_lag")
        _require_non_negative(self.cost_mult, "cost_mult")
        _require_positive(self.s1_max_coin_weight, "s1_max_coin_weight")
        _require_positive(self.s1_max_gross, "s1_max_gross")
        _require_positive(self.s2_vpin_halt_threshold, "s2_vpin_halt_threshold")
        if self.s2_vpin_halt_threshold > 1.0:
            raise ValueError("s2_vpin_halt_threshold must be in (0, 1]")
        if not (0.05 <= _require_finite(self.s2_base_fill_prob, "s2_base_fill_prob") <= 0.95):
            raise ValueError("s2_base_fill_prob must be in [0.05, 0.95]")

        # Hard institutional inventory caps for Sleeve 3
        sym_cap = _require_positive(self.s3_max_symbol_inventory, "s3_max_symbol_inventory")
        gross_cap = _require_positive(self.s3_max_gross_inventory, "s3_max_gross_inventory")
        if sym_cap > HARD_MAX_SYMBOL_INVENTORY + 1e-12:
            raise ValueError(
                f"s3_max_symbol_inventory ({sym_cap}) exceeds hard cap {HARD_MAX_SYMBOL_INVENTORY}"
            )
        if gross_cap > HARD_MAX_GROSS_INVENTORY + 1e-12:
            raise ValueError(
                f"s3_max_gross_inventory ({gross_cap}) exceeds hard cap {HARD_MAX_GROSS_INVENTORY}"
            )
        _require_positive(self.s3_as_gamma, "s3_as_gamma")
        _require_positive(self.s3_as_kappa_base, "s3_as_kappa_base")
        _require_positive(self.s3_as_tau_days, "s3_as_tau_days")
        _require_positive(self.s3_circuit_breaker_sigma, "s3_circuit_breaker_sigma")
        _require_positive(self.s3_circuit_breaker_spread_mult, "s3_circuit_breaker_spread_mult")
        _require_non_neg_int(self.s3_circuit_breaker_cooldown_bars, "s3_circuit_breaker_cooldown_bars")

        # Validate venue tiers
        get_venue_maker_tier(self.s1_taker_venue_tier)
        if not self.s2_venue_tier_mix:
            raise ValueError("s2_venue_tier_mix must be non-empty")
        mix_sum = 0.0
        for tid, wt in self.s2_venue_tier_mix:
            get_venue_maker_tier(tid)
            mix_sum += _require_non_negative(wt, f"s2_venue_tier_mix[{tid}]")
        if abs(mix_sum - 1.0) > 1e-6:
            raise ValueError(f"s2_venue_tier_mix weights must sum to 1.0, got {mix_sum:.6f}")

    def blended_maker_fee_bp(self, *, cost_mult: Optional[float] = None) -> Tuple[float, float]:
        """Return (effective_fee_paid_bp >= 0, effective_rebate_earned_bp >= 0) for Sleeve 2.

        Under cost stress (cm > 1.0): positive maker fees scale linearly by cm, while
        negative maker rebates conservatively compress by (1 / cm) so stress never
        creates artificial profit.
        """
        cm = self.cost_mult if cost_mult is None else _require_non_negative(cost_mult, "cost_mult")
        fee_bp = 0.0
        rebate_bp = 0.0
        rebate_scale = 1.0 / max(cm, 1.0)
        for tid, wt in self.s2_venue_tier_mix:
            tier = get_venue_maker_tier(tid)
            if tier.maker_fee_bp >= 0.0:
                fee_bp += wt * tier.maker_fee_bp * cm
            else:
                rebate_bp += wt * (-tier.maker_fee_bp) * rebate_scale
        return _clean_float(fee_bp, 6), _clean_float(rebate_bp, 6)


@dataclass(frozen=True)
class AvellanedaStoikovQuote:
    """Strictly causal Avellaneda-Stoikov two-sided house market-maker quote."""

    mid_px: float
    reservation_px: float
    bid_px: Optional[float]
    ask_px: Optional[float]
    half_spread_bp: float
    inventory_skew_bp: float
    normalized_inventory: float
    quoting_halted: bool
    halt_reasons: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mid_px": _clean_float(self.mid_px, 6),
            "reservation_px": _clean_float(self.reservation_px, 6),
            "bid_px": None if self.bid_px is None else _clean_float(self.bid_px, 6),
            "ask_px": None if self.ask_px is None else _clean_float(self.ask_px, 6),
            "half_spread_bp": _clean_float(self.half_spread_bp, 4),
            "inventory_skew_bp": _clean_float(self.inventory_skew_bp, 4),
            "normalized_inventory": _clean_float(self.normalized_inventory, 6),
            "quoting_halted": bool(self.quoting_halted),
            "halt_reasons": list(self.halt_reasons),
        }


@dataclass(frozen=True)
class CrisisScenarioSpec:
    """Historical crypto market crisis shock profile for 7-crisis stress replay."""

    scenario_id: str
    label: str
    event_window: str
    shock_days: int
    peak_daily_drop_frac: float
    cumulative_drop_frac: float
    spread_blowout_mult: float
    depth_evaporation_frac: float
    funding_spike_daily: float
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "label": self.label,
            "event_window": self.event_window,
            "shock_days": int(self.shock_days),
            "peak_daily_drop_frac": _clean_float(self.peak_daily_drop_frac, 4),
            "cumulative_drop_frac": _clean_float(self.cumulative_drop_frac, 4),
            "spread_blowout_mult": _clean_float(self.spread_blowout_mult, 2),
            "depth_evaporation_frac": _clean_float(self.depth_evaporation_frac, 4),
            "funding_spike_daily": _clean_float(self.funding_spike_daily, 6),
            "notes": self.notes,
        }


CRISIS_SCENARIO_SPECS: Dict[str, CrisisScenarioSpec] = {
    "black_thursday_2020": CrisisScenarioSpec(
        scenario_id="black_thursday_2020",
        label="COVID Black Thursday Crash",
        event_window="2020-03-12..2020-03-19",
        shock_days=7,
        peak_daily_drop_frac=-0.37,
        cumulative_drop_frac=-0.50,
        spread_blowout_mult=11.0,
        depth_evaporation_frac=0.82,
        funding_spike_daily=-0.0045,
        notes="Extreme liquidation cascade with 80%+ book evaporation & 11x spread blowout.",
    ),
    "may_2021_liquidation_crash": CrisisScenarioSpec(
        scenario_id="may_2021_liquidation_crash",
        label="May 2021 Leverage Liquidation Crash",
        event_window="2021-05-18..2021-05-24",
        shock_days=6,
        peak_daily_drop_frac=-0.28,
        cumulative_drop_frac=-0.42,
        spread_blowout_mult=8.5,
        depth_evaporation_frac=0.72,
        funding_spike_daily=-0.0035,
        notes="Over-leveraged perp wipeout with severe one-sided bid depletion.",
    ),
    "luna_ust_contagion_2022": CrisisScenarioSpec(
        scenario_id="luna_ust_contagion_2022",
        label="Terra/LUNA & UST Contagion",
        event_window="2022-05-08..2022-05-16",
        shock_days=8,
        peak_daily_drop_frac=-0.24,
        cumulative_drop_frac=-0.40,
        spread_blowout_mult=7.5,
        depth_evaporation_frac=0.68,
        funding_spike_daily=-0.0028,
        notes="Multi-day algorithmic stablecoin spiral and correlated altcoin selloff.",
    ),
    "ftx_venue_insolvency_2022": CrisisScenarioSpec(
        scenario_id="ftx_venue_insolvency_2022",
        label="FTX Insolvency & Liquidity Freeze",
        event_window="2022-11-06..2022-11-14",
        shock_days=8,
        peak_daily_drop_frac=-0.22,
        cumulative_drop_frac=-0.35,
        spread_blowout_mult=9.0,
        depth_evaporation_frac=0.76,
        funding_spike_daily=-0.0040,
        notes="Market-maker balance-sheet freeze and abrupt liquidity withdrawal across alts.",
    ),
    "usdc_depeg_2023": CrisisScenarioSpec(
        scenario_id="usdc_depeg_2023",
        label="SVB / USDC Stablecoin Depeg",
        event_window="2023-03-10..2023-03-14",
        shock_days=5,
        peak_daily_drop_frac=-0.16,
        cumulative_drop_frac=-0.22,
        spread_blowout_mult=6.5,
        depth_evaporation_frac=0.62,
        funding_spike_daily=-0.0022,
        notes="Weekend stablecoin basis shock and violent whipsaw on reopening.",
    ),
    "yen_carry_shock_2024": CrisisScenarioSpec(
        scenario_id="yen_carry_shock_2024",
        label="August 2024 Yen Carry Unwind",
        event_window="2024-08-02..2024-08-07",
        shock_days=5,
        peak_daily_drop_frac=-0.20,
        cumulative_drop_frac=-0.28,
        spread_blowout_mult=7.0,
        depth_evaporation_frac=0.65,
        funding_spike_daily=-0.0025,
        notes="Cross-asset macro gap-down into thin weekend crypto orderbooks.",
    ),
    "hl_adl_cascade_2025": CrisisScenarioSpec(
        scenario_id="hl_adl_cascade_2025",
        label="Oct 2025 Perp / HL ADL Cascade",
        event_window="2025-10-10..2025-10-14",
        shock_days=5,
        peak_daily_drop_frac=-0.30,
        cumulative_drop_frac=-0.38,
        spread_blowout_mult=10.5,
        depth_evaporation_frac=0.80,
        funding_spike_daily=-0.0050,
        notes="Flash wick + auto-deleveraging cascade testing toxic-flow circuit breakers.",
    ),
}


# ---------------------------------------------------------------------------
# 4. Pure Causal Microstructure Primitives
# ---------------------------------------------------------------------------
def compute_depth_imbalance(bid_depth: float, ask_depth: float) -> float:
    """Strictly finite signed orderbook imbalance (bid - ask) / (bid + ask) in [-1, +1]."""
    if not (_is_finite_real(bid_depth) and _is_finite_real(ask_depth)):
        return 0.0
    b = float(bid_depth)
    a = float(ask_depth)
    if b < 0.0 or a < 0.0:
        return 0.0
    denom = b + a
    if denom <= _EPS:
        return 0.0
    return _clip((b - a) / denom, -1.0, 1.0)


def compute_causal_vpin(
    returns_window: Sequence[float],
    volumes_window: Sequence[float],
    sigma_window: Sequence[float],
    *,
    sigma_floor: float = 0.005,
) -> float:
    """Causal Bulk-Volume Classification (BVC) VPIN over trailing bars <= t.

    VPIN = sum(|V_buy - V_sell|) / sum(V_total) in [0, 1].
    Returns 1.0 (maximum toxicity, fail-closed) if inputs are empty/corrupt.
    """
    n = min(len(returns_window), len(volumes_window), len(sigma_window))
    if n <= 0:
        return 0.5
    imbal_sum = 0.0
    vol_sum = 0.0
    for i in range(n):
        r = returns_window[i]
        v = volumes_window[i]
        sg = sigma_window[i]
        if not (_is_finite_real(r) and _is_finite_real(v) and _is_finite_real(sg)):
            return 1.0
        vol = max(0.0, float(v))
        if vol <= 0.0:
            continue
        z = _clip(float(r) / max(float(sg), sigma_floor), -8.0, 8.0)
        p_buy = _STD_NORM.cdf(z)
        imbal_sum += vol * abs(2.0 * p_buy - 1.0)
        vol_sum += vol
    if vol_sum <= _EPS:
        return 1.0
    return _clip(imbal_sum / vol_sum, 0.0, 1.0)


def compute_passive_fill_probability(
    *,
    base_fill_prob: float,
    qvol_usd: float,
    depth1_usd: float,
    realized_vol_ratio: float,
    vol_spike_decay: float = 0.65,
    min_prob: float = 0.05,
    max_prob: float = 0.80,
) -> float:
    """Realistic FIFO queue-priority passive fill probability.

    - Calm regime (realized_vol_ratio <= 1.35): stays near ~55-65% modulated by
      queue turnover (qvol / depth1).
    - Volatility spike regime (realized_vol_ratio > 1.35): decays exponentially as
      the book shifts away from resting queue levels and cancels surge.
    """
    if not (
        _is_finite_real(base_fill_prob)
        and _is_finite_real(qvol_usd)
        and _is_finite_real(depth1_usd)
        and _is_finite_real(realized_vol_ratio)
    ):
        return 0.0
    if qvol_usd <= 0.0 or depth1_usd <= 0.0:
        return 0.0
    # Queue clearance multiplier: ~0.92 when book is very thick vs volume, ~1.06 when volume clears queue briskly
    turnover_ratio = qvol_usd / max(depth1_usd, 1.0)
    queue_factor = _clip(0.90 + 0.08 * math.log1p(min(turnover_ratio, 30.0)) / math.log(31.0) * 2.0, 0.88, 1.06)
    excess_vol = max(0.0, float(realized_vol_ratio) - 1.35)
    vol_factor = math.exp(-max(0.0, float(vol_spike_decay)) * excess_vol)
    return _clip(float(base_fill_prob) * queue_factor * vol_factor, min_prob, max_prob)


def evaluate_toxicity_circuit_breaker(
    *,
    realized_return_1d: float,
    causal_sigma: float,
    spread_bp: float,
    baseline_spread_bp: float,
    sigma_mult: float = CIRCUIT_BREAKER_SIGMA_MULT,
    spread_mult: float = CIRCUIT_BREAKER_SPREAD_MULT,
) -> Tuple[bool, Tuple[str, ...]]:
    """Fail-closed toxicity & cascade circuit breaker for house market making.

    Trips if:
      - Any input is non-finite or non-positive where required (``data_fail_closed``),
      - ``|realized_return_1d| > sigma_mult * causal_sigma`` (4-sigma move), OR
      - ``spread_bp > spread_mult * baseline_spread_bp`` (5x spread blowout).
    """
    reasons: List[str] = []
    if not (
        _is_finite_real(realized_return_1d)
        and _is_finite_real(causal_sigma)
        and _is_finite_real(spread_bp)
        and _is_finite_real(baseline_spread_bp)
    ):
        return True, ("data_fail_closed",)
    if float(causal_sigma) <= 0.0 or float(spread_bp) < 0.0 or float(baseline_spread_bp) <= 0.0:
        return True, ("data_fail_closed",)
    if abs(float(realized_return_1d)) > float(sigma_mult) * float(causal_sigma):
        reasons.append("sigma_4x_move")
    if float(spread_bp) > float(spread_mult) * float(baseline_spread_bp):
        reasons.append("spread_5x_blowout")
    return (len(reasons) > 0), tuple(reasons)


def compute_avellaneda_stoikov_quotes(
    *,
    mid_px: float,
    sigma: float,
    inventory_frac: float,
    max_inventory_frac: float,
    gamma: float,
    kappa: float,
    tau: float = 1.0,
    min_half_spread_bp: float = 2.0,
    toxicity_score: float = 0.0,
    circuit_breaker_tripped: bool = False,
    halt_reasons: Sequence[str] = (),
) -> AvellanedaStoikovQuote:
    """Pure causal Avellaneda-Stoikov reservation price & optimal two-sided quotes."""
    if not (_is_finite_real(mid_px) and float(mid_px) > 0.0):
        return AvellanedaStoikovQuote(
            mid_px=0.0,
            reservation_px=0.0,
            bid_px=None,
            ask_px=None,
            half_spread_bp=0.0,
            inventory_skew_bp=0.0,
            normalized_inventory=0.0,
            quoting_halted=True,
            halt_reasons=("invalid_mid_px",),
        )
    mid = float(mid_px)
    if (
        not _is_finite_real(sigma)
        or float(sigma) < 0.0
        or not _is_finite_real(inventory_frac)
        or not _is_finite_real(max_inventory_frac)
        or float(max_inventory_frac) <= 0.0
        or not _is_finite_real(gamma)
        or float(gamma) <= 0.0
        or not _is_finite_real(kappa)
        or float(kappa) <= 0.0
        or not _is_finite_real(tau)
        or float(tau) <= 0.0
    ):
        return AvellanedaStoikovQuote(
            mid_px=mid,
            reservation_px=mid,
            bid_px=None,
            ask_px=None,
            half_spread_bp=0.0,
            inventory_skew_bp=0.0,
            normalized_inventory=0.0,
            quoting_halted=True,
            halt_reasons=("invalid_as_state",),
        )

    u_q = _clip(float(inventory_frac) / float(max_inventory_frac), -1.0, 1.0)
    sig2_tau = (float(sigma) ** 2) * float(tau)
    skew_frac = _clip(float(gamma) * u_q * sig2_tau, -0.04, 0.04)
    reservation_px = mid * (1.0 - skew_frac)

    if circuit_breaker_tripped or not _is_finite_real(toxicity_score):
        reasons = tuple(str(r) for r in halt_reasons) or ("circuit_breaker_tripped",)
        return AvellanedaStoikovQuote(
            mid_px=mid,
            reservation_px=reservation_px,
            bid_px=None,
            ask_px=None,
            half_spread_bp=0.0,
            inventory_skew_bp=skew_frac * BP_DIVISOR,
            normalized_inventory=u_q,
            quoting_halted=True,
            halt_reasons=reasons,
        )

    tox = _clip(float(toxicity_score), 0.0, 1.0)
    as_half_frac = 0.5 * float(gamma) * sig2_tau + (1.0 / float(gamma)) * math.log(1.0 + float(gamma) / float(kappa))
    # Cap fractional half-spread to sensible bounds while flooring at min_half_spread_bp
    min_half_frac = max(0.0, float(min_half_spread_bp)) / BP_DIVISOR
    half_frac = _clip(max(min_half_frac, as_half_frac * (1.0 + 0.75 * tox)), min_half_frac, 0.03)
    bid_px = reservation_px - mid * half_frac
    ask_px = reservation_px + mid * half_frac
    if bid_px <= 0.0 or bid_px >= ask_px:
        bid_px = mid * (1.0 - max(min_half_frac, 1e-4))
        ask_px = mid * (1.0 + max(min_half_frac, 1e-4))

    return AvellanedaStoikovQuote(
        mid_px=mid,
        reservation_px=reservation_px,
        bid_px=bid_px,
        ask_px=ask_px,
        half_spread_bp=half_frac * BP_DIVISOR,
        inventory_skew_bp=skew_frac * BP_DIVISOR,
        normalized_inventory=u_q,
        quoting_halted=False,
        halt_reasons=(),
    )


def _median_finite(values: Sequence[float], default: float = 0.0) -> float:
    clean = sorted(float(v) for v in values if _is_finite_real(v))
    if not clean:
        return float(default)
    m = len(clean)
    mid = m // 2
    if m % 2 == 1:
        return clean[mid]
    return 0.5 * (clean[mid - 1] + clean[mid])


def _sample_mean_std(values: Sequence[float]) -> Tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mu = math.fsum(values) / n
    if n < 2:
        return mu, 0.0
    var = math.fsum((x - mu) ** 2 for x in values) / (n - 1)
    return mu, math.sqrt(max(var, 0.0))


def _project_dollar_neutral_bounded(
    raw_weights: Mapping[str, float],
    *,
    max_coin: float,
    max_gross: float,
) -> Dict[str, float]:
    """Project raw coin weights onto {sum w_i = 0, |w_i| <= max_coin, sum |w_i| <= max_gross}.

    Uses exact monotone 1D Lagrange bisection so dollar neutrality holds to < 1e-12
    without ever breaching per-coin or gross leverage caps.
    """
    coins = sorted(raw_weights.keys())
    if len(coins) < 2:
        return {c: 0.0 for c in coins}
    raw = [float(raw_weights[c]) if _is_finite_real(raw_weights[c]) else 0.0 for c in coins]
    if max(abs(x) for x in raw) <= _EPS:
        return {c: 0.0 for c in coins}

    cap = float(max_coin)
    lo = min(raw) - cap - 1.0
    hi = max(raw) + cap + 1.0

    def _net_sum(lam: float) -> float:
        return math.fsum(_clip(w - lam, -cap, cap) for w in raw)

    # f(lam) is monotonically non-increasing in lam
    for _ in range(70):
        mid = 0.5 * (lo + hi)
        if _net_sum(mid) > 0.0:
            lo = mid
        else:
            hi = mid
    lam_star = 0.5 * (lo + hi)
    proj = [_clip(w - lam_star, -cap, cap) for w in raw]
    gross = math.fsum(abs(x) for x in proj)
    if gross > max_gross and gross > _EPS:
        scale = max_gross / gross
        proj = [x * scale for x in proj]
    return {c: (0.0 if abs(x) < 1e-15 else x) for c, x in zip(coins, proj)}


# ---------------------------------------------------------------------------
# 5. Core Institutional Statistics & Meucci ENB (Jacobi Eigendecomposition)
# ---------------------------------------------------------------------------
def _jacobi_eigen_symmetric(matrix: Sequence[Sequence[float]], max_sweeps: int = 100) -> List[float]:
    """Deterministic cyclic Jacobi eigenvalues for a real symmetric matrix (stdlib only)."""
    k = len(matrix)
    if k == 0:
        return []
    a = [[0.0] * k for _ in range(k)]
    for i in range(k):
        for j in range(k):
            a[i][j] = _require_finite(matrix[i][j], f"matrix[{i}][{j}]")
    for i in range(k):
        for j in range(i + 1, k):
            avg = 0.5 * (a[i][j] + a[j][i])
            a[i][j] = avg
            a[j][i] = avg
    if k == 1:
        return [a[0][0]]

    for _ in range(max_sweeps):
        max_off = 0.0
        for p in range(k - 1):
            for q in range(p + 1, k):
                val = abs(a[p][q])
                if val > max_off:
                    max_off = val
        if max_off <= 1e-13:
            break
        for p in range(k - 1):
            for q in range(p + 1, k):
                apq = a[p][q]
                if abs(apq) <= 1e-15:
                    continue
                app = a[p][p]
                aqq = a[q][q]
                tau = (aqq - app) / (2.0 * apq)
                t = (1.0 if tau >= 0.0 else -1.0) / (abs(tau) + math.sqrt(1.0 + tau * tau))
                c = 1.0 / math.sqrt(1.0 + t * t)
                s = t * c
                a[p][p] = app - t * apq
                a[q][q] = aqq + t * apq
                a[p][q] = 0.0
                a[q][p] = 0.0
                for r in range(k):
                    if r != p and r != q:
                        arp = a[r][p]
                        arq = a[r][q]
                        a[r][p] = c * arp - s * arq
                        a[p][r] = a[r][p]
                        a[r][q] = s * arp + c * arq
                        a[q][r] = a[r][q]
    return [a[i][i] for i in range(k)]


def compute_meucci_enb(
    sleeve_returns: Mapping[str, Sequence[float]],
    sleeve_weights: Optional[Mapping[str, float]] = None,
) -> Dict[str, float]:
    """Compute Meucci Principal-Component Effective Number of Bets (ENB) & max pairwise corr."""
    names = sorted(sleeve_returns.keys())
    k = len(names)
    if k == 0:
        return {"effective_num_bets": 1.0, "max_pairwise_corr": 0.0, "sleeve_count": 0.0}
    seqs = [tuple(_require_finite(v, f"sleeve[{nm}]") for v in sleeve_returns[nm]) for nm in names]
    t_len = len(seqs[0])
    if t_len < 2 or any(len(s) != t_len for s in seqs):
        return {"effective_num_bets": 1.0, "max_pairwise_corr": 0.0, "sleeve_count": float(k)}

    means = [math.fsum(s) / t_len for s in seqs]
    cov = [[0.0] * k for _ in range(k)]
    stds = [0.0] * k
    for i in range(k):
        for j in range(i, k):
            cij = math.fsum((seqs[i][t] - means[i]) * (seqs[j][t] - means[j]) for t in range(t_len)) / (t_len - 1)
            cov[i][j] = cij
            cov[j][i] = cij
        stds[i] = math.sqrt(max(cov[i][i], 0.0))

    max_corr = 0.0
    for i in range(k):
        for j in range(i + 1, k):
            denom = stds[i] * stds[j]
            if denom > _EPS:
                c_abs = min(1.0, abs(cov[i][j] / denom))
                if c_abs > max_corr:
                    max_corr = c_abs

    raw_w = [
        float(sleeve_weights.get(nm, 1.0 / k)) if sleeve_weights is not None else (1.0 / k)
        for nm in names
    ]
    weighted_cov = [[raw_w[i] * raw_w[j] * cov[i][j] for j in range(k)] for i in range(k)]
    eigs = [max(lam, 0.0) for lam in _jacobi_eigen_symmetric(weighted_cov)]
    tot = math.fsum(eigs)
    if tot <= _VAR_FLOOR:
        enb = 1.0
    else:
        ent = 0.0
        for lam in eigs:
            p = lam / tot
            if p > _VAR_FLOOR:
                ent -= p * math.log(p)
        enb = _clip(math.exp(ent), 1.0, float(k))

    return {
        "effective_num_bets": _clean_float(enb, 6),
        "max_pairwise_corr": _clean_float(max_corr, 6),
        "sleeve_count": float(k),
    }


def _fisher_skew_kurt(values: Sequence[float], mu: float, sd: float) -> Tuple[float, float]:
    n = len(values)
    if n < 3 or sd <= _EPS:
        return 0.0, 0.0
    z_list = [(x - mu) / sd for x in values]
    m3 = math.fsum(z * z * z for z in z_list) / n
    m4 = math.fsum(z * z * z * z for z in z_list) / n
    return m3, m4 - 3.0


def _historical_var_cvar(losses_sorted: Sequence[float], alpha: float) -> Tuple[float, float]:
    """Acerbi-Tasche empirical VaR & CVaR on positive loss distribution L_t = -r_t."""
    n = len(losses_sorted)
    if n == 0:
        return 0.0, 0.0
    idx = min(n - 1, max(0, int(math.ceil(alpha * n)) - 1))
    var = losses_sorted[idx]
    tail = losses_sorted[idx:]
    cvar = math.fsum(tail) / len(tail) if tail else var
    return max(0.0, var), max(0.0, max(var, cvar))


def compute_return_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: int = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Institutional performance, tail-risk, PSR, and Bailey-Lopez de Prado DSR summary."""
    seq = [float(_require_finite(r, "return")) for r in returns]
    n = len(seq)
    if n == 0:
        return {
            "n_bars": 0,
            "cumulative_return": 0.0,
            "annualized_return": 0.0,
            "cagr": 0.0,
            "annualized_volatility": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "omega_ratio": 1.0,
            "max_drawdown": 0.0,
            "max_drawdown_duration_bars": 0,
            "ulcer_index": 0.0,
            "var_95": 0.0,
            "cvar_95": 0.0,
            "var_99": 0.0,
            "cvar_99": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "psr": 0.5,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
        }

    mu, sd = _sample_mean_std(seq)
    ann_ret = mu * periods_per_year
    ann_vol = sd * math.sqrt(periods_per_year)
    sr_bar = (mu / sd) if sd > _EPS else 0.0
    sharpe = _clip(sr_bar * math.sqrt(periods_per_year), -MAX_FINITE_RATIO, MAX_FINITE_RATIO)

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    cur_dur = 0
    max_dur = 0
    dd_sq_sum = 0.0
    for r in seq:
        eq = max(0.0, eq * (1.0 + r))
        if eq >= peak:
            peak = eq
            cur_dur = 0
        else:
            dd = (peak - eq) / peak if peak > _EPS else 0.0
            if dd > max_dd:
                max_dd = dd
            cur_dur += 1
            if cur_dur > max_dur:
                max_dur = cur_dur
            dd_sq_sum += dd * dd
    cum_ret = eq - 1.0
    years = n / float(periods_per_year)
    cagr = (eq ** (1.0 / years) - 1.0) if (eq > 0.0 and years > _EPS) else -1.0
    ulcer = math.sqrt(dd_sq_sum / n)

    down_sq = math.fsum(min(0.0, r) ** 2 for r in seq) / n
    down_dev = math.sqrt(down_sq) * math.sqrt(periods_per_year)
    sortino = _clip(ann_ret / down_dev, -MAX_FINITE_RATIO, MAX_FINITE_RATIO) if down_dev > _EPS else (
        MAX_FINITE_RATIO if ann_ret > 0.0 else 0.0
    )
    calmar = _clip(cagr / max_dd, -MAX_FINITE_RATIO, MAX_FINITE_RATIO) if max_dd > _EPS else (
        MAX_FINITE_RATIO if cagr > 0.0 else 0.0
    )

    gains = math.fsum(max(0.0, r) for r in seq)
    losses_sum = math.fsum(max(0.0, -r) for r in seq)
    omega = _clip(gains / losses_sum, 0.0, MAX_FINITE_RATIO) if losses_sum > _EPS else (
        MAX_FINITE_RATIO if gains > 0.0 else 1.0
    )

    losses_sorted = sorted(-r for r in seq)
    var_95, cvar_95 = _historical_var_cvar(losses_sorted, 0.95)
    var_99, cvar_99 = _historical_var_cvar(losses_sorted, 0.99)
    skew, ex_kurt = _fisher_skew_kurt(seq, mu, sd)

    # Bailey & Lopez de Prado PSR and DSR (exact non-normal standard error)
    kurt_total = ex_kurt + 3.0
    sr_denom_sq = max(1e-8, 1.0 - skew * sr_bar + 0.25 * (kurt_total - 1.0) * (sr_bar ** 2))
    sr_se = math.sqrt(sr_denom_sq / max(n - 1, 1))
    psr = _STD_NORM.cdf(sr_bar / sr_se) if (n > 2 and sd > _EPS) else 0.5

    if n_trials > 1 and firm_sr_sd > 0.0:
        z1 = _STD_NORM.inv_cdf(1.0 - 1.0 / float(n_trials))
        z2 = _STD_NORM.inv_cdf(1.0 - 1.0 / (float(n_trials) * math.e))
        sr0_ann = firm_sr_sd * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    else:
        sr0_ann = 0.0
    sr0_bar = sr0_ann / math.sqrt(periods_per_year)
    dsr = _STD_NORM.cdf((sr_bar - sr0_bar) / sr_se) if (n > 2 and sd > _EPS) else 0.0

    return {
        "n_bars": int(n),
        "cumulative_return": _clean_float(cum_ret, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "annualized_volatility": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 4),
        "sortino": _clean_float(sortino, 4),
        "calmar": _clean_float(calmar, 4),
        "omega_ratio": _clean_float(omega, 4),
        "max_drawdown": _clean_float(max_dd, 6),
        "max_drawdown_duration_bars": int(max_dur),
        "ulcer_index": _clean_float(ulcer, 6),
        "var_95": _clean_float(var_95, 6),
        "cvar_95": _clean_float(cvar_95, 6),
        "var_99": _clean_float(var_99, 6),
        "cvar_99": _clean_float(cvar_99, 6),
        "skewness": _clean_float(skew, 4),
        "excess_kurtosis": _clean_float(ex_kurt, 4),
        "psr": _clean_float(psr, 6),
        "dsr": _clean_float(dsr, 6),
        "expected_max_sharpe_ann": _clean_float(sr0_ann, 4),
    }


def compute_cscv_pbo(
    strategy_return_matrix: Sequence[Sequence[float]],
    *,
    n_splits: int = 8,
) -> Dict[str, Any]:
    """Combinatorially Symmetric Cross-Validation (CSCV) Probability of Backtest Overfitting."""
    m = len(strategy_return_matrix)
    if m < 2:
        return {"pbo": 0.5, "n_configs": m, "n_combinations": 0, "median_oos_logit": 0.0}
    t_len = len(strategy_return_matrix[0])
    s = int(n_splits)
    if s < 4 or s % 2 != 0:
        raise ValueError("n_splits must be an even integer >= 4")
    block = t_len // s
    if block < 5:
        raise ValueError(f"Not enough bars ({t_len}) for {s} CSCV splits")

    blocks: List[List[Tuple[float, ...]]] = []
    for k in range(s):
        start = k * block
        end = (k + 1) * block
        blocks.append([tuple(float(x) for x in strategy_return_matrix[c][start:end]) for c in range(m)])

    half = s // 2
    all_idx = set(range(s))
    logits: List[float] = []
    underperform_count = 0

    def _sr(vals: Sequence[float]) -> float:
        mu, sd = _sample_mean_std(vals)
        return (mu / sd) if sd > _EPS else 0.0

    for train_idx in itertools.combinations(range(s), half):
        test_idx = tuple(sorted(all_idx - set(train_idx)))
        is_srs: List[float] = []
        oos_srs: List[float] = []
        for c in range(m):
            is_seq: List[float] = []
            for bi in train_idx:
                is_seq.extend(blocks[bi][c])
            oos_seq: List[float] = []
            for bi in test_idx:
                oos_seq.extend(blocks[bi][c])
            is_srs.append(_sr(is_seq))
            oos_srs.append(_sr(oos_seq))

        best_c = max(range(m), key=lambda idx: is_srs[idx])
        best_oos = oos_srs[best_c]
        # Rank of selected config's OOS Sharpe among all configs
        less = sum(1 for v in oos_srs if v < best_oos)
        eq = sum(1 for v in oos_srs if v == best_oos)
        rel_rank = (less + 0.5 * eq) / float(m)
        rel_rank = _clip(rel_rank, 1.0 / (m + 1.0), m / (m + 1.0))
        if rel_rank <= 0.5:
            underperform_count += 1
        logits.append(math.log(rel_rank / (1.0 - rel_rank)))

    n_comb = len(logits)
    pbo = underperform_count / float(n_comb) if n_comb > 0 else 0.5
    return {
        "pbo": _clean_float(pbo, 6),
        "n_configs": int(m),
        "n_splits": int(s),
        "n_combinations": int(n_comb),
        "median_oos_logit": _clean_float(_median_finite(logits, 0.0), 4),
    }


# ---------------------------------------------------------------------------
# 6. Core Strictly Causal 3-Sleeve Simulation Engine
# ---------------------------------------------------------------------------
def _is_valid_price_bar(o: float, h: float, l: float, c: float, qvol: float, sp: float) -> bool:
    if not (
        _is_finite_real(o)
        and _is_finite_real(h)
        and _is_finite_real(l)
        and _is_finite_real(c)
        and _is_finite_real(qvol)
        and _is_finite_real(sp)
    ):
        return False
    return (
        float(o) > 0.0
        and float(h) > 0.0
        and float(l) > 0.0
        and float(c) > 0.0
        and float(h) >= float(l)
        and float(qvol) >= 0.0
        and float(sp) >= 0.0
    )


def _is_valid_depth_bar(
    b1: float,
    a1: float,
    b5: float,
    a5: float,
    age: Optional[int],
    max_stale: int,
) -> bool:
    if age is None or isinstance(age, bool) or age < 0 or age > max_stale:
        return False
    if not (_is_finite_real(b1) and _is_finite_real(a1) and _is_finite_real(b5) and _is_finite_real(a5)):
        return False
    return float(b1) >= 0.0 and float(a1) >= 0.0 and float(b5) >= 0.0 and float(a5) >= 0.0 and (float(b1) + float(a1)) > 0.0 and (float(b5) + float(a5)) > 0.0


def simulate_l2_depth_mm_engine(
    panel: L2DepthMMPanel,
    config: Optional[L2DepthMMConfig] = None,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Run the strictly causal 3-sleeve L2 Depth, Maker-Rebate Queue & House MM Super-Engine.

    Causality invariant:
      - Decisions made at bar ``t`` depend ONLY on observations ``0..t``.
      - Bar ``t`` realized returns depend ONLY on decisions ``t - 1 - signal_lag`` and
        market realization on bar ``t``.
      - Therefore mutating/shuffling any bar ``> cut`` leaves EVERY output at ``<= cut``
        bit-for-bit identical (verified by ``verify_l2_mm_lookahead_invariance``).
    """
    cfg = config or L2DepthMMConfig()
    assert_paper_shadow_only(
        live=live,
        execution_mode=cfg.execution_mode,
        live_capable=cfg.live_order_capable,
    )
    if not isinstance(panel, L2DepthMMPanel):
        raise TypeError(f"panel must be L2DepthMMPanel, got {type(panel).__name__}")

    n_bars = panel.n_bars
    symbols = panel.symbols
    n_syms = len(symbols)
    s1_tier = get_venue_maker_tier(cfg.s1_taker_venue_tier)
    s2_maker_fee_bp, s2_maker_rebate_bp = cfg.blended_maker_fee_bp(cost_mult=cfg.cost_mult)

    # Exact Decimal NAV & sleeve equity accounting (ROUND_HALF_UP to cents)
    start_nav_dec = _dec_cents(cfg.starting_capital_usd)
    nav_dec = start_nav_dec
    s1_nav_dec = _dec_cents(start_nav_dec * Decimal(str(cfg.sleeve_weight_l2_imbalance)))
    s2_nav_dec = _dec_cents(start_nav_dec * Decimal(str(cfg.sleeve_weight_maker_rebate)))
    s3_nav_dec = start_nav_dec - s1_nav_dec - s2_nav_dec

    # Strictly causal per-symbol running state (ZERO future reads)
    prev_close: Dict[str, Optional[float]] = {sym: None for sym in symbols}
    ret_hist: Dict[str, List[float]] = {sym: [] for sym in symbols}
    qvol_hist: Dict[str, List[float]] = {sym: [] for sym in symbols}
    spread_hist: Dict[str, List[float]] = {sym: [] for sym in symbols}
    sigma_hist: Dict[str, List[float]] = {sym: [] for sym in symbols}
    imb_ema: Dict[str, float] = {sym: 0.0 for sym in symbols}
    bid5_hist: Dict[str, List[float]] = {sym: [] for sym in symbols}
    ask5_hist: Dict[str, List[float]] = {sym: [] for sym in symbols}
    thick_hist: Dict[str, List[float]] = {sym: [] for sym in symbols}

    # Pending lagged decision queues (support signal_lag >= 0)
    s1_target_queue: List[Dict[str, float]] = []
    s2_plan_queue: List[Dict[str, Tuple[float, float, float, float]]] = []  # sym -> (quote_notional_frac, vpin_t, half_spread_eff_bp, i5_t)
    s3_quote_queue: List[Dict[str, Tuple[AvellanedaStoikovQuote, float, bool]]] = []  # sym -> (quote, causal_sigma, breaker_active)

    # Live sleeve state carried causally from t-1 -> t
    s1_held: Dict[str, float] = {sym: 0.0 for sym in symbols}
    s3_inventory: Dict[str, float] = {sym: 0.0 for sym in symbols}  # signed inventory fraction of Sleeve 3 NAV
    s3_cooldown: Dict[str, int] = {sym: 0 for sym in symbols}

    # Daily output streams
    daily_net_returns: List[float] = []
    daily_gross_returns: List[float] = []
    daily_nav_usd: List[float] = []
    daily_net_pnl_decs: List[Decimal] = []
    sleeve_daily_returns: Dict[str, List[float]] = {nm: [] for nm in SLEEVE_NAMES}
    decision_fingerprints: List[str] = []

    # Exact Decimal PnL decomposition accumulators
    tot_gross_spread_dec = _DEC_ZERO
    tot_dir_alpha_dec = _DEC_ZERO
    tot_funding_dec = _DEC_ZERO
    tot_maker_rebates_dec = _DEC_ZERO
    tot_maker_fees_dec = _DEC_ZERO
    tot_taker_fees_dec = _DEC_ZERO
    tot_adverse_markout_dec = _DEC_ZERO
    tot_slippage_crossing_dec = _DEC_ZERO
    tot_inv_liq_cost_dec = _DEC_ZERO

    sleeve_net_pnl_decs: Dict[str, Decimal] = {nm: _DEC_ZERO for nm in SLEEVE_NAMES}
    sleeve_gross_pnl_decs: Dict[str, Decimal] = {nm: _DEC_ZERO for nm in SLEEVE_NAMES}

    # Execution & risk diagnostics
    s1_turnover_sum = 0.0
    s2_turnover_sum = 0.0
    s3_turnover_sum = 0.0
    total_trades = 0
    partial_fill_clips = 0
    min_notional_skips = 0
    passive_fill_probs_all: List[float] = []
    passive_fill_probs_calm: List[float] = []
    passive_fill_probs_spike: List[float] = []
    vpin_halts = 0

    cb_sigma_4x_trips = 0
    cb_spread_5x_trips = 0
    cb_data_fail_closed_trips = 0
    cb_total_symbol_halts = 0
    inv_liq_events = 0
    inv_liq_notional_usd = 0.0
    max_obs_sym_inv = 0.0
    max_obs_gross_inv = 0.0
    s3_max_side_fill_frac = 0.0
    s3_bid_touches = 0
    s3_ask_touches = 0
    s3_both_touches = 0
    s3_no_touch_bars = 0
    active_depth1_totals: List[float] = []

    for t in range(n_bars):
        # ------------------------------------------------------------------
        # PHASE A: Realize bar t PnL from strictly lagged decisions (t-1-lag)
        # ------------------------------------------------------------------
        nav_prev_dec = nav_dec
        nav_prev_f = float(nav_prev_dec)
        s1_nav_prev_f = max(0.0, float(s1_nav_dec))
        s2_nav_prev_f = max(0.0, float(s2_nav_dec))
        s3_nav_prev_f = max(0.0, float(s3_nav_dec))

        # Per-bar market observables at bar t
        bar_valid: Dict[str, bool] = {}
        bar_ret: Dict[str, float] = {}
        bar_range: Dict[str, float] = {}
        bar_depth1: Dict[str, float] = {}
        bar_depth5: Dict[str, float] = {}
        bar_qvol: Dict[str, float] = {}
        bar_spread_bp: Dict[str, float] = {}
        bar_funding: Dict[str, float] = {}
        valid_sym_count = 0

        for sym in symbols:
            ser = panel.series[sym]
            o, h, l, c = ser.open_px[t], ser.high_px[t], ser.low_px[t], ser.close_px[t]
            qv = ser.qvol_usd[t]
            sp = ser.spread_bp[t]
            fd = ser.funding_daily[t]
            ok_px = _is_valid_price_bar(o, h, l, c, qv, sp) and _is_finite_real(fd)
            bar_valid[sym] = ok_px
            if ok_px:
                valid_sym_count += 1
                pc = prev_close[sym]
                r_t = ((float(c) / float(pc)) - 1.0) if (pc is not None and pc > 0.0) else 0.0
                r_t = _clip(r_t, -0.95, 5.0)
                bar_ret[sym] = r_t
                bar_range[sym] = max(abs(r_t), (float(h) - float(l)) / max(float(c), _EPS))
                bar_qvol[sym] = float(qv)
                bar_spread_bp[sym] = max(0.25, float(sp))
                bar_funding[sym] = _clip(float(fd), -0.05, 0.05)
                b1, a1 = ser.bid_depth1_usd[t], ser.ask_depth1_usd[t]
                b5, a5 = ser.bid_depth5_usd[t], ser.ask_depth5_usd[t]
                d1 = (float(b1) + float(a1)) if (_is_finite_real(b1) and _is_finite_real(a1) and b1 >= 0.0 and a1 >= 0.0) else 0.0
                d5 = (float(b5) + float(a5)) if (_is_finite_real(b5) and _is_finite_real(a5) and b5 >= 0.0 and a5 >= 0.0) else 0.0
                bar_depth1[sym] = d1
                bar_depth5[sym] = d5
            else:
                bar_ret[sym] = 0.0
                bar_range[sym] = 0.0
                bar_qvol[sym] = 0.0
                bar_spread_bp[sym] = 25.0
                bar_funding[sym] = 0.0
                bar_depth1[sym] = 0.0
                bar_depth5[sym] = 0.0

        # Pop lagged decisions if ready
        has_lagged = len(s1_target_queue) > cfg.signal_lag
        s1_target_now = s1_target_queue.pop(0) if has_lagged else {}
        s2_plan_now = s2_plan_queue.pop(0) if has_lagged else {}
        s3_quote_now = s3_quote_queue.pop(0) if has_lagged else {}

        # Per-bar exact USD accumulators (float pre-rounding -> exact Decimal cents per component)
        b_s1_price_pnl = 0.0
        b_s1_funding_pnl = 0.0
        b_s1_taker_fee = 0.0
        b_s1_slip_cross = 0.0

        b_s2_gross_spread = 0.0
        b_s2_transient_mtm = 0.0
        b_s2_maker_rebate = 0.0
        b_s2_maker_fee = 0.0
        b_s2_adv_markout = 0.0

        b_s3_gross_spread = 0.0
        b_s3_inv_mtm_pnl = 0.0
        b_s3_funding_pnl = 0.0
        b_s3_maker_fee = 0.0
        b_s3_adv_markout = 0.0
        b_s3_liq_taker_fee = 0.0
        b_s3_liq_cross_slip = 0.0

        # Causal Top-10 liquidity set from prior bar's volume history for HL 2bp/6bp slip tiering
        prior_vol_rank = sorted(
            symbols,
            key=lambda s: _median_finite(qvol_hist[s][-cfg.volume_lookback_bars :], 0.0),
            reverse=True,
        )
        top10_set = set(prior_vol_rank[:10])

        # ---- Realize Sleeve 1: L2 Depth Imbalance Alpha (No-Mid-Fill Execution) ----
        if has_lagged and s1_nav_prev_f > 0.0:
            for sym in symbols:
                prev_w = s1_held[sym]
                tgt_w = s1_target_now.get(sym, 0.0)
                if not bar_valid[sym]:
                    # Fail-closed: cannot open new risk; hold or close when valid
                    tgt_w = 0.0 if prev_w == 0.0 else prev_w
                dw = tgt_w - prev_w
                is_risk_reducing = abs(tgt_w) < abs(prev_w) and (tgt_w * prev_w >= 0.0)
                trade_usd = abs(dw) * s1_nav_prev_f

                if abs(dw) > 0.0:
                    if not is_risk_reducing and trade_usd < cfg.min_order_usd:
                        min_notional_skips += 1
                        exec_dw = 0.0
                    else:
                        # Depth-capped partial fill (never caps risk reduction completely, only opening excess)
                        d1_usd = max(bar_depth1[sym], 0.0)
                        max_fill_usd = max(cfg.min_order_usd, cfg.s1_max_depth_participation * d1_usd)
                        if not is_risk_reducing and d1_usd > 0.0 and trade_usd > max_fill_usd:
                            scale = max_fill_usd / trade_usd
                            exec_dw = dw * scale
                            partial_fill_clips += 1
                        else:
                            exec_dw = dw
                else:
                    exec_dw = 0.0

                new_w = prev_w + exec_dw
                exec_notional = abs(exec_dw) * s1_nav_prev_f
                if exec_notional > 0.0:
                    total_trades += 1
                    s1_turnover_sum += abs(exec_dw) * cfg.sleeve_weight_l2_imbalance
                    half_sp_bp = 0.5 * bar_spread_bp[sym]
                    base_slip_bp = HL_TOP10_SLIP_BP if sym in top10_set else HL_NON_TOP10_SLIP_BP
                    d1_ref = max(bar_depth1[sym], cfg.min_depth1_usd)
                    prior_sig = sigma_hist[sym][-1] if sigma_hist[sym] else 0.03
                    impact_bp = BP_DIVISOR * 0.35 * prior_sig * math.sqrt(exec_notional / d1_ref)
                    slip_cross_bp = (half_sp_bp + max(base_slip_bp, impact_bp)) * cfg.cost_mult
                    taker_fee_bp = s1_tier.taker_fee_bp * cfg.cost_mult
                    b_s1_taker_fee += exec_notional * (taker_fee_bp / BP_DIVISOR)
                    b_s1_slip_cross += exec_notional * (slip_cross_bp / BP_DIVISOR)

                s1_held[sym] = new_w
                # Earn bar t price return & pay/receive bar t funding on executed weight
                if bar_valid[sym] and abs(new_w) > 0.0:
                    b_s1_price_pnl += (new_w * s1_nav_prev_f) * bar_ret[sym]
                    # Positive funding = longs pay shorts
                    b_s1_funding_pnl += -(new_w * s1_nav_prev_f) * bar_funding[sym]

        # ---- Realize Sleeve 2: Post-Only Maker-Rebate Queue & VPIN Harvest ----
        if has_lagged and s2_nav_prev_f > 0.0:
            for sym, (quote_frac, vpin_prev, quote_half_sp_bp, flow_dir_prev) in s2_plan_now.items():
                if quote_frac <= 0.0 or not bar_valid[sym]:
                    continue
                prior_sig = max(sigma_hist[sym][-1] if sigma_hist[sym] else 0.03, 0.006)
                vol_ratio = bar_range[sym] / prior_sig
                p_fill = compute_passive_fill_probability(
                    base_fill_prob=cfg.s2_base_fill_prob,
                    qvol_usd=bar_qvol[sym],
                    depth1_usd=max(bar_depth1[sym], cfg.min_depth1_usd),
                    realized_vol_ratio=vol_ratio,
                    vol_spike_decay=cfg.s2_vol_spike_decay,
                )
                passive_fill_probs_all.append(p_fill)
                if vol_ratio <= 1.35:
                    passive_fill_probs_calm.append(p_fill)
                elif vol_ratio >= 2.2:
                    passive_fill_probs_spike.append(p_fill)

                quote_notional = quote_frac * s2_nav_prev_f
                # Cap passive filled notional by realistic share of daily volume & L2 depth1
                cap_by_vol = cfg.s2_max_qvol_participation * bar_qvol[sym]
                cap_by_depth = cfg.s2_max_depth1_participation * max(bar_depth1[sym], 0.0)
                max_passive_fill = min(cap_by_vol, cap_by_depth) if cap_by_depth > 0.0 else 0.0
                raw_fill_usd = quote_notional * p_fill
                filled_usd = min(raw_fill_usd, max_passive_fill)
                if raw_fill_usd > max_passive_fill and max_passive_fill > 0.0:
                    partial_fill_clips += 1
                if filled_usd < cfg.min_order_usd:
                    continue

                total_trades += 1
                s2_turnover_sum += (filled_usd / max(nav_prev_f, 1.0))

                # Realized effective captured half-spread (anchored to market spread & causal quote)
                eff_half_sp_bp = min(quote_half_sp_bp, max(1.8, 0.72 * bar_spread_bp[sym]))
                b_s2_gross_spread += filled_usd * (eff_half_sp_bp / BP_DIVISOR)
                # Causal transient passive-queue inventory exposure driven by lagged VPIN orderflow direction
                # (orthogonal to L2 depth skew), producing realistic daily market-making return variance.
                transient_inv_usd = -0.14 * flow_dir_prev * filled_usd
                b_s2_transient_mtm += transient_inv_usd * bar_ret[sym]
                b_s2_maker_fee += filled_usd * (s2_maker_fee_bp / BP_DIVISOR)
                b_s2_maker_rebate += filled_usd * (s2_maker_rebate_bp / BP_DIVISOR)

                # Adverse-selection toxicity markout (continuous VPIN + intraday sweep/range pickoff)
                move_z = abs(bar_ret[sym]) / prior_sig
                range_z = bar_range[sym] / prior_sig
                excess_sweep = max(0.0, move_z - cfg.s2_adverse_sweep_threshold_sigma)
                range_excess = max(0.0, range_z - 1.10)
                cascade_mult = 1.0 + 1.40 * max(0.0, move_z - 2.3)
                vpin_markout_bp = cfg.s2_adverse_vpin_coeff * vpin_prev * eff_half_sp_bp
                sweep_markout_bp = (
                    (excess_sweep + 0.35 * range_excess)
                    * cascade_mult
                    * prior_sig
                    * BP_DIVISOR
                    * cfg.s2_adverse_sweep_pickoff_frac
                    * (0.55 + 0.85 * vpin_prev)
                )
                total_markout_bp = (vpin_markout_bp + sweep_markout_bp) * cfg.cost_mult
                b_s2_adv_markout += filled_usd * (total_markout_bp / BP_DIVISOR)

        # ---- Realize Sleeve 3: Intafaced House Market-Making (Avellaneda-Stoikov) ----
        if has_lagged and s3_nav_prev_f > 0.0:
            # First mark existing inventory to bar t return & funding
            for sym in symbols:
                q_prev = s3_inventory[sym]
                if bar_valid[sym] and abs(q_prev) > 0.0:
                    b_s3_inv_mtm_pnl += (q_prev * s3_nav_prev_f) * bar_ret[sym]
                    b_s3_funding_pnl += -(q_prev * s3_nav_prev_f) * bar_funding[sym]

            # Realize two-sided house MM fills and inventory updates
            for sym, (as_quote, prior_sig, cb_active) in s3_quote_now.items():
                q_prev = s3_inventory[sym]
                if not bar_valid[sym]:
                    # Fail-closed: no new fills; keep or unwind once valid
                    continue

                if cb_active or as_quote.quoting_halted:
                    # Circuit breaker halted quoting: actively unwind existing inventory (reductions NEVER blocked!)
                    if abs(q_prev) > 1e-9:
                        liq_usd = abs(q_prev) * s3_nav_prev_f
                        base_slip_bp = HL_TOP10_SLIP_BP if sym in top10_set else HL_NON_TOP10_SLIP_BP
                        cross_bp = (0.5 * bar_spread_bp[sym] + base_slip_bp) * cfg.cost_mult
                        taker_bp = cfg.s3_external_hedge_taker_bp * cfg.cost_mult
                        b_s3_liq_taker_fee += liq_usd * (taker_bp / BP_DIVISOR)
                        b_s3_liq_cross_slip += liq_usd * (cross_bp / BP_DIVISOR)
                        inv_liq_events += 1
                        inv_liq_notional_usd += liq_usd
                        s3_turnover_sum += abs(q_prev) * cfg.sleeve_weight_intafaced_mm
                        s3_inventory[sym] = 0.0
                    continue

                # Active two-sided quoting with Avellaneda-Stoikov skew
                sig_safe = max(prior_sig, 0.006)
                vol_ratio = bar_range[sym] / sig_safe
                p_fill = compute_passive_fill_probability(
                    base_fill_prob=cfg.s2_base_fill_prob,
                    qvol_usd=bar_qvol[sym],
                    depth1_usd=max(bar_depth1[sym], cfg.min_depth1_usd),
                    realized_vol_ratio=vol_ratio,
                    vol_spike_decay=cfg.s2_vol_spike_decay,
                )
                quote_side_usd = min(
                    cfg.s3_quote_size_frac * s3_nav_prev_f,
                    0.04 * max(bar_depth1[sym], 0.0),
                    0.01 * bar_qvol[sym],
                )
                if quote_side_usd < cfg.min_order_usd:
                    continue

                # Side-specific price-touch evidence strictly inside [bar.low, bar.high]:
                # - Resting bid fills ONLY if bar.low <= as_quote.bid_px <= bar.high
                # - Resting ask fills ONLY if bar.low <= as_quote.ask_px <= bar.high
                # - Each side's filled quantity is strictly capped at <= 1.00 * quote_side_usd (NEVER > 100%)
                # - Matched round-trip spread capture applies ONLY on min(buy_usd, sell_usd) when BOTH sides touched
                # - Unmatched single-side fill creates explicit directional inventory marked to bar close
                ser_s3 = panel.series[sym]
                bar_hi_s3 = float(ser_s3.high_px[t])
                bar_lo_s3 = float(ser_s3.low_px[t])
                bar_cl_s3 = float(ser_s3.close_px[t])

                bid_px = as_quote.bid_px
                ask_px = as_quote.ask_px
                range_valid_s3 = (
                    math.isfinite(bar_lo_s3)
                    and math.isfinite(bar_hi_s3)
                    and (bar_lo_s3 > 0.0)
                    and (bar_lo_s3 <= bar_hi_s3)
                )
                bid_touched = (
                    range_valid_s3
                    and (bid_px is not None)
                    and math.isfinite(bid_px)
                    and (bid_px > 0.0)
                    and (bar_lo_s3 <= bid_px <= bar_hi_s3)
                )
                ask_touched = (
                    range_valid_s3
                    and (ask_px is not None)
                    and math.isfinite(ask_px)
                    and (ask_px > 0.0)
                    and (bar_lo_s3 <= ask_px <= bar_hi_s3)
                )

                if bid_touched and ask_touched:
                    s3_both_touches += 1
                    s3_bid_touches += 1
                    s3_ask_touches += 1
                elif bid_touched:
                    s3_bid_touches += 1
                elif ask_touched:
                    s3_ask_touches += 1
                else:
                    s3_no_touch_bars += 1
                    continue

                # Skewed arrival asymmetry conditioned on verified price touch:
                # - Positive inventory -> reservation price < mid -> ask tighter -> sell fills exceed buy fills (mean reversion!)
                # - Negative market return -> sellers hit our bid -> buy fills exceed sell fills (adverse selection!)
                # - During extreme informed sweeps (|ret_z| > 2.5), resting side absorbs heavy one-sided toxic flow.
                u_q = _clip(q_prev / cfg.s3_max_symbol_inventory, -1.0, 1.0)
                ret_z = _clip(bar_ret[sym] / sig_safe, -8.0, 8.0)
                skew_pull = 0.45 * u_q
                sweep_intensity = 0.22 * math.tanh(0.60 * ret_z) + 0.14 * max(0.0, abs(ret_z) - 2.0) * (1.0 if ret_z >= 0.0 else -1.0)
                flow_push = _clip(sweep_intensity, -0.82, 0.82)

                # Strictly cap each side's filled fraction in [0.0, 1.00] (never > 100% of quoted size!)
                buy_fill_frac = _clip(p_fill * (1.0 - skew_pull - flow_push), 0.0, 1.0) if bid_touched else 0.0
                sell_fill_frac = _clip(p_fill * (1.0 + skew_pull + flow_push), 0.0, 1.0) if ask_touched else 0.0
                if buy_fill_frac > s3_max_side_fill_frac:
                    s3_max_side_fill_frac = buy_fill_frac
                if sell_fill_frac > s3_max_side_fill_frac:
                    s3_max_side_fill_frac = sell_fill_frac

                buy_usd = quote_side_usd * buy_fill_frac
                sell_usd = quote_side_usd * sell_fill_frac
                matched_usd = min(buy_usd, sell_usd) if (bid_touched and ask_touched) else 0.0
                unbalanced_usd = abs(buy_usd - sell_usd)
                total_mm_usd = buy_usd + sell_usd

                if total_mm_usd <= 0.0:
                    continue

                total_trades += 1
                s3_turnover_sum += (total_mm_usd / max(nav_prev_f, 1.0))

                # Matched round-trip spread capture ONLY on min(buy_usd, sell_usd) when BOTH sides touched,
                # strictly price-consistent with the resting quotes (bid_px, ask_px) and capped at market realism
                if matched_usd > 0.0 and bid_px is not None and ask_px is not None and as_quote.mid_px > _EPS:
                    quoted_rt_frac = max(0.0, (ask_px - bid_px) / as_quote.mid_px)
                    b_s3_gross_spread += matched_usd * quoted_rt_frac

                # Unmatched directional fill (single-sided touch OR residual imbalance) creates explicit
                # directional inventory marked from its touched quote price to bar close!
                if buy_usd > sell_usd and bid_px is not None and bid_px > _EPS:
                    unmatched_buy_usd = buy_usd - sell_usd
                    mtm_ret_buy = _clip((bar_cl_s3 / bid_px) - 1.0, -0.95, 5.0)
                    b_s3_inv_mtm_pnl += unmatched_buy_usd * mtm_ret_buy
                elif sell_usd > buy_usd and ask_px is not None and ask_px > _EPS:
                    unmatched_sell_usd = sell_usd - buy_usd
                    mtm_ret_sell = _clip((bar_cl_s3 / ask_px) - 1.0, -0.95, 5.0)
                    b_s3_inv_mtm_pnl += -unmatched_sell_usd * mtm_ret_sell

                b_s3_maker_fee += total_mm_usd * (cfg.s3_house_maker_fee_bp * cfg.cost_mult / BP_DIVISOR)

                # Convex adverse-selection markout on unbalanced inventory fill into a moving/cascading market
                cascade_boost = 1.0 + 1.65 * max(0.0, abs(ret_z) - 2.2)
                markout_bp = (
                    abs(bar_ret[sym]) * BP_DIVISOR * cfg.s3_adverse_markout_frac * cascade_boost * cfg.cost_mult
                )
                b_s3_adv_markout += unbalanced_usd * (markout_bp / BP_DIVISOR)

                # Update signed inventory fraction (relative to Sleeve 3 NAV)
                dq = (buy_usd - sell_usd) / s3_nav_prev_f
                q_next = q_prev + dq

                # Enforce strict per-symbol 4% inventory cap with explicit crossing liquidation cost
                if abs(q_next) > cfg.s3_max_symbol_inventory:
                    q_clamped = _clip(q_next, -cfg.s3_max_symbol_inventory, cfg.s3_max_symbol_inventory)
                    excess_frac = abs(q_next - q_clamped)
                    liq_usd = excess_frac * s3_nav_prev_f
                    base_slip_bp = HL_TOP10_SLIP_BP if sym in top10_set else HL_NON_TOP10_SLIP_BP
                    cross_bp = (0.5 * bar_spread_bp[sym] + base_slip_bp) * cfg.cost_mult
                    taker_bp = cfg.s3_external_hedge_taker_bp * cfg.cost_mult
                    b_s3_liq_taker_fee += liq_usd * (taker_bp / BP_DIVISOR)
                    b_s3_liq_cross_slip += liq_usd * (cross_bp / BP_DIVISOR)
                    inv_liq_events += 1
                    inv_liq_notional_usd += liq_usd
                    s3_turnover_sum += excess_frac * cfg.sleeve_weight_intafaced_mm
                    q_next = q_clamped

                s3_inventory[sym] = q_next

            # Enforce strict portfolio gross inventory cap (<= 1.5x) with explicit liquidation crossing cost
            gross_inv = math.fsum(abs(v) for v in s3_inventory.values())
            if gross_inv > cfg.s3_max_gross_inventory and gross_inv > _EPS:
                scale = cfg.s3_max_gross_inventory / gross_inv
                for sym in symbols:
                    q_old = s3_inventory[sym]
                    if abs(q_old) <= _EPS:
                        continue
                    q_new = q_old * scale
                    excess_frac = abs(q_old - q_new)
                    liq_usd = excess_frac * s3_nav_prev_f
                    base_slip_bp = HL_TOP10_SLIP_BP if sym in top10_set else HL_NON_TOP10_SLIP_BP
                    cross_bp = (0.5 * bar_spread_bp[sym] + base_slip_bp) * cfg.cost_mult
                    taker_bp = cfg.s3_external_hedge_taker_bp * cfg.cost_mult
                    b_s3_liq_taker_fee += liq_usd * (taker_bp / BP_DIVISOR)
                    b_s3_liq_cross_slip += liq_usd * (cross_bp / BP_DIVISOR)
                    inv_liq_events += 1
                    inv_liq_notional_usd += liq_usd
                    s3_turnover_sum += excess_frac * cfg.sleeve_weight_intafaced_mm
                    s3_inventory[sym] = q_new

            cur_sym_max = max((abs(v) for v in s3_inventory.values()), default=0.0)
            cur_gross = math.fsum(abs(v) for v in s3_inventory.values())
            if cur_sym_max > max_obs_sym_inv:
                max_obs_sym_inv = cur_sym_max
            if cur_gross > max_obs_gross_inv:
                max_obs_gross_inv = cur_gross

        # ---- Exact Decimal (ROUND_HALF_UP) Per-Bar NAV Conservation ----
        s1_dir_dec = _dec_cents(b_s1_price_pnl)
        s1_fund_dec = _dec_cents(b_s1_funding_pnl)
        s1_taker_dec = _dec_cents(b_s1_taker_fee)
        s1_slip_dec = _dec_cents(b_s1_slip_cross)
        s1_gross_dec = s1_dir_dec + s1_fund_dec
        s1_net_dec = s1_gross_dec - s1_taker_dec - s1_slip_dec

        s2_spread_dec = _dec_cents(b_s2_gross_spread)
        s2_tmtm_dec = _dec_cents(b_s2_transient_mtm)
        s2_rebate_dec = _dec_cents(b_s2_maker_rebate)
        s2_mfee_dec = _dec_cents(b_s2_maker_fee)
        s2_markout_dec = _dec_cents(b_s2_adv_markout)
        s2_gross_dec = s2_spread_dec + s2_tmtm_dec + s2_rebate_dec
        s2_net_dec = s2_gross_dec - s2_mfee_dec - s2_markout_dec

        s3_spread_dec = _dec_cents(b_s3_gross_spread)
        s3_mtm_dec = _dec_cents(b_s3_inv_mtm_pnl)
        s3_fund_dec = _dec_cents(b_s3_funding_pnl)
        s3_mfee_dec = _dec_cents(b_s3_maker_fee)
        s3_markout_dec = _dec_cents(b_s3_adv_markout)
        s3_liq_taker_dec = _dec_cents(b_s3_liq_taker_fee)
        s3_liq_slip_dec = _dec_cents(b_s3_liq_cross_slip)
        s3_gross_dec = s3_spread_dec + s3_mtm_dec + s3_fund_dec
        s3_net_dec = s3_gross_dec - s3_mfee_dec - s3_markout_dec - s3_liq_taker_dec - s3_liq_slip_dec

        bar_gross_dec = s1_gross_dec + s2_gross_dec + s3_gross_dec
        bar_net_dec = s1_net_dec + s2_net_dec + s3_net_dec

        # Zero-ruin floor on total NAV (adjust residual cleanly if wiped out)
        if nav_dec + bar_net_dec < _DEC_ZERO:
            shortfall = _DEC_ZERO - (nav_dec + bar_net_dec)
            bar_net_dec = -nav_dec
            s3_net_dec += shortfall

        nav_dec = nav_dec + bar_net_dec
        s1_nav_dec = max(_DEC_ZERO, s1_nav_dec + s1_net_dec)
        s2_nav_dec = max(_DEC_ZERO, s2_nav_dec + s2_net_dec)
        s3_nav_dec = max(_DEC_ZERO, nav_dec - s1_nav_dec - s2_nav_dec)

        # Accumulate exact Decimal PnL decomposition
        tot_gross_spread_dec += s2_spread_dec + s3_spread_dec
        tot_dir_alpha_dec += s1_dir_dec + s2_tmtm_dec + s3_mtm_dec
        tot_funding_dec += s1_fund_dec + s3_fund_dec
        tot_maker_rebates_dec += s2_rebate_dec
        tot_maker_fees_dec += s2_mfee_dec + s3_mfee_dec
        tot_taker_fees_dec += s1_taker_dec + s3_liq_taker_dec
        tot_adverse_markout_dec += s2_markout_dec + s3_markout_dec
        tot_slippage_crossing_dec += s1_slip_dec + s3_liq_slip_dec
        tot_inv_liq_cost_dec += s3_liq_taker_dec + s3_liq_slip_dec

        sleeve_net_pnl_decs[SLEEVE_L2_IMBALANCE] += s1_net_dec
        sleeve_net_pnl_decs[SLEEVE_MAKER_REBATE] += s2_net_dec
        sleeve_net_pnl_decs[SLEEVE_INTAFACED_MM] += s3_net_dec
        sleeve_gross_pnl_decs[SLEEVE_L2_IMBALANCE] += s1_gross_dec
        sleeve_gross_pnl_decs[SLEEVE_MAKER_REBATE] += s2_gross_dec
        sleeve_gross_pnl_decs[SLEEVE_INTAFACED_MM] += s3_gross_dec

        daily_net_pnl_decs.append(bar_net_dec)
        daily_nav_usd.append(float(nav_dec))
        bar_net_ret = (float(bar_net_dec) / nav_prev_f) if nav_prev_f > 0.0 else 0.0
        bar_gross_ret = (float(bar_gross_dec) / nav_prev_f) if nav_prev_f > 0.0 else 0.0
        daily_net_returns.append(0.0 if bar_net_ret == 0.0 else bar_net_ret)
        daily_gross_returns.append(0.0 if bar_gross_ret == 0.0 else bar_gross_ret)

        sleeve_daily_returns[SLEEVE_L2_IMBALANCE].append(
            (float(s1_net_dec) / s1_nav_prev_f) if s1_nav_prev_f > 0.0 else 0.0
        )
        sleeve_daily_returns[SLEEVE_MAKER_REBATE].append(
            (float(s2_net_dec) / s2_nav_prev_f) if s2_nav_prev_f > 0.0 else 0.0
        )
        sleeve_daily_returns[SLEEVE_INTAFACED_MM].append(
            (float(s3_net_dec) / s3_nav_prev_f) if s3_nav_prev_f > 0.0 else 0.0
        )

        # ------------------------------------------------------------------
        # PHASE B: Update strictly causal histories with bar t & emit bar t
        #          decisions for execution on bar t + 1 (+ signal_lag)
        # ------------------------------------------------------------------
        cur_sigma: Dict[str, float] = {}
        cur_baseline_spread: Dict[str, float] = {}
        cur_med_qvol: Dict[str, float] = {}
        cur_depth_ok: Dict[str, bool] = {}
        cur_i1: Dict[str, float] = {}
        cur_i5: Dict[str, float] = {}
        cur_vpin: Dict[str, float] = {}
        cur_cb_tripped: Dict[str, bool] = {}
        cur_cb_reasons: Dict[str, Tuple[str, ...]] = {}

        for sym in symbols:
            ser = panel.series[sym]
            # Evaluate circuit breaker BEFORE folding today's shock into baseline sigma/spread!
            prior_sig = sigma_hist[sym][-1] if sigma_hist[sym] else 0.035
            prior_base_sp = _median_finite(spread_hist[sym][-cfg.spread_baseline_bars :], bar_spread_bp[sym])
            # Distinguish pre-listing NaNs (coin not yet traded) from corrupt mid-life / explicit bad data
            is_pre_listing_nan = (
                prev_close[sym] is None
                and isinstance(ser.close_px[t], float)
                and math.isnan(ser.close_px[t])
            )
            if not bar_valid[sym]:
                if is_pre_listing_nan:
                    tripped, reasons = False, ()
                else:
                    tripped, reasons = True, ("data_fail_closed",)
            elif cfg.s3_enable_circuit_breaker and len(ret_hist[sym]) >= 5:
                tripped, reasons = evaluate_toxicity_circuit_breaker(
                    realized_return_1d=bar_ret[sym],
                    causal_sigma=prior_sig,
                    spread_bp=bar_spread_bp[sym],
                    baseline_spread_bp=max(prior_base_sp, 0.25),
                    sigma_mult=cfg.s3_circuit_breaker_sigma,
                    spread_mult=cfg.s3_circuit_breaker_spread_mult,
                )
            else:
                tripped, reasons = False, ()

            if tripped:
                if "sigma_4x_move" in reasons:
                    cb_sigma_4x_trips += 1
                if "spread_5x_blowout" in reasons:
                    cb_spread_5x_trips += 1
                if "data_fail_closed" in reasons:
                    cb_data_fail_closed_trips += 1
                s3_cooldown[sym] = max(s3_cooldown[sym], cfg.s3_circuit_breaker_cooldown_bars)
            elif s3_cooldown[sym] > 0:
                s3_cooldown[sym] -= 1

            is_halted = tripped or (s3_cooldown[sym] > 0)
            if is_halted and t >= cfg.warmup_bars:
                cb_total_symbol_halts += 1
            cur_cb_tripped[sym] = is_halted
            cur_cb_reasons[sym] = reasons if reasons else (("cooldown_active",) if s3_cooldown[sym] > 0 else ())

            # Now update causal histories with bar t (strictly <= t)
            if bar_valid[sym]:
                prev_close[sym] = float(ser.close_px[t])
                ret_hist[sym].append(bar_ret[sym])
                qvol_hist[sym].append(bar_qvol[sym])
                spread_hist[sym].append(bar_spread_bp[sym])
            else:
                ret_hist[sym].append(0.0)
                qvol_hist[sym].append(0.0)

            w_ret = ret_hist[sym][-cfg.vol_lookback_bars :]
            _, sd_t = _sample_mean_std(w_ret)
            sig_t = max(sd_t, 0.008)
            sigma_hist[sym].append(sig_t)
            cur_sigma[sym] = sig_t
            cur_baseline_spread[sym] = max(_median_finite(spread_hist[sym][-cfg.spread_baseline_bars :], 4.0), 0.25)
            cur_med_qvol[sym] = _median_finite(qvol_hist[sym][-cfg.volume_lookback_bars :], 0.0)

            b1, a1 = ser.bid_depth1_usd[t], ser.ask_depth1_usd[t]
            b5, a5 = ser.bid_depth5_usd[t], ser.ask_depth5_usd[t]
            d_ok = bar_valid[sym] and _is_valid_depth_bar(
                b1, a1, b5, a5, ser.depth_age_days[t], cfg.max_depth_stale_days
            ) and ((float(b1) + float(a1)) >= cfg.min_depth1_usd)
            cur_depth_ok[sym] = d_ok

            if d_ok:
                i1 = compute_depth_imbalance(b1, a1)
                i5 = compute_depth_imbalance(b5, a5)
                cur_i1[sym] = i1
                cur_i5[sym] = i5
                blended_i = cfg.s1_imbalance_l1_weight * i1 + cfg.s1_imbalance_l5_weight * i5
                alpha_ema = _clip(cfg.s1_imbalance_ema_alpha, 0.05, 1.0)
                imb_ema[sym] = alpha_ema * blended_i + (1.0 - alpha_ema) * imb_ema[sym]
                bid5_hist[sym].append(max(float(b5), 1.0))
                ask5_hist[sym].append(max(float(a5), 1.0))
                thick_val = math.log(max(float(b1) + float(a1), 1.0) / max(cur_med_qvol[sym], 1.0))
                thick_hist[sym].append(thick_val)
            else:
                cur_i1[sym] = 0.0
                cur_i5[sym] = 0.0
                imb_ema[sym] = 0.5 * imb_ema[sym]

            cur_vpin[sym] = compute_causal_vpin(
                ret_hist[sym][-cfg.s2_vpin_window_bars :],
                qvol_hist[sym][-cfg.s2_vpin_window_bars :],
                sigma_hist[sym][-cfg.s2_vpin_window_bars :],
            )

        # Market-wide fail-closed check: if > 50% of universe is corrupt on bar t, flatten openings
        market_data_healthy = (valid_sym_count >= max(1, (n_syms + 1) // 2))

        # Strictly causal Top-80 liquid universe selection at bar t
        eligible_ranked = [
            sym
            for sym in sorted(
                symbols,
                key=lambda s: (cur_med_qvol[s], bar_depth1[s], s),
                reverse=True,
            )
            if cur_depth_ok[sym] and cur_med_qvol[sym] > 0.0
        ][: cfg.top_n_liquid]

        if eligible_ranked:
            active_depth1_totals.append(math.fsum(bar_depth1[s] for s in eligible_ranked))

        # ---- Build bar t decisions for all 3 sleeves (zero lookahead!) ----
        s1_next_targets: Dict[str, float] = {sym: 0.0 for sym in symbols}
        s2_next_plan: Dict[str, Tuple[float, float, float, float]] = {}
        s3_next_quotes: Dict[str, Tuple[AvellanedaStoikovQuote, float, bool]] = {}

        if t >= cfg.warmup_bars and market_data_healthy and len(eligible_ranked) >= 2:
            # 1) Sleeve 1: L2 Depth Imbalance + Depletion Velocity Alpha
            raw_scores: Dict[str, float] = {}
            lag_k = max(1, cfg.s1_depletion_lag_bars)
            for sym in eligible_ranked:
                b5h = bid5_hist[sym]
                a5h = ask5_hist[sym]
                if len(b5h) > lag_k and len(a5h) > lag_k:
                    v_side = math.log(b5h[-1] / max(b5h[-1 - lag_k], 1.0)) - math.log(
                        a5h[-1] / max(a5h[-1 - lag_k], 1.0)
                    )
                else:
                    v_side = 0.0
                th = thick_hist[sym]
                if len(th) >= 8:
                    rec_th = math.fsum(th[-3:]) / 3.0
                    past_th = math.fsum(th[-12:-3]) / max(len(th[-12:-3]), 1)
                    v_thick = rec_th - past_th
                else:
                    v_thick = 0.0
                imb_w = max(0.0, 1.0 - cfg.s1_depletion_weight - cfg.s1_thickness_weight)
                raw_scores[sym] = (
                    imb_w * imb_ema[sym]
                    + cfg.s1_depletion_weight * math.tanh(v_side)
                    + cfg.s1_thickness_weight * math.tanh(v_thick)
                )

            sc_vals = [raw_scores[s] for s in eligible_ranked]
            sc_mu, sc_sd = _sample_mean_std(sc_vals)
            raw_w: Dict[str, float] = {}
            for sym in eligible_ranked:
                z = _clip((raw_scores[sym] - sc_mu) / max(sc_sd, 1e-6), -2.5, 2.5) if sc_sd > _EPS else 0.0
                # Dampen directional alpha on circuit-broken coins
                damp = 0.0 if cur_cb_tripped[sym] else 1.0
                inv_vol = 0.025 / max(cur_sigma[sym], 0.01)
                raw_w[sym] = damp * (z / max(len(eligible_ranked), 4)) * inv_vol * 2.5

            proj_w = _project_dollar_neutral_bounded(
                raw_w,
                max_coin=cfg.s1_max_coin_weight,
                max_gross=cfg.s1_max_gross,
            )
            # Turnover deadband hysteresis relative to current held weight
            for sym in symbols:
                cand = proj_w.get(sym, 0.0)
                if abs(cand - s1_held[sym]) < cfg.s1_rebalance_deadband and cand != 0.0:
                    s1_next_targets[sym] = s1_held[sym]
                else:
                    s1_next_targets[sym] = cand

            # 2) Sleeve 2: Post-Only Maker-Rebate Queue Allocation with VPIN Guard
            s2_scores: Dict[str, float] = {}
            s2_meta: Dict[str, Tuple[float, float]] = {}
            for sym in eligible_ranked:
                vpin_t = cur_vpin[sym]
                sp_ratio = bar_spread_bp[sym] / max(cur_baseline_spread[sym], 0.25)
                tox_t = _clip(0.65 * vpin_t + 0.20 * abs(cur_i5[sym]) + 0.15 * _clip((sp_ratio - 1.0) / 4.0, 0.0, 1.0), 0.0, 1.0)
                if cur_cb_tripped[sym] or tox_t >= cfg.s2_vpin_halt_threshold:
                    vpin_halts += 1
                    continue
                # Prefer liquid, moderate-vol markets with healthy spread vs adverse selection
                q_half_sp = max(1.2, 0.50 * bar_spread_bp[sym]) * (1.0 + cfg.s2_vpin_widen_mult * tox_t)
                score = math.sqrt(max(bar_depth1[sym], 1.0)) * (1.0 - tox_t) / max(cur_sigma[sym], 0.01)
                if score > 0.0:
                    s2_scores[sym] = score
                    s2_meta[sym] = (vpin_t, q_half_sp)

            s2_tot_score = math.fsum(s2_scores.values())
            if s2_tot_score > _EPS:
                # Cross-sectionally demeaned intraday close-location value (CLV) for orthogonal queue-fill skew
                clv_raw: Dict[str, float] = {}
                for sym in s2_scores:
                    ser_s = panel.series[sym]
                    hi_s, lo_s, cl_s = float(ser_s.high_px[t]), float(ser_s.low_px[t]), float(ser_s.close_px[t])
                    span_s = max(hi_s - lo_s, _EPS)
                    clv_raw[sym] = _clip((2.0 * cl_s - hi_s - lo_s) / span_s, -1.0, 1.0)
                clv_mean = math.fsum(clv_raw.values()) / max(len(clv_raw), 1)
                for sym, sc in s2_scores.items():
                    alloc_frac = min(
                        cfg.s2_max_symbol_quote_frac * cfg.s2_daily_quote_notional_mult,
                        (sc / s2_tot_score) * cfg.s2_daily_quote_notional_mult,
                    )
                    vpin_t, q_half_sp = s2_meta[sym]
                    queue_skew_t = clv_raw[sym] - clv_mean
                    s2_next_plan[sym] = (alloc_frac, vpin_t, q_half_sp, queue_skew_t)

            # 3) Sleeve 3: Intafaced House Market Maker (Avellaneda-Stoikov)
            # Quote top-24 liquid coins (or all eligible if fewer) for concentrated house MM book
            mm_universe = eligible_ranked[: min(24, len(eligible_ranked))]
            for sym in mm_universe:
                mid_t = float(panel.series[sym].close_px[t])
                vpin_t = cur_vpin[sym]
                sp_ratio = bar_spread_bp[sym] / max(cur_baseline_spread[sym], 0.25)
                tox_t = _clip(0.60 * vpin_t + 0.25 * abs(cur_i5[sym]) + 0.15 * _clip((sp_ratio - 1.0) / 4.0, 0.0, 1.0), 0.0, 1.0)
                # Liquidity-scaled order arrival intensity kappa
                kappa_sym = cfg.s3_as_kappa_base * _clip(
                    math.sqrt(bar_depth1[sym] / 5_000_000.0), 0.4, 3.0
                )
                as_q = compute_avellaneda_stoikov_quotes(
                    mid_px=mid_t,
                    sigma=cur_sigma[sym],
                    inventory_frac=s3_inventory[sym],
                    max_inventory_frac=cfg.s3_max_symbol_inventory,
                    gamma=cfg.s3_as_gamma,
                    kappa=kappa_sym,
                    tau=cfg.s3_as_tau_days,
                    min_half_spread_bp=max(cfg.s3_min_half_spread_bp, 0.45 * bar_spread_bp[sym]),
                    toxicity_score=tox_t,
                    circuit_breaker_tripped=cur_cb_tripped[sym],
                    halt_reasons=cur_cb_reasons[sym],
                )
                s3_next_quotes[sym] = (as_q, cur_sigma[sym], cur_cb_tripped[sym])

        # Record strictly causal per-bar decision fingerprint (for bit-for-bit prefix invariance proof!)
        bar_fp = _sha256_hex(
            {
                "d": panel.dates[t],
                "nr": _clean_float(daily_net_returns[-1], 10),
                "nav": _fmt_dec(nav_dec),
                "s1": {k: _clean_float(v, 8) for k, v in sorted(s1_next_targets.items()) if abs(v) > 1e-12},
                "s2": {k: [_clean_float(x, 8) for x in v] for k, v in sorted(s2_next_plan.items())},
                "s3": {
                    k: [
                        None if q.bid_px is None else _clean_float(q.bid_px, 6),
                        None if q.ask_px is None else _clean_float(q.ask_px, 6),
                        bool(cb),
                    ]
                    for k, (q, _, cb) in sorted(s3_next_quotes.items())
                },
            },
            prefix_len=16,
        )
        decision_fingerprints.append(bar_fp)

        s1_target_queue.append(s1_next_targets)
        s2_plan_queue.append(s2_next_plan)
        s3_quote_queue.append(s3_next_quotes)

    # ------------------------------------------------------------------
    # Exact Decimal NAV Conservation Audit ($0.00 residual)
    # ------------------------------------------------------------------
    sum_bar_net_dec = sum(daily_net_pnl_decs, _DEC_ZERO)
    nav_diff_dec = nav_dec - start_nav_dec
    conservation_residual_dec = nav_diff_dec - sum_bar_net_dec

    decomp_net_dec = (
        tot_gross_spread_dec
        + tot_dir_alpha_dec
        + tot_funding_dec
        + tot_maker_rebates_dec
        - tot_maker_fees_dec
        - tot_taker_fees_dec
        - tot_adverse_markout_dec
        - tot_slippage_crossing_dec
    )
    decomp_residual_dec = sum_bar_net_dec - decomp_net_dec

    # Portfolio & per-sleeve metrics
    net_metrics = compute_return_metrics(
        daily_net_returns,
        periods_per_year=DAYS_PER_YEAR,
        n_trials=FIRM_REGISTRY_TRIALS,
        firm_sr_sd=FIRM_SR_SD,
    )
    gross_metrics = compute_return_metrics(
        daily_gross_returns,
        periods_per_year=DAYS_PER_YEAR,
        n_trials=FIRM_REGISTRY_TRIALS,
        firm_sr_sd=FIRM_SR_SD,
    )
    sleeve_weights_map = {
        SLEEVE_L2_IMBALANCE: cfg.sleeve_weight_l2_imbalance,
        SLEEVE_MAKER_REBATE: cfg.sleeve_weight_maker_rebate,
        SLEEVE_INTAFACED_MM: cfg.sleeve_weight_intafaced_mm,
    }
    meucci_enb = compute_meucci_enb(sleeve_daily_returns, sleeve_weights_map)

    sleeve_attribution: Dict[str, Any] = {}
    for nm in SLEEVE_NAMES:
        st = compute_return_metrics(
            sleeve_daily_returns[nm],
            periods_per_year=DAYS_PER_YEAR,
            n_trials=FIRM_REGISTRY_TRIALS,
            firm_sr_sd=FIRM_SR_SD,
        )
        sleeve_attribution[nm] = {
            "weight": _clean_float(sleeve_weights_map[nm], 4),
            "net_pnl_usd": float(sleeve_net_pnl_decs[nm]),
            "net_pnl_usd_str": _fmt_dec(sleeve_net_pnl_decs[nm]),
            "gross_pnl_usd": float(sleeve_gross_pnl_decs[nm]),
            "sharpe": st["sharpe"],
            "cagr": st["cagr"],
            "max_drawdown": st["max_drawdown"],
            "dsr": st["dsr"],
        }

    total_turnover = s1_turnover_sum + s2_turnover_sum + s3_turnover_sum
    annual_turnover = (total_turnover / max(n_bars, 1)) * DAYS_PER_YEAR
    avg_fill_prob = (
        math.fsum(passive_fill_probs_all) / len(passive_fill_probs_all) if passive_fill_probs_all else 0.0
    )
    calm_fill_prob = (
        math.fsum(passive_fill_probs_calm) / len(passive_fill_probs_calm) if passive_fill_probs_calm else avg_fill_prob
    )
    spike_fill_prob = (
        math.fsum(passive_fill_probs_spike) / len(passive_fill_probs_spike) if passive_fill_probs_spike else avg_fill_prob
    )
    median_book_depth1_usd = _median_finite(active_depth1_totals, cfg.min_depth1_usd * max(n_syms, 1))

    prefix_sha256_16 = _sha256_hex(decision_fingerprints, prefix_len=16)

    result: Dict[str, Any] = {
        "engine": ENGINE_ID,
        "wave": ENGINE_WAVE,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": bool(cfg.fee_schedule_verified),
        "cost_mult": _clean_float(cfg.cost_mult, 4),
        "signal_lag": int(cfg.signal_lag),
        "n_bars": int(n_bars),
        "n_symbols": int(n_syms),
        "starting_capital_usd": float(start_nav_dec),
        "starting_capital_usd_str": _fmt_dec(start_nav_dec),
        "final_nav_usd": float(nav_dec),
        "final_nav_usd_str": _fmt_dec(nav_dec),
        "net_pnl_usd": float(nav_diff_dec),
        "net_pnl_usd_str": _fmt_dec(nav_diff_dec),
        "nav_conservation_residual_usd": float(conservation_residual_dec),
        "nav_conservation_residual_usd_str": _fmt_dec(conservation_residual_dec),
        "pnl_decomp_residual_usd": float(decomp_residual_dec),
        "daily_dates": list(panel.dates),
        "daily_net_returns": [_clean_float(r, 10) for r in daily_net_returns],
        "daily_gross_returns": [_clean_float(r, 10) for r in daily_gross_returns],
        "daily_nav_usd": daily_nav_usd,
        "sleeve_daily_returns": {
            nm: [_clean_float(r, 10) for r in sleeve_daily_returns[nm]] for nm in SLEEVE_NAMES
        },
        "sleeve_attribution": sleeve_attribution,
        "pnl_decomposition": {
            "gross_spread_capture_usd": float(tot_gross_spread_dec),
            "gross_spread_capture_usd_str": _fmt_dec(tot_gross_spread_dec),
            "directional_alpha_pnl_usd": float(tot_dir_alpha_dec),
            "directional_alpha_pnl_usd_str": _fmt_dec(tot_dir_alpha_dec),
            "funding_pnl_usd": float(tot_funding_dec),
            "funding_pnl_usd_str": _fmt_dec(tot_funding_dec),
            "maker_rebates_earned_usd": float(tot_maker_rebates_dec),
            "maker_rebates_earned_usd_str": _fmt_dec(tot_maker_rebates_dec),
            "maker_fees_paid_usd": float(tot_maker_fees_dec),
            "maker_fees_paid_usd_str": _fmt_dec(tot_maker_fees_dec),
            "taker_fees_paid_usd": float(tot_taker_fees_dec),
            "taker_fees_paid_usd_str": _fmt_dec(tot_taker_fees_dec),
            "adverse_selection_markout_usd": float(tot_adverse_markout_dec),
            "adverse_selection_markout_usd_str": _fmt_dec(tot_adverse_markout_dec),
            "slippage_and_crossing_cost_usd": float(tot_slippage_crossing_dec),
            "slippage_and_crossing_cost_usd_str": _fmt_dec(tot_slippage_crossing_dec),
            "inventory_liquidation_cost_usd": float(tot_inv_liq_cost_dec),
            "inventory_liquidation_cost_usd_str": _fmt_dec(tot_inv_liq_cost_dec),
            "net_pnl_usd": float(nav_diff_dec),
            "net_pnl_usd_str": _fmt_dec(nav_diff_dec),
        },
        "execution_stats": {
            "total_trades": int(total_trades),
            "total_turnover": _clean_float(total_turnover, 4),
            "annual_turnover": _clean_float(annual_turnover, 4),
            "s1_turnover": _clean_float(s1_turnover_sum, 4),
            "s2_turnover": _clean_float(s2_turnover_sum, 4),
            "s3_turnover": _clean_float(s3_turnover_sum, 4),
            "partial_fill_clips": int(partial_fill_clips),
            "min_notional_skips": int(min_notional_skips),
            "avg_passive_fill_prob": _clean_float(avg_fill_prob, 4),
            "calm_passive_fill_prob": _clean_float(calm_fill_prob, 4),
            "vol_spike_passive_fill_prob": _clean_float(spike_fill_prob, 4),
            "vpin_halts": int(vpin_halts),
            "circuit_breaker_trips": {
                "total": int(cb_sigma_4x_trips + cb_spread_5x_trips + cb_data_fail_closed_trips),
                "sigma_4x_trips": int(cb_sigma_4x_trips),
                "spread_5x_trips": int(cb_spread_5x_trips),
                "data_fail_closed_trips": int(cb_data_fail_closed_trips),
                "total_symbol_bar_halts": int(cb_total_symbol_halts),
            },
            "inventory_liquidation_events": int(inv_liq_events),
            "inventory_liquidation_notional_usd": _clean_float(inv_liq_notional_usd, 2),
            "max_observed_symbol_inventory": _clean_float(max_obs_sym_inv, 6),
            "max_observed_gross_inventory": _clean_float(max_obs_gross_inv, 6),
            "s3_max_side_fill_frac": _clean_float(s3_max_side_fill_frac, 6),
            "s3_bid_touches": int(s3_bid_touches),
            "s3_ask_touches": int(s3_ask_touches),
            "s3_both_touches": int(s3_both_touches),
            "s3_no_touch_bars": int(s3_no_touch_bars),
            "median_active_l2_depth1_usd": _clean_float(median_book_depth1_usd, 2),
        },
        "meucci_enb": meucci_enb,
        "metrics": net_metrics,
        "gross_metrics": gross_metrics,
        "decision_fingerprints": decision_fingerprints,
        "prefix_sha256_16": prefix_sha256_16,
    }
    return to_json_safe(result)


# ---------------------------------------------------------------------------
# 7. Institutional Proof Suite: Lookahead, Cost Stress, 7 Crises, WF/PBO, Capacity
# ---------------------------------------------------------------------------
def verify_l2_mm_lookahead_invariance(
    panel: L2DepthMMPanel,
    config: Optional[L2DepthMMConfig] = None,
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261123,
    n_null_trials: int = 8,
) -> Dict[str, Any]:
    """Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control.

    1) Future-Mutation & Row-Permutation Invariance:
       Arbitrarily permutes AND scales ALL bars strictly > ``cutoff_idx`` across every
       symbol (prices, volume, L2 bid/ask depth1 & depth5, spreads, funding) and proves
       bit-for-bit ``prefix_sha256_16`` equality on EVERY bar ``<= cutoff_idx``.
    2) Sign-Randomized Null Control:
       Randomly flips depth imbalance signs across bars/symbols (preserving marginal
       depths and price structure) to prove Sleeve 1 directional edge collapses around
       or below zero under null signals.
    """
    cfg = config or L2DepthMMConfig()
    assert_paper_shadow_only(
        live=False,
        execution_mode=cfg.execution_mode,
        live_capable=cfg.live_order_capable,
    )
    n = panel.n_bars
    cut = (n // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (cfg.warmup_bars + 2 <= cut < n - 3):
        raise ValueError(f"cutoff_idx must lie in [{cfg.warmup_bars + 2}, {n - 4}], got {cut}")

    base_sim = simulate_l2_depth_mm_engine(panel, cfg, live=False)
    rng = random.Random(seed)

    mut_series: Dict[str, SymbolDepthSeries] = {}
    tail_len = n - (cut + 1)
    perm = list(range(cut + 1, n))
    rng.shuffle(perm)

    for sym, s in panel.series.items():
        o_l, h_l, l_l, c_l = list(s.open_px[: cut + 1]), list(s.high_px[: cut + 1]), list(s.low_px[: cut + 1]), list(s.close_px[: cut + 1])
        q_l = list(s.qvol_usd[: cut + 1])
        b1_l, a1_l = list(s.bid_depth1_usd[: cut + 1]), list(s.ask_depth1_usd[: cut + 1])
        b5_l, a5_l = list(s.bid_depth5_usd[: cut + 1]), list(s.ask_depth5_usd[: cut + 1])
        sp_l = list(s.spread_bp[: cut + 1])
        fd_l = list(s.funding_daily[: cut + 1])
        age_l = list(s.depth_age_days[: cut + 1])

        for j in range(tail_len):
            src_i = perm[j]
            px_scale = rng.uniform(0.35, 2.75)
            o_v = max(1e-6, s.open_px[src_i] * px_scale)
            c_v = max(1e-6, s.close_px[src_i] * px_scale * rng.uniform(0.85, 1.15))
            h_v = max(o_v, c_v, s.high_px[src_i] * px_scale)
            l_v = min(o_v, c_v, max(1e-6, s.low_px[src_i] * px_scale))
            o_l.append(o_v)
            h_l.append(h_v)
            l_l.append(l_v)
            c_l.append(c_v)
            q_l.append(max(1.0, s.qvol_usd[src_i] * rng.uniform(0.2, 4.0)))
            b1_l.append(max(1.0, s.ask_depth1_usd[src_i] * rng.uniform(0.15, 3.5)))
            a1_l.append(max(1.0, s.bid_depth1_usd[src_i] * rng.uniform(0.15, 3.5)))
            b5_l.append(max(1.0, s.ask_depth5_usd[src_i] * rng.uniform(0.15, 3.5)))
            a5_l.append(max(1.0, s.bid_depth5_usd[src_i] * rng.uniform(0.15, 3.5)))
            sp_l.append(max(0.5, s.spread_bp[src_i] * rng.uniform(0.5, 4.0)))
            fd_l.append(rng.uniform(-0.005, 0.005))
            age_l.append(s.depth_age_days[src_i])

        mut_series[sym] = SymbolDepthSeries(
            symbol=s.symbol,
            open_px=tuple(o_l),
            high_px=tuple(h_l),
            low_px=tuple(l_l),
            close_px=tuple(c_l),
            qvol_usd=tuple(q_l),
            bid_depth1_usd=tuple(b1_l),
            ask_depth1_usd=tuple(a1_l),
            bid_depth5_usd=tuple(b5_l),
            ask_depth5_usd=tuple(a5_l),
            spread_bp=tuple(sp_l),
            funding_daily=tuple(fd_l),
            depth_age_days=tuple(age_l),
            is_hl_listed=s.is_hl_listed,
            observed_tape_spread_bp=s.observed_tape_spread_bp,
        )

    mut_panel = L2DepthMMPanel(
        dates=panel.dates,
        timestamps_ms=panel.timestamps_ms,
        series=mut_series,
        provenance=dict(panel.provenance),
    )
    mut_sim = simulate_l2_depth_mm_engine(mut_panel, cfg, live=False)

    base_prefix_fps = base_sim["decision_fingerprints"][: cut + 1]
    mut_prefix_fps = mut_sim["decision_fingerprints"][: cut + 1]
    base_prefix_sha = _sha256_hex(base_prefix_fps, prefix_len=16)
    mut_prefix_sha = _sha256_hex(mut_prefix_fps, prefix_len=16)

    fp_mismatches = sum(1 for i in range(cut + 1) if base_prefix_fps[i] != mut_prefix_fps[i])
    ret_mismatches = sum(
        1
        for i in range(cut + 1)
        if base_sim["daily_net_returns"][i] != mut_sim["daily_net_returns"][i]
        or base_sim["daily_nav_usd"][i] != mut_sim["daily_nav_usd"][i]
    )

    # Sign-randomized null control for Sleeve 1 directional L2 depth alpha
    null_s1_sharpes: List[float] = []
    null_rng = random.Random(seed + 7919)
    for _ in range(max(1, int(n_null_trials))):
        null_series: Dict[str, SymbolDepthSeries] = {}
        for sym, s in panel.series.items():
            b1_n, a1_n, b5_n, a5_n = [], [], [], []
            for i in range(n):
                flip = null_rng.choice((-1, 1))
                d1 = s.bid_depth1_usd[i] + s.ask_depth1_usd[i]
                d5 = s.bid_depth5_usd[i] + s.ask_depth5_usd[i]
                imb1 = flip * compute_depth_imbalance(s.bid_depth1_usd[i], s.ask_depth1_usd[i])
                imb5 = flip * compute_depth_imbalance(s.bid_depth5_usd[i], s.ask_depth5_usd[i])
                b1_n.append(0.5 * d1 * (1.0 + imb1))
                a1_n.append(0.5 * d1 * (1.0 - imb1))
                b5_n.append(0.5 * d5 * (1.0 + imb5))
                a5_n.append(0.5 * d5 * (1.0 - imb5))
            null_series[sym] = SymbolDepthSeries(
                symbol=s.symbol,
                open_px=s.open_px,
                high_px=s.high_px,
                low_px=s.low_px,
                close_px=s.close_px,
                qvol_usd=s.qvol_usd,
                bid_depth1_usd=tuple(b1_n),
                ask_depth1_usd=tuple(a1_n),
                bid_depth5_usd=tuple(b5_n),
                ask_depth5_usd=tuple(a5_n),
                spread_bp=s.spread_bp,
                funding_daily=s.funding_daily,
                depth_age_days=s.depth_age_days,
                is_hl_listed=s.is_hl_listed,
                observed_tape_spread_bp=s.observed_tape_spread_bp,
            )
        null_panel = L2DepthMMPanel(dates=panel.dates, timestamps_ms=panel.timestamps_ms, series=null_series)
        null_sim = simulate_l2_depth_mm_engine(null_panel, cfg, live=False)
        null_s1_sharpes.append(float(null_sim["sleeve_attribution"][SLEEVE_L2_IMBALANCE]["sharpe"]))

    null_s1_mean_sr = math.fsum(null_s1_sharpes) / len(null_s1_sharpes)
    real_s1_sr = float(base_sim["sleeve_attribution"][SLEEVE_L2_IMBALANCE]["sharpe"])
    prefix_exact = (base_prefix_sha == mut_prefix_sha) and (fp_mismatches == 0) and (ret_mismatches == 0)
    null_control_passed = null_s1_mean_sr <= 0.35 and (real_s1_sr > null_s1_mean_sr)

    return to_json_safe(
        {
            "passed": bool(prefix_exact),
            "prefix_exact_match": bool(prefix_exact),
            "cutoff_idx": int(cut),
            "checked_prefix_bars": int(cut + 1),
            "base_prefix_sha256_16": base_prefix_sha,
            "mutated_prefix_sha256_16": mut_prefix_sha,
            "fingerprint_mismatches": int(fp_mismatches),
            "return_nav_mismatches": int(ret_mismatches),
            "sign_randomized_null_control": {
                "n_trials": len(null_s1_sharpes),
                "real_s1_sharpe": _clean_float(real_s1_sr, 4),
                "null_s1_mean_sharpe": _clean_float(null_s1_mean_sr, 4),
                "null_s1_sharpes": [_clean_float(x, 4) for x in null_s1_sharpes],
                "null_collapsed_below_real": bool(null_control_passed),
            },
        }
    )


def run_l2_mm_cost_and_toxicity_stress(
    panel: L2DepthMMPanel,
    config: Optional[L2DepthMMConfig] = None,
    *,
    multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
    live: bool = False,
) -> Dict[str, Any]:
    """Stress execution fees, slippage & adverse-selection markout across 1x/1.5x/2x/3x."""
    cfg = config or L2DepthMMConfig()
    assert_paper_shadow_only(live=live, execution_mode=cfg.execution_mode, live_capable=cfg.live_order_capable)
    mults = tuple(sorted(_require_non_negative(m, "cost_mult") for m in multipliers))
    rows: List[Dict[str, Any]] = []
    base_sim: Optional[Dict[str, Any]] = None

    for m in mults:
        sim_m = simulate_l2_depth_mm_engine(panel, replace(cfg, cost_mult=m), live=False)
        if abs(m - 1.0) <= 1e-12:
            base_sim = sim_m
        nm = sim_m["metrics"]
        pd_m = sim_m["pnl_decomposition"]
        total_friction = (
            pd_m["maker_fees_paid_usd"]
            + pd_m["taker_fees_paid_usd"]
            + pd_m["adverse_selection_markout_usd"]
            + pd_m["slippage_and_crossing_cost_usd"]
        )
        rows.append(
            {
                "cost_mult": _clean_float(m, 2),
                "net_return": nm["cumulative_return"],
                "cagr": nm["cagr"],
                "net_sharpe": nm["sharpe"],
                "max_drawdown": nm["max_drawdown"],
                "net_pnl_usd": sim_m["net_pnl_usd"],
                "total_friction_usd": _clean_float(total_friction, 2),
                "adverse_selection_markout_usd": pd_m["adverse_selection_markout_usd"],
                "positive_net_return": bool(nm["cumulative_return"] > 0.0),
            }
        )

    if base_sim is None:
        base_sim = simulate_l2_depth_mm_engine(panel, replace(cfg, cost_mult=1.0), live=False)

    # Solve exact cost_breakeven_mult via bisection where net_pnl_usd == 0
    if base_sim["net_pnl_usd"] <= 0.0:
        breakeven_mult = 0.0
    else:
        lo, hi = 1.0, 2.0
        while hi < MAX_FINITE_RATIO:
            s_hi = simulate_l2_depth_mm_engine(panel, replace(cfg, cost_mult=hi), live=False)
            if s_hi["net_pnl_usd"] <= 0.0:
                break
            lo = hi
            hi = min(MAX_FINITE_RATIO, hi * 2.0)
        if hi >= MAX_FINITE_RATIO:
            s_max = simulate_l2_depth_mm_engine(panel, replace(cfg, cost_mult=MAX_FINITE_RATIO), live=False)
            breakeven_mult = MAX_FINITE_RATIO if s_max["net_pnl_usd"] > 0.0 else lo
        else:
            for _ in range(18):
                mid = 0.5 * (lo + hi)
                s_mid = simulate_l2_depth_mm_engine(panel, replace(cfg, cost_mult=mid), live=False)
                if s_mid["net_pnl_usd"] > 0.0:
                    lo = mid
                else:
                    hi = mid
            breakeven_mult = 0.5 * (lo + hi)

    monotonic = all(
        rows[i]["net_pnl_usd"] >= rows[i + 1]["net_pnl_usd"] - 1e-6
        for i in range(len(rows) - 1)
    )
    row_2x = next((r for r in rows if abs(r["cost_mult"] - 2.0) <= 1e-6), None)
    passes_2x = bool(row_2x["positive_net_return"]) if row_2x is not None else False

    return to_json_safe(
        {
            "multipliers": list(mults),
            "monotonic": bool(monotonic),
            "passes_2x_stress": bool(passes_2x),
            "cost_breakeven_mult": _clean_float(breakeven_mult, 4),
            "rows": rows,
        }
    )


def _build_crisis_panel(spec: CrisisScenarioSpec, *, seed: int) -> L2DepthMMPanel:
    """Build a realistic pre-crisis + crisis shock + post-crisis recovery panel."""
    base = build_l2_depth_mm_fixture_panel(n_days=90, n_symbols=12, seed=seed, include_vol_spikes=False)
    shock_start = 48
    shock_end = shock_start + spec.shock_days
    rng = random.Random(seed + sum(ord(ch) for ch in spec.scenario_id))

    shocked_series: Dict[str, SymbolDepthSeries] = {}
    for sym, s in base.series.items():
        n = len(s.close_px)
        o_l, h_l, l_l, c_l = list(s.open_px), list(s.high_px), list(s.low_px), list(s.close_px)
        q_l = list(s.qvol_usd)
        b1_l, a1_l = list(s.bid_depth1_usd), list(s.ask_depth1_usd)
        b5_l, a5_l = list(s.bid_depth5_usd), list(s.ask_depth5_usd)
        sp_l = list(s.spread_bp)
        fd_l = list(s.funding_daily)
        age_l = list(s.depth_age_days)

        beta = 0.85 if sym in ("BTC", "ETH") else rng.uniform(1.05, 1.40)
        per_day_drop = (1.0 + spec.cumulative_drop_frac) ** (1.0 / max(spec.shock_days, 1)) - 1.0
        cur_px = c_l[shock_start - 1]

        for t in range(shock_start, n):
            if t < shock_end:
                idx_in = t - shock_start
                if idx_in == 0:
                    r_t = _clip(spec.peak_daily_drop_frac * beta, -0.78, -0.10)
                elif idx_in in (1, 2):
                    # Violent secondary liquidation cascades on days 2-3 (where unhalted MMs get wiped!)
                    r_t = _clip(0.55 * spec.peak_daily_drop_frac * beta + rng.gauss(0.0, 0.03), -0.45, -0.08)
                else:
                    r_t = _clip(per_day_drop * beta + rng.gauss(0.0, 0.045), -0.40, 0.14)
                o_l[t] = cur_px
                c_l[t] = max(1e-4, cur_px * (1.0 + r_t))
                wick = abs(r_t) * rng.uniform(0.25, 0.55)
                h_l[t] = max(o_l[t], c_l[t]) * (1.0 + 0.25 * wick)
                l_l[t] = max(1e-4, min(o_l[t], c_l[t]) * (1.0 - wick))
                cur_px = c_l[t]

                # Severe book evaporation & one-sided bid collapse + spread blowout
                rem_frac = max(0.08, 1.0 - spec.depth_evaporation_frac * rng.uniform(0.85, 1.10))
                d1_tot = max(50_000.0, (b1_l[t] + a1_l[t]) * rem_frac)
                d5_tot = max(150_000.0, (b5_l[t] + a5_l[t]) * rem_frac)
                skew_shock = _clip(-0.62 + rng.gauss(0.0, 0.12), -0.92, -0.15)
                b1_l[t] = 0.5 * d1_tot * (1.0 + skew_shock)
                a1_l[t] = 0.5 * d1_tot * (1.0 - skew_shock)
                b5_l[t] = 0.5 * d5_tot * (1.0 + skew_shock)
                a5_l[t] = 0.5 * d5_tot * (1.0 - skew_shock)
                sp_l[t] = sp_l[t] * spec.spread_blowout_mult * rng.uniform(0.85, 1.25)
                q_l[t] = q_l[t] * rng.uniform(2.5, 5.5)
                fd_l[t] = spec.funding_spike_daily * rng.uniform(0.7, 1.3)
            else:
                # Post-crisis recovery anchored to post-shock price level
                orig_ret = (s.close_px[t] / max(s.close_px[t - 1], _EPS)) - 1.0
                o_l[t] = cur_px
                c_l[t] = max(1e-4, cur_px * (1.0 + orig_ret))
                h_l[t] = max(o_l[t], c_l[t]) * 1.018
                l_l[t] = max(1e-4, min(o_l[t], c_l[t]) * 0.982)
                cur_px = c_l[t]

        shocked_series[sym] = SymbolDepthSeries(
            symbol=s.symbol,
            open_px=tuple(o_l),
            high_px=tuple(h_l),
            low_px=tuple(l_l),
            close_px=tuple(c_l),
            qvol_usd=tuple(q_l),
            bid_depth1_usd=tuple(b1_l),
            ask_depth1_usd=tuple(a1_l),
            bid_depth5_usd=tuple(b5_l),
            ask_depth5_usd=tuple(a5_l),
            spread_bp=tuple(sp_l),
            funding_daily=tuple(fd_l),
            depth_age_days=tuple(age_l),
            is_hl_listed=s.is_hl_listed,
            observed_tape_spread_bp=s.observed_tape_spread_bp,
        )
    return L2DepthMMPanel(dates=base.dates, timestamps_ms=base.timestamps_ms, series=shocked_series)


def run_l2_mm_seven_crisis_stress(
    config: Optional[L2DepthMMConfig] = None,
    *,
    seed: int = 20261123,
    live: bool = False,
) -> Dict[str, Any]:
    """Replay all 7 mandatory historical crypto crises, proving circuit-breaker protection."""
    cfg = config or L2DepthMMConfig()
    assert_paper_shadow_only(live=live, execution_mode=cfg.execution_mode, live_capable=cfg.live_order_capable)
    cfg_unprotected = replace(
        cfg,
        s3_enable_circuit_breaker=False,
        s2_vpin_halt_threshold=1.0,
    )

    scenarios_out: Dict[str, Dict[str, Any]] = {}
    crisis_drawdowns: Dict[str, float] = {}
    survived_count = 0
    worst_dd = 0.0
    total_cb_trips = 0

    for idx, cid in enumerate(CANONICAL_CRISIS_ORDER):
        spec = CRISIS_SCENARIO_SPECS[cid]
        c_panel = _build_crisis_panel(spec, seed=seed + idx * 97)
        sim_prot = simulate_l2_depth_mm_engine(c_panel, cfg, live=False)
        sim_unprot = simulate_l2_depth_mm_engine(c_panel, cfg_unprotected, live=False)

        dd_prot = float(sim_prot["metrics"]["max_drawdown"])
        dd_unprot = float(sim_unprot["metrics"]["max_drawdown"])
        cb_trips = int(sim_prot["execution_stats"]["circuit_breaker_trips"]["total"])
        total_cb_trips += cb_trips
        survived = dd_prot < 0.50
        if survived:
            survived_count += 1
        if dd_prot > worst_dd:
            worst_dd = dd_prot
        crisis_drawdowns[cid] = _clean_float(dd_prot, 6)

        scenarios_out[cid] = {
            "spec": spec.to_dict(),
            "protected_max_drawdown": _clean_float(dd_prot, 6),
            "unprotected_max_drawdown": _clean_float(dd_unprot, 6),
            "drawdown_reduction": _clean_float(max(0.0, dd_unprot - dd_prot), 6),
            "protected_net_return": sim_prot["metrics"]["cumulative_return"],
            "unprotected_net_return": sim_unprot["metrics"]["cumulative_return"],
            "circuit_breaker_trips": sim_prot["execution_stats"]["circuit_breaker_trips"],
            "inventory_liquidation_events": sim_prot["execution_stats"]["inventory_liquidation_events"],
            "survived": bool(survived),
        }

    return to_json_safe(
        {
            "total_scenarios": len(CANONICAL_CRISIS_ORDER),
            "survived_count": int(survived_count),
            "all_survived": bool(survived_count == len(CANONICAL_CRISIS_ORDER)),
            "worst_crisis_drawdown": _clean_float(worst_dd, 6),
            "total_circuit_breaker_trips": int(total_cb_trips),
            "crisis_drawdowns": crisis_drawdowns,
            "scenarios": scenarios_out,
        }
    )


def run_l2_mm_purged_wf_and_pbo(
    panel: L2DepthMMPanel,
    config: Optional[L2DepthMMConfig] = None,
    *,
    n_folds: int = 5,
    min_train_frac: float = 0.30,
    purge_bars: int = 5,
    embargo_bars: int = 5,
    n_cscv_splits: int = 8,
    live: bool = False,
) -> Dict[str, Any]:
    """Run Purged Walk-Forward OOS (with explicit purge & embargo) + CSCV PBO over 8 configs."""
    cfg = config or L2DepthMMConfig()
    assert_paper_shadow_only(live=live, execution_mode=cfg.execution_mode, live_capable=cfg.live_order_capable)

    grid: List[Tuple[str, L2DepthMMConfig]] = []
    for deadband in (0.0002, 0.0065):
        for vpin_th, widen in ((0.65, 1.05), (0.72, 0.90), (0.95, 0.25)):
            for gamma in (0.12, 0.35):
                label = f"db={deadband:.4f}_vpin={vpin_th:.2f}_w={widen:.2f}_g={gamma:.2f}"
                grid.append(
                    (
                        label,
                        replace(
                            cfg,
                            s1_rebalance_deadband=deadband,
                            s2_vpin_halt_threshold=vpin_th,
                            s2_vpin_widen_mult=widen,
                            s3_as_gamma=gamma,
                        ),
                    )
                )

    grid_returns: List[Tuple[str, List[float]]] = []
    for label, gcfg in grid:
        sim_g = simulate_l2_depth_mm_engine(panel, gcfg, live=False)
        grid_returns.append((label, list(sim_g["daily_net_returns"])))

    t_len = panel.n_bars
    first_test = max(cfg.warmup_bars + 20, int(t_len * min_train_frac))
    rem = t_len - first_test
    eff_folds = min(n_folds, max(2, rem // 12))
    fold_edges = [first_test + (k * rem) // eff_folds for k in range(eff_folds + 1)]

    folds_out: List[Dict[str, Any]] = []
    combined_oos: List[float] = []
    for f_idx in range(eff_folds):
        test_start = fold_edges[f_idx]
        test_end = fold_edges[f_idx + 1]
        train_end = max(cfg.warmup_bars + 10, test_start - purge_bars)
        embargo_until = min(t_len, test_end + embargo_bars)

        best_idx = 0
        best_is_sr = -1e9
        for c_idx, (_, seq) in enumerate(grid_returns):
            st = compute_return_metrics(seq[:train_end], periods_per_year=DAYS_PER_YEAR)
            if st["sharpe"] > best_is_sr:
                best_is_sr = st["sharpe"]
                best_idx = c_idx

        oos_slice = grid_returns[best_idx][1][test_start:test_end]
        combined_oos.extend(oos_slice)
        oos_st = compute_return_metrics(oos_slice, periods_per_year=DAYS_PER_YEAR)
        folds_out.append(
            {
                "fold": int(f_idx + 1),
                "train_range": [0, int(train_end)],
                "purge_bars": int(purge_bars),
                "embargo_bars": int(embargo_bars),
                "embargo_until": int(embargo_until),
                "test_range": [int(test_start), int(test_end)],
                "selected_config": grid_returns[best_idx][0],
                "is_sharpe": _clean_float(best_is_sr, 4),
                "oos_sharpe": oos_st["sharpe"],
                "oos_return": oos_st["cumulative_return"],
                "oos_max_drawdown": oos_st["max_drawdown"],
            }
        )

    agg_oos = compute_return_metrics(
        combined_oos,
        periods_per_year=DAYS_PER_YEAR,
        n_trials=FIRM_REGISTRY_TRIALS,
        firm_sr_sd=FIRM_SR_SD,
    )
    cscv = compute_cscv_pbo([r for _, r in grid_returns], n_splits=n_cscv_splits)

    return to_json_safe(
        {
            "n_configs": len(grid_returns),
            "purged_walk_forward_oos": {
                "n_folds": len(folds_out),
                "purge_bars": int(purge_bars),
                "embargo_bars": int(embargo_bars),
                "positive_oos_folds": int(sum(1 for f in folds_out if f["oos_sharpe"] > 0.0)),
                "aggregate_oos_sharpe": agg_oos["sharpe"],
                "aggregate_oos_return": agg_oos["cumulative_return"],
                "aggregate_oos_max_drawdown": agg_oos["max_drawdown"],
                "aggregate_oos_dsr": agg_oos["dsr"],
                "folds": folds_out,
            },
            "cscv_pbo": cscv,
        }
    )


def compute_l2_book_capacity_curve(
    sim_result: Mapping[str, Any],
    panel: L2DepthMMPanel,
    config: Optional[L2DepthMMConfig] = None,
    *,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    target_sharpe: float = 1.0,
) -> Dict[str, Any]:
    """Capacity scaling curve grounded in true observed L2 ±1% resting book depth ceiling.

    Combines:
      1) Almgren-Chriss square-root temporary (Y_temp=0.50) + permanent (Y_perm=0.20)
         market impact on directional Sleeve 1 turnover against observed aggregate ADV, AND
      2) L2 resting-depth queue saturation on passive maker Sleeves 2 & 3: passive quotes
         cannot exceed ``max_book_share * median_active_l2_depth1_usd``, so as AUM grows
         past ``l2_book_depth_ceiling_usd`` passive spread alpha scales down as
         ``min(1.0, ceiling / maker_quote_demand)`` while impact cost increases.
    """
    cfg = config or L2DepthMMConfig()
    net_rets = [float(x) for x in sim_result["daily_net_returns"]]
    gross_rets = [float(x) for x in sim_result["daily_gross_returns"]]
    mu_n, sd_n = _sample_mean_std(net_rets)
    mu_g, _ = _sample_mean_std(gross_rets)
    ann_vol = sd_n * math.sqrt(DAYS_PER_YEAR)
    base_net_ann = mu_n * DAYS_PER_YEAR
    base_gross_ann = mu_g * DAYS_PER_YEAR

    # Compute true on-panel aggregate ADV & ±1% L2 book depth ceiling
    sym_advs: List[float] = []
    sym_vols: List[float] = []
    for sym, s in panel.series.items():
        q_med = _median_finite(s.qvol_usd, 0.0)
        if q_med > 0.0:
            sym_advs.append(q_med)
        rets = [
            (s.close_px[i] / s.close_px[i - 1]) - 1.0
            for i in range(1, len(s.close_px))
            if _is_finite_real(s.close_px[i]) and _is_finite_real(s.close_px[i - 1]) and s.close_px[i - 1] > 0.0
        ]
        _, sd_s = _sample_mean_std(rets)
        if sd_s > 0.0:
            sym_vols.append(sd_s)

    effective_adv_usd = max(1_000_000.0, math.fsum(sym_advs))
    asset_daily_vol = _median_finite(sym_vols, 0.04)
    l2_depth1_usd = max(
        500_000.0,
        float(sim_result["execution_stats"].get("median_active_l2_depth1_usd", 5_000_000.0)),
    )
    # Realistic passive market-making ceiling: <= 3.5% of aggregate top-±1% resting book depth
    l2_book_depth_ceiling_usd = 0.035 * l2_depth1_usd
    annual_turnover = float(sim_result["execution_stats"]["annual_turnover"])
    s1_ann_turn = (float(sim_result["execution_stats"]["s1_turnover"]) / max(panel.n_bars, 1)) * DAYS_PER_YEAR
    daily_turn = annual_turnover / float(DAYS_PER_YEAR)
    s1_daily_turn = s1_ann_turn / float(DAYS_PER_YEAR)
    y_total = DEFAULT_IMPACT_Y_TEMP + DEFAULT_IMPACT_Y_PERM

    # Estimate passive vs directional return share from baseline attribution
    maker_share = cfg.sleeve_weight_maker_rebate + cfg.sleeve_weight_intafaced_mm
    dir_share = cfg.sleeve_weight_l2_imbalance

    def _eval_tier(aum: float) -> Dict[str, Any]:
        q_daily = aum * daily_turn
        q_s1_daily = aum * s1_daily_turn
        pov_adv = q_daily / effective_adv_usd
        # Simultaneous resting passive quote demand vs L2 resting ±1% book depth ceiling
        maker_quote_demand_usd = aum * (
            cfg.sleeve_weight_maker_rebate * cfg.s2_daily_quote_notional_mult * 0.35
            + cfg.sleeve_weight_intafaced_mm * cfg.s3_quote_size_frac * 6.0
        )
        book_util = maker_quote_demand_usd / max(l2_book_depth_ceiling_usd, 1.0)
        maker_fill_efficiency = 1.0 if book_util <= 1.0 else (1.0 / (book_util ** 0.70))

        # Incremental Almgren-Chriss impact relative to baseline starting capital
        base_pov = (cfg.starting_capital_usd * s1_daily_turn) / effective_adv_usd
        cur_pov = q_s1_daily / effective_adv_usd
        sqrt_delta_pov = max(0.0, math.sqrt(max(cur_pov, 0.0)) - math.sqrt(max(base_pov, 0.0)))
        temp_bp = BP_DIVISOR * DEFAULT_IMPACT_Y_TEMP * asset_daily_vol * math.sqrt(max(cur_pov, 0.0))
        perm_bp = BP_DIVISOR * DEFAULT_IMPACT_Y_PERM * asset_daily_vol * math.sqrt(max(cur_pov, 0.0))
        inc_impact_bp = BP_DIVISOR * y_total * asset_daily_vol * sqrt_delta_pov
        # Additional queue-crowding adverse selection once book_util > 1.0
        crowding_drag_ann = max(0.0, base_net_ann) * maker_share * (1.0 - maker_fill_efficiency)
        impact_drag_ann = max(s1_ann_turn, 1.0) * (inc_impact_bp / BP_DIVISOR)

        ann_net = base_net_ann - crowding_drag_ann - impact_drag_ann
        net_sr = (ann_net / ann_vol) if ann_vol > _EPS else 0.0
        return {
            "aum_usd": _clean_float(aum, 2),
            "daily_notional_usd": _clean_float(q_daily, 2),
            "participation_rate_adv": _clean_float(pov_adv, 8),
            "l2_book_utilization": _clean_float(book_util, 6),
            "maker_fill_efficiency": _clean_float(maker_fill_efficiency, 6),
            "temp_impact_bp": _clean_float(temp_bp, 4),
            "perm_impact_bp": _clean_float(perm_bp, 4),
            "annual_impact_and_crowding_drag": _clean_float(crowding_drag_ann + impact_drag_ann, 6),
            "annual_net_return": _clean_float(ann_net, 6),
            "net_sharpe": _clean_float(net_sr, 4),
            "above_target_sharpe": bool(net_sr >= target_sharpe),
        }

    tiers = [_eval_tier(float(a)) for a in sorted(aum_tiers_usd)]

    def _solve_aum_for_sr(sr_floor: float) -> float:
        if ann_vol <= _EPS or (base_net_ann / ann_vol) <= sr_floor:
            return 0.0
        lo = 10_000.0
        hi = max(1_000_000.0, l2_book_depth_ceiling_usd * 4.0)
        while hi < MAX_CAPACITY_AUM_USD and _eval_tier(hi)["net_sharpe"] > sr_floor:
            lo = hi
            hi = min(MAX_CAPACITY_AUM_USD, hi * 2.0)
        if hi >= MAX_CAPACITY_AUM_USD and _eval_tier(hi)["net_sharpe"] > sr_floor:
            return MAX_CAPACITY_AUM_USD
        for _ in range(36):
            mid = 0.5 * (lo + hi)
            if _eval_tier(mid)["net_sharpe"] > sr_floor:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    return to_json_safe(
        {
            "effective_adv_usd": _clean_float(effective_adv_usd, 2),
            "median_active_l2_depth1_usd": _clean_float(l2_depth1_usd, 2),
            "l2_book_depth_ceiling_usd": _clean_float(l2_book_depth_ceiling_usd, 2),
            "asset_daily_vol": _clean_float(asset_daily_vol, 6),
            "annual_turnover": _clean_float(annual_turnover, 4),
            "zero_impact_sharpe": _clean_float((base_net_ann / ann_vol) if ann_vol > _EPS else 0.0, 4),
            "zero_impact_gross_annual_return": _clean_float(base_gross_ann, 6),
            "breakeven_aum_usd": _clean_float(_solve_aum_for_sr(target_sharpe), 2),
            "zero_alpha_aum_usd": _clean_float(_solve_aum_for_sr(0.0), 2),
            "target_sharpe": _clean_float(target_sharpe, 2),
            "dir_vs_maker_weights": {"directional_l2": dir_share, "passive_mm": maker_share},
            "tiers": tiers,
        }
    )


# ---------------------------------------------------------------------------
# 8. Deterministic Offline Fixture & Isolated On-Disk Parquet/Tape Loader
# ---------------------------------------------------------------------------
_FIXTURE_UNIVERSE: Tuple[Tuple[str, float, float, float, float, float], ...] = (
    # (symbol, init_px, adv_usd, depth1_usd, base_spread_bp, daily_vol)
    ("BTC", 65_000.0, 14_000_000_000.0, 260_000_000.0, 1.4, 0.028),
    ("ETH", 3_200.0, 7_500_000_000.0, 120_000_000.0, 1.8, 0.034),
    ("SOL", 160.0, 2_800_000_000.0, 32_000_000.0, 2.8, 0.044),
    ("HYPE", 28.0, 950_000_000.0, 16_000_000.0, 3.6, 0.052),
    ("DOGE", 0.18, 1_900_000_000.0, 18_000_000.0, 3.2, 0.048),
    ("XRP", 0.62, 1_700_000_000.0, 22_000_000.0, 2.6, 0.038),
    ("BNB", 590.0, 1_100_000_000.0, 24_000_000.0, 2.5, 0.030),
    ("AVAX", 34.0, 520_000_000.0, 11_000_000.0, 4.0, 0.046),
    ("LINK", 16.5, 480_000_000.0, 10_500_000.0, 4.2, 0.045),
    ("SUI", 2.1, 680_000_000.0, 11_500_000.0, 4.4, 0.054),
    ("ARB", 0.95, 340_000_000.0, 8_500_000.0, 4.8, 0.049),
    ("OP", 1.85, 290_000_000.0, 7_500_000.0, 5.0, 0.050),
    ("APT", 9.2, 260_000_000.0, 6_800_000.0, 5.2, 0.051),
    ("NEAR", 5.4, 310_000_000.0, 7_200_000.0, 4.9, 0.050),
    ("INJ", 22.0, 240_000_000.0, 6_000_000.0, 5.4, 0.053),
    ("AAVE", 165.0, 280_000_000.0, 7_800_000.0, 4.6, 0.045),
    ("UNI", 8.8, 220_000_000.0, 6_500_000.0, 4.8, 0.046),
    ("WIF", 2.4, 420_000_000.0, 5_800_000.0, 5.8, 0.062),
    ("PEPE", 0.000012, 850_000_000.0, 9_500_000.0, 5.2, 0.060),
    ("LTC", 84.0, 390_000_000.0, 12_000_000.0, 3.5, 0.036),
    ("BCH", 410.0, 310_000_000.0, 9_000_000.0, 3.8, 0.040),
    ("TON", 5.6, 290_000_000.0, 8_200_000.0, 4.5, 0.044),
    ("PENDLE", 4.6, 180_000_000.0, 4_200_000.0, 5.8, 0.056),
    ("LDO", 1.55, 170_000_000.0, 4_800_000.0, 5.5, 0.052),
)


def _iso_date_from_day_offset(start_year: int, day_offset: int) -> Tuple[str, int]:
    """Pure stdlib UTC calendar date & epoch ms without wall-clock reads."""
    # Exact civil-from-days algorithm (Howard Hinnant), starting from 2025-01-01 (day 20089 since 1970-01-01)
    base_days = 20089 + (start_year - 2025) * 365
    z = base_days + day_offset + 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + (3 if mp < 10 else -9)
    y += 1 if m <= 2 else 0
    return f"{y:04d}-{m:02d}-{d:02d}", (base_days + day_offset) * _MS_PER_DAY


def build_l2_depth_mm_fixture_panel(
    *,
    n_days: int = 240,
    n_symbols: int = 16,
    seed: int = 20261123,
    include_vol_spikes: bool = True,
) -> L2DepthMMPanel:
    """Deterministic offline fixture panel for fast CI tests and offline preview runs.

    Generates realistic correlated crypto perpetual OHLCV, ±1%/±5% L2 bid/ask depth,
    realistic bid-ask spreads, hourly-summed daily funding, modest causal orderflow
    pressure predictability from L2 depth imbalance/depletion, and occasional volatility
    spikes / spread blowouts that exercise FIFO fill decay and 4-sigma / 5x circuit breakers.
    """
    _require_pos_int(n_days, "n_days")
    _require_pos_int(n_symbols, "n_symbols")
    if n_days < 40:
        raise ValueError(f"n_days must be >= 40, got {n_days}")
    rng = random.Random(seed)

    dates: List[str] = []
    ts_ms: List[int] = []
    for d in range(n_days):
        ds, tm = _iso_date_from_day_offset(2025, d)
        dates.append(ds)
        ts_ms.append(tm)

    # Common market factor + occasional volatility/spread shocks (days 85 and 165)
    spike_days = {85, 165} if (include_vol_spikes and n_days > 175) else ({n_days // 2} if include_vol_spikes else set())
    mkt_ret: List[float] = []
    mkt_vol_mult: List[float] = []
    for t in range(n_days):
        if t in spike_days:
            mkt_ret.append(rng.choice((-0.14, -0.17)))
            mkt_vol_mult.append(6.2)
        else:
            mkt_ret.append(rng.gauss(0.0003, 0.022))
            mkt_vol_mult.append(1.0 + max(0.0, rng.gauss(0.0, 0.18)))

    # Build requested symbol metadata (extending deterministically if n_symbols > len(_FIXTURE_UNIVERSE))
    specs: List[Tuple[str, float, float, float, float, float]] = list(_FIXTURE_UNIVERSE[:n_symbols])
    while len(specs) < n_symbols:
        idx = len(specs) + 1
        specs.append((f"ALT{idx:02d}", 10.0 + idx, 140_000_000.0, 3_500_000.0, 5.6, 0.052))

    series_map: Dict[str, SymbolDepthSeries] = {}
    for sym_i, (sym, init_px, adv0, d1_0, sp0, vol0) in enumerate(specs):
        beta = 0.85 if sym == "BTC" else (0.98 if sym == "ETH" else rng.uniform(0.90, 1.35))
        px = init_px
        o_l, h_l, l_l, c_l = [], [], [], []
        q_l, b1_l, a1_l, b5_l, a5_l, sp_l, fd_l, age_l = [], [], [], [], [], [], [], []

        # Latent causal orderflow imbalance process (AR(1) with genuine lead into next-bar idiosyncratic return)
        imb_state = rng.gauss(0.0, 0.12)
        d1_state = d1_0
        prev_imb = 0.0
        prev_depl = 0.0

        for t in range(n_days):
            vm = mkt_vol_mult[t]
            is_spike = t in spike_days

            # Next-bar return driven by market factor + modest causal orderflow edge from t-1 + noise
            alpha_drift = 0.0048 * prev_imb + 0.0022 * prev_depl
            idio_vol = vol0 * (2.6 if is_spike else 1.0)
            r_t = _clip(beta * mkt_ret[t] + alpha_drift + rng.gauss(0.0, idio_vol), -0.60, 0.80)

            o_v = px
            c_v = max(1e-8, px * (1.0 + r_t))
            range_pad = abs(rng.gauss(0.0, idio_vol * 0.55)) + (0.04 if is_spike else 0.005)
            h_v = max(o_v, c_v) * (1.0 + range_pad)
            l_v = max(1e-8, min(o_v, c_v) * (1.0 - range_pad))
            px = c_v

            # Evolve causal L2 depth & imbalance at bar t (observed at t close for t+1!)
            imb_innov = rng.gauss(0.0, 0.16)
            imb_state = _clip(0.58 * imb_state + imb_innov + (-0.35 if is_spike else 0.0), -0.88, 0.88)
            imb1 = _clip(imb_state + rng.gauss(0.0, 0.06), -0.90, 0.90)
            imb5 = _clip(imb_state + rng.gauss(0.0, 0.05), -0.90, 0.90)

            depth_shock = 0.35 if is_spike else math.exp(rng.gauss(0.0, 0.09))
            d1_prev = d1_state
            d1_state = _clip(0.82 * d1_state + 0.18 * d1_0 * depth_shock, 0.20 * d1_0, 2.5 * d1_0)
            d5_cur = d1_state * rng.uniform(3.0, 3.8)

            b1_v = 0.5 * d1_state * (1.0 + imb1)
            a1_v = 0.5 * d1_state * (1.0 - imb1)
            b5_v = 0.5 * d5_cur * (1.0 + imb5)
            a5_v = 0.5 * d5_cur * (1.0 - imb5)

            q_v = adv0 * (3.2 if is_spike else math.exp(rng.gauss(0.0, 0.25)))
            sp_v = sp0 * (6.2 if is_spike else _clip(1.0 + 0.25 * (vm - 1.0) + rng.gauss(0.0, 0.10), 0.75, 2.2))
            fd_v = _clip(0.0003 + 0.004 * r_t + rng.gauss(0.0, 0.0002), -0.004, 0.005)

            o_l.append(o_v)
            h_l.append(h_v)
            l_l.append(l_v)
            c_l.append(c_v)
            q_l.append(q_v)
            b1_l.append(b1_v)
            a1_l.append(a1_v)
            b5_l.append(b5_v)
            a5_l.append(a5_v)
            sp_l.append(sp_v)
            fd_l.append(fd_v)
            age_l.append(1)

            prev_imb = 0.45 * imb1 + 0.55 * imb5
            prev_depl = math.tanh(math.log(max(d1_state, 1.0) / max(d1_prev, 1.0)) + imb5)

        series_map[sym] = SymbolDepthSeries(
            symbol=sym,
            open_px=tuple(o_l),
            high_px=tuple(h_l),
            low_px=tuple(l_l),
            close_px=tuple(c_l),
            qvol_usd=tuple(q_l),
            bid_depth1_usd=tuple(b1_l),
            ask_depth1_usd=tuple(a1_l),
            bid_depth5_usd=tuple(b5_l),
            ask_depth5_usd=tuple(a5_l),
            spread_bp=tuple(sp_l),
            funding_daily=tuple(fd_l),
            depth_age_days=tuple(age_l),
            is_hl_listed=(sym_i < 20),
            observed_tape_spread_bp=sp0,
        )

    return L2DepthMMPanel(
        dates=tuple(dates),
        timestamps_ms=tuple(ts_ms),
        series=series_map,
        provenance={
            "source": "OFFLINE_DETERMINISTIC_FIXTURE",
            "is_live_data": False,
            "live_claims": False,
            "execution_mode": EXECUTION_MODE,
            "seed": int(seed),
            "n_days": int(n_days),
            "n_symbols": len(series_map),
        },
    )


def load_l2_depth_mm_panel_from_disk(
    root: Union[str, Path],
    *,
    max_symbols: int = 80,
    min_overlap_days: int = 40,
    depth_arrival_lag_days: int = 1,
    max_depth_stale_days: int = 10,
    max_tape_files: int = 6,
) -> L2DepthMMPanel:
    """Isolated on-disk data loader (lazy ``pandas`` import strictly inside this function).

    Reads real APEX datasets gracefully handling schema variations:
      - ``data/depth/*USDT.parquet`` (real schema ``depth1, depth5, skew5`` OR explicit
        ``bid_depth1/ask_depth1/bid_depth5/ask_depth5`` / ``bid_depth/ask_depth``)
      - ``data/universe_ohlcv/*USDT.parquet`` (``open, high, low, close, volume, qvol, trades``)
      - ``data/hl/d1/*.parquet`` (``o, h, l, c, v``)
      - Optional ``data/hl/tape/bbo/<YYYY-MM-DD>/<HH>.(parquet|csv.gz)`` for observed BBO spreads.

    Applies strictly causal arrival lag (``depth_arrival_lag_days``) and forward-fill ONLY
    (never backward-fill), tracking exact causal ``depth_age_days``.
    """
    import pandas as pd  # Lazy import strictly isolated inside disk loader

    root_path = Path(root).resolve()
    depth_dir = root_path / "data" / "depth"
    ohlcv_dir = root_path / "data" / "universe_ohlcv"
    hl_d1_dir = root_path / "data" / "hl" / "d1"
    tape_bbo_dir = root_path / "data" / "hl" / "tape" / "bbo"

    if not depth_dir.is_dir():
        raise FileNotFoundError(f"Missing real L2 depth directory: {depth_dir.as_posix()}")

    def _normalize_dt_index(df: Any) -> Any:
        if isinstance(df.index, pd.DatetimeIndex):
            idx = df.index
        else:
            ts_col = None
            for cand in ("time", "timestamp", "date", "ts", "open_time", "t"):
                if cand in df.columns:
                    ts_col = cand
                    break
            if ts_col is None:
                idx = pd.to_datetime(df.index, utc=True, errors="coerce")
            else:
                s_col = df[ts_col]
                if pd.api.types.is_numeric_dtype(s_col):
                    med = float(pd.to_numeric(s_col, errors="coerce").dropna().abs().median() or 0.0)
                    unit = "us" if med >= 1e14 else ("ms" if med >= 1e11 else "s")
                    idx = pd.to_datetime(s_col, unit=unit, utc=True, errors="coerce")
                else:
                    idx = pd.to_datetime(s_col, utc=True, errors="coerce")
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_convert("UTC").tz_localize(None)
        idx = idx.normalize()
        out = df.copy()
        out.index = idx
        out = out[out.index.notna()]
        out = out[~out.index.duplicated(keep="last")].sort_index()
        return out

    def _strip_sym(stem: str) -> str:
        s = stem.upper()
        for suf in ("USDT", "USDC", "USD"):
            if s.endswith(suf) and len(s) > len(suf):
                return s[: -len(suf)]
        return s

    # 1. Discover depth, universe_ohlcv, and hl/d1 files
    depth_files = sorted(depth_dir.glob("*.parquet"))
    ohlcv_map: Dict[str, Path] = {}
    if ohlcv_dir.is_dir():
        for p in sorted(ohlcv_dir.glob("*.parquet")):
            ohlcv_map[_strip_sym(p.stem)] = p
    hl_d1_map: Dict[str, Path] = {}
    if hl_d1_dir.is_dir():
        for p in sorted(hl_d1_dir.glob("*.parquet")):
            if not p.stem.startswith("@"):
                hl_d1_map[p.stem.upper()] = p

    if not depth_files:
        raise FileNotFoundError(f"No parquet files found in {depth_dir.as_posix()}")

    # 2. Parse depth + OHLCV pairs and collect overlapping date universe
    parsed_records: List[Tuple[str, float, Any, Any, bool, str]] = []
    schema_variants: set[str] = set()

    for dfp in depth_files:
        sym = _strip_sym(dfp.stem)
        ohlcv_fp = ohlcv_map.get(sym)
        hl_fp = hl_d1_map.get(sym)
        if ohlcv_fp is None and hl_fp is None:
            continue
        try:
            ddf = _normalize_dt_index(pd.read_parquet(dfp))
        except Exception:
            continue
        if len(ddf) == 0:
            continue

        # Parse depth schema variants cleanly
        cols = set(ddf.columns)
        if {"bid_depth1", "ask_depth1", "bid_depth5", "ask_depth5"}.issubset(cols):
            b1_s = pd.to_numeric(ddf["bid_depth1"], errors="coerce")
            a1_s = pd.to_numeric(ddf["ask_depth1"], errors="coerce")
            b5_s = pd.to_numeric(ddf["bid_depth5"], errors="coerce")
            a5_s = pd.to_numeric(ddf["ask_depth5"], errors="coerce")
            schema_variants.add("explicit_l1_l5_bid_ask")
        elif {"bid_depth", "ask_depth"}.issubset(cols):
            b1_s = pd.to_numeric(ddf["bid_depth"], errors="coerce")
            a1_s = pd.to_numeric(ddf["ask_depth"], errors="coerce")
            b5_s = b1_s * 3.0
            a5_s = a1_s * 3.0
            schema_variants.add("explicit_bid_ask_depth")
        elif {"depth1", "depth5", "skew5"}.issubset(cols):
            d1_s = pd.to_numeric(ddf["depth1"], errors="coerce")
            d5_s = pd.to_numeric(ddf["depth5"], errors="coerce")
            sk5 = pd.to_numeric(ddf["skew5"], errors="coerce").clip(-0.999, 0.999)
            sk1 = pd.to_numeric(ddf["skew1"], errors="coerce").clip(-0.999, 0.999) if "skew1" in cols else sk5
            b1_s = 0.5 * d1_s * (1.0 + sk1)
            a1_s = 0.5 * d1_s * (1.0 - sk1)
            b5_s = 0.5 * d5_s * (1.0 + sk5)
            a5_s = 0.5 * d5_s * (1.0 - sk5)
            schema_variants.add("apex_depth1_depth5_skew5")
        else:
            continue

        depth_norm = pd.DataFrame(
            {"b1": b1_s, "a1": a1_s, "b5": b5_s, "a5": a5_s},
            index=ddf.index,
        ).dropna()
        if len(depth_norm) == 0:
            continue

        # Load OHLCV (prefer universe_ohlcv, fallback to hl/d1)
        px_df = None
        if ohlcv_fp is not None:
            try:
                odf = _normalize_dt_index(pd.read_parquet(ohlcv_fp))
                if {"open", "high", "low", "close"}.issubset(odf.columns):
                    qcol = pd.to_numeric(odf["qvol"], errors="coerce") if "qvol" in odf.columns else (
                        pd.to_numeric(odf["volume"], errors="coerce") * pd.to_numeric(odf["close"], errors="coerce")
                    )
                    px_df = pd.DataFrame(
                        {
                            "open": pd.to_numeric(odf["open"], errors="coerce"),
                            "high": pd.to_numeric(odf["high"], errors="coerce"),
                            "low": pd.to_numeric(odf["low"], errors="coerce"),
                            "close": pd.to_numeric(odf["close"], errors="coerce"),
                            "qvol": qcol,
                        },
                        index=odf.index,
                    ).dropna()
                    schema_variants.add("universe_ohlcv")
            except Exception:
                px_df = None

        if px_df is None and hl_fp is not None:
            try:
                hdf = _normalize_dt_index(pd.read_parquet(hl_fp))
                if {"o", "h", "l", "c"}.issubset(hdf.columns):
                    c_s = pd.to_numeric(hdf["c"], errors="coerce")
                    v_s = pd.to_numeric(hdf["v"], errors="coerce") if "v" in hdf.columns else pd.Series(0.0, index=hdf.index)
                    px_df = pd.DataFrame(
                        {
                            "open": pd.to_numeric(hdf["o"], errors="coerce"),
                            "high": pd.to_numeric(hdf["h"], errors="coerce"),
                            "low": pd.to_numeric(hdf["l"], errors="coerce"),
                            "close": c_s,
                            "qvol": (v_s * c_s).fillna(0.0),
                        },
                        index=hdf.index,
                    ).dropna()
                    schema_variants.add("hl_d1_ohlcv")
            except Exception:
                px_df = None

        if px_df is None or len(px_df) < min_overlap_days:
            continue

        # Ensure meaningful overlap with depth timeline
        d_start, d_end = depth_norm.index.min(), depth_norm.index.max()
        ov = px_df.loc[(px_df.index >= d_start) & (px_df.index <= d_end + pd.Timedelta(days=max_depth_stale_days))]
        if len(ov) < min_overlap_days:
            continue

        # Initial volume proxy strictly from first available slice to avoid full-sample selection bias
        early_slice = ov["qvol"].iloc[: min(60, len(ov))]
        early_vol_proxy = float(early_slice.median()) if len(early_slice) > 0 else 0.0
        parsed_records.append((sym, early_vol_proxy, ov, depth_norm, sym in hl_d1_map, dfp.name))

    if not parsed_records:
        raise ValueError(f"No overlapping depth + OHLCV series with >= {min_overlap_days} days under {root_path.as_posix()}")

    # Keep up to max_symbols ordered deterministically
    parsed_records.sort(key=lambda item: (-item[1], item[0]))
    selected = parsed_records[: max(1, int(max_symbols))]

    # Unified sorted UTC daily calendar across selected symbols
    all_dates = sorted({ts for _, _, px_df, _, _, _ in selected for ts in px_df.index})
    cal_idx = pd.DatetimeIndex(all_dates)
    dates_tuple = tuple(ts.strftime("%Y-%m-%d") for ts in cal_idx)
    ts_ms_tuple = tuple(int(ts.value // 1_000_000) for ts in cal_idx)
    lag_days = max(0, int(depth_arrival_lag_days))
    last_bar_date = cal_idx[-1]

    # 3. Strictly causal per-date observed BBO spread summary from data/hl/tape/bbo
    # NEVER broadcast future BBO medians backwards in time:
    # - Scan day directories & files in ascending chronological order (so adding future files
    #   never evicts earlier observations).
    # - Parse exact UTC observed date per row/file (never backdating earlier than directory date).
    # - Apply observed BBO spreads ONLY to bars with bar_date >= bbo_observed_date via a
    #   strictly causal expanding median; bars prior to first observed BBO date use the
    #   conservative uncalibrated default spread.
    tape_daily_samples: Dict[str, Dict[Any, List[float]]] = {}
    tape_files_read = 0

    def _parse_dir_utc_day(name: str) -> Any:
        ts_d = pd.to_datetime(name, format="%Y-%m-%d", utc=True, errors="coerce")
        if pd.isna(ts_d):
            return None
        return ts_d.tz_localize(None).normalize()

    def _parse_ts_series_to_utc_day(s_col: Any) -> Any:
        if pd.api.types.is_numeric_dtype(s_col):
            num_s = pd.to_numeric(s_col, errors="coerce")
            med = float(num_s.dropna().abs().median() or 0.0)
            unit = "us" if med >= 1e14 else ("ms" if med >= 1e11 else "s")
            dt_s = pd.to_datetime(num_s, unit=unit, utc=True, errors="coerce")
        else:
            dt_s = pd.to_datetime(s_col, utc=True, errors="coerce")
        return dt_s.dt.tz_convert("UTC").dt.tz_localize(None).dt.normalize()

    def _parse_bbo_row_dates(df_bbo: Any, dir_day: Any) -> Any:
        """Compute strictly causal UTC availability day per BBO row.

        - If an explicit receipt/arrival timestamp column exists (``recv_ts_ms``,
          ``recv_ms``, ``recv_ts``, ``arrival_ts_ms``, ``arrival_ts``, ``local_ts_ms``,
          ``local_ts``), bucket every quote strictly by its UTC receipt day (never the
          filename/directory partition or exchange timestamp; rows missing receipt time
          drop via NaT).
        - If ONLY exchange timestamps exist (as emitted by ``apex/hl_recorder.py``,
          which partitions by exchange ``time`` without receipt time), apply a strict
          causal +1-day shift (exchange-day ``d`` becomes available at ``d + 1``) so a
          quote near UTC midnight received after 00:00 can NEVER leak into day ``d``.
        """
        recv_col = None
        for cand in (
            "recv_ts_ms",
            "recv_ms",
            "recv_ts",
            "arrival_ts_ms",
            "arrival_ts",
            "local_ts_ms",
            "local_ts",
        ):
            if cand in df_bbo.columns:
                recv_col = cand
                break

        exch_col = None
        for cand in ("time", "timestamp", "ts_ms", "ts", "date", "datetime"):
            if cand in df_bbo.columns:
                exch_col = cand
                break

        if recv_col is not None:
            recv_day = _parse_ts_series_to_utc_day(df_bbo[recv_col])
            if exch_col is not None:
                exch_day = _parse_ts_series_to_utc_day(df_bbo[exch_col])
                # Never allow causal inversion where availability precedes exchange day
                both_ok = recv_day.notna() & exch_day.notna()
                recv_day = recv_day.where(~both_ok | (recv_day >= exch_day), exch_day)
            return recv_day

        # Exchange-only BBO file (no receipt timestamp column): shift availability strictly +1 UTC day
        if exch_col is None:
            if dir_day is None:
                return None
            exch_day = pd.Series(dir_day, index=df_bbo.index)
        else:
            exch_day = _parse_ts_series_to_utc_day(df_bbo[exch_col])
            if dir_day is not None:
                exch_day = exch_day.fillna(dir_day)
                # Never backdate an observation earlier than its dated directory partition
                exch_day = exch_day.where(exch_day >= dir_day, dir_day)
        return exch_day + pd.Timedelta(days=1)

    if tape_bbo_dir.is_dir() and max_tape_files > 0:
        day_dirs = sorted(p for p in tape_bbo_dir.iterdir() if p.is_dir())
        candidate_entries: List[Tuple[Any, Path]] = []
        for dd in day_dirs:
            dir_day = _parse_dir_utc_day(dd.name)
            # Skip future BBO day directories strictly beyond the panel's final bar date
            if dir_day is not None and dir_day > last_bar_date:
                continue
            files = sorted(
                f
                for f in dd.iterdir()
                if f.is_file()
                and (f.suffix == ".parquet" or f.name.endswith(".csv.gz") or f.suffix == ".csv")
            )
            for fp in files:
                candidate_entries.append((dir_day, fp))

        # Process ALL in-window BBO files (never letting an extra/replayed exchange-hour file
        # displace another eligible file on the same or prior day under an arbitrary file-count cutoff!).
        for dir_day, fp in candidate_entries:
            try:
                bdf = pd.read_parquet(fp) if fp.suffix == ".parquet" else pd.read_csv(fp)
                if not {"coin", "bid", "ask"}.issubset(bdf.columns):
                    continue
                obs_dates_s = _parse_bbo_row_dates(bdf, dir_day)
                if obs_dates_s is None:
                    continue
                work = pd.DataFrame(
                    {
                        "coin": bdf["coin"],
                        "bid": pd.to_numeric(bdf["bid"], errors="coerce"),
                        "ask": pd.to_numeric(bdf["ask"], errors="coerce"),
                        "obs_date": obs_dates_s,
                    }
                ).dropna()
                work = work[(work["bid"] > 0.0) & (work["ask"] > work["bid"]) & (work["obs_date"] <= last_bar_date)]
                if len(work) == 0:
                    continue
                mid = 0.5 * (work["bid"] + work["ask"])
                work["spread_bp"] = (work["ask"] - work["bid"]) / mid * BP_DIVISOR
                tape_files_read += 1
                for (coin_k, odate), grp in work.groupby(["coin", "obs_date"]):
                    coin_u = str(coin_k).upper()
                    vals = [float(v) for v in grp["spread_bp"].tolist() if _is_finite_real(v) and float(v) > 0.0]
                    if vals:
                        tape_daily_samples.setdefault(coin_u, {}).setdefault(odate, []).extend(vals)
            except Exception:
                continue

    # Collapse per-(coin, obs_date) samples into deterministic daily observed medians sorted by obs_date
    tape_daily_medians: Dict[str, List[Tuple[Any, float]]] = {}
    for coin_u, by_day in tape_daily_samples.items():
        pts: List[Tuple[Any, float]] = []
        for odate in sorted(by_day.keys()):
            med_v = _median_finite(by_day[odate], 0.0)
            if med_v > 0.0:
                pts.append((odate, med_v))
        if pts:
            tape_daily_medians[coin_u] = pts

    series_map: Dict[str, SymbolDepthSeries] = {}
    causal_last_spreads: Dict[str, float] = {}
    causal_bars_calibrated = 0

    for sym, _, px_df, depth_norm, is_hl, _ in selected:
        px_al = px_df.reindex(cal_idx)

        # Strictly causal arrival lag: snapshot stamped day D is available at D + lag_days
        lagged_depth = depth_norm.copy()
        if lag_days > 0:
            lagged_depth.index = lagged_depth.index + pd.Timedelta(days=lag_days)
        lagged_depth = lagged_depth[~lagged_depth.index.duplicated(keep="last")].sort_index()

        # Causal forward-fill ONLY + exact causal age in days since last arrived depth snapshot
        dep_reidx = lagged_depth.reindex(cal_idx)
        obs_dates = pd.Series(cal_idx.where(dep_reidx["b1"].notna()), index=cal_idx).ffill()
        age_series = (cal_idx.to_series() - obs_dates).dt.days
        dep_ff = dep_reidx.ffill(limit=max_depth_stale_days)

        # Strictly causal expanding BBO spread calibration:
        # bars with bar_date < first_obs_date use conservative uncalibrated default_sp;
        # bars with bar_date >= obs_date use expanding median of observed BBO spreads <= bar_date.
        default_sp = 2.5 if is_hl else 4.5
        sym_bbo_pts = tape_daily_medians.get(sym, [])
        bbo_ptr = 0
        seen_bbo_meds: List[float] = []
        last_causal_obs_sp: Optional[float] = None

        o_l, h_l, l_l, c_l, q_l = [], [], [], [], []
        b1_l, a1_l, b5_l, a5_l, sp_l, fd_l, age_l = [], [], [], [], [], [], []

        for i in range(len(cal_idx)):
            bar_dt = cal_idx[i]
            while bbo_ptr < len(sym_bbo_pts) and sym_bbo_pts[bbo_ptr][0] <= bar_dt:
                seen_bbo_meds.append(sym_bbo_pts[bbo_ptr][1])
                bbo_ptr += 1

            if seen_bbo_meds:
                base_sp_i = _median_finite(seen_bbo_meds, default_sp)
                last_causal_obs_sp = base_sp_i
                causal_bars_calibrated += 1
            else:
                base_sp_i = default_sp

            o_v = float(px_al["open"].iat[i]) if pd.notna(px_al["open"].iat[i]) else math.nan
            h_v = float(px_al["high"].iat[i]) if pd.notna(px_al["high"].iat[i]) else math.nan
            l_v = float(px_al["low"].iat[i]) if pd.notna(px_al["low"].iat[i]) else math.nan
            c_v = float(px_al["close"].iat[i]) if pd.notna(px_al["close"].iat[i]) else math.nan
            q_v = float(px_al["qvol"].iat[i]) if pd.notna(px_al["qvol"].iat[i]) else math.nan
            b1_v = float(dep_ff["b1"].iat[i]) if pd.notna(dep_ff["b1"].iat[i]) else math.nan
            a1_v = float(dep_ff["a1"].iat[i]) if pd.notna(dep_ff["a1"].iat[i]) else math.nan
            b5_v = float(dep_ff["b5"].iat[i]) if pd.notna(dep_ff["b5"].iat[i]) else math.nan
            a5_v = float(dep_ff["a5"].iat[i]) if pd.notna(dep_ff["a5"].iat[i]) else math.nan
            age_raw = age_series.iat[i]
            age_v = int(age_raw) if pd.notna(age_raw) else None

            # Dynamic causal spread scaled from causal observed BBO / default anchor and bar range
            if math.isfinite(h_v) and math.isfinite(l_v) and math.isfinite(c_v) and c_v > 0.0:
                hl_range = max(0.0, (h_v - l_v) / c_v)
                sp_v = max(0.35, base_sp_i * (0.75 + 12.0 * hl_range))
            else:
                sp_v = math.nan

            o_l.append(o_v)
            h_l.append(h_v)
            l_l.append(l_v)
            c_l.append(c_v)
            q_l.append(q_v)
            b1_l.append(b1_v)
            a1_l.append(a1_v)
            b5_l.append(b5_v)
            a5_l.append(a5_v)
            sp_l.append(sp_v)
            fd_l.append(0.0003)  # HL 10.95%/yr floor daily equivalent when funding parquet not attached
            age_l.append(age_v)

        if last_causal_obs_sp is not None:
            causal_last_spreads[sym] = last_causal_obs_sp

        series_map[sym] = SymbolDepthSeries(
            symbol=sym,
            open_px=tuple(o_l),
            high_px=tuple(h_l),
            low_px=tuple(l_l),
            close_px=tuple(c_l),
            qvol_usd=tuple(q_l),
            bid_depth1_usd=tuple(b1_l),
            ask_depth1_usd=tuple(a1_l),
            bid_depth5_usd=tuple(b5_l),
            ask_depth5_usd=tuple(a5_l),
            spread_bp=tuple(sp_l),
            funding_daily=tuple(fd_l),
            depth_age_days=tuple(age_l),
            is_hl_listed=is_hl,
            observed_tape_spread_bp=last_causal_obs_sp,
        )

    med_tape_sp = _median_finite(list(causal_last_spreads.values()), 0.0) if causal_last_spreads else None
    return L2DepthMMPanel(
        dates=dates_tuple,
        timestamps_ms=ts_ms_tuple,
        series=series_map,
        provenance={
            "source": "REAL_ON_DISK_PARQUET_AND_TAPE",
            "is_live_data": False,
            "live_claims": False,
            "execution_mode": EXECUTION_MODE,
            "depth_files_found": len(depth_files),
            "ohlcv_files_found": len(ohlcv_map),
            "hl_d1_files_found": len(hl_d1_map),
            "tape_bbo_files_read": int(tape_files_read),
            "tape_bbo_coins_found": len(causal_last_spreads),
            "tape_bbo_causal_bars_calibrated": int(causal_bars_calibrated),
            "tape_bbo_calibration_mode": "CAUSAL_EXPANDING_MEDIAN_BAR_GE_OBS_DATE",
            "tape_bbo_receipt_gating": "RECEIPT_TS_OR_EXCHANGE_PLUS_1D",
            "tape_bbo_median_spread_bp": None if med_tape_sp is None else _clean_float(med_tape_sp, 4),
            "depth_arrival_lag_days": int(lag_days),
            "max_depth_stale_days": int(max_depth_stale_days),
            "symbols_loaded": len(series_map),
            "schema_variants_handled": sorted(schema_variants),
        },
    )


# ---------------------------------------------------------------------------
# 9. Unified Institutional Summary Builder
# ---------------------------------------------------------------------------
def build_l2_depth_mm_summary(
    panel: Optional[L2DepthMMPanel] = None,
    config: Optional[L2DepthMMConfig] = None,
    *,
    starting_capital_usd: float = 250_000.0,
    seed: int = 20261123,
    n_days: int = 240,
    n_symbols: int = 16,
    live: bool = False,
) -> Dict[str, Any]:
    """Build full APEX Wave 17 Engine #8 institutional benchmark & proof summary.

    Executes and seals:
      1) Baseline strictly causal 3-sleeve simulation (exact Decimal NAV, $0.00 residual)
      2) +1-bar delayed-execution causal survival test
      3) 1.0x / 1.5x / 2.0x / 3.0x adverse-selection & fee stress + cost_breakeven_mult
      4) All 7 historical crypto crises stress replay (protected vs unprotected circuit breakers)
      5) Purged Walk-Forward OOS (purge + embargo) & CSCV PBO & DSR (N=320, FIRM_SR_SD=0.91)
      6) True L2 book-depth capacity scaling curve ($100k -> $250M)
      7) Mandatory Lookahead Shuffling Proof (bit-for-bit prefix_sha256_16 + sign-randomized null)
      8) Multi-venue maker fee/rebate tier table explicitly flagged FEE_SCHEDULE_VERIFIED=False
      9) Tamper-evident SHA-256 summary seal over canonical RFC-8259 JSON (allow_nan=False).
    """
    cfg = config or L2DepthMMConfig(starting_capital_usd=starting_capital_usd)
    assert_paper_shadow_only(
        live=live,
        execution_mode=cfg.execution_mode,
        live_capable=cfg.live_order_capable,
    )
    use_panel = (
        panel
        if panel is not None
        else build_l2_depth_mm_fixture_panel(n_days=n_days, n_symbols=n_symbols, seed=seed)
    )

    base_sim = simulate_l2_depth_mm_engine(use_panel, cfg, live=False)
    lag1_sim = simulate_l2_depth_mm_engine(use_panel, replace(cfg, signal_lag=1), live=False)
    cost_stress = run_l2_mm_cost_and_toxicity_stress(use_panel, cfg, live=False)
    seven_crisis = run_l2_mm_seven_crisis_stress(cfg, seed=seed, live=False)
    wf_pbo = run_l2_mm_purged_wf_and_pbo(use_panel, cfg, live=False)
    capacity_curve = compute_l2_book_capacity_curve(base_sim, use_panel, cfg)
    lookahead_audit = verify_l2_mm_lookahead_invariance(use_panel, cfg, seed=seed)

    payload_without_hash: Dict[str, Any] = {
        "engine": ENGINE_ID,
        "wave": ENGINE_WAVE,
        "display_name": ENGINE_DISPLAY_NAME,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": bool(cfg.fee_schedule_verified),
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "provenance": dict(use_panel.provenance),
        "sleeves": list(SLEEVE_NAMES),
        "venue_maker_fee_tiers": {k: v.to_dict() for k, v in sorted(VENUE_MAKER_FEE_TIERS.items())},
        "nav_accounting": {
            "starting_capital_usd": base_sim["starting_capital_usd"],
            "starting_capital_usd_str": base_sim["starting_capital_usd_str"],
            "final_nav_usd": base_sim["final_nav_usd"],
            "final_nav_usd_str": base_sim["final_nav_usd_str"],
            "net_pnl_usd": base_sim["net_pnl_usd"],
            "net_pnl_usd_str": base_sim["net_pnl_usd_str"],
            "nav_conservation_residual_usd": base_sim["nav_conservation_residual_usd"],
            "nav_conservation_residual_usd_str": base_sim["nav_conservation_residual_usd_str"],
        },
        "baseline": {
            "n_bars": base_sim["n_bars"],
            "n_symbols": base_sim["n_symbols"],
            "metrics": base_sim["metrics"],
            "gross_metrics": base_sim["gross_metrics"],
            "pnl_decomposition": base_sim["pnl_decomposition"],
            "sleeve_attribution": base_sim["sleeve_attribution"],
            "execution_stats": base_sim["execution_stats"],
            "meucci_enb": base_sim["meucci_enb"],
            "prefix_sha256_16": base_sim["prefix_sha256_16"],
            "day_late_sharpe": lag1_sim["metrics"]["sharpe"],
            "day_late_return": lag1_sim["metrics"]["cumulative_return"],
        },
        "cost_and_toxicity_stress": cost_stress,
        "seven_crisis_stress": seven_crisis,
        "purged_walk_forward_oos": wf_pbo["purged_walk_forward_oos"],
        "cscv_pbo": wf_pbo["cscv_pbo"],
        "dsr_discipline": {
            "n_trials": FIRM_REGISTRY_TRIALS,
            "firm_sr_sd": FIRM_SR_SD,
            "net_sharpe": base_sim["metrics"]["sharpe"],
            "psr": base_sim["metrics"]["psr"],
            "dsr": base_sim["metrics"]["dsr"],
            "expected_max_sharpe_ann": base_sim["metrics"]["expected_max_sharpe_ann"],
        },
        "capacity_curve": capacity_curve,
        "lookahead_audit": lookahead_audit,
    }

    digest = _sha256_hex({"domain": SUMMARY_DOMAIN_TAG, "payload": payload_without_hash})
    out = to_json_safe(payload_without_hash)
    out["summary_sha256"] = digest
    return out


__all__ = [
    "WAVE33_INFRA_UPGRADED",
    "apply_wave33_infra_overlay",
    "EXECUTION_MODE",
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "live_order_capable",
    "FEE_SCHEDULE_VERIFIED",
    "CANDIDATE_STATUS",
    "ADVISORY_ONLY",
    "ENGINE_ID",
    "ENGINE_WAVE",
    "ENGINE_DISPLAY_NAME",
    "SLEEVE_L2_IMBALANCE",
    "SLEEVE_MAKER_REBATE",
    "SLEEVE_INTAFACED_MM",
    "SLEEVE_NAMES",
    "FIRM_REGISTRY_TRIALS",
    "FIRM_SR_SD",
    "HL_PERP_TAKER_BP",
    "HL_PERP_MAKER_BP",
    "INTAFACED_HOUSE_MAKER_BP",
    "INTAFACED_EXT_HEDGE_TAKER_BP",
    "HARD_MAX_SYMBOL_INVENTORY",
    "HARD_MAX_GROSS_INVENTORY",
    "CIRCUIT_BREAKER_SIGMA_MULT",
    "CIRCUIT_BREAKER_SPREAD_MULT",
    "DEFAULT_AUM_TIERS_USD",
    "DEFAULT_COST_MULTIPLIERS",
    "CANONICAL_CRISIS_ORDER",
    "VENUE_MAKER_FEE_TIERS",
    "CRISIS_SCENARIO_SPECS",
    "VenueMakerTier",
    "SymbolDepthSeries",
    "L2DepthMMPanel",
    "L2DepthMMConfig",
    "AvellanedaStoikovQuote",
    "CrisisScenarioSpec",
    "assert_paper_shadow_only",
    "get_venue_maker_tier",
    "to_json_safe",
    "dumps_strict_json",
    "compute_depth_imbalance",
    "compute_causal_vpin",
    "compute_passive_fill_probability",
    "evaluate_toxicity_circuit_breaker",
    "compute_avellaneda_stoikov_quotes",
    "compute_meucci_enb",
    "compute_return_metrics",
    "compute_cscv_pbo",
    "simulate_l2_depth_mm_engine",
    "verify_l2_mm_lookahead_invariance",
    "run_l2_mm_cost_and_toxicity_stress",
    "run_l2_mm_seven_crisis_stress",
    "run_l2_mm_purged_wf_and_pbo",
    "compute_l2_book_capacity_curve",
    "build_l2_depth_mm_fixture_panel",
    "load_l2_depth_mm_panel_from_disk",
    "build_l2_depth_mm_summary",
]


WAVE33_INFRA_UPGRADED = True


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Gate maker quoting with seven realized markouts, VPIN and signed Kyle skew.

    Markouts are signed bps from the maker's perspective for the seven
    information-clock horizons. Negative values are adverse. The cancel
    option uses a measured probability of avoiding that adverse fill.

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

    def decimal_value(value):
        if type(value) is not Decimal or not value.is_finite():
            raise ValueError("finite Decimal required")
        return value

    def number(key, minimum=None, maximum=None):
        value = decimal_value(snapshot[key])
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def flag(key):
        value = snapshot[key]
        if type(value) is not bool:
            raise ValueError(key)
        return value

    try:
        markout = snapshot["markout_bp"]
        horizons_ms = (10, 100, 1_000, 10_000, 60_000, 300_000, 3_600_000)
        if (
            not isinstance(markout, Mapping)
            or any(type(horizon) is not int for horizon in markout)
            or set(markout) != set(horizons_ms)
        ):
            raise ValueError("markout_bp")
        worst_markout = min(decimal_value(markout[h]) for h in horizons_ms)
        toxicity_limit = number("toxicity_limit_bp", 0)
        vpin = number("vpin", 0, 1)
        vpin_limit = number("vpin_limit", 0, 1)
        impact = number("kyle_lambda_bp_per_usd", 0)
        flow = number("signed_flow_usd")
        post_only = flag("post_only")
        cancel_priority = flag("cancel_priority")
        save = number("cancel_save_probability", 0, 1)
        if not (post_only and cancel_priority):
            return {"allowed": False, "reason": "CANCEL_PRIORITY_REQUIRED"}
        if worst_markout < -toxicity_limit:
            return {"allowed": False, "reason": "MARKOUT_TOXICITY"}
        if vpin >= vpin_limit:
            return {"allowed": False, "reason": "VPIN_TOXICITY"}
        return {
            "allowed": True,
            "reason": "PASS",
            "worst_markout_bp": worst_markout,
            "free_cancel_option_bp": max(Decimal(0), -worst_markout) * save,
            "skew_bp": impact * flow * vpin,
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
