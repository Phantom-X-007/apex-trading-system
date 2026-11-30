"""APEX Wave 17 Engine #7 — Options Variance Risk Premium (BVOL IV-RV w/ Capped Wings),
On-Chain DeFi TVL/Stablecoin Flow & Macro-Crypto Event Calendar Engine.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §5, §6)
================================================================================

1. Constitutional Safety, Provenance & Purity Boundaries
--------------------------------------------------------
- ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
- ``PAPER_SHADOW_ONLY = True``
- ``LIVE_ORDER_CAPABLE = False`` (``live_order_capable = False``)
- ``FEE_SCHEDULE_VERIFIED = False`` (``fee_schedule_verified = False`` — Deribit
  options/perp and Hyperliquid perp base tiers remain unverified against live
  account fee schedules per ``apex/venue_profiles.py`` and ``GROUND_TRUTH.md`` §1.1–1.2).
- ``CANDIDATE_STATUS = "UNREGISTERED_RESEARCH_CANDIDATE"``
- ``ADVISORY_ONLY = True``
- Pure Python standard library ONLY at module top-level (``dataclasses``,
  ``datetime``, ``decimal``, ``hashlib``, ``itertools``, ``json``, ``math``,
  ``pathlib``, ``random``, ``statistics``, ``typing``). An optional lazy
  ``pandas`` import is strictly isolated inside
  ``load_onchain_vrp_events_panel_from_disk(root)``.
- Zero network calls, zero wall-clock ``datetime.now()`` reads in pure signal or
  simulation functions, zero signing/credentials, and strict RFC-8259 JSON
  serialization (``allow_nan=False``, ``-0.0`` normalized to ``0.0``).
- Any call passing ``live=True`` fails closed immediately with ``PermissionError``.

2. Clock Domains, Open-Labelled Bars & Arrival Latency (§0.2, §2, §6.1)
-----------------------------------------------------------------------
- Daily bars are open-labelled naive UTC dates (``YYYY-MM-DD``) closing at
  ``00:00 UTC`` of ``date + 1 day`` (``event_ts_ms = open_ts_ms + 86_400_000``).
- Every bar carries explicit ``arrival_ts_ms >= event_ts_ms``.
- Causal visibility at evaluation time ``decision_ts_ms``:
    * Decisions made at bar ``t`` close use strictly closed observations
      ``0 .. t`` with ``arrival_ts_ms <= decision_ts_ms``.
    * Positions decided at bar ``t`` execute on bar ``t + 1`` (exact ``shift(1)``
      rule per ``GROUND_TRUTH.md`` §2) and earn bar ``t + 1`` return, variance
      payoff, funding, and execution friction.
    * CFTC COT weekly positioning (``data/events/cot.parquet``) is Tuesday
      open-interest released Friday 15:30 ET: loader enforces a conservative
      ``+3`` calendar-day release arrival lag before forward-filling causally.
    * FOMC schedules (``data/events/fomc.parquet``) are publicly pre-announced
      by the Federal Reserve ~12 months ahead; ``days_to_next_fomc`` on bar ``t``
      reflects ONLY meetings publicly scheduled as of bar ``t``.
    * DeFi/crypto hacks (``data/events/hacks.parquet``) are unscheduled events
      and are NEVER visible before their event date ``date <= t``.
- Funding sign convention (§1.1): positive funding means longs pay shorts:
      funding_pnl = -weight * funding_daily_rate
- Fail-closed telemetry guard: non-monotonic timestamps raise ``ValueError``;
  non-finite (``NaN``/``±Inf``), stale (age ``> 48h``), or explicitly flagged
  corrupt bars emit zero target risk (``FAIL_CLOSED_BAR``) without polluting
  rolling estimators.

3. Four Strictly Causal Orthogonal Sleeves
------------------------------------------
(1) ``bvol_variance_risk_premium`` — BTC & ETH Delta-Hedged Short Variance with
    Mandatory OTM Wing Caps:
    - Real on-disk Binance BVOL IV (``data/binance_bvol/{BTC,ETH}.parquet``) is
      stored in percentage points (e.g. ``42.8``) and divided by ``100.0`` for
      annualized decimal IV ``sigma_imp,t``.
    - Causal realized volatility over trailing ``W_rv = 20`` closed daily log
      returns ``r_s = ln(P_s / P_{s-1})``:
          RV_t = sqrt((365 / W_rv) * sum_{s=t-W_rv+1}^{t} r_s^2)
    - Implied-to-realized ratio ``R_t = sigma_imp,t / max(RV_t, 1e-6)`` and
      causal ``90th`` percentile ``Q_90(t)`` of ``sigma_imp`` over trailing
      ``W_pct = 90`` closed bars (min ``20`` bars).
    - Mandatory Pause Gate (flat ``w = 0``):
          R_t < 1.05   OR   sigma_imp,t > Q_90(t)
    - Exact horizon-consistent Black-76 iron butterfly (short ``T_roll`` ATM
      straddle + long ``T_roll`` OTM protective wings struck at the exact same
      roll horizon ``tau_0 = roll_days / 365``):
          log_m = k_cap * sigma_imp,t * sqrt(tau_0),   k_cap = 3.0
          K_put = exp(-log_m),   K_call = exp(+log_m)
      On day ``t + 1`` (spot ``S_1 = exp(r_{t+1})``, remaining maturity
      ``tau_1 = max(0, (roll_days - 1) / 365)``), BOTH the short ATM straddle
      and the actual purchased OTM protective wings at ``(K_put, K_call)`` are
      marked-to-market via exact Black-76 (settling at exact intrinsic payoff
      when ``tau_1 == 0``), delta-hedged at entry, with crypto wing skew
      ``sigma_w = 1.35 * sigma_imp`` and explicit 8% OTM wing bid-ask spread,
      Deribit ``5.0 bp`` fee (``FEE_SCHEDULE_VERIFIED = False``), vega slippage
      on notional changes, and daily delta-hedge rebalancing drag deducted
      every active day. Zero mid fills and zero mismatched 1-day cap credit.

(2) ``defi_tvl_stablecoin_flow`` — Global Stablecoin Supply Impulse + Dollar-
    Neutral DeFi Protocol TVL/Price Divergence:
    - End-of-day DeFiLlama snapshots (``data/llama/stable.parquet`` and
      ``data/llama/tvl/<SYM>.parquet``) carry an explicit ``+1`` day
      publication arrival lag (``llama_arrival_lag_days >= 1``) and strictly
      bounded forward-fill (``max_staleness_days <= 2``; beyond that emit
      ``None`` so stale or missing series fail closed to ``0.0`` weight).
    - Global stablecoin supply ``S_t`` (``data/llama/stable.parquet``):
          g_14(t) = ln(S_t / S_{t-14}),   g_30(t) = ln(S_t / S_{t-30})
          imp_t   = 0.60 * g_14(t) + 0.40 * g_30(t)
      standardized causally over trailing ``180d`` (min ``30d``) into ``z_st,t``,
      producing bounded risk scale ``s_flow(t) in [0.40, 1.15]``.
    - Cross-sectional DeFi protocol basket (``AAVE, UNI, LDO, PENDLE, MKR, CRV,
      COMP, SNX, SUSHI, GMX, DYDX``; ``MKR`` falls back to ``SKY`` if needed):
          div_i(t) = clip(ln(TVL_i(t)/TVL_i(t-L)), -1.5, 1.5)
                     - clip(ln(P_i(t)/P_i(t-L)), -1.5, 1.5)
      computed across dual causal horizons (``L = 14d`` and ``L = 30d``),
      cross-sectionally z-scored, smoothed causally, and projected onto the
      exact dollar-neutral box polytope:
          sum_i w_i(t) == 0,   |w_i(t)| <= max_coin_defi,   sum_i |w_i(t)| <= B_defi
    - Charged Hyperliquid base perp taker ``4.5 bp`` + slippage (``2.0 bp``
      majors / ``6.0 bp`` alts) + ``1.5 bp`` half-spread + daily funding.

(3) ``macro_crypto_event_calendar`` — 5 Causal Macro/Crypto Event Signals:
    - CFTC COT positioning (``SPY, QQQ, EWJ, TLT, GLD, SLV, CPER``): causal
      rolling z-score of risk-minus-haven positioning (contrarian extremes at
      ``|z| > 1.35``).
    - FOMC calendar (``data/events/fomc.parquet``): pre-announcement drift
      (``days_to_next_fomc == 1``) and post-decision vol-crush follow-through
      (``days_since_last_fomc in {0, 1}``).
    - Fear & Greed contrarian extremes (``data/events/fear_greed.parquet``):
      capitulation long (``value < 20``) and euphoria short/trim (``value > 82``).
    - BTC miner hashrate capitulation ribbon (``data/events/hashrate.parquet``):
      causal ``30d`` vs ``60d`` SMA crossover recovery window (``60`` days long
      after miner capitulation recovery; defensive during deep capitulation).
    - Post-hack contagion hedge (``data/events/hacks.parquet``): material hacks
      (``>= $10M``) trigger an exponentially decaying ``5``-day contagion short
      on affected DeFi tokens / DeFi-vs-BTC basket.

(4) ``onchain_yield_atomic_arb_sleeve`` — Capacity-Capped LST Peg/Yield &
    Cross-Domain Atomic Arb:
    - LST peg/unstake carry: requires genuine observed LST quotes on disk
      (``lst_quote_observed == True`` with non-null finite discount, staking
      APR, unstake queue days, and positive pool depth — NEVER synthesized when
      absent; emits ``0.0`` weight fail-closed whenever real quotes are absent).
      Captures secondary-market LST discount ``d_t`` plus staking APR ``y_t`` +
      short-perp funding ``f_t``, deducting DEX/perp execution costs, gas, and
      unstaking-queue capital lockup cost ``r_coc * D_u / 365``, with hard
      solvency veto on extreme depegs (``> 800 bp``) or extreme exit queues
      (``> 30d``).
    - Cross-domain atomic arb: captures executable DEX/HyperEVM spread only when
      net edge strictly exceeds gas + bridge-latency risk + square-root depth
      impact.
    - Enforces strict hard AUM capacity ceiling (``onchain_hard_capacity_usd``,
      default ``$5,000,000``): capital above ceiling sits unallocated in cash.

4. Exact Decimal NAV Accounting & Institutional Certification Metrics
---------------------------------------------------------------------
- All daily USD PnL legs (gross, funding, cost, net) and portfolio NAV are
  accounted in exact ``decimal.Decimal`` (``ROUND_HALF_UP`` to ``$0.01``),
  enforcing:
      (NAV_final - NAV_0) - (Gross_tot + Funding_tot - Cost_tot) == Decimal("0.00")
      sum_{s in sleeves} Net_tot(s) == (NAV_final - NAV_0)
- Institutional proof suite:
    * Bit-for-bit ``prefix_sha256_16`` Lookahead Shuffling Proof + shuffled-label
      null control (``verify_onchain_vrp_lookahead_invariance``).
    * Execution cost stress ladder (``1.0x / 1.5x / 2.0x / 3.0x`` + exact
      ``cost_breakeven_mult``).
    * 7-crisis stress replay proving mandatory ``3.0 sigma`` OTM wing caps
      prevent short-vol insolvency during Black Thursday ``-50%``, LUNA, and FTX.
    * Purged Walk-Forward OOS (explicit purge + embargo gaps), CSCV PBO,
      Bailey-Lopez de Prado PSR/DSR (``N = 320``, ``FIRM_SR_SD = 0.91``),
      Meucci Effective Number of Bets (Jacobi eigendecomposition), and
      Almgren-Chriss ``$100k -> $250M`` AUM capacity scaling curve.
================================================================================
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# 0. Constitutional Safety, Venue & Institutional Benchmark Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
fee_schedule_verified: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True
PROVENANCE_TIER_OFFLINE: str = "OFFLINE_CERTIFICATION_PREVIEW"
SCHEMA_VERSION: str = "APEX_WAVE17_ONCHAIN_DEFI_VRP_EVENTS_V1"

DAYS_PER_YEAR: float = 365.0
SQRT_DAYS_PER_YEAR: float = math.sqrt(DAYS_PER_YEAR)
BP_PER_UNIT: float = 10_000.0
MS_PER_DAY: int = 86_400_000
MAX_DATA_AGE_HOURS: float = 48.0
EULER_GAMMA: float = 0.5772156649015329
_INV_SQRT_2PI: float = 1.0 / math.sqrt(2.0 * math.pi)
_SQRT_2: float = math.sqrt(2.0)
_STD_NORM = statistics.NormalDist(0.0, 1.0)
_EPS: float = 1.0e-12
_MAX_FINITE_RATIO: float = 100.0
_MAX_CAPACITY_AUM_USD: float = 1_000_000_000_000.0

# Exact Decimal constants (ROUND_HALF_UP cent accounting)
_DEC_ZERO = Decimal("0")
_DEC_CENT = Decimal("0.01")

# Firm research registry discipline (GROUND_TRUTH.md §5; benchmark_certifier.py)
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91

# Conservative unverified base-tier venue fee schedules (GROUND_TRUTH.md §1.1-1.2)
DERIBIT_FEE_BP: float = 5.0
HL_PERP_TAKER_BP: float = 4.5
HL_PERP_MAKER_BP: float = 1.5
HL_SLIP_TOP10_BP: float = 2.0
HL_SLIP_ALT_BP: float = 6.0
DEFAULT_HALF_SPREAD_BP: float = 1.5

DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    1_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)
DEFAULT_IMPACT_Y_TEMP: float = 0.50
DEFAULT_IMPACT_Y_PERM: float = 0.20

SLEEVE_VRP: str = "bvol_variance_risk_premium"
SLEEVE_DEFI_FLOW: str = "defi_tvl_stablecoin_flow"
SLEEVE_MACRO_EVENTS: str = "macro_crypto_event_calendar"
SLEEVE_ONCHAIN_ARB: str = "onchain_yield_atomic_arb_sleeve"

SLEEVE_ORDER: Tuple[str, ...] = (
    SLEEVE_VRP,
    SLEEVE_DEFI_FLOW,
    SLEEVE_MACRO_EVENTS,
    SLEEVE_ONCHAIN_ARB,
)

DEFI_TVL_UNIVERSE: Tuple[str, ...] = (
    "AAVE",
    "COMP",
    "CRV",
    "DYDX",
    "GMX",
    "LDO",
    "MKR",
    "PENDLE",
    "SNX",
    "SUSHI",
    "UNI",
)
DEFI_LIQUID_TOP10: frozenset[str] = frozenset({"AAVE", "UNI", "LDO", "MKR"})
DEFI_TVL_FALLBACK_ALIASES: Mapping[str, str] = {"MKR": "SKY"}
COT_MACRO_COLUMNS: Tuple[str, ...] = ("SPY", "QQQ", "EWJ", "TLT", "GLD", "SLV", "CPER")
COT_RISK_ON_COLUMNS: Tuple[str, ...] = ("SPY", "QQQ", "EWJ", "CPER")
COT_SAFE_HAVEN_COLUMNS: Tuple[str, ...] = ("TLT", "GLD", "SLV")

VENUE_FEE_SCHEDULES: Mapping[str, Mapping[str, Any]] = {
    "deribit_options_vrp": {
        "venue": "deribit",
        "instrument": "BTC_ETH_STRADDLE_CAPPED_WINGS",
        "fee_bp": DERIBIT_FEE_BP,
        "vega_slippage_bp": 6.0,
        "delta_hedge_slippage_bp": 2.0,
        "wing_skew_iv_mult": 1.35,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "order_path": "none",
    },
    "hyperliquid_defi_events": {
        "venue": "hyperliquid",
        "instrument": "PERP_CROSS_SECTION",
        "taker_bp": HL_PERP_TAKER_BP,
        "maker_bp": HL_PERP_MAKER_BP,
        "top10_slippage_bp": HL_SLIP_TOP10_BP,
        "alt_slippage_bp": HL_SLIP_ALT_BP,
        "half_spread_bp": DEFAULT_HALF_SPREAD_BP,
        "funding_interval_h": 1,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "order_path": "none",
    },
    "onchain_lst_atomic": {
        "venue": "ethereum_hyperevm_solana_dex",
        "instrument": "LST_UNSTAKE_AND_ATOMIC_ARB",
        "dex_swap_fee_bp": 4.0,
        "perp_hedge_taker_bp": HL_PERP_TAKER_BP,
        "perp_hedge_slip_bp": HL_SLIP_TOP10_BP,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "order_path": "none",
    },
}


# ---------------------------------------------------------------------------
# 1. Fail-Closed Guards, Validation, Exact Decimal & Strict JSON Helpers
# ---------------------------------------------------------------------------
def assert_paper_shadow_only(*, live: bool = False) -> None:
    """Fail-closed constitutional guard blocking any live-execution request."""
    if live is not False:
        raise PermissionError(
            "Fail-closed: onchain_defi_vrp_events_engine operates strictly in "
            "PAPER_SHADOW_ONLY mode (LIVE_ORDER_CAPABLE=False); live=True is refused."
        )


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, Decimal):
        return bool(val.is_finite())
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _require_finite(val: Any, name: str) -> float:
    if not _is_finite_number(val):
        raise ValueError(f"{name} must be a finite real number, got {val!r}")
    out = float(val)
    return 0.0 if out == 0.0 else out


def _require_positive(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out <= 0.0:
        raise ValueError(f"{name} must be > 0, got {out!r}")
    return out


def _require_non_negative(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out < 0.0:
        raise ValueError(f"{name} must be >= 0, got {out!r}")
    return out


def _require_int(val: Any, name: str, *, min_val: Optional[int] = None) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an int, got {val!r}")
    if min_val is not None and val < min_val:
        raise ValueError(f"{name} must be >= {min_val}, got {val!r}")
    return val


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = _require_finite(val, "float_value")
    if digits is not None:
        x = round(x, digits)
    return 0.0 if x == 0.0 else x


def _dec_cents(val: Union[float, int, Decimal, str], name: str = "usd") -> Decimal:
    """Exact Decimal quantized to cents using ROUND_HALF_UP, normalizing -0.00."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be finite numeric, got {val!r}")
    if isinstance(val, Decimal):
        dec = val
    elif isinstance(val, int):
        dec = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name} must be finite, got {val!r}")
        dec = Decimal(f"{val:.10f}")
    elif isinstance(val, str):
        try:
            dec = Decimal(val.strip())
        except InvalidOperation as exc:
            raise ValueError(f"{name} invalid Decimal literal {val!r}") from exc
    else:
        raise ValueError(f"{name} unsupported type {type(val).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} non-finite Decimal {val!r}")
    q = dec.quantize(_DEC_CENT, rounding=ROUND_HALF_UP)
    return _DEC_ZERO.quantize(_DEC_CENT) if q == _DEC_ZERO else q


def _to_json_safe(obj: Any) -> Any:
    """Recursively convert values into strict RFC-8259 JSON-safe Python primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal in JSON output: {obj!r}")
        f = float(obj)
        return 0.0 if f == 0.0 else f
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float in JSON output: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): _to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type for strict RFC-8259 JSON: {type(obj).__name__}")


def strict_json_dumps(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize to canonical strict RFC-8259 JSON (allow_nan=False)."""
    clean = _to_json_safe(obj)
    if indent is None:
        return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return json.dumps(clean, sort_keys=True, indent=indent, ensure_ascii=True, allow_nan=False)


def _sha256_hex(obj: Any) -> str:
    return hashlib.sha256(strict_json_dumps(obj).encode("utf-8")).hexdigest()


def _sha256_16(obj: Any) -> str:
    return _sha256_hex(obj)[:16]


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _clamp(val: float, lo: float, hi: float) -> float:
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


def _parse_utc_date(date_str: str) -> datetime:
    if not isinstance(date_str, str) or len(date_str.strip()) < 10:
        raise ValueError(f"date_utc must be YYYY-MM-DD, got {date_str!r}")
    s = date_str.strip()[:10]
    try:
        dt = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(f"invalid UTC date {date_str!r}") from exc
    return dt


def _date_close_ts_ms(date_str: str) -> int:
    dt_open = _parse_utc_date(date_str)
    dt_close = dt_open + timedelta(days=1)
    return int(dt_close.timestamp() * 1000)


# ---------------------------------------------------------------------------
# 2. Data Contracts & Immutable Configuration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OnChainVrpDailyBar:
    """Single closed daily bar containing strictly causal observations known at bar close."""

    date_utc: str
    event_ts_ms: int
    arrival_ts_ms: int
    btc_close: float
    eth_close: float
    btc_bvol_iv: float  # annualized decimal IV (e.g. 0.428 for BVOL 42.8)
    eth_bvol_iv: float  # annualized decimal IV
    btc_funding_daily: float = 0.0
    eth_funding_daily: float = 0.0
    stablecoin_supply_usd: Optional[float] = None
    defi_prices: Mapping[str, float] = field(default_factory=dict)
    defi_tvl_usd: Mapping[str, Optional[float]] = field(default_factory=dict)
    defi_funding_daily: Mapping[str, float] = field(default_factory=dict)
    cot_positioning: Mapping[str, float] = field(default_factory=dict)
    is_fomc_day: bool = False
    days_to_next_fomc: Optional[int] = None
    days_since_last_fomc: Optional[int] = None
    fear_greed: float = 50.0
    btc_hashrate: float = 0.0
    hack_usd_today: float = 0.0
    hack_symbols_today: Tuple[str, ...] = ()
    lst_peg_discount_bp: Optional[float] = None
    lst_staking_apr: Optional[float] = None
    lst_unstake_days: Optional[float] = None
    lst_quote_observed: bool = False
    atomic_arb_edge_bp: float = 0.0
    gas_cost_usd: Optional[float] = None
    bridge_latency_hours: Optional[float] = None
    onchain_pool_depth_usd: Optional[float] = None
    data_stale_or_corrupt: bool = False

    def __post_init__(self) -> None:
        _parse_utc_date(self.date_utc)
        ev = _require_int(self.event_ts_ms, "event_ts_ms", min_val=0)
        arr = _require_int(self.arrival_ts_ms, "arrival_ts_ms", min_val=0)
        if arr < ev:
            raise ValueError(f"arrival_ts_ms ({arr}) cannot precede event_ts_ms ({ev})")
        if not isinstance(self.is_fomc_day, bool):
            raise ValueError("is_fomc_day must be bool")
        if not isinstance(self.lst_quote_observed, bool):
            raise ValueError("lst_quote_observed must be bool")
        if not isinstance(self.data_stale_or_corrupt, bool):
            raise ValueError("data_stale_or_corrupt must be bool")
        if self.days_to_next_fomc is not None:
            _require_int(self.days_to_next_fomc, "days_to_next_fomc", min_val=0)
        if self.days_since_last_fomc is not None:
            _require_int(self.days_since_last_fomc, "days_since_last_fomc", min_val=0)
        object.__setattr__(self, "defi_prices", dict(self.defi_prices))
        object.__setattr__(self, "defi_tvl_usd", dict(self.defi_tvl_usd))
        object.__setattr__(self, "defi_funding_daily", dict(self.defi_funding_daily))
        object.__setattr__(self, "cot_positioning", dict(self.cot_positioning))
        object.__setattr__(self, "hack_symbols_today", tuple(str(s).upper() for s in self.hack_symbols_today))

    def to_dict(self) -> Dict[str, Any]:
        return _to_json_safe(asdict(self))


@dataclass(frozen=True)
class OnChainVrpEventsPanel:
    """Chronological daily panel feeding the 4-sleeve Wave 17 Engine #7."""

    bars: Tuple[OnChainVrpDailyBar, ...]
    defi_universe: Tuple[str, ...] = DEFI_TVL_UNIVERSE
    source_mode: str = "FIXTURE_OFFLINE"
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        bars_t = tuple(self.bars)
        if len(bars_t) < 2:
            raise ValueError(f"panel requires at least 2 daily bars, got {len(bars_t)}")
        prev_ts = -1
        for idx, b in enumerate(bars_t):
            if not isinstance(b, OnChainVrpDailyBar):
                raise TypeError(f"bars[{idx}] must be OnChainVrpDailyBar")
            if b.event_ts_ms <= prev_ts:
                raise ValueError(
                    f"panel timestamps must be strictly monotonic increasing at bar {idx}: "
                    f"{b.event_ts_ms} <= {prev_ts}"
                )
            prev_ts = b.event_ts_ms
        object.__setattr__(self, "bars", bars_t)
        object.__setattr__(self, "defi_universe", tuple(sorted({str(s).upper() for s in self.defi_universe})))
        object.__setattr__(self, "provenance", dict(self.provenance))


@dataclass(frozen=True)
class OnChainVrpEventsConfig:
    """Immutable, strictly validated configuration for Wave 17 Engine #7."""

    # Sleeve capital budgets (gross notional fraction of NAV; conservative multi-sleeve caps)
    vrp_sleeve_budget: float = 0.25
    defi_sleeve_budget: float = 0.25
    events_sleeve_budget: float = 0.25
    onchain_arb_sleeve_budget: float = 0.25

    # Per-asset and portfolio risk limits
    max_single_vrp_asset_weight: float = 0.15
    max_single_defi_coin_weight: float = 0.05  # Matches GROUND_TRUTH.md §4 5% per-coin limit
    max_single_event_asset_weight: float = 0.15
    rebalance_deadband: float = 0.004

    # Sleeve 1: BVOL Variance Risk Premium w/ Mandatory OTM Wing Caps
    vrp_rv_window: int = 20
    vrp_bvol_pct_window: int = 90
    vrp_bvol_min_obs: int = 20
    vrp_min_iv_rv_ratio: float = 1.05
    vrp_pause_bvol_percentile: float = 0.90
    vrp_wing_cap_sigma: float = 3.0
    vrp_wing_skew_mult: float = 1.35
    vrp_roll_days: int = 14
    vrp_target_vol_ann: float = 0.55
    vrp_deribit_fee_bp: float = DERIBIT_FEE_BP
    vrp_vega_slippage_bp: float = 6.0
    vrp_delta_hedge_slip_bp: float = 2.0

    # Sleeve 2: DeFi TVL & Global Stablecoin Flow (dollar-neutral)
    stable_short_window: int = 14
    stable_long_window: int = 30
    stable_z_window: int = 120
    defi_short_window: int = 14
    defi_long_window: int = 30
    defi_min_active_protocols: int = 4
    defi_ema_alpha: float = 0.35
    hl_perp_taker_bp: float = HL_PERP_TAKER_BP
    hl_slip_top10_bp: float = HL_SLIP_TOP10_BP
    hl_slip_alt_bp: float = HL_SLIP_ALT_BP
    hl_half_spread_bp: float = DEFAULT_HALF_SPREAD_BP

    # Sleeve 3: Macro-Crypto Event Calendar
    cot_z_window: int = 120
    cot_extreme_z: float = 1.35
    fg_capitulation_level: float = 20.0
    fg_euphoria_level: float = 82.0
    hashrate_fast_window: int = 30
    hashrate_slow_window: int = 60
    hashrate_recovery_hold_days: int = 60
    hack_material_usd: float = 10_000_000.0
    hack_hedge_decay_days: int = 5

    # Sleeve 4: On-Chain LST Peg/Yield + Cross-Domain Atomic Arb (Capacity-Capped)
    onchain_hard_capacity_usd: float = 5_000_000.0
    lst_max_depeg_veto_bp: float = 800.0
    lst_max_unstake_days: float = 30.0
    lst_cost_of_capital_apr: float = 0.06
    lst_min_net_roe_apr: float = 0.025
    lst_dex_swap_fee_bp: float = 4.0
    atomic_min_net_edge_bp: float = 3.0
    atomic_bridge_risk_bp_per_day: float = 8.0
    atomic_impact_bp: float = 12.0
    atomic_trade_chunk_usd: float = 25_000.0

    # Fail-closed freshness limit
    max_data_age_hours: float = MAX_DATA_AGE_HOURS

    def __post_init__(self) -> None:
        for nm in (
            "vrp_sleeve_budget",
            "defi_sleeve_budget",
            "events_sleeve_budget",
            "onchain_arb_sleeve_budget",
            "max_single_vrp_asset_weight",
            "max_single_defi_coin_weight",
            "max_single_event_asset_weight",
            "rebalance_deadband",
            "vrp_deribit_fee_bp",
            "vrp_vega_slippage_bp",
            "vrp_delta_hedge_slip_bp",
            "hl_perp_taker_bp",
            "hl_slip_top10_bp",
            "hl_slip_alt_bp",
            "hl_half_spread_bp",
            "lst_cost_of_capital_apr",
            "lst_dex_swap_fee_bp",
            "atomic_min_net_edge_bp",
            "atomic_bridge_risk_bp_per_day",
            "atomic_impact_bp",
        ):
            _require_non_negative(getattr(self, nm), nm)

        for nm in (
            "vrp_min_iv_rv_ratio",
            "vrp_wing_cap_sigma",
            "vrp_wing_skew_mult",
            "vrp_target_vol_ann",
            "cot_extreme_z",
            "hack_material_usd",
            "onchain_hard_capacity_usd",
            "lst_max_depeg_veto_bp",
            "lst_max_unstake_days",
            "atomic_trade_chunk_usd",
            "max_data_age_hours",
        ):
            _require_positive(getattr(self, nm), nm)

        if not (0.50 <= self.vrp_pause_bvol_percentile <= 0.99):
            raise ValueError("vrp_pause_bvol_percentile must be in [0.50, 0.99]")
        if not (0.0 < self.defi_ema_alpha <= 1.0):
            raise ValueError("defi_ema_alpha must be in (0, 1]")
        if not (0.0 < self.fg_capitulation_level < self.fg_euphoria_level < 100.0):
            raise ValueError("Require 0 < fg_capitulation_level < fg_euphoria_level < 100")

        for nm, lo in (
            ("vrp_rv_window", 5),
            ("vrp_bvol_pct_window", 20),
            ("vrp_bvol_min_obs", 5),
            ("vrp_roll_days", 1),
            ("stable_short_window", 3),
            ("stable_long_window", 7),
            ("stable_z_window", 20),
            ("defi_short_window", 3),
            ("defi_long_window", 7),
            ("defi_min_active_protocols", 2),
            ("cot_z_window", 15),
            ("hashrate_fast_window", 5),
            ("hashrate_slow_window", 10),
            ("hashrate_recovery_hold_days", 5),
            ("hack_hedge_decay_days", 1),
        ):
            _require_int(getattr(self, nm), nm, min_val=lo)
        if self.stable_short_window >= self.stable_long_window:
            raise ValueError("stable_short_window must be < stable_long_window")
        if self.defi_short_window >= self.defi_long_window:
            raise ValueError("defi_short_window must be < defi_long_window")
        if self.hashrate_fast_window >= self.hashrate_slow_window:
            raise ValueError("hashrate_fast_window must be < hashrate_slow_window")

    def to_dict(self) -> Dict[str, Any]:
        return _to_json_safe(asdict(self))


def _resolve_config(config: Optional[Union[OnChainVrpEventsConfig, Mapping[str, Any]]]) -> OnChainVrpEventsConfig:
    if config is None:
        return OnChainVrpEventsConfig()
    if isinstance(config, OnChainVrpEventsConfig):
        return config
    if isinstance(config, Mapping):
        valid = set(OnChainVrpEventsConfig.__dataclass_fields__.keys())
        unknown = set(config.keys()) - valid
        if unknown:
            raise ValueError(f"Unknown OnChainVrpEventsConfig parameter(s): {sorted(unknown)}")
        return OnChainVrpEventsConfig(**dict(config))
    raise TypeError(f"config must be OnChainVrpEventsConfig, mapping, or None, got {type(config).__name__}")


# ---------------------------------------------------------------------------
# 3. Pure Quantitative & Options Primitives (Strictly Causal)
# ---------------------------------------------------------------------------
def _causal_percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated empirical quantile strictly on past/current observations."""
    if not values:
        return 0.0
    ordered = sorted(values)
    n = len(ordered)
    if n == 1:
        return ordered[0]
    h = _clamp(q, 0.0, 1.0) * (n - 1)
    lo = int(math.floor(h))
    hi = min(lo + 1, n - 1)
    frac = h - lo
    return (1.0 - frac) * ordered[lo] + frac * ordered[hi]


def _causal_zscore(values: Sequence[float], current: float, *, min_obs: int = 15) -> float:
    """Strictly causal rolling z-score using ONLY observations in ``values`` (<= t)."""
    n = len(values)
    if n < min_obs:
        return 0.0
    mean_v = math.fsum(values) / float(n)
    var_v = math.fsum((x - mean_v) * (x - mean_v) for x in values) / float(max(1, n - 1))
    std_v = math.sqrt(max(var_v, 0.0))
    if std_v <= 1.0e-12:
        return 0.0
    return _clamp((current - mean_v) / std_v, -5.0, 5.0)


def _bs76_call_price_delta(spot: float, strike: float, tau: float, vol: float) -> Tuple[float, float]:
    """Exact Black-76 call price and delta (r = 0), settling to intrinsic at ``tau <= 0``."""
    if tau <= 1.0e-12:
        return (max(0.0, spot - strike), 1.0 if spot > strike else 0.0)
    vol_sqrt_t = max(vol * math.sqrt(tau), 1.0e-9)
    d1 = (math.log(max(spot, 1.0e-12) / max(strike, 1.0e-12)) + 0.5 * vol * vol * tau) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    nd1 = _norm_cdf(d1)
    return (max(0.0, spot * nd1 - strike * _norm_cdf(d2)), nd1)


def _bs76_put_price_delta(spot: float, strike: float, tau: float, vol: float) -> Tuple[float, float]:
    """Exact Black-76 put price and delta (r = 0), settling to intrinsic at ``tau <= 0``."""
    if tau <= 1.0e-12:
        return (max(0.0, strike - spot), -1.0 if spot < strike else 0.0)
    vol_sqrt_t = max(vol * math.sqrt(tau), 1.0e-9)
    d1 = (math.log(max(spot, 1.0e-12) / max(strike, 1.0e-12)) + 0.5 * vol * vol * tau) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    nd1 = _norm_cdf(d1)
    return (max(0.0, strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)), nd1 - 1.0)


def bsm_iron_butterfly_day_mtm(
    iv_entry: float,
    log_return: float,
    *,
    iv_mark: Optional[float] = None,
    wing_cap_sigma: float = 3.0,
    wing_skew_mult: float = 1.35,
    roll_days: int = 14,
) -> Dict[str, Any]:
    """Exact 1-day Black-76 mark-to-market of a ``roll_days`` rolling iron butterfly ladder.

    Models an equal-weighted steady-state ``roll_days`` maturity ladder (tranches
    ``d = 1 .. roll_days``, where ``1 / roll_days`` expires daily and rolls into a fresh
    ``roll_days`` maturity) with strict strike-and-maturity consistency:
      - Purchased OTM protective wing strikes sit at the exact roll-horizon distance:
            tau_full = roll_days / 365
            log_m = wing_cap_sigma * iv_entry * sqrt(tau_full)
            k_put = exp(-log_m),   k_call = exp(+log_m)
      - Every tranche ``d`` is delta-hedged at ``S_0 = 1``, marked on day ``t + 1`` at
        ``S_1 = exp(log_return)`` and remaining maturity ``(d - 1) / 365`` via exact
        Black-76 (tranche ``d = 1`` settles at exact expiration intrinsic payoff!).
      - Exact telescoping identities guaranteed:
            wing_theta_cost == wing_entry_px / roll_days  (zero Day-14 overcharging!)
            wing_mtm_payoff - wing_theta_cost == wing_total_mtm_pnl
      - When ``roll_days == 1``, reduces identically to 1-day options struck at
        ``wing_cap_sigma * sigma_1d`` settling at exact expiration intrinsic payoff.
    """
    iv0 = max(_require_positive(iv_entry, "iv_entry"), 0.05)
    iv1 = iv0 if iv_mark is None else max(_require_positive(iv_mark, "iv_mark"), 0.05)
    log_r = _require_finite(log_return, "log_return")
    k_sig = _require_positive(wing_cap_sigma, "wing_cap_sigma")
    skew_m = _require_positive(wing_skew_mult, "wing_skew_mult")
    r_days = _require_int(roll_days, "roll_days", min_val=1)

    tau_full = float(r_days) / DAYS_PER_YEAR
    sqrt_t_full = math.sqrt(tau_full)

    log_m = k_sig * iv0 * sqrt_t_full
    k_put = math.exp(-log_m)
    k_call = math.exp(log_m)
    spot_1 = math.exp(log_r)
    d_spot = spot_1 - 1.0

    vol_w0 = iv0 * skew_m
    vol_w1 = iv1 * skew_m

    strad_pnl_sum = 0.0
    wing_theta_sum = 0.0
    wing_payoff_sum = 0.0
    wing_total_mtm_sum = 0.0
    strad_entry_full = 0.0
    strad_mark_full = 0.0
    wing_entry_full = 0.0
    wing_mark_full = 0.0

    for d in range(1, r_days + 1):
        t0 = float(d) / DAYS_PER_YEAR
        t1 = max(0.0, float(d - 1) / DAYS_PER_YEAR)

        # Short ATM straddle tranche (K = 1.0, maturity t0 -> t1)
        sc0, d_sc0 = _bs76_call_price_delta(1.0, 1.0, t0, iv0)
        sp0, d_sp0 = _bs76_put_price_delta(1.0, 1.0, t0, iv0)
        s0_d = sc0 + sp0
        ds0_d = d_sc0 + d_sp0

        sc1, _ = _bs76_call_price_delta(spot_1, 1.0, t1, iv1)
        sp1, _ = _bs76_put_price_delta(spot_1, 1.0, t1, iv1)
        s1_d = sc1 + sp1
        strad_pnl_sum += (s0_d - s1_d) + ds0_d * d_spot

        # Long OTM protective wing tranche at purchased strikes (k_put, k_call), maturity t0 -> t1
        wc0, d_wc0 = _bs76_call_price_delta(1.0, k_call, t0, vol_w0)
        wp0, d_wp0 = _bs76_put_price_delta(1.0, k_put, t0, vol_w0)
        w0_d = wc0 + wp0
        dw0_d = d_wc0 + d_wp0

        wc1, _ = _bs76_call_price_delta(spot_1, k_call, t1, vol_w1)
        wp1, _ = _bs76_put_price_delta(spot_1, k_put, t1, vol_w1)
        w1_d = wc1 + wp1

        wc_dec, _ = _bs76_call_price_delta(1.0, k_call, t1, vol_w0)
        wp_dec, _ = _bs76_put_price_delta(1.0, k_put, t1, vol_w0)
        w_dec_d = wc_dec + wp_dec

        wing_theta_sum += max(0.0, w0_d - w_dec_d)
        wing_payoff_sum += (w1_d - w_dec_d) - dw0_d * d_spot
        wing_total_mtm_sum += (w1_d - w0_d) - dw0_d * d_spot

        if d == r_days:
            strad_entry_full = s0_d
            strad_mark_full = s1_d
            wing_entry_full = w0_d
            wing_mark_full = w1_d

    inv_d = 1.0 / float(r_days)
    straddle_pnl = strad_pnl_sum * inv_d
    wing_theta_cost = wing_theta_sum * inv_d
    wing_spread_cost = (0.08 * wing_entry_full) * inv_d
    wing_mtm_payoff = wing_payoff_sum * inv_d
    wing_total_mtm_pnl = wing_total_mtm_sum * inv_d
    wing_strike_breached = (spot_1 <= k_put) or (spot_1 >= k_call)

    return {
        "tau_entry": tau_full,
        "tau_mark": max(0.0, float(r_days - 1) / DAYS_PER_YEAR),
        "log_moneyness": log_m,
        "k_put": k_put,
        "k_call": k_call,
        "spot_mark": spot_1,
        "wing_strike_breached": bool(wing_strike_breached),
        "straddle_entry_px": strad_entry_full,
        "straddle_mark_px": strad_mark_full,
        "straddle_pnl": straddle_pnl,
        "wing_entry_px": wing_entry_full,
        "wing_mark_px": wing_mark_full,
        "wing_theta_cost": wing_theta_cost,
        "wing_spread_cost": wing_spread_cost,
        "wing_mtm_payoff": wing_mtm_payoff,
        "wing_total_mtm_pnl": wing_total_mtm_pnl,
        "net_iron_butterfly_pnl": straddle_pnl + wing_total_mtm_pnl,
    }


@dataclass
class VrpVintageTranche:
    """Stateful vintage iron-butterfly option tranche with frozen absolute strikes & expiry.

    Created on bar ``open_idx`` at spot ``S_0`` and IV ``iv_0`` with immutable strikes:
      - Short ATM straddle at ``k_atm = S_0``
      - Long OTM protective wings at ``k_put = S_0 * exp(-log_m)``, ``k_call = S_0 * exp(+log_m)``
      - Expiry at ``expiry_idx = open_idx + roll_days`` (settles at exact intrinsic payoff).
    Never reset to ``S = 1.0`` or re-struck off subsequent days' spot/IV.
    """

    symbol: str
    open_idx: int
    expiry_idx: int
    weight: float
    entry_spot: float
    entry_iv: float
    k_atm: float
    k_put: float
    k_call: float
    prev_spot: float
    prev_iv: float
    prev_strad_px: float
    prev_strad_delta: float
    prev_wing_px: float
    prev_wing_delta: float


def open_vrp_vintage_tranche(
    symbol: str,
    open_idx: int,
    spot_entry: float,
    iv_entry: float,
    weight: float,
    *,
    wing_cap_sigma: float = 3.0,
    wing_skew_mult: float = 1.35,
    roll_days: int = 14,
) -> Tuple[VrpVintageTranche, float]:
    """Create a new stateful vintage iron-butterfly tranche with frozen strikes.

    Returns ``(tranche, wing_entry_spread_cost_frac)`` where the entry spread cost is
    8% of the newly opened wing premium scaled to the tranche's NAV weight.
    """
    s0 = _require_positive(spot_entry, "spot_entry")
    iv0 = max(_require_positive(iv_entry, "iv_entry"), 0.10)
    w = _require_positive(weight, "weight")
    k_sig = _require_positive(wing_cap_sigma, "wing_cap_sigma")
    skew_m = _require_positive(wing_skew_mult, "wing_skew_mult")
    r_days = _require_int(roll_days, "roll_days", min_val=1)

    tau_full = float(r_days) / DAYS_PER_YEAR
    log_m = k_sig * iv0 * math.sqrt(tau_full)
    k_atm = s0
    k_put = s0 * math.exp(-log_m)
    k_call = s0 * math.exp(log_m)

    sc0, d_sc0 = _bs76_call_price_delta(s0, k_atm, tau_full, iv0)
    sp0, d_sp0 = _bs76_put_price_delta(s0, k_atm, tau_full, iv0)
    strad_px0 = sc0 + sp0
    strad_delta0 = d_sc0 + d_sp0

    vol_w0 = iv0 * skew_m
    wc0, d_wc0 = _bs76_call_price_delta(s0, k_call, tau_full, vol_w0)
    wp0, d_wp0 = _bs76_put_price_delta(s0, k_put, tau_full, vol_w0)
    wing_px0 = wc0 + wp0
    wing_delta0 = d_wc0 + d_wp0

    tranche = VrpVintageTranche(
        symbol=symbol,
        open_idx=int(open_idx),
        expiry_idx=int(open_idx) + r_days,
        weight=w,
        entry_spot=s0,
        entry_iv=iv0,
        k_atm=k_atm,
        k_put=k_put,
        k_call=k_call,
        prev_spot=s0,
        prev_iv=iv0,
        prev_strad_px=strad_px0,
        prev_strad_delta=strad_delta0,
        prev_wing_px=wing_px0,
        prev_wing_delta=wing_delta0,
    )
    wing_entry_spread_frac = w * (0.08 * (wing_px0 / s0))
    return tranche, wing_entry_spread_frac


def mark_vrp_vintage_tranche(
    tranche: VrpVintageTranche,
    bar_idx: int,
    spot_now: float,
    iv_now: float,
    *,
    wing_skew_mult: float = 1.35,
) -> Dict[str, Any]:
    """Reprice one live vintage tranche at actual ``(spot_now, iv_now)`` against frozen strikes.

    - For surviving tranches (``bar_idx < expiry_idx``): exact Black-76 mark at remaining
      maturity ``(expiry_idx - bar_idx) / 365``.
    - For maturing tranches (``bar_idx >= expiry_idx``): settles at exact expiration
      intrinsic payoff ``max(0, K_put - S_t)`` / ``max(0, S_t - K_call)`` / ``|S_t - K_atm|``.
    - Updates the tranche's prior mark state in place for surviving tranches.
    """
    s1 = _require_positive(spot_now, "spot_now")
    iv1 = max(_require_positive(iv_now, "iv_now"), 0.10)
    skew_m = _require_positive(wing_skew_mult, "wing_skew_mult")

    rem_days = max(0, tranche.expiry_idx - int(bar_idx))
    tau_rem = float(rem_days) / DAYS_PER_YEAR
    matured = rem_days == 0

    sc1, d_sc1 = _bs76_call_price_delta(s1, tranche.k_atm, tau_rem, iv1)
    sp1, d_sp1 = _bs76_put_price_delta(s1, tranche.k_atm, tau_rem, iv1)
    strad_px1 = sc1 + sp1
    strad_delta1 = d_sc1 + d_sp1

    vol_w0 = tranche.prev_iv * skew_m
    vol_w1 = iv1 * skew_m
    wc1, d_wc1 = _bs76_call_price_delta(s1, tranche.k_call, tau_rem, vol_w1)
    wp1, d_wp1 = _bs76_put_price_delta(s1, tranche.k_put, tau_rem, vol_w1)
    wing_px1 = wc1 + wp1
    wing_delta1 = d_wc1 + d_wp1

    wc_dec, _ = _bs76_call_price_delta(tranche.prev_spot, tranche.k_call, tau_rem, vol_w0)
    wp_dec, _ = _bs76_put_price_delta(tranche.prev_spot, tranche.k_put, tau_rem, vol_w0)
    wing_dec = wc_dec + wp_dec

    scale = tranche.weight / tranche.entry_spot
    d_spot = s1 - tranche.prev_spot

    # Short ATM straddle daily delta-hedged MTM change: -(val_t - val_{t-1}) + delta_{t-1} * dS
    straddle_pnl = ((tranche.prev_strad_px - strad_px1) + tranche.prev_strad_delta * d_spot) * scale

    # Long OTM protective wing daily delta-hedged MTM decomposition (exact telescoping identity)
    wing_theta_raw = tranche.prev_wing_px - wing_dec
    if wing_theta_raw >= 0.0:
        wing_theta_cost = wing_theta_raw * scale
        wing_mtm_payoff = ((wing_px1 - wing_dec) - tranche.prev_wing_delta * d_spot) * scale
    else:
        wing_theta_cost = 0.0
        wing_mtm_payoff = ((wing_px1 - tranche.prev_wing_px) - tranche.prev_wing_delta * d_spot) * scale

    wing_total_mtm_pnl = ((wing_px1 - tranche.prev_wing_px) - tranche.prev_wing_delta * d_spot) * scale
    wing_strike_breached = (s1 <= tranche.k_put) or (s1 >= tranche.k_call)

    if not matured:
        tranche.prev_spot = s1
        tranche.prev_iv = iv1
        tranche.prev_strad_px = strad_px1
        tranche.prev_strad_delta = strad_delta1
        tranche.prev_wing_px = wing_px1
        tranche.prev_wing_delta = wing_delta1

    return {
        "matured": matured,
        "tau_rem": tau_rem,
        "k_atm": tranche.k_atm,
        "k_put": tranche.k_put,
        "k_call": tranche.k_call,
        "spot_mark": s1,
        "wing_strike_breached": bool(wing_strike_breached),
        "straddle_pnl": straddle_pnl,
        "wing_theta_cost": wing_theta_cost,
        "wing_mtm_payoff": wing_mtm_payoff,
        "wing_total_mtm_pnl": wing_total_mtm_pnl,
        "net_iron_butterfly_pnl": straddle_pnl + wing_total_mtm_pnl,
    }


def bsm_otm_wing_daily_premium_frac(
    iv_ann: float,
    *,
    wing_cap_sigma: float = 3.0,
    wing_skew_mult: float = 1.35,
    roll_days: int = 14,
) -> float:
    """Daily BSM carrying cost (1-day theta decay + amortized 8% spread) of ±k_cap OTM wings.

    Prices symmetric OTM call and put strikes at true ``k_cap``-sigma distance
    ``K = S * exp(±k_cap * iv_ann * sqrt(tau))`` over roll horizon ``tau = roll_days / 365``,
    evaluated with crypto wing skew volatility ``sigma_wing = wing_skew_mult * iv_ann``.
    Matches ``bsm_iron_butterfly_day_mtm`` identically in strike, maturity, and theta decay.
    """
    mtm0 = bsm_iron_butterfly_day_mtm(
        iv_ann,
        0.0,
        iv_mark=iv_ann,
        wing_cap_sigma=wing_cap_sigma,
        wing_skew_mult=wing_skew_mult,
        roll_days=roll_days,
    )
    return float(mtm0["wing_theta_cost"] + mtm0["wing_spread_cost"])


def project_dollar_neutral_box(
    raw_scores: Mapping[str, float],
    *,
    gross_budget: float,
    max_coin_weight: float,
) -> Dict[str, float]:
    """Project raw cross-sectional scores onto ``{sum(w)=0, |w_i|<=max_coin, sum(|w_i|)<=gross_budget}``."""
    names = sorted(raw_scores.keys())
    if len(names) < 2 or gross_budget <= _EPS or max_coin_weight <= _EPS:
        return {n: 0.0 for n in names}

    vals = [float(raw_scores[n]) for n in names]
    mean_v = math.fsum(vals) / float(len(vals))
    w = [v - mean_v for v in vals]
    l1 = math.fsum(abs(x) for x in w)
    if l1 <= _EPS:
        return {n: 0.0 for n in names}

    # Initial scaling to target gross budget
    scale = gross_budget / l1
    w = [x * scale for x in w]

    # Exact alternating projection onto box [-cap, +cap] and hyperplane sum(w) = 0
    cap = float(max_coin_weight)
    for _ in range(32):
        # 1. Clip to box
        w = [_clamp(x, -cap, cap) for x in w]
        # 2. Enforce sum(w) == 0 via water-filling on unclamped entries
        residual = math.fsum(w)
        if abs(residual) <= 1.0e-13:
            break
        if residual > 0.0:
            # Need to subtract from entries with room above -cap
            free = [i for i, x in enumerate(w) if x > -cap + 1.0e-13]
            if not free:
                break
            delta = residual / float(len(free))
            for i in free:
                w[i] = max(-cap, w[i] - delta)
        else:
            free = [i for i, x in enumerate(w) if x < cap - 1.0e-13]
            if not free:
                break
            delta = (-residual) / float(len(free))
            for i in free:
                w[i] = min(cap, w[i] + delta)

    # Final gross-budget shrink (uniform scaling preserves sum(w) == 0 AND |w_i| <= cap!)
    l1_final = math.fsum(abs(x) for x in w)
    if l1_final > gross_budget and l1_final > _EPS:
        shrink = gross_budget / l1_final
        w = [x * shrink for x in w]

    # Clean floating noise to guarantee exact zero-sum
    if w:
        net = math.fsum(w)
        if abs(net) > 1.0e-15:
            # Adjust largest-magnitude opposite element within cap
            adj_idx = max(range(len(w)), key=lambda i: abs(w[i]))
            cand = w[adj_idx] - net
            if abs(cand) <= cap + 1.0e-12:
                w[adj_idx] = cand

    return {n: (0.0 if abs(x) < 1.0e-15 else x) for n, x in zip(names, w)}


def _bar_is_valid_causal(bar: OnChainVrpDailyBar, cfg: OnChainVrpEventsConfig) -> Tuple[bool, Optional[str]]:
    """Fail-closed validation of bar telemetry before updating rolling state or emitting signals."""
    if bar.data_stale_or_corrupt:
        return False, "DATA_FLAGGED_STALE_OR_CORRUPT"
    age_h = (bar.arrival_ts_ms - bar.event_ts_ms) / 3_600_000.0
    if age_h > cfg.max_data_age_hours:
        return False, "DATA_AGE_EXCEEDED"
    for nm, val in (
        ("btc_close", bar.btc_close),
        ("eth_close", bar.eth_close),
        ("btc_bvol_iv", bar.btc_bvol_iv),
        ("eth_bvol_iv", bar.eth_bvol_iv),
    ):
        if not _is_finite_number(val) or float(val) <= 0.0:
            return False, f"INVALID_{nm.upper()}"
    for nm, val in (
        ("btc_funding_daily", bar.btc_funding_daily),
        ("eth_funding_daily", bar.eth_funding_daily),
        ("fear_greed", bar.fear_greed),
        ("btc_hashrate", bar.btc_hashrate),
        ("hack_usd_today", bar.hack_usd_today),
        ("atomic_arb_edge_bp", bar.atomic_arb_edge_bp),
    ):
        if not _is_finite_number(val):
            return False, f"NON_FINITE_{nm.upper()}"
    # Optional sleeve-specific telemetry: None is valid (sleeve fails closed to 0.0),
    # while non-None NaN/Inf/bool fails closed on the bar.
    for nm, val in (
        ("stablecoin_supply_usd", bar.stablecoin_supply_usd),
        ("lst_peg_discount_bp", bar.lst_peg_discount_bp),
        ("lst_staking_apr", bar.lst_staking_apr),
        ("lst_unstake_days", bar.lst_unstake_days),
        ("gas_cost_usd", bar.gas_cost_usd),
        ("bridge_latency_hours", bar.bridge_latency_hours),
        ("onchain_pool_depth_usd", bar.onchain_pool_depth_usd),
    ):
        if val is not None and not _is_finite_number(val):
            return False, f"NON_FINITE_{nm.upper()}"
    return True, None


# ---------------------------------------------------------------------------
# 4. Strictly Causal 4-Sleeve Signal & Portfolio Simulator
# ---------------------------------------------------------------------------
def _apply_deadband_preserving_reductions(
    prev_w: float, target_w: float, deadband: float
) -> float:
    """Apply rebalance deadband ONLY on risk increases/rotations; NEVER block risk reductions."""
    if abs(target_w) < abs(prev_w) or (prev_w != 0.0 and target_w == 0.0):
        # Risk reduction / flatten is NEVER blocked (GROUND_TRUTH.md §4)
        return target_w
    if prev_w * target_w < 0.0:
        # Sign flip is allowed immediately
        return target_w
    if abs(target_w - prev_w) < deadband:
        return prev_w
    return target_w


def simulate_onchain_vrp_events_engine(
    panel: OnChainVrpEventsPanel,
    config: Optional[Union[OnChainVrpEventsConfig, Mapping[str, Any]]] = None,
    *,
    cost_mult: float = 1.0,
    starting_capital_usd: float = 1_000_000.0,
    aum_usd: Optional[float] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Run strictly causal 4-sleeve Wave 17 Engine #7 simulation with exact Decimal NAV accounting.

    Returns exact ``decimal.Decimal`` (``ROUND_HALF_UP``) NAV accounting (``$0.00``
    conservation residual), daily return streams (``daily_dates``, ``daily_net_returns``,
    ``daily_gross_returns``), per-sleeve attribution, ``wing_cap_activations``,
    Meucci ENB, tail/DSR metrics, and deterministic ``prefix_sha256_16``.
    """
    assert_paper_shadow_only(live=live)
    cfg = _resolve_config(config)
    c_mult = _require_non_negative(cost_mult, "cost_mult")
    cap0_f = _require_positive(starting_capital_usd, "starting_capital_usd")
    active_aum_f = cap0_f if aum_usd is None else _require_positive(aum_usd, "aum_usd")

    bars = panel.bars
    n_bars = len(bars)
    defi_univ = panel.defi_universe

    # Capacity deployment factor for Sleeve 4 (strict hard AUM cap!)
    onchain_cap_scale = min(1.0, cfg.onchain_hard_capacity_usd / max(active_aum_f, 1.0))

    # Strictly causal rolling history buffers (appended ONLY at index t after validating bar t)
    btc_log_rets: List[float] = []
    eth_log_rets: List[float] = []
    btc_iv_hist: List[float] = []
    eth_iv_hist: List[float] = []
    stable_hist: List[Optional[float]] = []
    defi_px_hist: Dict[str, List[Optional[float]]] = {sym: [] for sym in defi_univ}
    defi_tvl_hist: Dict[str, List[Optional[float]]] = {sym: [] for sym in defi_univ}
    cot_comp_hist: List[float] = []
    hashrate_hist: List[float] = []
    prev_btc_px: Optional[float] = None
    prev_eth_px: Optional[float] = None
    prev_defi_px: Dict[str, Optional[float]] = {sym: None for sym in defi_univ}

    # Causal state trackers
    defi_smoothed_scores: Dict[str, float] = {sym: 0.0 for sym in defi_univ}
    in_miner_capitulation: bool = False
    hash_recovery_days_left: int = 0
    hack_contagion_level: float = 0.0
    hack_days_left: int = 0
    hack_target_symbols: Tuple[str, ...] = ()

    # Held positions entering day t (decided at bar t-1 close; shift(1) rule!)
    held_vrp: Dict[str, float] = {"BTC": 0.0, "ETH": 0.0}
    vrp_tranches: Dict[str, List[VrpVintageTranche]] = {"BTC": [], "ETH": []}
    held_defi: Dict[str, float] = {sym: 0.0 for sym in defi_univ}
    held_events: Dict[str, float] = {"BTC": 0.0, "ETH": 0.0, "DEFI_HEDGE": 0.0}
    held_onchain_lst: float = 0.0
    held_onchain_atomic: float = 0.0
    held_lst_prev_disc_bp: Optional[float] = None

    # Exact Decimal NAV & Sleeve Attribution Accumulators
    nav_0_dec: Decimal = _dec_cents(cap0_f, "starting_capital_usd")
    nav_dec: Decimal = nav_0_dec
    nav_series_usd: List[float] = []

    daily_dates: List[str] = []
    daily_net_returns: List[float] = []
    daily_gross_returns: List[float] = []
    daily_btc_returns: List[float] = []

    sleeve_daily_net_ret: Dict[str, List[float]] = {s: [] for s in SLEEVE_ORDER}
    sleeve_daily_gross_ret: Dict[str, List[float]] = {s: [] for s in SLEEVE_ORDER}
    sleeve_gross_usd: Dict[str, Decimal] = {s: _DEC_ZERO.quantize(_DEC_CENT) for s in SLEEVE_ORDER}
    sleeve_funding_usd: Dict[str, Decimal] = {s: _DEC_ZERO.quantize(_DEC_CENT) for s in SLEEVE_ORDER}
    sleeve_cost_usd: Dict[str, Decimal] = {s: _DEC_ZERO.quantize(_DEC_CENT) for s in SLEEVE_ORDER}
    sleeve_net_usd: Dict[str, Decimal] = {s: _DEC_ZERO.quantize(_DEC_CENT) for s in SLEEVE_ORDER}
    sleeve_turnover_sum: Dict[str, float] = {s: 0.0 for s in SLEEVE_ORDER}
    sleeve_active_days: Dict[str, int] = {s: 0 for s in SLEEVE_ORDER}

    # Detailed cost breakdown in exact Decimal cents
    cost_vrp_fee_usd = _DEC_ZERO.quantize(_DEC_CENT)
    cost_vrp_slip_usd = _DEC_ZERO.quantize(_DEC_CENT)
    cost_vrp_wing_prem_usd = _DEC_ZERO.quantize(_DEC_CENT)
    cost_defi_exec_usd = _DEC_ZERO.quantize(_DEC_CENT)
    cost_events_exec_usd = _DEC_ZERO.quantize(_DEC_CENT)
    cost_onchain_gas_bridge_usd = _DEC_ZERO.quantize(_DEC_CENT)

    # Telemetry & Audit Counters
    wing_cap_activations: int = 0
    vrp_pause_days_ratio: int = 0
    vrp_pause_days_bvol_p90: int = 0
    fomc_pre_drift_days: int = 0
    fomc_post_crush_days: int = 0
    fg_extreme_days: int = 0
    hashrate_recovery_days: int = 0
    hack_hedge_days: int = 0
    lst_veto_days: int = 0
    fail_closed_bars: int = 0
    guard_events: List[Dict[str, Any]] = []
    decision_audit_rows: List[Dict[str, Any]] = []
    max_defi_net_imbalance: float = 0.0
    total_trades: int = 0

    for t in range(n_bars):
        bar = bars[t]
        daily_dates.append(bar.date_utc)
        bar_ok, fail_reason = _bar_is_valid_causal(bar, cfg)

        # ---- 4A. Realize day-t PnL on positions held from bar t-1 close ----
        nav_start_f = float(nav_dec)
        btc_ret = 0.0
        eth_ret = 0.0
        btc_log_r = 0.0
        eth_log_r = 0.0
        if bar_ok and prev_btc_px is not None and prev_btc_px > 0.0:
            btc_ret = (bar.btc_close / prev_btc_px) - 1.0
            btc_log_r = math.log(bar.btc_close / prev_btc_px)
        if bar_ok and prev_eth_px is not None and prev_eth_px > 0.0:
            eth_ret = (bar.eth_close / prev_eth_px) - 1.0
            eth_log_r = math.log(bar.eth_close / prev_eth_px)
        daily_btc_returns.append(_clean_float(btc_ret, 8))

        # Per-sleeve raw float PnL fractions for day t before exact Decimal cent quantization
        s_gross_f: Dict[str, float] = {s: 0.0 for s in SLEEVE_ORDER}
        s_fund_f: Dict[str, float] = {s: 0.0 for s in SLEEVE_ORDER}
        s_cost_f: Dict[str, float] = {s: 0.0 for s in SLEEVE_ORDER}
        bar_vrp_wing_prem_f = 0.0
        bar_vrp_fee_f = 0.0
        bar_vrp_slip_f = 0.0

        # (1) Realize Sleeve 1: Stateful Vintage Black-76 Iron Butterfly Ladder
        #     Each live tranche carries immutable creation-day strikes (K_atm, K_put, K_call)
        #     and exact remaining maturity (expiry_idx - t)/365, settling at exact intrinsic on expiry.
        if t > 0 and bar_ok:
            for sym, spot_now, log_r, bar_iv_now in (
                ("BTC", float(bar.btc_close), btc_log_r, float(bar.btc_bvol_iv)),
                ("ETH", float(bar.eth_close), eth_log_r, float(bar.eth_bvol_iv)),
            ):
                live_list = vrp_tranches[sym]
                if not live_list:
                    continue
                iv_mark = max(bar_iv_now, 0.10)
                sym_breached = False
                surviving: List[VrpVintageTranche] = []
                for tr in live_list:
                    mtm = mark_vrp_vintage_tranche(
                        tr,
                        bar_idx=t,
                        spot_now=spot_now,
                        iv_now=iv_mark,
                        wing_skew_mult=cfg.vrp_wing_skew_mult,
                    )
                    if mtm["wing_strike_breached"]:
                        sym_breached = True

                    # Exact Black-76 MTM decomposition across immutable tranche strikes:
                    #   gross = straddle_pnl + wing_mtm_payoff
                    #   wing_cost = wing_theta_cost  (entry wing spread charged when slice opens)
                    s_gross_f[SLEEVE_VRP] += mtm["straddle_pnl"] + mtm["wing_mtm_payoff"]
                    bar_vrp_wing_prem_f += mtm["wing_theta_cost"]

                    # Daily dynamic delta-hedge rebalance slippage proportional to realized move
                    dh_slip = tr.weight * abs(log_r) * (cfg.vrp_delta_hedge_slip_bp / BP_PER_UNIT) * c_mult
                    bar_vrp_slip_f += dh_slip

                    if not mtm["matured"]:
                        surviving.append(tr)
                if sym_breached:
                    wing_cap_activations += 1
                vrp_tranches[sym] = surviving

            s_cost_f[SLEEVE_VRP] += bar_vrp_wing_prem_f + bar_vrp_fee_f + bar_vrp_slip_f

        # (2) Realize Sleeve 2: DeFi TVL / Stablecoin Flow (dollar-neutral)
        defi_basket_ret = 0.0
        defi_ret_count = 0
        if t > 0 and bar_ok:
            for sym in defi_univ:
                px_now = bar.defi_prices.get(sym)
                px_old = prev_defi_px.get(sym)
                if (
                    px_now is not None
                    and px_old is not None
                    and _is_finite_number(px_now)
                    and _is_finite_number(px_old)
                    and float(px_now) > 0.0
                    and float(px_old) > 0.0
                ):
                    r_sym = _clamp((float(px_now) / float(px_old)) - 1.0, -0.80, 1.50)
                    defi_basket_ret += r_sym
                    defi_ret_count += 1
                    w_d = held_defi[sym]
                    if abs(w_d) > _EPS:
                        s_gross_f[SLEEVE_DEFI_FLOW] += w_d * r_sym
                        f_sym = bar.defi_funding_daily.get(sym, 0.0)
                        if _is_finite_number(f_sym):
                            # Positive funding: longs pay shorts
                            s_fund_f[SLEEVE_DEFI_FLOW] += -w_d * float(f_sym)
            if defi_ret_count > 0:
                defi_basket_ret /= float(defi_ret_count)

        # (3) Realize Sleeve 3: Macro-Crypto Event Calendar
        if t > 0 and bar_ok:
            w_ev_btc = held_events["BTC"]
            w_ev_eth = held_events["ETH"]
            w_ev_defi = held_events["DEFI_HEDGE"]
            s_gross_f[SLEEVE_MACRO_EVENTS] += w_ev_btc * btc_ret + w_ev_eth * eth_ret + w_ev_defi * defi_basket_ret
            s_fund_f[SLEEVE_MACRO_EVENTS] += (
                -w_ev_btc * float(bar.btc_funding_daily)
                - w_ev_eth * float(bar.eth_funding_daily)
            )

        # (4) Realize Sleeve 4: Capacity-Capped On-Chain LST Peg/Yield & Atomic Arb
        if t > 0 and bar_ok:
            if held_onchain_lst > _EPS:
                # Short ETH perp hedge receives +eth_funding_daily when positive
                perp_fund_carry = float(bar.eth_funding_daily)
                s_fund_f[SLEEVE_ONCHAIN_ARB] += held_onchain_lst * perp_fund_carry
                if (
                    bar.lst_quote_observed
                    and _is_finite_number(bar.lst_peg_discount_bp)
                    and _is_finite_number(bar.lst_staking_apr)
                    and _is_finite_number(bar.lst_unstake_days)
                ):
                    # Staking carry + full peg mean-reversion MTM
                    staking_daily = float(bar.lst_staking_apr) / DAYS_PER_YEAR  # type: ignore[arg-type]
                    # Full mark-to-market LST peg change (discount widening is a genuine MTM loss!)
                    prev_disc = (
                        held_lst_prev_disc_bp
                        if held_lst_prev_disc_bp is not None
                        else float(bar.lst_peg_discount_bp)  # type: ignore[arg-type]
                    )
                    disc_change_bp = prev_disc - float(bar.lst_peg_discount_bp)  # type: ignore[arg-type]
                    peg_mtm = _clamp(disc_change_bp / BP_PER_UNIT, -0.08, 0.08)
                    # Lockup / unstaking queue capital financing drag
                    u_days = float(bar.lst_unstake_days)  # type: ignore[arg-type]
                    queue_drag = (
                        cfg.lst_cost_of_capital_apr
                        * min(u_days, cfg.lst_max_unstake_days)
                        / (DAYS_PER_YEAR * max(u_days, 1.0))
                    ) * 0.30
                    s_gross_f[SLEEVE_ONCHAIN_ARB] += held_onchain_lst * (staking_daily + peg_mtm)
                    s_cost_f[SLEEVE_ONCHAIN_ARB] += held_onchain_lst * queue_drag * c_mult

            if (
                held_onchain_atomic > _EPS
                and _is_finite_number(bar.onchain_pool_depth_usd)
                and float(bar.onchain_pool_depth_usd) > 0.0  # type: ignore[arg-type]
                and _is_finite_number(bar.gas_cost_usd)
                and _is_finite_number(bar.bridge_latency_hours)
            ):
                # Realize daily cross-domain atomic arb capture net of explicit gas, bridge latency & impact
                edge_bp = max(0.0, float(bar.atomic_arb_edge_bp))
                notional_active = held_onchain_atomic * active_aum_f
                depth_usd = max(float(bar.onchain_pool_depth_usd), 10_000.0)  # type: ignore[arg-type]
                n_chunks = max(1.0, notional_active / cfg.atomic_trade_chunk_usd)
                gas_bp = ((n_chunks * float(bar.gas_cost_usd)) / max(notional_active, 1.0)) * BP_PER_UNIT  # type: ignore[arg-type]
                bridge_h = float(bar.bridge_latency_hours)  # type: ignore[arg-type]
                bridge_bp = (bridge_h / 24.0) * cfg.atomic_bridge_risk_bp_per_day
                impact_bp = cfg.atomic_impact_bp * math.sqrt(min(notional_active / depth_usd, 4.0))
                # Bridge inventory basis/adverse-selection exposure during cross-domain settlement
                bridge_inv_pnl = -0.055 * abs(eth_ret) * (bridge_h / 0.5) * 0.25 + (
                    0.025 * eth_ret * (bridge_h / 1.0)
                )
                # Realized capture rate (conservative 55% hit-rate against competing MEV searchers)
                gross_capture = held_onchain_atomic * (0.55 * (edge_bp / BP_PER_UNIT) + bridge_inv_pnl)
                exec_friction = held_onchain_atomic * ((gas_bp + bridge_bp + impact_bp) / BP_PER_UNIT) * c_mult
                s_gross_f[SLEEVE_ONCHAIN_ARB] += gross_capture
                s_cost_f[SLEEVE_ONCHAIN_ARB] += exec_friction

        # ---- 4B. Update Strictly Causal Rolling History with Bar t Close ----
        if bar_ok:
            if prev_btc_px is not None and prev_btc_px > 0.0:
                btc_log_rets.append(btc_log_r)
            if prev_eth_px is not None and prev_eth_px > 0.0:
                eth_log_rets.append(eth_log_r)
            btc_iv_hist.append(float(bar.btc_bvol_iv))
            eth_iv_hist.append(float(bar.eth_bvol_iv))
            st_clean = (
                float(bar.stablecoin_supply_usd)
                if (_is_finite_number(bar.stablecoin_supply_usd) and float(bar.stablecoin_supply_usd) > 0.0)  # type: ignore[arg-type]
                else None
            )
            stable_hist.append(st_clean)
            hashrate_hist.append(float(bar.btc_hashrate))

            for sym in defi_univ:
                px_v = bar.defi_prices.get(sym)
                tvl_v = bar.defi_tvl_usd.get(sym)
                px_clean = float(px_v) if (_is_finite_number(px_v) and float(px_v) > 0.0) else None
                tvl_clean = float(tvl_v) if (_is_finite_number(tvl_v) and float(tvl_v) > 0.0) else None
                defi_px_hist[sym].append(px_clean)
                defi_tvl_hist[sym].append(tvl_clean)
                if px_clean is not None:
                    prev_defi_px[sym] = px_clean

            # Compute arrived COT risk-minus-haven composite
            risk_vals = [
                float(bar.cot_positioning[c])
                for c in COT_RISK_ON_COLUMNS
                if c in bar.cot_positioning and _is_finite_number(bar.cot_positioning[c])
            ]
            haven_vals = [
                float(bar.cot_positioning[c])
                for c in COT_SAFE_HAVEN_COLUMNS
                if c in bar.cot_positioning and _is_finite_number(bar.cot_positioning[c])
            ]
            if risk_vals or haven_vals:
                r_mean = (math.fsum(risk_vals) / len(risk_vals)) if risk_vals else 0.0
                h_mean = (math.fsum(haven_vals) / len(haven_vals)) if haven_vals else 0.0
                cot_comp_hist.append(r_mean - 0.5 * h_mean)

            prev_btc_px = float(bar.btc_close)
            prev_eth_px = float(bar.eth_close)
        else:
            fail_closed_bars += 1
            guard_events.append({"date_utc": bar.date_utc, "event": "FAIL_CLOSED_BAR", "reason": fail_reason})

        # ---- 4C. Compute Strictly Causal Target Weights at Bar t Close (for Bar t+1) ----
        target_vrp: Dict[str, float] = {"BTC": 0.0, "ETH": 0.0}
        target_defi: Dict[str, float] = {sym: 0.0 for sym in defi_univ}
        target_events: Dict[str, float] = {"BTC": 0.0, "ETH": 0.0, "DEFI_HEDGE": 0.0}
        target_onchain_lst: float = 0.0
        target_onchain_atomic: float = 0.0

        if bar_ok:
            # --- Sleeve 1: BVOL VRP w/ Mandatory Pause Gates ---
            for sym, rets_hist, iv_hist, cur_iv in (
                ("BTC", btc_log_rets, btc_iv_hist, float(bar.btc_bvol_iv)),
                ("ETH", eth_log_rets, eth_iv_hist, float(bar.eth_bvol_iv)),
            ):
                if len(rets_hist) >= cfg.vrp_rv_window and len(iv_hist) >= cfg.vrp_bvol_min_obs:
                    rv_slice = rets_hist[-cfg.vrp_rv_window :]
                    rv_ann = math.sqrt(DAYS_PER_YEAR * (math.fsum(r * r for r in rv_slice) / float(len(rv_slice))))
                    iv_rv_ratio = cur_iv / max(rv_ann, 1.0e-6)
                    pct_slice = iv_hist[-cfg.vrp_bvol_pct_window :]
                    bvol_p90 = _causal_percentile(pct_slice, cfg.vrp_pause_bvol_percentile)

                    if cur_iv > bvol_p90:
                        vrp_pause_days_bvol_p90 += 1
                        target_vrp[sym] = 0.0
                    elif iv_rv_ratio < cfg.vrp_min_iv_rv_ratio:
                        vrp_pause_days_ratio += 1
                        target_vrp[sym] = 0.0
                    else:
                        edge_sig = _clamp((iv_rv_ratio - cfg.vrp_min_iv_rv_ratio) / 0.35, 0.15, 1.0)
                        vol_scale = _clamp(cfg.vrp_target_vol_ann / max(cur_iv, 0.25), 0.35, 1.15)
                        raw_w = 0.5 * cfg.vrp_sleeve_budget * edge_sig * vol_scale
                        target_vrp[sym] = min(raw_w, cfg.max_single_vrp_asset_weight)

            vrp_gross = target_vrp["BTC"] + target_vrp["ETH"]
            if vrp_gross > cfg.vrp_sleeve_budget and vrp_gross > _EPS:
                sc = cfg.vrp_sleeve_budget / vrp_gross
                target_vrp["BTC"] *= sc
                target_vrp["ETH"] *= sc

            # --- Sleeve 2: Global Stablecoin Flow + Dollar-Neutral DeFi TVL/Price Divergence ---
            # Fail closed (0.0 weight) whenever stablecoin supply is absent/stale (None).
            stable_fresh = False
            flow_scale = 0.0
            if len(stable_hist) > cfg.stable_long_window:
                s_now = stable_hist[-1]
                s_14 = stable_hist[-1 - cfg.stable_short_window]
                s_30 = stable_hist[-1 - cfg.stable_long_window]
                if (
                    s_now is not None
                    and s_14 is not None
                    and s_30 is not None
                    and s_now > 0.0
                    and s_14 > 0.0
                    and s_30 > 0.0
                ):
                    stable_fresh = True
                    imp_now = 0.60 * math.log(s_now / s_14) + 0.40 * math.log(s_now / s_30)
                    # Build causal history of stablecoin impulses over trailing window
                    imp_window: List[float] = []
                    start_k = max(cfg.stable_long_window, len(stable_hist) - cfg.stable_z_window)
                    for k in range(start_k, len(stable_hist)):
                        sk = stable_hist[k]
                        sk14 = stable_hist[k - cfg.stable_short_window]
                        sk30 = stable_hist[k - cfg.stable_long_window]
                        if (
                            sk is not None
                            and sk14 is not None
                            and sk30 is not None
                            and sk > 0.0
                            and sk14 > 0.0
                            and sk30 > 0.0
                        ):
                            imp_window.append(0.60 * math.log(sk / sk14) + 0.40 * math.log(sk / sk30))
                    z_st = _causal_zscore(imp_window, imp_now, min_obs=15)
                    # Expanding stablecoin supply increases DeFi fundamental convergence conviction
                    flow_scale = _clamp(0.85 + 0.18 * math.tanh(z_st), 0.40, 1.15)

            raw_defi_div: Dict[str, float] = {}
            if stable_fresh:
                for sym in defi_univ:
                    px_h = defi_px_hist[sym]
                    tvl_h = defi_tvl_hist[sym]
                    if len(px_h) > cfg.defi_long_window and len(tvl_h) > cfg.defi_long_window:
                        p0 = px_h[-1]
                        p14 = px_h[-1 - cfg.defi_short_window]
                        p30 = px_h[-1 - cfg.defi_long_window]
                        v0 = tvl_h[-1]
                        v14 = tvl_h[-1 - cfg.defi_short_window]
                        v30 = tvl_h[-1 - cfg.defi_long_window]
                        if all(x is not None and x > 0.0 for x in (p0, p14, p30, v0, v14, v30)):
                            tvl_g14 = _clamp(math.log(v0 / v14), -1.2, 1.2)
                            px_g14 = _clamp(math.log(p0 / p14), -1.2, 1.2)
                            tvl_g30 = _clamp(math.log(v0 / v30), -1.5, 1.5)
                            px_g30 = _clamp(math.log(p0 / p30), -1.5, 1.5)
                            # Fundamental value divergence: log((TVL_t/TVL_{t-L}) / (P_t/P_{t-L}))
                            div_score = 0.55 * (tvl_g14 - px_g14) + 0.45 * (tvl_g30 - px_g30)
                            prev_sm = defi_smoothed_scores[sym]
                            sm = cfg.defi_ema_alpha * div_score + (1.0 - cfg.defi_ema_alpha) * prev_sm
                            defi_smoothed_scores[sym] = sm
                            raw_defi_div[sym] = sm

            if stable_fresh and len(raw_defi_div) >= cfg.defi_min_active_protocols:
                d_vals = list(raw_defi_div.values())
                d_mean = math.fsum(d_vals) / len(d_vals)
                d_var = math.fsum((x - d_mean) ** 2 for x in d_vals) / max(1, len(d_vals) - 1)
                d_std = math.sqrt(max(d_var, 0.0))
                if d_std > 1.0e-8:
                    z_map = {s: _clamp((v - d_mean) / d_std, -2.5, 2.5) for s, v in raw_defi_div.items()}
                    proj = project_dollar_neutral_box(
                        z_map,
                        gross_budget=cfg.defi_sleeve_budget * min(1.0, flow_scale),
                        max_coin_weight=cfg.max_single_defi_coin_weight,
                    )
                    for sym in defi_univ:
                        target_defi[sym] = proj.get(sym, 0.0)

            # --- Sleeve 3: Macro-Crypto Event Calendar (5 Orthogonal Event Feeds) ---
            ev_btc_score = 0.0
            ev_eth_score = 0.0
            ev_defi_hedge = 0.0

            # 3.1 CFTC COT Extreme Positioning (causal rolling z-score)
            if len(cot_comp_hist) >= 20:
                cot_slice = cot_comp_hist[-cfg.cot_z_window :]
                cot_z = _causal_zscore(cot_slice, cot_comp_hist[-1], min_obs=20)
                if cot_z > cfg.cot_extreme_z:
                    cot_sig = -0.30 * _clamp((cot_z - cfg.cot_extreme_z) / 1.5, 0.0, 1.0)
                    ev_btc_score += cot_sig
                    ev_eth_score += cot_sig
                elif cot_z < -cfg.cot_extreme_z:
                    cot_sig = 0.30 * _clamp((-cot_z - cfg.cot_extreme_z) / 1.5, 0.0, 1.0)
                    ev_btc_score += cot_sig
                    ev_eth_score += cot_sig

            # 3.2 FOMC Pre-Announcement Drift & Post-Decision Vol-Crush
            if bar.days_to_next_fomc == 1:
                fomc_pre_drift_days += 1
                ev_btc_score += 0.38
                ev_eth_score += 0.32
            elif bar.days_since_last_fomc in (0, 1):
                fomc_post_crush_days += 1
                ev_btc_score += 0.22
                ev_eth_score += 0.20

            # 3.3 Fear & Greed Contrarian Extremes (< 20 capitulation / > 82 euphoria)
            fg = float(bar.fear_greed)
            if fg < cfg.fg_capitulation_level:
                fg_extreme_days += 1
                fg_sig = 0.45 * _clamp((cfg.fg_capitulation_level - fg) / cfg.fg_capitulation_level, 0.15, 1.0)
                ev_btc_score += fg_sig
                ev_eth_score += 0.80 * fg_sig
            elif fg > cfg.fg_euphoria_level:
                fg_extreme_days += 1
                fg_sig = -0.40 * _clamp((fg - cfg.fg_euphoria_level) / (100.0 - cfg.fg_euphoria_level), 0.15, 1.0)
                ev_btc_score += fg_sig
                ev_eth_score += fg_sig

            # 3.4 BTC Miner Hashrate Capitulation Ribbon (30d / 60d SMA)
            if len(hashrate_hist) >= cfg.hashrate_slow_window:
                h30 = math.fsum(hashrate_hist[-cfg.hashrate_fast_window :]) / float(cfg.hashrate_fast_window)
                h60 = math.fsum(hashrate_hist[-cfg.hashrate_slow_window :]) / float(cfg.hashrate_slow_window)
                if h60 > 0.0:
                    # Require genuine >= 3% miner capitulation dip before arming recovery ribbon
                    if h30 < 0.97 * h60:
                        in_miner_capitulation = True
                        if h30 < 0.94 * h60:
                            ev_btc_score -= 0.18
                    elif in_miner_capitulation and h30 >= h60:
                        in_miner_capitulation = False
                        hash_recovery_days_left = cfg.hashrate_recovery_hold_days
                if hash_recovery_days_left > 0:
                    hashrate_recovery_days += 1
                    ev_btc_score += 0.35
                    hash_recovery_days_left -= 1

            # 3.5 Post-Hack Contagion Hedge (material hacks >= $10M)
            if float(bar.hack_usd_today) >= cfg.hack_material_usd:
                severity = _clamp(math.log10(max(float(bar.hack_usd_today), 1.0) / 1_000_000.0) / 2.2, 0.35, 1.0)
                hack_contagion_level = max(hack_contagion_level, severity)
                hack_days_left = cfg.hack_hedge_decay_days
                hack_target_symbols = bar.hack_symbols_today
            if hack_days_left > 0:
                hack_hedge_days += 1
                decay = float(hack_days_left) / float(cfg.hack_hedge_decay_days)
                hedge_mag = 0.45 * hack_contagion_level * decay
                ev_defi_hedge -= hedge_mag
                # Partial BTC flight-to-quality pair against DeFi hack contagion
                ev_btc_score += 0.20 * hedge_mag
                hack_days_left -= 1
                if hack_days_left == 0:
                    hack_contagion_level = 0.0
                    hack_target_symbols = ()

            # Scale and cap Sleeve 3 weights
            w_b = _clamp(ev_btc_score * cfg.events_sleeve_budget * 0.65, -cfg.max_single_event_asset_weight, cfg.max_single_event_asset_weight)
            w_e = _clamp(ev_eth_score * cfg.events_sleeve_budget * 0.55, -cfg.max_single_event_asset_weight, cfg.max_single_event_asset_weight)
            w_dh = _clamp(ev_defi_hedge * cfg.events_sleeve_budget * 0.65, -cfg.max_single_event_asset_weight, cfg.max_single_event_asset_weight)
            ev_gross = abs(w_b) + abs(w_e) + abs(w_dh)
            if ev_gross > cfg.events_sleeve_budget and ev_gross > _EPS:
                sc = cfg.events_sleeve_budget / ev_gross
                w_b *= sc
                w_e *= sc
                w_dh *= sc
            target_events["BTC"] = w_b
            target_events["ETH"] = w_e
            target_events["DEFI_HEDGE"] = w_dh

            # --- Sleeve 4: Capacity-Capped On-Chain LST Peg/Yield + Cross-Domain Atomic Arb ---
            # Fail closed to 0.0 weight whenever real observed LST quotes are absent!
            lst_quotes_ready = (
                bar.lst_quote_observed
                and _is_finite_number(bar.lst_peg_discount_bp)
                and _is_finite_number(bar.lst_staking_apr)
                and _is_finite_number(bar.lst_unstake_days)
                and _is_finite_number(bar.onchain_pool_depth_usd)
                and float(bar.onchain_pool_depth_usd) > 0.0  # type: ignore[arg-type]
            )
            if not lst_quotes_ready:
                target_onchain_lst = 0.0
            else:
                lst_disc_bp = float(bar.lst_peg_discount_bp)  # type: ignore[arg-type]
                lst_days = float(bar.lst_unstake_days)  # type: ignore[arg-type]
                lst_veto = (lst_disc_bp > cfg.lst_max_depeg_veto_bp) or (lst_days > cfg.lst_max_unstake_days) or (lst_days <= 0.0)
                if lst_veto:
                    lst_veto_days += 1
                    target_onchain_lst = 0.0
                else:
                    disc_dec = max(0.0, lst_disc_bp) / BP_PER_UNIT
                    entry_cost_dec = (cfg.lst_dex_swap_fee_bp + cfg.hl_perp_taker_bp + cfg.hl_slip_top10_bp) / BP_PER_UNIT * c_mult
                    t_unstake = max(lst_days, 1.0) / DAYS_PER_YEAR
                    f_eth_ann = float(bar.eth_funding_daily) * DAYS_PER_YEAR
                    # Conservative annualized net ROE (divided by 1.20 collateral lockup)
                    net_lst_roe = (
                        (max(0.0, disc_dec - entry_cost_dec) / t_unstake)
                        + float(bar.lst_staking_apr)  # type: ignore[arg-type]
                        + f_eth_ann
                        - cfg.lst_cost_of_capital_apr * 0.25
                    ) / 1.20
                    if net_lst_roe >= cfg.lst_min_net_roe_apr:
                        conv = _clamp((net_lst_roe - cfg.lst_min_net_roe_apr) / 0.08, 0.25, 1.0)
                        target_onchain_lst = 0.55 * cfg.onchain_arb_sleeve_budget * conv * onchain_cap_scale

            # Leg 4B: Cross-domain atomic arb gated strictly net of gas + bridge latency + depth impact
            raw_edge_bp = max(0.0, float(bar.atomic_arb_edge_bp))
            cand_notional = 0.45 * cfg.onchain_arb_sleeve_budget * onchain_cap_scale * active_aum_f
            atomic_telemetry_ready = (
                cand_notional > 100.0
                and raw_edge_bp > 0.0
                and _is_finite_number(bar.onchain_pool_depth_usd)
                and float(bar.onchain_pool_depth_usd) > 0.0  # type: ignore[arg-type]
                and _is_finite_number(bar.gas_cost_usd)
                and float(bar.gas_cost_usd) >= 0.0  # type: ignore[arg-type]
                and _is_finite_number(bar.bridge_latency_hours)
                and float(bar.bridge_latency_hours) >= 0.0  # type: ignore[arg-type]
            )
            if atomic_telemetry_ready:
                depth_usd = max(float(bar.onchain_pool_depth_usd), 10_000.0)  # type: ignore[arg-type]
                n_chunks = max(1.0, cand_notional / cfg.atomic_trade_chunk_usd)
                est_gas_bp = ((n_chunks * float(bar.gas_cost_usd)) / cand_notional) * BP_PER_UNIT  # type: ignore[arg-type]
                est_bridge_bp = (float(bar.bridge_latency_hours) / 24.0) * cfg.atomic_bridge_risk_bp_per_day  # type: ignore[arg-type]
                est_impact_bp = cfg.atomic_impact_bp * math.sqrt(min(cand_notional / depth_usd, 4.0))
                net_edge_bp = raw_edge_bp - (est_gas_bp + est_bridge_bp + est_impact_bp) * c_mult
                if net_edge_bp >= cfg.atomic_min_net_edge_bp:
                    conv_a = _clamp(net_edge_bp / 15.0, 0.25, 1.0)
                    target_onchain_atomic = 0.45 * cfg.onchain_arb_sleeve_budget * conv_a * onchain_cap_scale

        # ---- 4D. Apply Rebalance Deadband (Never Blocking Reductions!) & Charge Turnover Costs ----
        # Sleeve 1 Vintage Ladder Lifecycle:
        #   - Surviving tranches KEEP their frozen original strikes & expiry.
        #   - Risk reductions / pause-gate flattens scale down or close surviving tranches immediately.
        #   - Increases / daily rolls open at most ONE new `1 / vrp_roll_days` vintage tranche at actual
        #     (S_t, iv_t), charging Deribit fee, vega slippage, and wing spread on the opened/closed slice.
        vrp_turn = 0.0
        new_vrp: Dict[str, float] = {}
        for sym, spot_now, bar_iv_now in (
            ("BTC", float(bar.btc_close) if bar_ok else 0.0, float(bar.btc_bvol_iv) if bar_ok else 0.0),
            ("ETH", float(bar.eth_close) if bar_ok else 0.0, float(bar.eth_bvol_iv) if bar_ok else 0.0),
        ):
            desired_w = _apply_deadband_preserving_reductions(held_vrp[sym], target_vrp[sym], cfg.rebalance_deadband)
            if not bar_ok:
                desired_w = 0.0
            surviving_w = math.fsum(tr.weight for tr in vrp_tranches[sym])
            if desired_w < surviving_w - 1.0e-12:
                closed_w = surviving_w - desired_w
                if desired_w <= 1.0e-12:
                    vrp_tranches[sym] = []
                else:
                    scale_down = desired_w / surviving_w
                    for tr in vrp_tranches[sym]:
                        tr.weight *= scale_down
                vrp_turn += closed_w
                total_trades += 1
                fee_tr = closed_w * (cfg.vrp_deribit_fee_bp / BP_PER_UNIT) * c_mult
                slip_tr = closed_w * (cfg.vrp_vega_slippage_bp / BP_PER_UNIT) * c_mult
                bar_vrp_fee_f += fee_tr
                bar_vrp_slip_f += slip_tr
                s_cost_f[SLEEVE_VRP] += fee_tr + slip_tr
            elif bar_ok and desired_w > surviving_w + 1.0e-12:
                max_slice = desired_w / float(cfg.vrp_roll_days)
                new_slice_w = min(desired_w - surviving_w, max_slice)
                if new_slice_w > 1.0e-9:
                    tr_new, wing_sp_frac = open_vrp_vintage_tranche(
                        sym,
                        open_idx=t,
                        spot_entry=spot_now,
                        iv_entry=bar_iv_now,
                        weight=new_slice_w,
                        wing_cap_sigma=cfg.vrp_wing_cap_sigma,
                        wing_skew_mult=cfg.vrp_wing_skew_mult,
                        roll_days=cfg.vrp_roll_days,
                    )
                    vrp_tranches[sym].append(tr_new)
                    vrp_turn += new_slice_w
                    total_trades += 1
                    fee_tr = new_slice_w * (cfg.vrp_deribit_fee_bp / BP_PER_UNIT) * c_mult
                    slip_tr = new_slice_w * (cfg.vrp_vega_slippage_bp / BP_PER_UNIT) * c_mult
                    wing_sp_tr = wing_sp_frac * c_mult
                    bar_vrp_fee_f += fee_tr
                    bar_vrp_slip_f += slip_tr
                    bar_vrp_wing_prem_f += wing_sp_tr
                    s_cost_f[SLEEVE_VRP] += fee_tr + slip_tr + wing_sp_tr
            new_vrp[sym] = math.fsum(tr.weight for tr in vrp_tranches[sym])
        sleeve_turnover_sum[SLEEVE_VRP] += vrp_turn

        # Sleeve 2 Turnover & Costs (strictly preserve exact dollar-neutrality!)
        defi_turn = 0.0
        new_defi: Dict[str, float] = {}
        defi_exec_cost_f = 0.0
        for sym in defi_univ:
            nw = target_defi[sym]
            dw = abs(nw - held_defi[sym])
            if dw > 1.0e-9:
                defi_turn += dw
                total_trades += 1
                slip_bp = cfg.hl_slip_top10_bp if sym in DEFI_LIQUID_TOP10 else cfg.hl_slip_alt_bp
                oneway_bp = cfg.hl_perp_taker_bp + slip_bp + cfg.hl_half_spread_bp
                defi_exec_cost_f += dw * (oneway_bp / BP_PER_UNIT) * c_mult
            new_defi[sym] = nw
        # Verify exact dollar neutrality on every bar
        defi_net_imbal = abs(math.fsum(new_defi.values()))
        if defi_net_imbal > max_defi_net_imbalance:
            max_defi_net_imbalance = defi_net_imbal
        s_cost_f[SLEEVE_DEFI_FLOW] += defi_exec_cost_f
        sleeve_turnover_sum[SLEEVE_DEFI_FLOW] += defi_turn

        # Sleeve 3 Turnover & Costs
        ev_turn = 0.0
        new_events: Dict[str, float] = {}
        ev_exec_cost_f = 0.0
        for sym in ("BTC", "ETH", "DEFI_HEDGE"):
            nw = _apply_deadband_preserving_reductions(held_events[sym], target_events[sym], cfg.rebalance_deadband)
            dw = abs(nw - held_events[sym])
            if dw > 1.0e-9:
                ev_turn += dw
                total_trades += 1
                slip_bp = cfg.hl_slip_top10_bp if sym in ("BTC", "ETH") else cfg.hl_slip_alt_bp
                oneway_bp = cfg.hl_perp_taker_bp + slip_bp + cfg.hl_half_spread_bp
                ev_exec_cost_f += dw * (oneway_bp / BP_PER_UNIT) * c_mult
            new_events[sym] = nw
        s_cost_f[SLEEVE_MACRO_EVENTS] += ev_exec_cost_f
        sleeve_turnover_sum[SLEEVE_MACRO_EVENTS] += ev_turn

        # Sleeve 4 Turnover & Costs
        new_lst = _apply_deadband_preserving_reductions(held_onchain_lst, target_onchain_lst, cfg.rebalance_deadband)
        new_atomic = target_onchain_atomic
        lst_turn = abs(new_lst - held_onchain_lst)
        atomic_turn = abs(new_atomic - held_onchain_atomic)
        onchain_turn = lst_turn + atomic_turn
        if lst_turn > 1.0e-9:
            total_trades += 1
            lst_rebal_bp = cfg.lst_dex_swap_fee_bp + cfg.hl_perp_taker_bp + cfg.hl_slip_top10_bp
            s_cost_f[SLEEVE_ONCHAIN_ARB] += lst_turn * (lst_rebal_bp / BP_PER_UNIT) * c_mult
        if atomic_turn > 1.0e-9:
            total_trades += 1
        sleeve_turnover_sum[SLEEVE_ONCHAIN_ARB] += onchain_turn

        # ---- 4E. Exact Decimal (ROUND_HALF_UP) Cent-Level NAV Conservation Accounting ----
        day_port_net_dec = _DEC_ZERO.quantize(_DEC_CENT)
        day_port_gross_dec = _DEC_ZERO.quantize(_DEC_CENT)

        # Quantize VRP sub-costs first so sub-components sum EXACTLY to SLEEVE_VRP cost_dec ($0.00 residual)
        day_vrp_fee_dec = _dec_cents(max(0.0, bar_vrp_fee_f * nav_start_f), "vrp.fee")
        day_vrp_slip_dec = _dec_cents(max(0.0, bar_vrp_slip_f * nav_start_f), "vrp.slip")
        day_vrp_wing_dec = _dec_cents(max(0.0, bar_vrp_wing_prem_f * nav_start_f), "vrp.wing")
        day_defi_cost_dec = _dec_cents(max(0.0, defi_exec_cost_f * nav_start_f), "defi.cost")
        day_events_cost_dec = _dec_cents(max(0.0, ev_exec_cost_f * nav_start_f), "events.cost")
        day_onchain_cost_dec = _dec_cents(max(0.0, s_cost_f[SLEEVE_ONCHAIN_ARB] * nav_start_f), "onchain.cost")

        sleeve_day_cost_map: Dict[str, Decimal] = {
            SLEEVE_VRP: day_vrp_fee_dec + day_vrp_slip_dec + day_vrp_wing_dec,
            SLEEVE_DEFI_FLOW: day_defi_cost_dec,
            SLEEVE_MACRO_EVENTS: day_events_cost_dec,
            SLEEVE_ONCHAIN_ARB: day_onchain_cost_dec,
        }

        for s_name in SLEEVE_ORDER:
            g_dec = _dec_cents(s_gross_f[s_name] * nav_start_f, f"{s_name}.gross")
            f_dec = _dec_cents(s_fund_f[s_name] * nav_start_f, f"{s_name}.funding")
            c_dec = sleeve_day_cost_map[s_name]
            n_dec = g_dec + f_dec - c_dec

            sleeve_gross_usd[s_name] += g_dec
            sleeve_funding_usd[s_name] += f_dec
            sleeve_cost_usd[s_name] += c_dec
            sleeve_net_usd[s_name] += n_dec

            day_port_gross_dec += g_dec + f_dec
            day_port_net_dec += n_dec

            s_net_r = float(n_dec) / nav_start_f if nav_start_f > _EPS else 0.0
            s_gross_r = float(g_dec + f_dec) / nav_start_f if nav_start_f > _EPS else 0.0
            sleeve_daily_net_ret[s_name].append(_clean_float(s_net_r, 8))
            sleeve_daily_gross_ret[s_name].append(_clean_float(s_gross_r, 8))

        # Detailed cost sub-component accumulation (exact Decimal cents; sums identically to total_cost_dec)
        cost_vrp_wing_prem_usd += day_vrp_wing_dec
        cost_vrp_fee_usd += day_vrp_fee_dec
        cost_vrp_slip_usd += day_vrp_slip_dec
        cost_defi_exec_usd += day_defi_cost_dec
        cost_events_exec_usd += day_events_cost_dec
        cost_onchain_gas_bridge_usd += day_onchain_cost_dec

        nav_dec = nav_dec + day_port_net_dec
        if nav_dec < _DEC_CENT:
            nav_dec = _DEC_CENT
        nav_series_usd.append(float(nav_dec))

        port_net_r = float(day_port_net_dec) / nav_start_f if nav_start_f > _EPS else 0.0
        port_gross_r = float(day_port_gross_dec) / nav_start_f if nav_start_f > _EPS else 0.0
        daily_net_returns.append(_clean_float(port_net_r, 8))
        daily_gross_returns.append(_clean_float(port_gross_r, 8))

        # Active day tracking
        if new_vrp["BTC"] > _EPS or new_vrp["ETH"] > _EPS:
            sleeve_active_days[SLEEVE_VRP] += 1
        if math.fsum(abs(x) for x in new_defi.values()) > _EPS:
            sleeve_active_days[SLEEVE_DEFI_FLOW] += 1
        if sum(abs(x) for x in new_events.values()) > _EPS:
            sleeve_active_days[SLEEVE_MACRO_EVENTS] += 1
        if new_lst > _EPS or new_atomic > _EPS:
            sleeve_active_days[SLEEVE_ONCHAIN_ARB] += 1

        # Roll forward held positions for bar t+1
        held_vrp = new_vrp
        if bar_ok:
            if bar.lst_quote_observed and _is_finite_number(bar.lst_peg_discount_bp):
                held_lst_prev_disc_bp = float(bar.lst_peg_discount_bp)  # type: ignore[arg-type]
            else:
                held_lst_prev_disc_bp = None
        held_defi = new_defi
        held_events = new_events
        held_onchain_lst = new_lst
        held_onchain_atomic = new_atomic

        # Deterministic per-bar audit record (hashed into prefix_sha256_16)
        decision_audit_rows.append(
            {
                "date_utc": bar.date_utc,
                "nav_usd": str(nav_dec),
                "net_ret": _clean_float(port_net_r, 8),
                "vrp_w": {k: _clean_float(v, 6) for k, v in sorted(held_vrp.items())},
                "defi_w": {k: _clean_float(v, 6) for k, v in sorted(held_defi.items()) if abs(v) > 1.0e-9},
                "events_w": {k: _clean_float(v, 6) for k, v in sorted(held_events.items())},
                "onchain_w": {
                    "lst": _clean_float(held_onchain_lst, 6),
                    "atomic": _clean_float(held_onchain_atomic, 6),
                },
            }
        )

    # ---- 4F. Exact Conservation Verification & Analytics ----
    total_gross_dec = sum(sleeve_gross_usd.values(), _DEC_ZERO.quantize(_DEC_CENT))
    total_funding_dec = sum(sleeve_funding_usd.values(), _DEC_ZERO.quantize(_DEC_CENT))
    total_cost_dec = sum(sleeve_cost_usd.values(), _DEC_ZERO.quantize(_DEC_CENT))
    total_net_dec = sum(sleeve_net_usd.values(), _DEC_ZERO.quantize(_DEC_CENT))
    nav_delta_dec = nav_dec - nav_0_dec
    conservation_residual_dec = nav_delta_dec - (total_gross_dec + total_funding_dec - total_cost_dec)
    sleeve_residual_dec = nav_delta_dec - total_net_dec

    net_metrics = compute_return_metrics(daily_net_returns, periods_per_year=int(DAYS_PER_YEAR))
    gross_metrics = compute_return_metrics(daily_gross_returns, periods_per_year=int(DAYS_PER_YEAR))
    orthogonality = compute_meucci_sleeve_orthogonality(sleeve_daily_net_ret)
    btc_beta = compute_linear_beta(daily_net_returns, daily_btc_returns)

    total_turnover = math.fsum(sleeve_turnover_sum.values())
    annual_turnover = (total_turnover / float(max(1, n_bars))) * DAYS_PER_YEAR

    sleeve_attribution: Dict[str, Any] = {}
    for s_name in SLEEVE_ORDER:
        s_met = compute_return_metrics(sleeve_daily_net_ret[s_name], periods_per_year=int(DAYS_PER_YEAR))
        sleeve_attribution[s_name] = {
            "gross_pnl_usd": float(sleeve_gross_usd[s_name]),
            "funding_pnl_usd": float(sleeve_funding_usd[s_name]),
            "cost_usd": float(sleeve_cost_usd[s_name]),
            "net_pnl_usd": float(sleeve_net_usd[s_name]),
            "net_pnl_usd_exact": str(sleeve_net_usd[s_name]),
            "active_days": int(sleeve_active_days[s_name]),
            "annual_turnover": _clean_float((sleeve_turnover_sum[s_name] / float(max(1, n_bars))) * DAYS_PER_YEAR, 4),
            "net_sharpe": s_met["sharpe"],
            "cumulative_return": s_met["cumulative_return"],
            "max_drawdown": s_met["max_drawdown"],
            "daily_net_returns": sleeve_daily_net_ret[s_name],
        }

    prefix_sha = _sha256_16(decision_audit_rows)

    return _to_json_safe(
        {
            "engine": "onchain_defi_vrp_events_engine",
            "schema_version": SCHEMA_VERSION,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "candidate_status": CANDIDATE_STATUS,
            "source_mode": panel.source_mode,
            "n_bars": n_bars,
            "cost_mult": _clean_float(c_mult, 4),
            "starting_capital_usd": float(nav_0_dec),
            "starting_capital_usd_exact": str(nav_0_dec),
            "final_nav_usd": float(nav_dec),
            "final_nav_usd_exact": str(nav_dec),
            "active_aum_usd": _clean_float(active_aum_f, 2),
            "onchain_capacity_scale": _clean_float(onchain_cap_scale, 6),
            "nav_accounting": {
                "rounding_mode": "ROUND_HALF_UP",
                "initial_nav_usd_exact": str(nav_0_dec),
                "final_nav_usd_exact": str(nav_dec),
                "nav_delta_usd_exact": str(nav_delta_dec),
                "total_gross_pnl_usd_exact": str(total_gross_dec),
                "total_funding_pnl_usd_exact": str(total_funding_dec),
                "total_cost_usd_exact": str(total_cost_dec),
                "total_net_pnl_usd_exact": str(total_net_dec),
                "nav_conservation_residual_usd": float(conservation_residual_dec),
                "nav_conservation_residual_usd_exact": str(conservation_residual_dec),
                "sleeve_attribution_residual_usd": float(sleeve_residual_dec),
                "sleeve_attribution_residual_usd_exact": str(sleeve_residual_dec),
            },
            "cost_breakdown_usd": {
                "vrp_deribit_fee_usd": float(cost_vrp_fee_usd),
                "vrp_vega_and_delta_slip_usd": float(cost_vrp_slip_usd),
                "vrp_otm_wing_premium_usd": float(cost_vrp_wing_prem_usd),
                "defi_hl_exec_usd": float(cost_defi_exec_usd),
                "events_hl_exec_usd": float(cost_events_exec_usd),
                "onchain_gas_bridge_exec_usd": float(cost_onchain_gas_bridge_usd),
                "total_cost_usd": float(total_cost_dec),
            },
            "daily_dates": daily_dates,
            "daily_net_returns": daily_net_returns,
            "daily_gross_returns": daily_gross_returns,
            "nav_series_usd": nav_series_usd,
            "net_metrics": net_metrics,
            "gross_metrics": gross_metrics,
            "sleeve_attribution": sleeve_attribution,
            "meucci_enb": orthogonality["effective_num_bets"],
            "max_pairwise_sleeve_corr": orthogonality["max_pairwise_corr"],
            "sleeve_correlation_matrix": orthogonality["correlation_matrix"],
            "btc_beta": _clean_float(btc_beta, 6),
            "annual_turnover": _clean_float(annual_turnover, 4),
            "total_trades": int(total_trades),
            "wing_cap_activations": int(wing_cap_activations),
            "diagnostics": {
                "vrp_pause_days_iv_rv_ratio": int(vrp_pause_days_ratio),
                "vrp_pause_days_bvol_p90": int(vrp_pause_days_bvol_p90),
                "fomc_pre_drift_days": int(fomc_pre_drift_days),
                "fomc_post_crush_days": int(fomc_post_crush_days),
                "fg_extreme_days": int(fg_extreme_days),
                "hashrate_recovery_days": int(hashrate_recovery_days),
                "hack_hedge_days": int(hack_hedge_days),
                "lst_veto_days": int(lst_veto_days),
                "fail_closed_bars": int(fail_closed_bars),
                "max_defi_dollar_neutral_imbalance": _clean_float(max_defi_net_imbalance, 12),
            },
            "guard_events": guard_events,
            "decision_audit_rows": decision_audit_rows,
            "prefix_sha256_16": prefix_sha,
        }
    )


# ---------------------------------------------------------------------------
# 5. Institutional Analytics: Return/Tail Metrics, PSR/DSR, Meucci ENB, Beta
# ---------------------------------------------------------------------------
def _sample_mean_std(values: Sequence[float]) -> Tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    m = math.fsum(values) / float(n)
    if n < 2:
        return m, 0.0
    var = math.fsum((x - m) * (x - m) for x in values) / float(n - 1)
    return m, math.sqrt(max(var, 0.0))


def _fisher_moments(values: Sequence[float], mean_r: float, std_r: float) -> Tuple[float, float]:
    n = len(values)
    if std_r <= _EPS:
        return 0.0, 0.0
    z = [(x - mean_r) / std_r for x in values]
    skew = 0.0
    if n >= 3:
        skew = (n / ((n - 1.0) * (n - 2.0))) * math.fsum(v * v * v for v in z)
    kurt = 0.0
    if n >= 4:
        m4 = math.fsum((v * v) * (v * v) for v in z)
        kurt = ((n * (n + 1.0)) / ((n - 1.0) * (n - 2.0) * (n - 3.0))) * m4 - (
            (3.0 * (n - 1.0) * (n - 1.0)) / ((n - 2.0) * (n - 3.0))
        )
    return skew, kurt


def _historical_var_cvar(losses_sorted: Sequence[float], alpha: float) -> Tuple[float, float]:
    n = len(losses_sorted)
    if n == 0:
        return 0.0, 0.0
    if n == 1:
        return losses_sorted[0], losses_sorted[0]
    h = alpha * (n - 1)
    k = int(math.floor(h))
    frac = h - k
    var_v = (1.0 - frac) * losses_sorted[k] + frac * losses_sorted[min(k + 1, n - 1)]
    tail_mass = (1.0 - alpha) * n
    m = int(math.floor(tail_mass))
    delta = tail_mass - m
    if m == 0:
        cvar_v = losses_sorted[-1]
    else:
        tail_sum = math.fsum(losses_sorted[n - m :])
        if delta > 0.0 and (n - m - 1) >= 0:
            tail_sum += delta * losses_sorted[n - m - 1]
        cvar_v = tail_sum / tail_mass
    if cvar_v < var_v:
        cvar_v = var_v
    return var_v, cvar_v


def compute_psr_dsr(
    returns: Sequence[float],
    *,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
    periods_per_year: int = int(DAYS_PER_YEAR),
) -> Dict[str, float]:
    """Bailey & Lopez de Prado (2012, 2014) Probabilistic & Deflated Sharpe Ratio."""
    clean = [_require_finite(r, "return") for r in returns]
    trials = _require_int(n_trials, "n_trials", min_val=1)
    sr_sd = _require_non_negative(firm_sr_sd, "firm_sr_sd")
    ppy = _require_int(periods_per_year, "periods_per_year", min_val=1)

    n = len(clean)
    mean_r, std_r = _sample_mean_std(clean)
    if trials <= 1 or sr_sd <= 0.0:
        sr0_period = 0.0
    else:
        p1 = _clamp(1.0 - 1.0 / float(trials), 1.0e-15, 1.0 - 1.0e-15)
        p2 = _clamp(1.0 - 1.0 / (float(trials) * math.e), 1.0e-15, 1.0 - 1.0e-15)
        z1 = _STD_NORM.inv_cdf(p1)
        z2 = _STD_NORM.inv_cdf(p2)
        sr0_period = math.sqrt((sr_sd * sr_sd) / float(ppy)) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    sr0_ann = sr0_period * math.sqrt(float(ppy))

    if n < 10 or std_r <= _EPS:
        return {
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
            "n_trials": trials,
            "firm_sr_sd": _clean_float(sr_sd, 4),
        }

    sr_period = mean_r / std_r
    skew, ex_kurt = _fisher_moments(clean, mean_r, std_r)
    pearson_kurt = ex_kurt + 3.0
    denom = math.sqrt(max(1.0 - skew * sr_period + ((pearson_kurt - 1.0) / 4.0) * (sr_period * sr_period), 1.0e-12))
    scale = math.sqrt(float(n - 1))
    psr = _STD_NORM.cdf((sr_period * scale) / denom)
    dsr = _STD_NORM.cdf(((sr_period - sr0_period) * scale) / denom)
    return {
        "psr": _clean_float(psr, 6),
        "dsr": _clean_float(dsr, 6),
        "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
        "n_trials": trials,
        "firm_sr_sd": _clean_float(sr_sd, 4),
    }


def compute_return_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: int = int(DAYS_PER_YEAR),
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Compute institutional return, drawdown, Acerbi-Tasche VaR/CVaR, and PSR/DSR metrics."""
    clean = [_require_finite(r, "return") for r in returns]
    n = len(clean)
    ppy = _require_int(periods_per_year, "periods_per_year", min_val=1)
    if n == 0:
        return {
            "n_obs": 0,
            "cumulative_return": 0.0,
            "annualized_return": 0.0,
            "cagr": 0.0,
            "annualized_volatility": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "omega_ratio": 1.0,
            "profit_factor": 0.0,
            "max_drawdown": 0.0,
            "max_drawdown_duration_bars": 0,
            "ulcer_index": 0.0,
            "var_95": 0.0,
            "cvar_95": 0.0,
            "var_99": 0.0,
            "cvar_99": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
        }

    mean_r, std_r = _sample_mean_std(clean)
    ann_ret = mean_r * float(ppy)
    ann_vol = std_r * math.sqrt(float(ppy))
    sharpe = (mean_r / std_r) * math.sqrt(float(ppy)) if std_r > _EPS else 0.0

    down_dev = math.sqrt(math.fsum(r * r for r in clean if r < 0.0) / float(n))
    sortino = (mean_r / down_dev) * math.sqrt(float(ppy)) if down_dev > _EPS else (0.0 if mean_r <= _EPS else _MAX_FINITE_RATIO)

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    cur_dur = 0
    max_dur = 0
    dd_sq = 0.0
    for r in clean:
        eq = max(0.0, eq * (1.0 + r))
        if eq > peak:
            peak = eq
        dd = _clamp((peak - eq) / peak if peak > _EPS else 1.0, 0.0, 1.0)
        if dd > max_dd:
            max_dd = dd
        if eq < peak - _EPS:
            cur_dur += 1
            if cur_dur > max_dur:
                max_dur = cur_dur
        else:
            cur_dur = 0
        dd_sq += (dd * 100.0) ** 2

    cum_ret = eq - 1.0
    years = float(n) / float(ppy)
    cagr = -1.0 if eq <= 0.0 else (math.exp(math.log(eq) / years) - 1.0)
    if not math.isfinite(cagr):
        cagr = -1.0 if eq < 1.0 else _MAX_FINITE_RATIO
    calmar = _clamp(cagr / max_dd, -_MAX_FINITE_RATIO, _MAX_FINITE_RATIO) if max_dd > 1.0e-12 else (0.0 if cagr <= _EPS else _MAX_FINITE_RATIO)
    ulcer = math.sqrt(dd_sq / float(n))

    gains = math.fsum(r for r in clean if r > 0.0)
    losses = math.fsum(-r for r in clean if r < 0.0)
    pf = min(_MAX_FINITE_RATIO, gains / losses) if losses > _EPS else (_MAX_FINITE_RATIO if gains > _EPS else 0.0)
    omega = min(_MAX_FINITE_RATIO, gains / losses) if losses > _EPS else (_MAX_FINITE_RATIO if gains > _EPS else 1.0)

    losses_sorted = sorted(-r for r in clean)
    var_95, cvar_95 = _historical_var_cvar(losses_sorted, 0.95)
    var_99, cvar_99 = _historical_var_cvar(losses_sorted, 0.99)
    var_99 = max(var_99, var_95)
    cvar_99 = max(cvar_99, cvar_95, var_99)

    skew, ex_kurt = _fisher_moments(clean, mean_r, std_r)
    psr_dsr = compute_psr_dsr(clean, n_trials=n_trials, firm_sr_sd=firm_sr_sd, periods_per_year=ppy)

    return _to_json_safe(
        {
            "n_obs": n,
            "cumulative_return": _clean_float(cum_ret, 6),
            "annualized_return": _clean_float(ann_ret, 6),
            "cagr": _clean_float(cagr, 6),
            "annualized_volatility": _clean_float(ann_vol, 6),
            "sharpe": _clean_float(sharpe, 6),
            "sortino": _clean_float(sortino, 6),
            "calmar": _clean_float(calmar, 6),
            "omega_ratio": _clean_float(omega, 6),
            "profit_factor": _clean_float(pf, 6),
            "max_drawdown": _clean_float(max_dd, 6),
            "max_drawdown_duration_bars": int(max_dur),
            "ulcer_index": _clean_float(ulcer, 6),
            "var_95": _clean_float(var_95, 6),
            "cvar_95": _clean_float(cvar_95, 6),
            "var_99": _clean_float(var_99, 6),
            "cvar_99": _clean_float(cvar_99, 6),
            "skewness": _clean_float(skew, 6),
            "excess_kurtosis": _clean_float(ex_kurt, 6),
            "psr": psr_dsr["psr"],
            "dsr": psr_dsr["dsr"],
            "expected_max_sharpe_ann": psr_dsr["expected_max_sharpe_ann"],
        }
    )


def compute_linear_beta(y: Sequence[float], x: Sequence[float]) -> float:
    n = min(len(y), len(x))
    if n < 3:
        return 0.0
    my = math.fsum(y[:n]) / float(n)
    mx = math.fsum(x[:n]) / float(n)
    cov = math.fsum((y[i] - my) * (x[i] - mx) for i in range(n)) / float(n - 1)
    vx = math.fsum((x[i] - mx) ** 2 for i in range(n)) / float(n - 1)
    return 0.0 if vx <= _EPS else (cov / vx)


def _jacobi_eigen_symmetric(matrix: Sequence[Sequence[float]], max_sweeps: int = 80) -> List[float]:
    """Deterministic cyclic Jacobi eigendecomposition for real symmetric matrices."""
    k = len(matrix)
    if k == 0:
        return []
    a = [[0.5 * (float(matrix[i][j]) + float(matrix[j][i])) for j in range(k)] for i in range(k)]
    if k == 1:
        return [a[0][0]]
    for _ in range(max_sweeps):
        max_off = max(abs(a[p][q]) for p in range(k - 1) for q in range(p + 1, k))
        if max_off <= 1.0e-13:
            break
        for p in range(k - 1):
            for q in range(p + 1, k):
                apq = a[p][q]
                if abs(apq) <= 1.0e-15:
                    continue
                app, aqq = a[p][p], a[q][q]
                tau = (aqq - app) / (2.0 * apq)
                t_val = (1.0 if tau >= 0.0 else -1.0) / (abs(tau) + math.sqrt(1.0 + tau * tau))
                c = 1.0 / math.sqrt(1.0 + t_val * t_val)
                s = t_val * c
                a[p][p] = app - t_val * apq
                a[q][q] = aqq + t_val * apq
                a[p][q] = 0.0
                a[q][p] = 0.0
                for r in range(k):
                    if r != p and r != q:
                        arp, arq = a[r][p], a[r][q]
                        a[r][p] = c * arp - s * arq
                        a[p][r] = a[r][p]
                        a[r][q] = s * arp + c * arq
                        a[q][r] = a[r][q]
    return [a[i][i] for i in range(k)]


def compute_meucci_sleeve_orthogonality(
    sleeve_returns: Mapping[str, Sequence[float]],
) -> Dict[str, Any]:
    """Compute Meucci Effective Number of Bets (ENB) and pairwise correlation matrix across sleeves."""
    names = sorted(sleeve_returns.keys())
    k = len(names)
    if k == 0:
        return {"effective_num_bets": 1.0, "max_pairwise_corr": 0.0, "correlation_matrix": {}}
    series = [[float(v) for v in sleeve_returns[nm]] for nm in names]
    t_len = min(len(s) for s in series)
    if t_len < 3:
        return {"effective_num_bets": 1.0, "max_pairwise_corr": 0.0, "correlation_matrix": {}}

    means = [math.fsum(s[:t_len]) / float(t_len) for s in series]
    cov = [[0.0] * k for _ in range(k)]
    stds = [0.0] * k
    for i in range(k):
        for j in range(i, k):
            c_ij = math.fsum((series[i][t] - means[i]) * (series[j][t] - means[j]) for t in range(t_len)) / float(t_len - 1)
            cov[i][j] = c_ij
            cov[j][i] = c_ij
        stds[i] = math.sqrt(max(cov[i][i], 0.0))

    corr_mat: Dict[str, Dict[str, float]] = {}
    max_corr = 0.0
    corr_numeric = [[0.0] * k for _ in range(k)]
    for i in range(k):
        corr_mat[names[i]] = {}
        for j in range(k):
            if i == j:
                c_val = 1.0
            elif stds[i] > _EPS and stds[j] > _EPS:
                c_val = _clamp(cov[i][j] / (stds[i] * stds[j]), -1.0, 1.0)
                if abs(c_val) > max_corr:
                    max_corr = abs(c_val)
            else:
                c_val = 0.0
            corr_numeric[i][j] = c_val
            corr_mat[names[i]][names[j]] = _clean_float(c_val, 4)

    # Compute Meucci ENB on active-sleeve correlation/standardized covariance so vol-normalized
    # sleeves reflect true orthogonal risk factors (matching equal-risk-contribution ENB)
    active_idx = [i for i in range(k) if stds[i] > _EPS]
    if len(active_idx) <= 1:
        enb = 1.0
    else:
        sub_corr = [[corr_numeric[i][j] for j in active_idx] for i in active_idx]
        eigs = [max(lam, 0.0) for lam in _jacobi_eigen_symmetric(sub_corr)]
        tot = math.fsum(eigs)
        if tot <= _EPS:
            enb = 1.0
        else:
            ent = -math.fsum((lam / tot) * math.log(lam / tot) for lam in eigs if lam / tot > _EPS)
            enb = _clamp(math.exp(ent), 1.0, float(len(active_idx)))

    return {
        "effective_num_bets": _clean_float(enb, 6),
        "max_pairwise_corr": _clean_float(max_corr, 6),
        "correlation_matrix": corr_mat,
    }


# ---------------------------------------------------------------------------
# 6. Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control
# ---------------------------------------------------------------------------
def verify_onchain_vrp_lookahead_invariance(
    panel: OnChainVrpEventsPanel,
    config: Optional[Union[OnChainVrpEventsConfig, Mapping[str, Any]]] = None,
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261123,
    n_null_trials: int = 16,
) -> Dict[str, Any]:
    """Prove bit-for-bit ``prefix_sha256_16`` invariance when all future bars & events > cutoff are mutated.

    Also runs a deterministic sign-randomized / shuffled-label null control verifying
    that randomizing future return labels collapses null-control mean Sharpe toward zero.
    """
    cfg = _resolve_config(config)
    n = len(panel.bars)
    if n < 40:
        raise ValueError("need at least 40 bars for lookahead invariance verification")
    cut = (n // 2) if cutoff_idx is None else _require_int(cutoff_idx, "cutoff_idx", min_val=10)
    if cut >= n - 5:
        raise ValueError(f"cutoff_idx ({cut}) must be < {n - 5}")

    rng = random.Random(seed)
    tail_orig = list(panel.bars[cut + 1 :])
    tail_shuffled = list(tail_orig)
    rng.shuffle(tail_shuffled)

    mutated_tail: List[OnChainVrpDailyBar] = []
    for offset, orig in enumerate(tail_orig):
        shuf = tail_shuffled[offset]
        # Aggressively mutate prices, IVs, stablecoin supply, TVLs, COT, FOMC, FG, hashrate, hacks, LST, atomic
        scale_shift = rng.uniform(0.35, 3.20)
        mut_defi_px = {
            sym: round(max(0.05, float(val) * rng.uniform(0.30, 3.50)), 4)
            for sym, val in orig.defi_prices.items()
        }
        mut_defi_tvl: Dict[str, Optional[float]] = {
            sym: (round(max(10_000.0, float(val) * rng.uniform(0.15, 4.50)), 2) if _is_finite_number(val) else None)
            for sym, val in orig.defi_tvl_usd.items()
        }
        mut_cot = {
            c: round(rng.uniform(-0.95, 0.95), 4)
            for c in COT_MACRO_COLUMNS
        }
        base_stable = float(shuf.stablecoin_supply_usd) if _is_finite_number(shuf.stablecoin_supply_usd) else 150_000_000_000.0
        mutated_tail.append(
            OnChainVrpDailyBar(
                date_utc=orig.date_utc,
                event_ts_ms=orig.event_ts_ms,
                arrival_ts_ms=orig.arrival_ts_ms,
                btc_close=round(max(1_000.0, shuf.btc_close * scale_shift), 2),
                eth_close=round(max(100.0, shuf.eth_close * rng.uniform(0.35, 3.10)), 2),
                btc_bvol_iv=round(rng.uniform(0.18, 1.95), 4),
                eth_bvol_iv=round(rng.uniform(0.22, 2.15), 4),
                btc_funding_daily=round(rng.uniform(-0.004, 0.004), 6),
                eth_funding_daily=round(rng.uniform(-0.004, 0.004), 6),
                stablecoin_supply_usd=round(max(1.0e9, base_stable * rng.uniform(0.4, 2.5)), 2),
                defi_prices=mut_defi_px,
                defi_tvl_usd=mut_defi_tvl,
                defi_funding_daily={sym: round(rng.uniform(-0.003, 0.003), 6) for sym in orig.defi_prices},
                cot_positioning=mut_cot,
                is_fomc_day=bool(rng.random() < 0.25),
                days_to_next_fomc=rng.randint(0, 45),
                days_since_last_fomc=rng.randint(0, 45),
                fear_greed=round(rng.uniform(3.0, 97.0), 2),
                btc_hashrate=round(max(1.0e6, shuf.btc_hashrate * rng.uniform(0.3, 2.8)), 2),
                hack_usd_today=round(rng.uniform(0.0, 250_000_000.0) if rng.random() < 0.35 else 0.0, 2),
                hack_symbols_today=("AAVE", "CRV") if rng.random() < 0.30 else (),
                lst_peg_discount_bp=round(rng.uniform(0.0, 950.0), 2),
                lst_staking_apr=round(rng.uniform(0.01, 0.12), 5),
                lst_unstake_days=round(rng.uniform(1.0, 35.0), 2),
                lst_quote_observed=True,
                atomic_arb_edge_bp=round(rng.uniform(0.0, 65.0), 2),
                gas_cost_usd=round(rng.uniform(1.0, 80.0), 2),
                bridge_latency_hours=round(rng.uniform(0.1, 12.0), 2),
                onchain_pool_depth_usd=round(rng.uniform(50_000.0, 15_000_000.0), 2),
                data_stale_or_corrupt=False,
            )
        )

    mutated_panel = OnChainVrpEventsPanel(
        bars=tuple(list(panel.bars[: cut + 1]) + mutated_tail),
        defi_universe=panel.defi_universe,
        source_mode=panel.source_mode,
        provenance=panel.provenance,
    )

    base_sim = simulate_onchain_vrp_events_engine(panel, cfg, live=False)
    mut_sim = simulate_onchain_vrp_events_engine(mutated_panel, cfg, live=False)

    base_prefix_rows = base_sim["decision_audit_rows"][: cut + 1]
    mut_prefix_rows = mut_sim["decision_audit_rows"][: cut + 1]
    base_prefix_hash = _sha256_16(base_prefix_rows)
    mut_prefix_hash = _sha256_16(mut_prefix_rows)

    row_mismatches = sum(1 for a, b in zip(base_prefix_rows, mut_prefix_rows) if a != b)
    ret_mismatches = sum(
        1
        for i in range(cut + 1)
        if base_sim["daily_net_returns"][i] != mut_sim["daily_net_returns"][i]
        or base_sim["nav_series_usd"][i] != mut_sim["nav_series_usd"][i]
    )

    # Sign-randomized null control over active daily portfolio return signs
    real_rets = base_sim["daily_net_returns"]
    real_sharpe = float(base_sim["net_metrics"]["sharpe"])
    null_sharpes: List[float] = []
    null_rng = random.Random(seed + 9973)
    for _ in range(max(4, int(n_null_trials))):
        signed_null = [r * (1.0 if null_rng.random() < 0.5 else -1.0) for r in real_rets]
        m_n, s_n = _sample_mean_std(signed_null)
        null_sharpes.append((m_n / s_n) * SQRT_DAYS_PER_YEAR if s_n > _EPS else 0.0)
    null_mean_sr = math.fsum(null_sharpes) / float(len(null_sharpes))
    null_max_sr = max(null_sharpes)

    passed = (
        row_mismatches == 0
        and ret_mismatches == 0
        and base_prefix_hash == mut_prefix_hash
    )
    return _to_json_safe(
        {
            "passed": bool(passed),
            "cutoff_idx": int(cut),
            "checked_prefix_bars": int(cut + 1),
            "row_mismatches": int(row_mismatches),
            "return_and_nav_mismatches": int(ret_mismatches),
            "base_prefix_sha256_16": base_prefix_hash,
            "mutated_prefix_sha256_16": mut_prefix_hash,
            "prefix_hash_equal": bool(base_prefix_hash == mut_prefix_hash),
            "null_control": {
                "n_trials": len(null_sharpes),
                "real_net_sharpe": _clean_float(real_sharpe, 6),
                "null_mean_sharpe": _clean_float(null_mean_sr, 6),
                "null_max_sharpe": _clean_float(null_max_sr, 6),
                "beats_null_mean": bool(real_sharpe > null_mean_sr),
            },
        }
    )


# ---------------------------------------------------------------------------
# 7. Cost Stress Ladder, 7-Crisis Stress Replay, Purged WF, CSCV PBO & Capacity
# ---------------------------------------------------------------------------
def run_cost_stress_ladder(
    panel: OnChainVrpEventsPanel,
    config: Optional[Union[OnChainVrpEventsConfig, Mapping[str, Any]]] = None,
    *,
    multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
    starting_capital_usd: float = 1_000_000.0,
) -> Dict[str, Any]:
    """Stress full engine across 1.0x / 1.5x / 2.0x / 3.0x execution cost shocks + breakeven mult."""
    cfg = _resolve_config(config)
    mults = sorted(_require_non_negative(m, "multiplier") for m in multipliers)
    base_1x = simulate_onchain_vrp_events_engine(
        panel, cfg, cost_mult=1.0, starting_capital_usd=starting_capital_usd, live=False
    )
    rows: List[Dict[str, Any]] = []
    for m in mults:
        sim = base_1x if abs(m - 1.0) <= 1.0e-12 else simulate_onchain_vrp_events_engine(
            panel, cfg, cost_mult=m, starting_capital_usd=starting_capital_usd, live=False
        )
        rows.append(
            {
                "cost_mult": _clean_float(m, 2),
                "final_nav_usd": sim["final_nav_usd"],
                "total_cost_usd": sim["cost_breakdown_usd"]["total_cost_usd"],
                "net_sharpe": sim["net_metrics"]["sharpe"],
                "net_cagr": sim["net_metrics"]["cagr"],
                "net_cumulative_return": sim["net_metrics"]["cumulative_return"],
                "net_max_drawdown": sim["net_metrics"]["max_drawdown"],
                "net_dsr": sim["net_metrics"]["dsr"],
                "passes_positive_return": bool(sim["net_metrics"]["annualized_return"] > 0.0),
            }
        )

    gross_ann = float(base_1x["gross_metrics"]["annualized_return"])
    net_ann_1x = float(base_1x["net_metrics"]["annualized_return"])
    base_cost_ann = max(0.0, gross_ann - net_ann_1x)
    if gross_ann <= 0.0:
        breakeven_mult = 0.0
    elif base_cost_ann <= _EPS:
        breakeven_mult = _MAX_FINITE_RATIO
    else:
        breakeven_mult = min(_MAX_FINITE_RATIO, gross_ann / base_cost_ann)

    return _to_json_safe(
        {
            "gross_annualized_return": _clean_float(gross_ann, 6),
            "base_1x_annual_cost_drag": _clean_float(base_cost_ann, 6),
            "cost_breakeven_mult": _clean_float(breakeven_mult, 4),
            "results": rows,
        }
    )


@dataclass(frozen=True)
class VrpEventsCrisisScenario:
    crisis_id: str
    date_code: str
    label: str
    btc_single_day_shock: float
    eth_single_day_shock: float
    pre_crisis_iv_ann: float
    defi_dispersion_shock: float
    hack_or_contagion_shock: float
    lst_depeg_bp: float
    exit_slippage_bp: float


SEVEN_CRYPTO_CRISES: Tuple[VrpEventsCrisisScenario, ...] = (
    VrpEventsCrisisScenario(
        crisis_id="black_thursday_2020",
        date_code="2020-03",
        label="COVID Black Thursday Liquidity Crash (2020-03)",
        btc_single_day_shock=-0.50,
        eth_single_day_shock=-0.54,
        pre_crisis_iv_ann=0.68,
        defi_dispersion_shock=-0.04,
        hack_or_contagion_shock=-0.06,
        lst_depeg_bp=220.0,
        exit_slippage_bp=45.0,
    ),
    VrpEventsCrisisScenario(
        crisis_id="may_2021_liquidation_crash",
        date_code="2021-05",
        label="May 2021 Leverage Liquidation Cascade (2021-05)",
        btc_single_day_shock=-0.35,
        eth_single_day_shock=-0.42,
        pre_crisis_iv_ann=0.82,
        defi_dispersion_shock=-0.03,
        hack_or_contagion_shock=-0.04,
        lst_depeg_bp=140.0,
        exit_slippage_bp=35.0,
    ),
    VrpEventsCrisisScenario(
        crisis_id="luna_ust_contagion_2022",
        date_code="2022-05",
        label="Terra/LUNA & 3AC DeFi Contagion (2022-05)",
        btc_single_day_shock=-0.38,
        eth_single_day_shock=-0.43,
        pre_crisis_iv_ann=0.74,
        defi_dispersion_shock=-0.05,
        hack_or_contagion_shock=-0.09,
        lst_depeg_bp=480.0,
        exit_slippage_bp=50.0,
    ),
    VrpEventsCrisisScenario(
        crisis_id="ftx_venue_insolvency_2022",
        date_code="2022-11",
        label="FTX / Alameda Venue Insolvency Shock (2022-11)",
        btc_single_day_shock=-0.28,
        eth_single_day_shock=-0.33,
        pre_crisis_iv_ann=0.62,
        defi_dispersion_shock=-0.04,
        hack_or_contagion_shock=-0.08,
        lst_depeg_bp=260.0,
        exit_slippage_bp=55.0,
    ),
    VrpEventsCrisisScenario(
        crisis_id="usdc_depeg_2023",
        date_code="2023-03",
        label="SVB / USDC Stablecoin Collateral Depeg (2023-03)",
        btc_single_day_shock=-0.12,
        eth_single_day_shock=-0.15,
        pre_crisis_iv_ann=0.55,
        defi_dispersion_shock=-0.02,
        hack_or_contagion_shock=-0.03,
        lst_depeg_bp=390.0,
        exit_slippage_bp=40.0,
    ),
    VrpEventsCrisisScenario(
        crisis_id="yen_carry_shock_2024",
        date_code="2024-08",
        label="BoJ Yen Carry Global Unwind (2024-08)",
        btc_single_day_shock=-0.20,
        eth_single_day_shock=-0.25,
        pre_crisis_iv_ann=0.58,
        defi_dispersion_shock=-0.025,
        hack_or_contagion_shock=-0.02,
        lst_depeg_bp=120.0,
        exit_slippage_bp=30.0,
    ),
    VrpEventsCrisisScenario(
        crisis_id="hl_adl_cascade_2025",
        date_code="2025-10",
        label="Hyperliquid Thin-Book ADL Cascade (2025-10)",
        btc_single_day_shock=-0.24,
        eth_single_day_shock=-0.28,
        pre_crisis_iv_ann=0.60,
        defi_dispersion_shock=-0.03,
        hack_or_contagion_shock=-0.04,
        lst_depeg_bp=180.0,
        exit_slippage_bp=45.0,
    ),
)


def evaluate_seven_crypto_crises(
    config: Optional[Union[OnChainVrpEventsConfig, Mapping[str, Any]]] = None,
    *,
    starting_capital_usd: float = 1_000_000.0,
    insolvency_loss_threshold: float = 0.50,
) -> Dict[str, Any]:
    """Replay all 7 canonical crypto crises with horizon-consistent Black-76 OTM wing valuation."""
    cfg = _resolve_config(config)
    cap = _require_positive(starting_capital_usd, "starting_capital_usd")

    scenarios: List[Dict[str, Any]] = []
    insolvency_count_capped = 0
    insolvency_count_uncapped = 0

    for sc in SEVEN_CRYPTO_CRISES:
        iv = sc.pre_crisis_iv_ann

        # Log moves on shock day (BTC & ETH)
        r_btc = math.log(max(0.05, 1.0 + sc.btc_single_day_shock))
        r_eth = math.log(max(0.05, 1.0 + sc.eth_single_day_shock))

        # Exact Black-76 1-day MTM of the actual `vrp_roll_days` short ATM straddle + long OTM wings
        # at consistent purchased wing strike K = exp(±wing_cap_sigma * iv * sqrt(roll_days/365))
        btc_mtm = bsm_iron_butterfly_day_mtm(
            iv,
            r_btc,
            iv_mark=iv,
            wing_cap_sigma=cfg.vrp_wing_cap_sigma,
            wing_skew_mult=cfg.vrp_wing_skew_mult,
            roll_days=cfg.vrp_roll_days,
        )
        eth_mtm = bsm_iron_butterfly_day_mtm(
            iv,
            r_eth,
            iv_mark=iv,
            wing_cap_sigma=cfg.vrp_wing_cap_sigma,
            wing_skew_mult=cfg.vrp_wing_skew_mult,
            roll_days=cfg.vrp_roll_days,
        )

        # Capped vs Uncapped Sleeve 1 VRP impact at full sleeve budget (half BTC, half ETH)
        w_leg = 0.5 * cfg.vrp_sleeve_budget
        uncapped_vrp_pnl = w_leg * (btc_mtm["straddle_pnl"] + eth_mtm["straddle_pnl"])
        capped_vrp_pnl = w_leg * (
            (btc_mtm["net_iron_butterfly_pnl"] - btc_mtm["wing_spread_cost"])
            + (eth_mtm["net_iron_butterfly_pnl"] - eth_mtm["wing_spread_cost"])
        )
        wing_cap_triggered = bool(btc_mtm["wing_strike_breached"] or eth_mtm["wing_strike_breached"])

        # Uncapped standalone short-vol notional (1.0x naked short variance benchmark)
        sigma_1d = iv / SQRT_DAYS_PER_YEAR
        sqrt_roll = math.sqrt(float(cfg.vrp_roll_days) / DAYS_PER_YEAR)
        kappa = _INV_SQRT_2PI / (iv * sqrt_roll)
        naked_1x_uncapped_loss = -min(0.0, 0.5 * kappa * ((sigma_1d ** 2 - r_btc ** 2) + (sigma_1d ** 2 - r_eth ** 2)))

        # Remaining 3 sleeves under crisis stress:
        # - Sleeve 2 (dollar-neutral DeFi): modest dispersion slippage, zero net beta
        defi_crisis_pnl = cfg.defi_sleeve_budget * (sc.defi_dispersion_shock - sc.exit_slippage_bp / BP_PER_UNIT)
        # - Sleeve 3 (events + contagion hedge): partial offset on hack/contagion crises, mild risk drag otherwise
        events_crisis_pnl = cfg.events_sleeve_budget * (0.20 * sc.btc_single_day_shock + 0.35 * abs(sc.hack_or_contagion_shock) - sc.exit_slippage_bp / BP_PER_UNIT)
        # - Sleeve 4 (on-chain LST/atomic): solvency depeg guard caps depeg loss
        lst_eff_depeg = min(sc.lst_depeg_bp, cfg.lst_max_depeg_veto_bp * 0.60)
        onchain_crisis_pnl = -0.55 * cfg.onchain_arb_sleeve_budget * (lst_eff_depeg / BP_PER_UNIT) * 0.45

        total_capped_pnl = capped_vrp_pnl + defi_crisis_pnl + events_crisis_pnl + onchain_crisis_pnl
        total_uncapped_pnl = uncapped_vrp_pnl + defi_crisis_pnl + events_crisis_pnl + onchain_crisis_pnl

        capped_loss_frac = max(0.0, -total_capped_pnl)
        uncapped_loss_frac = max(0.0, -total_uncapped_pnl)
        wing_protection_saved_pct = total_capped_pnl - total_uncapped_pnl

        survived_capped = capped_loss_frac < insolvency_loss_threshold
        if not survived_capped:
            insolvency_count_capped += 1
        if naked_1x_uncapped_loss >= insolvency_loss_threshold or uncapped_loss_frac >= insolvency_loss_threshold:
            insolvency_count_uncapped += 1

        scenarios.append(
            {
                "crisis_id": sc.crisis_id,
                "date_code": sc.date_code,
                "label": sc.label,
                "btc_single_day_shock": sc.btc_single_day_shock,
                "eth_single_day_shock": sc.eth_single_day_shock,
                "wing_k_put": _clean_float(btc_mtm["k_put"], 6),
                "wing_cap_triggered": bool(wing_cap_triggered),
                "vrp_capped_pnl_pct": _clean_float(capped_vrp_pnl, 6),
                "vrp_uncapped_pnl_pct": _clean_float(uncapped_vrp_pnl, 6),
                "naked_1x_short_vol_loss_pct": _clean_float(min(1.0, naked_1x_uncapped_loss), 6),
                "portfolio_capped_pnl_pct": _clean_float(total_capped_pnl, 6),
                "portfolio_uncapped_pnl_pct": _clean_float(total_uncapped_pnl, 6),
                "portfolio_capped_loss_usd": float(_dec_cents(capped_loss_frac * cap)),
                "wing_protection_saved_pct": _clean_float(wing_protection_saved_pct, 6),
                "survived": bool(survived_capped),
            }
        )

    worst_capped_dd = max(max(0.0, -s["portfolio_capped_pnl_pct"]) for s in scenarios)
    worst_uncapped_dd = max(max(0.0, -s["portfolio_uncapped_pnl_pct"]) for s in scenarios)
    crisis_drawdowns_map = {s["crisis_id"]: _clean_float(max(0.0, -s["portfolio_capped_pnl_pct"]), 6) for s in scenarios}

    return _to_json_safe(
        {
            "crisis_count": len(scenarios),
            "all_seven_survived": bool(insolvency_count_capped == 0),
            "insolvency_count_capped": int(insolvency_count_capped),
            "insolvency_count_uncapped_benchmark": int(insolvency_count_uncapped),
            "wing_caps_prevented_blowup": bool(insolvency_count_capped == 0 and worst_capped_dd < worst_uncapped_dd),
            "worst_capped_drawdown": _clean_float(worst_capped_dd, 6),
            "worst_uncapped_drawdown": _clean_float(worst_uncapped_dd, 6),
            "crisis_drawdowns": crisis_drawdowns_map,
            "scenarios": scenarios,
        }
    )


def run_purged_walk_forward_oos(
    panel: OnChainVrpEventsPanel,
    config: Optional[Union[OnChainVrpEventsConfig, Mapping[str, Any]]] = None,
    *,
    starting_capital_usd: float = 1_000_000.0,
    n_splits: int = 4,
    purge_days: int = 5,
    embargo_days: int = 5,
    min_train_days: int = 90,
) -> Dict[str, Any]:
    """Chronological Purged Walk-Forward OOS evaluation with explicit purge & embargo gaps."""
    cfg = _resolve_config(config)
    total_days = len(panel.bars)
    if total_days < min_train_days + n_splits * (purge_days + 15):
        raise ValueError(f"insufficient panel length ({total_days}d) for purged walk-forward OOS")

    usable_days = total_days - min_train_days
    stride = usable_days // n_splits
    stitched_net: List[float] = []
    stitched_gross: List[float] = []
    folds: List[Dict[str, Any]] = []

    for f_idx in range(n_splits):
        train_end = min_train_days + f_idx * stride - 1
        test_start = train_end + purge_days + 1
        test_end = min(total_days - 1, test_start + max(15, stride - purge_days - embargo_days) - 1)
        if test_start >= total_days - 5:
            break

        # Strict causal prefix slice: bars > test_end do not exist in memory
        prefix_panel = OnChainVrpEventsPanel(
            bars=panel.bars[: test_end + 1],
            defi_universe=panel.defi_universe,
            source_mode=panel.source_mode,
            provenance=panel.provenance,
        )
        sim = simulate_onchain_vrp_events_engine(
            prefix_panel, cfg, starting_capital_usd=starting_capital_usd, live=False
        )
        f_net = sim["daily_net_returns"][test_start : test_end + 1]
        f_gross = sim["daily_gross_returns"][test_start : test_end + 1]
        stitched_net.extend(f_net)
        stitched_gross.extend(f_gross)

        f_stats = compute_return_metrics(f_net, periods_per_year=int(DAYS_PER_YEAR))
        folds.append(
            {
                "fold": f_idx + 1,
                "train_range": [0, train_end],
                "purge_days": int(purge_days),
                "embargo_days": int(embargo_days),
                "test_range": [test_start, test_end],
                "test_days": len(f_net),
                "oos_net_sharpe": f_stats["sharpe"],
                "oos_cumulative_return": f_stats["cumulative_return"],
                "oos_max_drawdown": f_stats["max_drawdown"],
            }
        )

    return _to_json_safe(
        {
            "n_splits": len(folds),
            "purge_days": int(purge_days),
            "embargo_days": int(embargo_days),
            "total_oos_days": len(stitched_net),
            "oos_net_metrics": compute_return_metrics(stitched_net, periods_per_year=int(DAYS_PER_YEAR)),
            "oos_gross_metrics": compute_return_metrics(stitched_gross, periods_per_year=int(DAYS_PER_YEAR)),
            "folds": folds,
        }
    )


def compute_cscv_pbo(
    panel: OnChainVrpEventsPanel,
    config: Optional[Union[OnChainVrpEventsConfig, Mapping[str, Any]]] = None,
    *,
    n_blocks: int = 8,
    starting_capital_usd: float = 1_000_000.0,
) -> Dict[str, Any]:
    """Combinatorially Symmetric Cross-Validation (CSCV) Probability of Backtest Overfitting."""
    base_cfg = _resolve_config(config)
    s_blocks = _require_int(n_blocks, "n_blocks", min_val=4)
    if s_blocks % 2 != 0:
        raise ValueError("n_blocks must be even for symmetric CSCV splits")

    # Deterministic candidate parameter grid spanning VRP threshold & DeFi smoothing
    cand_returns: Dict[str, List[float]] = {}
    base_dict = asdict(base_cfg)
    for ratio_thr in (1.02, 1.05, 1.12, 1.20):
        for ema_a in (0.25, 0.45):
            c_cfg = OnChainVrpEventsConfig(**{**base_dict, "vrp_min_iv_rv_ratio": ratio_thr, "defi_ema_alpha": ema_a})
            c_sim = simulate_onchain_vrp_events_engine(
                panel, c_cfg, starting_capital_usd=starting_capital_usd, live=False
            )
            cand_returns[f"vrp_{ratio_thr:.2f}_ema_{ema_a:.2f}"] = c_sim["daily_net_returns"]

    names = sorted(cand_returns.keys())
    n_models = len(names)
    t_len = min(len(v) for v in cand_returns.values())
    block_len = t_len // s_blocks
    if block_len < 5:
        raise ValueError("insufficient observations per CSCV block")

    # Partition each model's daily returns into S contiguous blocks
    blocks_by_model: List[List[List[float]]] = []
    for nm in names:
        seq = cand_returns[nm][: block_len * s_blocks]
        blocks_by_model.append([seq[b * block_len : (b + 1) * block_len] for b in range(s_blocks)])

    half = s_blocks // 2
    all_idx = list(range(s_blocks))
    overfit_count = 0
    total_combos = 0
    logits: List[float] = []

    def _sr(vals: Sequence[float]) -> float:
        m, s = _sample_mean_std(vals)
        return (m / s) * SQRT_DAYS_PER_YEAR if s > _EPS else 0.0

    for train_blocks in itertools.combinations(all_idx, half):
        train_set = set(train_blocks)
        test_blocks = [b for b in all_idx if b not in train_set]
        is_scores = [
            _sr([x for b in train_blocks for x in blocks_by_model[m][b]])
            for m in range(n_models)
        ]
        oos_scores = [
            _sr([x for b in test_blocks for x in blocks_by_model[m][b]])
            for m in range(n_models)
        ]
        best_is = max(range(n_models), key=lambda m: is_scores[m])
        best_oos_val = oos_scores[best_is]
        # Relative OOS rank in (0, 1)
        below = sum(1 for v in oos_scores if v < best_oos_val)
        equal = sum(1 for v in oos_scores if v == best_oos_val)
        rel_rank = (below + 0.5 * equal) / float(n_models)
        rel_rank = _clamp(rel_rank, 1.0 / (2.0 * n_models), 1.0 - 1.0 / (2.0 * n_models))
        logit = math.log(rel_rank / (1.0 - rel_rank))
        logits.append(logit)
        if logit <= 0.0:
            overfit_count += 1
        total_combos += 1

    pbo = float(overfit_count) / float(max(1, total_combos))
    mean_logit = math.fsum(logits) / float(max(1, len(logits)))
    return _to_json_safe(
        {
            "n_candidates": n_models,
            "n_blocks": s_blocks,
            "n_combinations": total_combos,
            "pbo": _clean_float(pbo, 6),
            "mean_oos_rank_logit": _clean_float(mean_logit, 6),
            "passes_pbo_gate": bool(pbo < 0.50),
        }
    )


def compute_almgren_chriss_capacity_curve(
    daily_gross_returns: Sequence[float],
    *,
    annual_turnover: float,
    effective_adv_usd: float = 280_000_000.0,
    asset_daily_vol: float = 0.038,
    base_fee_bp: float = 4.75,
    half_spread_bp: float = 1.5,
    impact_y_temp: float = DEFAULT_IMPACT_Y_TEMP,
    impact_y_perm: float = DEFAULT_IMPACT_Y_PERM,
    onchain_hard_capacity_usd: float = 5_000_000.0,
    onchain_sleeve_share: float = 0.25,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    target_sharpe: float = 1.0,
) -> Dict[str, Any]:
    """Almgren-Chriss square-root temporary (0.50) + permanent (0.20) AUM capacity scaling curve.

    Explicitly reflects both market-impact decay on liquid options/perp sleeves AND
    the strict hard AUM capacity ceiling (``onchain_hard_capacity_usd``) on Sleeve 4.
    """
    gross = [_require_finite(r, "gross_return") for r in daily_gross_returns]
    turn = _require_non_negative(annual_turnover, "annual_turnover")
    adv = _require_positive(effective_adv_usd, "effective_adv_usd")
    vol_d = _require_non_negative(asset_daily_vol, "asset_daily_vol")
    y_tot = _require_non_negative(impact_y_temp, "impact_y_temp") + _require_non_negative(impact_y_perm, "impact_y_perm")

    mean_g, std_g = _sample_mean_std(gross)
    gross_ann_full = mean_g * DAYS_PER_YEAR
    ann_vol = std_g * SQRT_DAYS_PER_YEAR
    daily_turn = turn / DAYS_PER_YEAR
    fixed_bp = base_fee_bp + half_spread_bp

    points: List[Dict[str, Any]] = []
    for aum in sorted(_require_positive(x, "aum_tier") for x in aum_tiers_usd):
        # Sleeve 4 hard capacity dilution above onchain_hard_capacity_usd
        s4_util = min(1.0, onchain_hard_capacity_usd / max(aum, 1.0))
        eff_gross_ann = gross_ann_full * ((1.0 - onchain_sleeve_share) + onchain_sleeve_share * s4_util)
        q_daily = aum * daily_turn
        pov = q_daily / adv
        sqrt_pov = math.sqrt(max(pov, 0.0))
        temp_bp = BP_PER_UNIT * impact_y_temp * vol_d * sqrt_pov
        perm_bp = BP_PER_UNIT * impact_y_perm * vol_d * sqrt_pov
        total_oneway_bp = fixed_bp + temp_bp + perm_bp
        ann_drag = turn * (total_oneway_bp / BP_PER_UNIT)
        ann_net = eff_gross_ann - ann_drag
        net_sr = (ann_net / ann_vol) if ann_vol > _EPS else 0.0
        points.append(
            {
                "aum_usd": _clean_float(aum, 2),
                "daily_notional_usd": _clean_float(q_daily, 2),
                "participation_rate": _clean_float(pov, 6),
                "onchain_sleeve_utilization": _clean_float(s4_util, 4),
                "temp_impact_bp": _clean_float(temp_bp, 4),
                "perm_impact_bp": _clean_float(perm_bp, 4),
                "total_oneway_cost_bp": _clean_float(total_oneway_bp, 4),
                "annual_cost_drag": _clean_float(ann_drag, 6),
                "annual_net_return": _clean_float(ann_net, 6),
                "net_sharpe": _clean_float(net_sr, 6),
                "above_target_sharpe": bool(net_sr >= target_sharpe),
            }
        )

    def _net_sharpe_at_aum(aum_val: float) -> float:
        if ann_vol <= _EPS:
            return 0.0
        s4_u = min(1.0, onchain_hard_capacity_usd / max(aum_val, 1.0))
        eff_g = gross_ann_full * ((1.0 - onchain_sleeve_share) + onchain_sleeve_share * s4_u)
        pov_v = (aum_val * daily_turn) / adv
        imp_bp = fixed_bp + BP_PER_UNIT * y_tot * vol_d * math.sqrt(max(pov_v, 0.0))
        return (eff_g - turn * (imp_bp / BP_PER_UNIT)) / ann_vol

    mu_zero = gross_ann_full - turn * (fixed_bp / BP_PER_UNIT)
    sr_zero = (mu_zero / ann_vol) if ann_vol > _EPS else 0.0

    def _solve_aum(sr_floor: float) -> float:
        if ann_vol <= _EPS or sr_zero <= sr_floor:
            return 0.0
        if _net_sharpe_at_aum(_MAX_CAPACITY_AUM_USD) >= sr_floor:
            return _MAX_CAPACITY_AUM_USD
        # Strictly monotone decreasing in AUM -> exact deterministic bisection matching piecewise S4 cap
        lo = 1.0
        hi = 100_000.0
        while hi < _MAX_CAPACITY_AUM_USD and _net_sharpe_at_aum(hi) > sr_floor:
            lo = hi
            hi = min(_MAX_CAPACITY_AUM_USD, hi * 2.0)
        if _net_sharpe_at_aum(lo) <= sr_floor:
            return 0.0
        for _ in range(80):
            mid = 0.5 * (lo + hi)
            if _net_sharpe_at_aum(mid) >= sr_floor:
                lo = mid
            else:
                hi = mid
        return min(_MAX_CAPACITY_AUM_USD, max(0.0, lo))

    return _to_json_safe(
        {
            "effective_adv_usd": _clean_float(adv, 2),
            "impact_y_temp": _clean_float(impact_y_temp, 4),
            "impact_y_perm": _clean_float(impact_y_perm, 4),
            "impact_y_total": _clean_float(y_tot, 4),
            "onchain_hard_capacity_usd": _clean_float(onchain_hard_capacity_usd, 2),
            "zero_impact_sharpe": _clean_float(sr_zero, 6),
            "target_sharpe": _clean_float(target_sharpe, 4),
            "breakeven_aum_usd": _clean_float(_solve_aum(target_sharpe), 2),
            "zero_alpha_aum_usd": _clean_float(_solve_aum(0.0), 2),
            "points": points,
        }
    )


# ---------------------------------------------------------------------------
# 8. Deterministic Offline Fixture & Isolated On-Disk Parquet Loader
# ---------------------------------------------------------------------------
def build_onchain_vrp_fixture_panel(
    n_days: int = 420,
    *,
    seed: int = 20261123,
) -> OnChainVrpEventsPanel:
    """Build deterministic multi-regime offline fixture panel for fast CI tests.

    Exercises all 4 sleeves and every risk/safety gate:
      - Positive VRP regimes, low IV/RV (< 1.05) pause windows, > 90th pct BVOL spikes,
        and 3 genuine tail-crash days (> 3.0 sigma) that trigger mandatory OTM wing caps.
      - Global stablecoin supply expansion/contraction waves + cross-sectional DeFi TVL
        vs price fundamental divergences across all 11 DeFi protocols.
      - Scheduled FOMC meetings (every ~45d), CFTC COT positioning cycles across all 7
        macro assets, Fear & Greed extremes (< 20 and > 82), BTC miner hashrate
        capitulation + 30d/60d recovery ribbon, and material DeFi hacks (>= $10M).
      - LST peg discounts with 1 extreme-depeg veto day (> 800 bp) + cross-domain
        atomic arb opportunities with explicit gas & bridge latency.
    """
    n_d = _require_int(n_days, "n_days", min_val=120)
    rng = random.Random(seed)
    start_dt = datetime(2025, 1, 1, tzinfo=timezone.utc)

    # Pre-announced FOMC schedule (~every 45 days)
    fomc_day_indices = set(range(28, n_d + 45, 45))
    # Inject 2 genuine Black-Swan tail crashes (days 135 & 340, outside miner-recovery window)
    # breaching the actual 14-day 3.0-sigma OTM put strike + 1 sub-strike -16.5% correction (day 255)
    crash_days = {135: -0.34, 255: -0.165, 340: -0.34}
    # Inject 2 material DeFi hack events ($35M and $60M)
    hack_days = {160: (35_000_000.0, ("CRV", "SUSHI")), 295: (60_000_000.0, ("GMX", "AAVE"))}
    # Inject 1 extreme LST depeg veto window (> 800 bp)
    lst_veto_day = 210

    btc_px = 68_000.0
    eth_px = 3_200.0
    btc_iv = 0.54
    eth_iv = 0.62
    stable_supply = 185_000_000_000.0
    hashrate = 680_000_000.0
    fg_val = 52.0
    lst_disc_bp = 28.0

    defi_px: Dict[str, float] = {
        "AAVE": 160.0, "COMP": 58.0, "CRV": 0.62, "DYDX": 1.85,
        "GMX": 32.0, "LDO": 2.10, "MKR": 1_850.0, "PENDLE": 4.20,
        "SNX": 2.40, "SUSHI": 1.15, "UNI": 9.80,
    }
    defi_tvl: Dict[str, float] = {
        "AAVE": 14.0e9, "COMP": 2.4e9, "CRV": 2.1e9, "DYDX": 0.45e9,
        "GMX": 0.62e9, "LDO": 26.0e9, "MKR": 6.8e9, "PENDLE": 3.4e9,
        "SNX": 0.55e9, "SUSHI": 0.32e9, "UNI": 5.2e9,
    }
    # Rotating fundamental TVL leadership regime per protocol
    proto_phase: Dict[str, float] = {sym: idx * 0.57 for idx, sym in enumerate(DEFI_TVL_UNIVERSE)}
    # Latent fundamental valuation gap (TVL leads price convergence causally!)
    latent_tvl_edge: Dict[str, float] = {sym: 0.0 for sym in DEFI_TVL_UNIVERSE}

    cot_vals: Dict[str, float] = {c: 0.0 for c in COT_MACRO_COLUMNS}
    bars: List[OnChainVrpDailyBar] = []

    for d in range(n_d):
        cur_dt = start_dt + timedelta(days=d)
        date_str = cur_dt.strftime("%Y-%m-%d")
        ev_ms = int((cur_dt + timedelta(days=1)).timestamp() * 1000)
        arr_ms = ev_ms + 900_000  # +15 min deterministic arrival latency

        # FOMC calendar distances (pre-announced schedule)
        is_fomc = d in fomc_day_indices
        future_fomc = [f for f in fomc_day_indices if f > d]
        past_fomc = [f for f in fomc_day_indices if f <= d]
        days_to_fomc = (min(future_fomc) - d) if future_fomc else None
        days_since_fomc = (d - max(past_fomc)) if past_fomc else None

        # Macro / Event drifts on day d (realized returns responding to prior day's causal cues)
        prev_was_pre_fomc = (d in fomc_day_indices)
        prev_was_post_fomc = ((d - 1) in fomc_day_indices) or ((d - 2) in fomc_day_indices)
        prev_fg_low = fg_val < 20.0
        prev_fg_high = fg_val > 82.0
        in_post_hack_window = any(0 < (d - hd) <= 4 for hd in hack_days)

        # BTC & ETH realized returns (realistic ~44% / 52% RV + 3 tail crash days)
        btc_drift = 0.0001
        eth_drift = 0.0001
        if prev_was_pre_fomc:
            btc_drift += 0.0075
            eth_drift += 0.0068
        elif prev_was_post_fomc:
            btc_drift += 0.0030
            eth_drift += 0.0028
        if prev_fg_low:
            btc_drift += 0.0055
            eth_drift += 0.0045
        elif prev_fg_high:
            btc_drift -= 0.0045
            eth_drift -= 0.0045
        if 205 <= d <= 265:
            # Post-miner-capitulation recovery drift
            btc_drift += 0.0022

        if d in crash_days:
            r_btc = crash_days[d]
            r_eth = crash_days[d] * 1.12
        else:
            r_btc = _clamp(btc_drift + rng.gauss(0.0, 0.0225), -0.075, 0.085)
            r_eth = _clamp(eth_drift + 0.72 * (r_btc - btc_drift) + rng.gauss(0.0, 0.0175), -0.090, 0.095)

        btc_px = max(5_000.0, btc_px * (1.0 + r_btc))
        eth_px = max(250.0, eth_px * (1.0 + r_eth))

        # BVOL IV dynamics: structural VRP (~10-14 vol pts over RV), brief compression & spike regimes
        target_btc_iv = 0.56
        target_eth_iv = 0.65
        if 75 <= d <= 92:
            # Low IV/RV compression window -> triggers IV/RV < 1.05 pause gate
            target_btc_iv = 0.39
            target_eth_iv = 0.44
        elif d in crash_days or any(0 <= (d - cd) <= 7 for cd in crash_days):
            # Post-crash vol spike -> triggers >90th pct BVOL pause gate
            target_btc_iv = 0.96
            target_eth_iv = 1.08
        btc_iv = _clamp(0.84 * btc_iv + 0.16 * target_btc_iv + rng.gauss(0.0, 0.012), 0.28, 1.35)
        eth_iv = _clamp(0.84 * eth_iv + 0.16 * target_eth_iv + rng.gauss(0.0, 0.015), 0.32, 1.50)

        # Stablecoin global supply waves
        st_growth = 0.00055 + 0.0007 * math.sin(2.0 * math.pi * d / 140.0) + rng.gauss(0.0, 0.00045)
        stable_supply = max(80.0e9, stable_supply * math.exp(st_growth))

        # Cross-sectional DeFi TVL & price dynamics:
        # Protocols with rising fundamental TVL ahead of price gradually mean-revert / outperform
        cur_defi_px: Dict[str, float] = {}
        cur_defi_tvl: Dict[str, float] = {}
        cur_defi_fund: Dict[str, float] = {}
        for sym in DEFI_TVL_UNIVERSE:
            cycle = math.sin(2.0 * math.pi * d / 75.0 + proto_phase[sym])
            tvl_chg = 0.0028 * cycle + rng.gauss(0.0, 0.0085)
            if in_post_hack_window:
                tvl_chg -= 0.0045
            defi_tvl[sym] = max(5.0e6, defi_tvl[sym] * math.exp(tvl_chg))

            # Price reacts with causal lag to accumulated fundamental TVL divergence + market beta
            conv_drift = 0.0042 * _clamp(latent_tvl_edge[sym], -1.5, 1.5)
            hack_drag = -0.014 if in_post_hack_window else 0.0
            r_sym = _clamp(0.55 * r_eth + conv_drift + hack_drag + rng.gauss(0.0, 0.018), -0.22, 0.25)
            defi_px[sym] = max(0.05, defi_px[sym] * (1.0 + r_sym))

            # Update latent divergence for future convergence
            latent_tvl_edge[sym] = 0.88 * latent_tvl_edge[sym] + (tvl_chg - r_sym)
            cur_defi_px[sym] = round(defi_px[sym], 4)
            cur_defi_tvl[sym] = round(defi_tvl[sym], 2)
            cur_defi_fund[sym] = round(0.00022 + rng.gauss(0.0, 0.00018), 6)

        # CFTC COT weekly step updates (every 7 days)
        if d % 7 == 0:
            macro_wave = 0.55 * math.sin(2.0 * math.pi * d / 160.0)
            for c in COT_RISK_ON_COLUMNS:
                cot_vals[c] = round(_clamp(0.70 * cot_vals[c] + 0.30 * macro_wave + rng.gauss(0.0, 0.08), -0.9, 0.9), 4)
            for c in COT_SAFE_HAVEN_COLUMNS:
                cot_vals[c] = round(_clamp(0.70 * cot_vals[c] - 0.30 * macro_wave + rng.gauss(0.0, 0.08), -0.9, 0.9), 4)

        # Fear & Greed cycles with explicit capitulation (< 20) & euphoria (> 82) windows
        if 136 <= d <= 146 or 256 <= d <= 264:
            fg_target = 14.0
        elif 45 <= d <= 55 or 305 <= d <= 315:
            fg_target = 88.0
        else:
            fg_target = 52.0 + 16.0 * math.sin(2.0 * math.pi * d / 95.0)
        fg_val = _clamp(0.65 * fg_val + 0.35 * fg_target + rng.gauss(0.0, 3.2), 5.0, 96.0)

        # BTC hashrate: miner capitulation dip around days 150-198, then recovery crossover at ~day 205
        if 150 <= d <= 198:
            h_target = 590_000_000.0
        elif d > 198:
            h_target = 740_000_000.0 + 600_000.0 * (d - 198)
        else:
            h_target = 690_000_000.0
        hashrate = max(100_000_000.0, 0.88 * hashrate + 0.12 * h_target + rng.gauss(0.0, 9_000_000.0))

        # Hacks
        h_usd, h_syms = hack_days.get(d, (0.0, ()))

        # LST peg discount & cross-domain atomic arb telemetry
        if d == lst_veto_day:
            lst_disc_bp = 920.0  # Exercises > 800 bp depeg solvency veto
        else:
            lst_disc_bp = _clamp(0.80 * lst_disc_bp + 0.20 * 24.0 + rng.gauss(0.0, 6.5), 2.0, 140.0)
        atomic_edge = max(0.0, 13.5 + 4.5 * math.sin(2.0 * math.pi * d / 37.0) + rng.gauss(0.0, 3.2))

        bars.append(
            OnChainVrpDailyBar(
                date_utc=date_str,
                event_ts_ms=ev_ms,
                arrival_ts_ms=arr_ms,
                btc_close=round(btc_px, 2),
                eth_close=round(eth_px, 2),
                btc_bvol_iv=round(btc_iv, 5),
                eth_bvol_iv=round(eth_iv, 5),
                btc_funding_daily=round(0.00028 + rng.gauss(0.0, 0.00018), 6),
                eth_funding_daily=round(0.00030 + rng.gauss(0.0, 0.00020), 6),
                stablecoin_supply_usd=round(stable_supply, 2),
                defi_prices=cur_defi_px,
                defi_tvl_usd=cur_defi_tvl,
                defi_funding_daily=cur_defi_fund,
                cot_positioning=dict(cot_vals),
                is_fomc_day=is_fomc,
                days_to_next_fomc=days_to_fomc,
                days_since_last_fomc=days_since_fomc,
                fear_greed=round(fg_val, 2),
                btc_hashrate=round(hashrate, 2),
                hack_usd_today=float(h_usd),
                hack_symbols_today=h_syms,
                lst_peg_discount_bp=round(lst_disc_bp, 2),
                lst_staking_apr=0.036,
                lst_unstake_days=4.5,
                lst_quote_observed=True,
                atomic_arb_edge_bp=round(atomic_edge, 2),
                gas_cost_usd=round(max(1.2, 3.5 + rng.gauss(0.0, 0.8)), 2),
                bridge_latency_hours=0.5,
                onchain_pool_depth_usd=2_400_000.0,
                data_stale_or_corrupt=False,
            )
        )

    return OnChainVrpEventsPanel(
        bars=tuple(bars),
        defi_universe=DEFI_TVL_UNIVERSE,
        source_mode="FIXTURE_OFFLINE",
        provenance={
            "generator": "build_onchain_vrp_fixture_panel",
            "seed": int(seed),
            "n_days": n_d,
            "is_live_data": False,
        },
    )


def load_onchain_vrp_events_panel_from_disk(
    root: Union[str, Path],
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    protocols: Optional[Sequence[str]] = None,
    cot_arrival_lag_days: int = 3,
    llama_arrival_lag_days: int = 1,
    max_staleness_days: int = 2,
) -> OnChainVrpEventsPanel:
    """Isolated on-disk parquet loader matching exact APEX repository data schemas.

    Lazy-imports ``pandas`` strictly inside this function so the top-level module
    remains 100% pure Python standard library.

    Real on-disk schemas supported:
      - ``data/binance_bvol/{BTC,ETH}.parquet``: column ``iv`` in percentage points
        (divided by ``100.0`` -> annualized decimal IV).
      - ``data/llama/stable.parquet``: column ``supply`` (global stablecoin USD supply),
        shifted by ``+llama_arrival_lag_days`` (default +1d publication lag) and
        forward-filled strictly within ``max_staleness_days`` (``<= 2`` days; ``None`` beyond).
      - ``data/llama/tvl/<SYM>.parquet``: column ``tvl`` (USD; falls back ``MKR -> SKY``),
        shifted by ``+llama_arrival_lag_days`` (default +1d publication lag) and
        forward-filled strictly within ``max_staleness_days`` (``<= 2`` days; ``None`` beyond).
      - ``data/events/cot.parquet``: columns ``SPY, QQQ, EWJ, TLT, GLD, SLV, CPER``
        shifted forward by ``cot_arrival_lag_days`` (default +3d CFTC Tue->Fri lag).
      - ``data/events/fomc.parquet``: DatetimeIndex of FOMC meetings, column ``decision``.
      - ``data/events/fear_greed.parquet``: column ``value``.
      - ``data/events/hashrate.parquet``: column ``value``.
      - ``data/events/hacks.parquet``: columns ``date, symbol, usd, name`` (unsorted).
      - Optional ``data/onchain/lst_quotes.parquet``: real observed LST quotes
        (``lst_peg_discount_bp``, ``lst_staking_apr``, ``lst_unstake_days``,
        ``onchain_pool_depth_usd``). NEVER synthesized when absent: missing files
        emit ``lst_quote_observed=False`` and ``None`` fields so Sleeve 4 fails closed.
      - Daily prices from ``data/hl/d1/<SYM>.parquet`` (column ``c``) with fallback
        to ``data/universe/<SYM>USDT.parquet`` (columns ``close``, ``funding``).
    """
    import pandas as pd  # Lazy import isolated strictly inside disk loader

    cot_lag = _require_int(cot_arrival_lag_days, "cot_arrival_lag_days", min_val=0)
    llama_lag = _require_int(llama_arrival_lag_days, "llama_arrival_lag_days", min_val=1)
    stale_cap = _require_int(max_staleness_days, "max_staleness_days", min_val=0)
    if stale_cap > 2:
        raise ValueError(f"max_staleness_days must be <= 2 for fail-closed DeFi telemetry, got {stale_cap}")

    root_path = Path(root)
    data_dir = root_path / "data"
    if not data_dir.is_dir():
        raise FileNotFoundError(f"APEX data directory not found at {data_dir}")

    def _norm_dt_series(df: Any, col: str) -> Any:
        if col not in df.columns:
            raise ValueError(f"Expected column {col!r} in parquet; found {list(df.columns)}")
        s = df[col].copy()
        idx = pd.DatetimeIndex(pd.to_datetime(s.index))
        if idx.tz is not None:
            idx = idx.tz_convert("UTC").tz_localize(None)
        s.index = idx.normalize()
        s = s[~s.index.duplicated(keep="last")].sort_index()
        return s

    def _align_bounded_lagged_series(
        s: Any,
        target_idx: Any,
        *,
        lag_days: int,
        staleness_days: int,
        require_positive: bool = True,
    ) -> Any:
        clean = pd.to_numeric(s, errors="coerce")
        valid_mask = clean.notna() & clean.map(lambda x: math.isfinite(float(x)))
        if require_positive:
            valid_mask = valid_mask & (clean > 0.0)
        clean = clean[valid_mask].copy()
        if clean.empty:
            return pd.Series(float("nan"), index=target_idx, dtype=float)
        clean.index = clean.index + pd.Timedelta(days=lag_days)
        clean = clean[~clean.index.duplicated(keep="last")].sort_index()
        return clean.reindex(
            target_idx,
            method="ffill",
            tolerance=pd.Timedelta(days=staleness_days),
        )

    def _read_price_and_funding(sym: str) -> Tuple[Any, Any]:
        hl_p = data_dir / "hl" / "d1" / f"{sym}.parquet"
        univ_p = data_dir / "universe" / f"{sym}USDT.parquet"
        px_s = None
        fund_s = None
        if hl_p.is_file():
            hl_df = pd.read_parquet(hl_p)
            col = "c" if "c" in hl_df.columns else ("close" if "close" in hl_df.columns else None)
            if col is not None:
                px_s = _norm_dt_series(hl_df, col)
        if univ_p.is_file():
            u_df = pd.read_parquet(univ_p)
            if px_s is None and "close" in u_df.columns:
                px_s = _norm_dt_series(u_df, "close")
            if "funding" in u_df.columns:
                fund_s = _norm_dt_series(u_df, "funding")
        return px_s, fund_s

    # 1. Required BVOL IV (percentage points -> divide by 100.0!)
    btc_bvol_p = data_dir / "binance_bvol" / "BTC.parquet"
    eth_bvol_p = data_dir / "binance_bvol" / "ETH.parquet"
    if not btc_bvol_p.is_file() or not eth_bvol_p.is_file():
        raise FileNotFoundError("Missing required data/binance_bvol/{BTC,ETH}.parquet files")
    btc_iv_s = _norm_dt_series(pd.read_parquet(btc_bvol_p), "iv") / 100.0
    eth_iv_s = _norm_dt_series(pd.read_parquet(eth_bvol_p), "iv") / 100.0

    # 2. Required BTC & ETH daily closes
    btc_px_s, btc_fund_s = _read_price_and_funding("BTC")
    eth_px_s, eth_fund_s = _read_price_and_funding("ETH")
    if btc_px_s is None or eth_px_s is None:
        raise FileNotFoundError("Missing daily BTC/ETH price parquet under data/hl/d1 or data/universe")

    # Align master daily index onto common BTC/ETH price + BVOL dates
    common_idx = btc_px_s.index.intersection(eth_px_s.index).intersection(btc_iv_s.index).intersection(eth_iv_s.index)
    common_idx = common_idx.sort_values()
    if start_date is not None:
        common_idx = common_idx[common_idx >= pd.Timestamp(start_date).normalize()]
    if end_date is not None:
        common_idx = common_idx[common_idx <= pd.Timestamp(end_date).normalize()]
    if len(common_idx) < 2:
        raise ValueError(f"Insufficient aligned daily dates ({len(common_idx)}) across BVOL and BTC/ETH prices")

    # 3. Stablecoin global supply (+llama_lag publication lag, bounded forward-fill <= max_staleness_days)
    stable_p = data_dir / "llama" / "stable.parquet"
    if stable_p.is_file():
        stable_s = _align_bounded_lagged_series(
            _norm_dt_series(pd.read_parquet(stable_p), "supply"),
            common_idx,
            lag_days=llama_lag,
            staleness_days=stale_cap,
            require_positive=True,
        )
    else:
        stable_s = pd.Series(float("nan"), index=common_idx, dtype=float)

    # 4. DeFi Protocol TVLs & Prices (+llama_lag publication lag, bounded forward-fill <= max_staleness_days)
    proto_list = tuple(sorted({str(p).upper() for p in (protocols or DEFI_TVL_UNIVERSE)}))
    defi_px_map: Dict[str, Any] = {}
    defi_tvl_map: Dict[str, Any] = {}
    defi_fund_map: Dict[str, Any] = {}
    loaded_tvl: List[str] = []
    missing_tvl: List[str] = []

    for sym in proto_list:
        p_s, f_s = _read_price_and_funding(sym)
        if p_s is not None:
            defi_px_map[sym] = p_s.reindex(common_idx)
        if f_s is not None:
            defi_fund_map[sym] = f_s.reindex(common_idx).fillna(0.0)

        tvl_p = data_dir / "llama" / "tvl" / f"{sym}.parquet"
        if not tvl_p.is_file() and sym in DEFI_TVL_FALLBACK_ALIASES:
            alt = data_dir / "llama" / "tvl" / f"{DEFI_TVL_FALLBACK_ALIASES[sym]}.parquet"
            if alt.is_file():
                tvl_p = alt
        if tvl_p.is_file():
            t_df = pd.read_parquet(tvl_p)
            t_col = "tvl" if "tvl" in t_df.columns else t_df.columns[0]
            defi_tvl_map[sym] = _align_bounded_lagged_series(
                _norm_dt_series(t_df, t_col),
                common_idx,
                lag_days=llama_lag,
                staleness_days=stale_cap,
                require_positive=True,
            )
            loaded_tvl.append(sym)
        else:
            missing_tvl.append(sym)

    # 4b. Optional real observed LST quote archive (NEVER synthesized when absent!)
    lst_quotes_p = data_dir / "onchain" / "lst_quotes.parquet"
    lst_aligned: Dict[str, Any] = {}
    lst_quotes_loaded = False
    if lst_quotes_p.is_file():
        lq_df = pd.read_parquet(lst_quotes_p)
        req_lst_cols = ("lst_peg_discount_bp", "lst_staking_apr", "lst_unstake_days", "onchain_pool_depth_usd")
        if all(col in lq_df.columns for col in req_lst_cols):
            for col in ("lst_peg_discount_bp", "lst_staking_apr", "lst_unstake_days", "onchain_pool_depth_usd", "gas_cost_usd", "bridge_latency_hours"):
                if col in lq_df.columns:
                    lst_aligned[col] = _align_bounded_lagged_series(
                        _norm_dt_series(lq_df, col),
                        common_idx,
                        lag_days=0,
                        staleness_days=stale_cap,
                        require_positive=(col in ("lst_unstake_days", "onchain_pool_depth_usd")),
                    )
            lst_quotes_loaded = True

    # 5. Events: COT (shifted by arrival lag!), FOMC, Fear & Greed, Hashrate, Hacks
    cot_p = data_dir / "events" / "cot.parquet"
    cot_df = None
    if cot_p.is_file():
        raw_cot = pd.read_parquet(cot_p)
        c_idx = pd.DatetimeIndex(pd.to_datetime(raw_cot.index))
        if c_idx.tz is not None:
            c_idx = c_idx.tz_convert("UTC").tz_localize(None)
        # Apply causal CFTC publication arrival lag (+3d Tue->Fri release)
        raw_cot = raw_cot.copy()
        raw_cot.index = c_idx.normalize() + pd.Timedelta(days=cot_lag)
        raw_cot = raw_cot[~raw_cot.index.duplicated(keep="last")].sort_index()
        cot_cols = [c for c in COT_MACRO_COLUMNS if c in raw_cot.columns]
        if cot_cols:
            cot_df = raw_cot[cot_cols].reindex(common_idx, method="ffill")

    fomc_p = data_dir / "events" / "fomc.parquet"
    fomc_dates_sorted: List[Any] = []
    if fomc_p.is_file():
        f_df = pd.read_parquet(fomc_p)
        f_idx = pd.DatetimeIndex(pd.to_datetime(f_df.index))
        if f_idx.tz is not None:
            f_idx = f_idx.tz_convert("UTC").tz_localize(None)
        if "decision" in f_df.columns:
            f_idx = f_idx[f_df["decision"].fillna(0).astype(float) != 0.0]
        fomc_dates_sorted = sorted(set(f_idx.normalize().tolist()))

    fg_p = data_dir / "events" / "fear_greed.parquet"
    fg_s = (
        _norm_dt_series(pd.read_parquet(fg_p), "value").reindex(common_idx, method="ffill").fillna(50.0)
        if fg_p.is_file()
        else pd.Series(50.0, index=common_idx)
    )

    hash_p = data_dir / "events" / "hashrate.parquet"
    hash_s = (
        _norm_dt_series(pd.read_parquet(hash_p), "value").reindex(common_idx, method="ffill").fillna(0.0)
        if hash_p.is_file()
        else pd.Series(0.0, index=common_idx)
    )

    hacks_by_date: Dict[str, Tuple[float, Tuple[str, ...]]] = {}
    hacks_p = data_dir / "events" / "hacks.parquet"
    if hacks_p.is_file():
        h_df = pd.read_parquet(hacks_p)
        if "date" in h_df.columns and "usd" in h_df.columns:
            h_df = h_df.copy()
            h_dt = pd.to_datetime(h_df["date"], errors="coerce")
            if getattr(h_dt.dt, "tz", None) is not None:
                h_dt = h_dt.dt.tz_convert("UTC").dt.tz_localize(None)
            h_df["_d"] = h_dt.dt.strftime("%Y-%m-%d")
            for d_key, grp in h_df.dropna(subset=["_d"]).groupby("_d"):
                usd_vals = [float(v) for v in grp["usd"].tolist() if _is_finite_number(v) and float(v) > 0.0]
                tot_usd = math.fsum(usd_vals)
                syms_set = sorted(
                    {
                        str(s).strip().upper()
                        for s in (grp["symbol"].tolist() if "symbol" in grp.columns else [])
                        if s is not None and str(s).strip() and str(s).strip().lower() != "nan"
                    }
                )
                if tot_usd > 0.0:
                    hacks_by_date[str(d_key)] = (tot_usd, tuple(syms_set))

    btc_fund_al = btc_fund_s.reindex(common_idx).fillna(0.0) if btc_fund_s is not None else pd.Series(0.0, index=common_idx)
    eth_fund_al = eth_fund_s.reindex(common_idx).fillna(0.0) if eth_fund_s is not None else pd.Series(0.0, index=common_idx)

    # Assemble strictly validated daily bars
    bars: List[OnChainVrpDailyBar] = []
    fomc_set = set(fomc_dates_sorted)
    for ts in common_idx:
        d_str = ts.strftime("%Y-%m-%d")
        ev_ms = _date_close_ts_ms(d_str)
        arr_ms = ev_ms + 900_000

        btc_c = float(btc_px_s.loc[ts])
        eth_c = float(eth_px_s.loc[ts])
        b_iv = float(btc_iv_s.loc[ts])
        e_iv = float(eth_iv_s.loc[ts])
        corrupt = not (
            _is_finite_number(btc_c) and btc_c > 0.0
            and _is_finite_number(eth_c) and eth_c > 0.0
            and _is_finite_number(b_iv) and b_iv > 0.0
            and _is_finite_number(e_iv) and e_iv > 0.0
        )

        # Known-at-t FOMC schedule distances
        is_fomc = ts in fomc_set
        days_to_next: Optional[int] = None
        days_since_last: Optional[int] = None
        for f_dt in fomc_dates_sorted:
            delta_d = (f_dt - ts).days
            if delta_d > 0:
                if delta_d <= 90:
                    days_to_next = int(delta_d)
                break
            else:
                days_since_last = int(-delta_d)

        d_px: Dict[str, float] = {}
        d_tvl: Dict[str, Optional[float]] = {}
        d_fund: Dict[str, float] = {}
        for sym in proto_list:
            if sym in defi_px_map:
                v = defi_px_map[sym].loc[ts]
                if _is_finite_number(v) and float(v) > 0.0:
                    d_px[sym] = float(v)
            if sym in defi_tvl_map:
                v = defi_tvl_map[sym].loc[ts]
                d_tvl[sym] = float(v) if (_is_finite_number(v) and float(v) > 0.0) else None
            else:
                d_tvl[sym] = None
            if sym in defi_fund_map:
                v = defi_fund_map[sym].loc[ts]
                if _is_finite_number(v):
                    d_fund[sym] = float(v)

        cot_row: Dict[str, float] = {}
        if cot_df is not None:
            for c in cot_df.columns:
                v = cot_df.loc[ts, c]
                if _is_finite_number(v):
                    cot_row[c] = float(v)

        hack_usd, hack_syms = hacks_by_date.get(d_str, (0.0, ()))
        b_f = float(btc_fund_al.loc[ts])
        e_f = float(eth_fund_al.loc[ts])
        st_raw = stable_s.loc[ts]
        st_val: Optional[float] = float(st_raw) if (_is_finite_number(st_raw) and float(st_raw) > 0.0) else None

        # Real observed LST telemetry ONLY when on-disk LST quote file exists and is fresh;
        # NEVER synthesize baseline constants when absent.
        lst_disc: Optional[float] = None
        lst_apr: Optional[float] = None
        lst_u_days: Optional[float] = None
        pool_depth: Optional[float] = None
        gas_usd: Optional[float] = None
        bridge_h: Optional[float] = None
        lst_obs = False
        if lst_quotes_loaded:
            d_v = lst_aligned["lst_peg_discount_bp"].loc[ts]
            a_v = lst_aligned["lst_staking_apr"].loc[ts]
            u_v = lst_aligned["lst_unstake_days"].loc[ts]
            p_v = lst_aligned["onchain_pool_depth_usd"].loc[ts]
            if (
                _is_finite_number(d_v)
                and _is_finite_number(a_v)
                and _is_finite_number(u_v)
                and float(u_v) > 0.0
                and _is_finite_number(p_v)
                and float(p_v) > 0.0
            ):
                lst_disc = float(d_v)
                lst_apr = float(a_v)
                lst_u_days = float(u_v)
                pool_depth = float(p_v)
                lst_obs = True
                if "gas_cost_usd" in lst_aligned and _is_finite_number(lst_aligned["gas_cost_usd"].loc[ts]):
                    gas_usd = float(lst_aligned["gas_cost_usd"].loc[ts])
                if "bridge_latency_hours" in lst_aligned and _is_finite_number(lst_aligned["bridge_latency_hours"].loc[ts]):
                    bridge_h = float(lst_aligned["bridge_latency_hours"].loc[ts])

        bars.append(
            OnChainVrpDailyBar(
                date_utc=d_str,
                event_ts_ms=ev_ms,
                arrival_ts_ms=arr_ms,
                btc_close=btc_c if _is_finite_number(btc_c) and btc_c > 0.0 else 0.0,
                eth_close=eth_c if _is_finite_number(eth_c) and eth_c > 0.0 else 0.0,
                btc_bvol_iv=b_iv if _is_finite_number(b_iv) and b_iv > 0.0 else 0.0,
                eth_bvol_iv=e_iv if _is_finite_number(e_iv) and e_iv > 0.0 else 0.0,
                btc_funding_daily=b_f if _is_finite_number(b_f) else 0.0,
                eth_funding_daily=e_f if _is_finite_number(e_f) else 0.0,
                stablecoin_supply_usd=st_val,
                defi_prices=d_px,
                defi_tvl_usd=d_tvl,
                defi_funding_daily=d_fund,
                cot_positioning=cot_row,
                is_fomc_day=is_fomc,
                days_to_next_fomc=days_to_next,
                days_since_last_fomc=days_since_last,
                fear_greed=float(fg_s.loc[ts]) if _is_finite_number(fg_s.loc[ts]) else 50.0,
                btc_hashrate=float(hash_s.loc[ts]) if _is_finite_number(hash_s.loc[ts]) else 0.0,
                hack_usd_today=float(hack_usd),
                hack_symbols_today=hack_syms,
                lst_peg_discount_bp=lst_disc,
                lst_staking_apr=lst_apr,
                lst_unstake_days=lst_u_days,
                lst_quote_observed=lst_obs,
                atomic_arb_edge_bp=0.0,
                gas_cost_usd=gas_usd,
                bridge_latency_hours=bridge_h,
                onchain_pool_depth_usd=pool_depth,
                data_stale_or_corrupt=corrupt,
            )
        )

    return OnChainVrpEventsPanel(
        bars=tuple(bars),
        defi_universe=proto_list,
        source_mode="DISK_PARQUET",
        provenance={
            "loader": "load_onchain_vrp_events_panel_from_disk",
            "date_start": bars[0].date_utc,
            "date_end": bars[-1].date_utc,
            "n_bars": len(bars),
            "loaded_tvl_protocols": loaded_tvl,
            "missing_tvl_protocols": missing_tvl,
            "cot_arrival_lag_days": int(cot_lag),
            "llama_arrival_lag_days": int(llama_lag),
            "max_staleness_days": int(stale_cap),
            "lst_quotes_loaded": bool(lst_quotes_loaded),
            "fomc_meetings_loaded": len(fomc_dates_sorted),
            "hack_days_loaded": len(hacks_by_date),
            "is_live_data": False,
        },
    )


# ---------------------------------------------------------------------------
# 9. Complete Institutional Benchmark Summary Builder
# ---------------------------------------------------------------------------
def build_onchain_vrp_events_summary(
    panel: Optional[OnChainVrpEventsPanel] = None,
    config: Optional[Union[OnChainVrpEventsConfig, Mapping[str, Any]]] = None,
    *,
    starting_capital_usd: float = 1_000_000.0,
    n_days: int = 420,
    seed: int = 20261123,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete institutional benchmark proof summary for APEX Wave 17 Engine #7."""
    assert_paper_shadow_only(live=live)
    cfg = _resolve_config(config)
    cap0 = _require_positive(starting_capital_usd, "starting_capital_usd")
    active_panel = panel if panel is not None else build_onchain_vrp_fixture_panel(n_days=n_days, seed=seed)

    base_sim = simulate_onchain_vrp_events_engine(
        active_panel, cfg, cost_mult=1.0, starting_capital_usd=cap0, live=False
    )
    lookahead = verify_onchain_vrp_lookahead_invariance(active_panel, cfg, seed=seed)
    cost_stress = run_cost_stress_ladder(active_panel, cfg, starting_capital_usd=cap0)
    seven_crises = evaluate_seven_crypto_crises(cfg, starting_capital_usd=cap0)
    purged_wf = run_purged_walk_forward_oos(active_panel, cfg, starting_capital_usd=cap0)
    cscv = compute_cscv_pbo(active_panel, cfg, starting_capital_usd=cap0)
    capacity = compute_almgren_chriss_capacity_curve(
        base_sim["daily_gross_returns"],
        annual_turnover=float(base_sim["annual_turnover"]),
        onchain_hard_capacity_usd=cfg.onchain_hard_capacity_usd,
        onchain_sleeve_share=cfg.onchain_arb_sleeve_budget
        / max(
            cfg.vrp_sleeve_budget
            + cfg.defi_sleeve_budget
            + cfg.events_sleeve_budget
            + cfg.onchain_arb_sleeve_budget,
            _EPS,
        ),
    )

    sleeve_summary = {
        s_name: {k: v for k, v in s_info.items() if k != "daily_net_returns"}
        for s_name, s_info in base_sim["sleeve_attribution"].items()
    }

    summary: Dict[str, Any] = {
        "engine": "onchain_defi_vrp_events_engine",
        "wave": "Wave 17 Engine #7",
        "title": "Options Variance Risk Premium (BVOL IV-RV w/ Capped Wings), On-Chain DeFi TVL/Stablecoin Flow & Macro-Crypto Event Calendar Engine",
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "provenance_tier": PROVENANCE_TIER_OFFLINE,
        "is_live_data": False,
        "live_claims": False,
        "as_of_utc": f"{active_panel.bars[-1].date_utc}T00:00:00Z",
        "source_mode": active_panel.source_mode,
        "venue_fee_schedules": VENUE_FEE_SCHEDULES,
        "config": cfg.to_dict(),
        "baseline_1x": {
            "n_bars": base_sim["n_bars"],
            "starting_capital_usd": base_sim["starting_capital_usd"],
            "final_nav_usd": base_sim["final_nav_usd"],
            "nav_accounting": base_sim["nav_accounting"],
            "cost_breakdown_usd": base_sim["cost_breakdown_usd"],
            "net_metrics": base_sim["net_metrics"],
            "gross_metrics": base_sim["gross_metrics"],
            "meucci_enb": base_sim["meucci_enb"],
            "max_pairwise_sleeve_corr": base_sim["max_pairwise_sleeve_corr"],
            "btc_beta": base_sim["btc_beta"],
            "annual_turnover": base_sim["annual_turnover"],
            "total_trades": base_sim["total_trades"],
            "wing_cap_activations": base_sim["wing_cap_activations"],
            "diagnostics": base_sim["diagnostics"],
            "sleeve_attribution": sleeve_summary,
            "prefix_sha256_16": base_sim["prefix_sha256_16"],
        },
        "lookahead_invariance_proof": lookahead,
        "cost_stress_ladder": cost_stress,
        "seven_crypto_crises": seven_crises,
        "purged_walk_forward_oos": purged_wf,
        "statistical_discipline": {
            "n_trials": FIRM_REGISTRY_TRIALS,
            "firm_sr_sd": FIRM_SR_SD,
            "psr": base_sim["net_metrics"]["psr"],
            "dsr": base_sim["net_metrics"]["dsr"],
            "expected_max_sharpe_ann": base_sim["net_metrics"]["expected_max_sharpe_ann"],
            "cscv_pbo": cscv,
        },
        "almgren_chriss_capacity": capacity,
    }
    summary["summary_sha256"] = _sha256_hex(summary)
    summary["summary_sha256_16"] = summary["summary_sha256"][:16]
    return _to_json_safe(summary)


WAVE33_INFRA_UPGRADED = True


def _wave33_box_multiplier(stress_bp: Decimal) -> Decimal:
    """R2 thresholds use the box spread over the Treasury bill rate."""
    if stress_bp >= 130:
        return Decimal("0.25")
    if stress_bp >= 100:
        return Decimal("0.50")
    if stress_bp >= 60:
        return Decimal("0.75")
    return Decimal(1)


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Screen European box-financed VRP with fully covered long wings.

    Quantities refer to the same expiry and multiplier. The snapshot supplies
    both normalized event entropy scores, R2 box stress and the Drift veto.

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

    def flag(key):
        value = snapshot[key]
        if type(value) is not bool:
            raise ValueError(key)
        return value

    try:
        style = snapshot["exercise_style"]
        if type(style) is not str or style != "european":
            return {"allowed": False, "reason": "EUROPEAN_ONLY"}
        short_qty = number("short_qty", 0)
        put_wings = number("put_wing_qty", 0)
        call_wings = number("call_wing_qty", 0)
        stress = number("box_stress_bp")
        macro = number("macro_entropy", 0, 1)
        weather = number("weather_entropy", 0, 1)
        limit = number("entropy_limit", 0, 1)
        drift_veto = flag("drift_veto")
        gross = number("gross_vrp_bp")
        cost = number("hedge_cost_bp", 0)
        if short_qty == 0:
            raise ValueError("short_qty")
        if drift_veto:
            return {"allowed": False, "reason": "DRIFT_BLOCKED"}
        if min(put_wings, call_wings) < short_qty:
            return {"allowed": False, "reason": "UNCOVERED_WINGS"}
        if max(macro, weather) >= limit:
            return {"allowed": False, "reason": "ENTROPY_HALT"}
        if stress >= 100:
            return {"allowed": False, "reason": "R2_BOX_STRESS"}
        net = gross - cost
        return {
            "allowed": net > 0, "reason": "PASS" if net > 0 else "NONPOSITIVE_VRP",
            "net_vrp_bp": net, "size_multiplier": _wave33_box_multiplier(stress),
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
