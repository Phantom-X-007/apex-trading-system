"""APEX Wave 17 Engine #6 — Spot-vs-Perp Cash-and-Carry Basis & Exchange Listing/Delisting/Leverage Notice Event Alpha Engine.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §5, §6)
================================================================================

1. Economic Mechanism, Scope & Constitutional Safety Boundaries
   - Combines three strictly causal, orthogonal structural and event-driven
     crypto alpha sleeves operating over Binance Spot + Binance USD-M Perp
     OHLCV, 8-hour funding settlements, and exchange announcement notices:
       1) ``spot_perp_cash_and_carry``:
          Delta-neutral long spot / short perp cash-and-carry (plus reverse
          short spot / long perp basis capture when perp trades at a steep
          discount net of short-spot borrow) across Top-80+ scale-matched
          overlapping spot+perp markets. Enters strictly when expected
          basis convergence + trailing funding income over the expected
          holding horizon clears explicit 2-leg crossing friction (spot
          10 bp base / 4 bp VIP + perp 4.5 bp + spot/perp half-spreads +
          tier slippage + short-spot borrow on reverse legs).
       2) ``delisting_notice_short_event``:
          Causal event-driven, BTC-beta-hedged short on exchange futures
          delisting, spot delisting, and optional monitoring-tag notices
          strictly after ``announcement_ts_ms <= decision_ts_ms``, held over
          the post-announcement liquidation window ``[0, T+5d]`` with a hard
          pre-delist exit buffer before scheduled settlement, strict daily
          quote-volume floor, explicit short-borrow scarcity surcharge,
          adverse squeeze stop-loss, and causal 30d rolling BTC-beta hedge.
       3) ``listing_leverage_tier_event``:
          Causal event sleeve on exchange perpetual/spot new listings and
          leverage-tier expansions/compressions strictly after
          ``announcement_ts_ms <= decision_ts_ms``:
            - Initial liquidity repricing long on new listings / leverage
              expansions (``after > before``),
            - Post-hype mean-reversion short after parabolic listing runups
              or overheated funding,
            - Forced-deleveraging short on leverage-tier compressions
              (``after < before``),
          with strict per-event position cap (``<= 4%`` of NAV), cost gate,
          liquidity floor, and causal BTC-beta hedge.
   - Constitutional safety locks (fail closed with ``PermissionError``):
       ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
       ``LIVE_ORDER_CAPABLE = False`` / ``live_order_capable = False``
       ``FEE_SCHEDULE_VERIFIED = False`` (docs/GROUND_TRUTH.md §1.1–§1.2)
   - Purity & Isolation:
       - Top-level imports are 100% pure Python standard library ONLY.
       - Optional lazy ``pandas`` import is strictly confined inside the
         isolated disk loader ``load_spot_basis_notices_panel_from_disk``.
       - Zero network calls, zero ``datetime.now()`` wall-clock calls inside
         pure signal/simulation functions, zero credentials or signing paths.
       - Strict RFC-8259 JSON serialization (``allow_nan=False``) everywhere.

2. Clock Domains, Open-Labelled Bar Availability & Notice Causality (§2, §6.1)
   - Daily bars are open-labelled in naive UTC (``YYYY-MM-DD 00:00:00 UTC``):
       bar_open_ts_ms[t]  = epoch_ms(date[t] 00:00:00 UTC)
       bar_close_ts_ms[t] = bar_open_ts_ms[t] + 86_400_000
   - Decision clock at bar ``t`` close:
       decision_ts_ms[t] = bar_close_ts_ms[t]
     Data arrival latency is explicit (``arrival_ts_ms >= bar_close_ts_ms``
     for market bars; ``arrival_ts_ms >= announcement_ts_ms`` for notices).
     A market bar ``t`` is usable at ``decision_ts_ms[t]`` IF AND ONLY IF
     ``arrival_ts_ms[t] <= decision_ts_ms[t]`` (zero post-decision tolerance;
     unarrived bars fail closed and cannot drive a fill at ``decision_ts_ms[t]``).
   - A notice ``e`` is causally visible at bar ``t`` IF AND ONLY IF:
       e.announcement_ts_ms <= decision_ts_ms[t]
       AND e.arrival_ts_ms  <= decision_ts_ms[t]
     Notice fields (including any scheduled effective/delist date parsed from
     the notice title) are NEVER inspected prior to visibility.
   - Strictly lagged execution & liquidity realism:
       Target weights ``w[t]`` decided at day ``t`` close (using ONLY arrived
       bars ``<= t`` and notices visible at ``decision_ts_ms[t]``) execute at
       bar ``t`` close (or bar ``t + signal_lag`` under delayed-execution
       stress) and become ``held[t + 1]``, earning bar ``t + 1`` spot/perp
       returns, daily funding settlement, and borrow carry. NEW openings and
       risk increases are strictly rejected whenever quote volume / executable
       liquidity is missing, non-finite, or ``<= 0``; risk-reducing closes
       remain permitted and volume-capped legs preserve their actual executable
       fill while carrying any residual unhedged exposure forward explicitly.
   - Fail-closed guards:
       Non-monotonic timestamps, stale bars (``> 48h``), clock skew (``> 5s``),
       non-finite (``NaN``/``Inf``) or non-positive prices, or negative spreads
       fail closed (flat weight ``0.0`` or explicit ``ValueError``).

3. Exact Sign Conventions, Basis, Funding & 2-Leg Cost Accounting (§1.1–§1.2)
   - Funding sign convention (GROUND_TRUTH.md §1.1):
       Positive funding rate ``F_{t,c} > 0`` means LONG perp pays
       ``+F_{t,c} * notional`` and SHORT perp receives ``+F_{t,c} * notional``.
       Hence perp funding PnL for held perp weight ``w_perp`` is:
         funding_pnl_{t,c} = -w_perp_{t,c} * F_{t,c}
   - Cross-venue funding clock normalization (GROUND_TRUTH.md §1.2):
       annualized_rate = interval_rate * (24 / interval_h) * 365
     Binance 8h settlements in ``data/funding_raw/<SYM>.parquet`` are summed
     per UTC day (00:00, 08:00, 16:00 UTC) so daily sum ``F_{t,c}`` annualizes
     as ``F_{t,c} * 365``.
   - Cash-and-carry spot-vs-perp basis & causal scale-matching:
       raw_basis_{t,c} = (P_perp_{t,c} - P_spot_{t,c}) / P_spot_{t,c}
       log_basis_{t,c} = ln(P_perp_{t,c} / P_spot_{t,c})
       scale_ok_{t,c}  = |median_{20d}(log_basis_{<=t, c})| < 0.08
     (Causally rejects multiplier/ticker collisions such as ``1000PEPEUSDT`` vs
     ``PEPEUSDT`` without future peeking.)
   - Delta-neutral cash-and-carry pair position ``u_{t,c}``:
       w_spot_{t,c} = +u_{t,c},    w_perp_{t,c} = -u_{t,c}
       price_basis_pnl = w_spot * r_spot + w_perp * r_perp = u * (r_spot - r_perp)
       funding_pnl     = -w_perp * F_perp                  = +u * F_perp
       borrow_cost     = max(0, -w_spot) * (borrow_ann_c / 365)
     2-leg one-way crossing cost (never simulated at mid):
       c_2leg_bp = spot_fee_bp + perp_fee_bp + hs_spot_bp + hs_perp_bp
                   + slip_spot_bp + slip_perp_bp
     where ``spot_fee_bp`` is ``10.0 bp`` (base) or ``4.0 bp`` (VIP),
     ``perp_fee_bp = 4.5 bp``, and ``slip = 2.0 bp`` (top-10) / ``6.0 bp`` (alt).
   - Exact Decimal NAV accounting (``decimal.Decimal``, ``ROUND_HALF_UP`` to cents):
       Each day ``t`` and each sleeve ``s`` computes exact cent-quantized
       ``price_basis_pnl_usd``, ``funding_pnl_usd``, ``borrow_cost_usd``, and
       ``exec_cost_usd``. Portfolio daily net PnL is the exact Decimal sum across
       sleeves and components, guaranteeing exact ``$0.00`` conservation residual.

4. Statistical Skepticism & Institutional Proof Suite (§5, §6.3)
   - Lookahead Shuffling Proof (``verify_spot_basis_lookahead_invariance``):
     Mutates & row-permutes all future bars ``> cutoff`` and all future notices
     ``announcement_ts_ms > decision_ts_ms[cutoff]`` (plus injects a ``+1 ms``
     post-cutoff notice) and asserts bit-for-bit ``prefix_sha256_16`` identity,
     paired with a deterministic sign-randomized null control.
   - Execution cost stress across ``1.0x / 1.5x / 2.0x / 3.0x`` + closed-form
     ``cost_breakeven_mult`` + ``+1 day`` delayed execution stress.
   - 7-Crisis Stress Replay across all 7 mandatory historical crypto crises
     (``2020-03``, ``2021-05``, ``2022-05``, ``2022-11``, ``2023-03``,
     ``2024-08``, ``2025-10``), including spot-perp basis blowout and exchange
     margin-squeeze / ADL / borrow-spike shocks.
   - Purged Walk-Forward OOS (explicit purge + embargo), CSCV PBO (70 splits),
     Bailey-Lopez de Prado PSR/DSR (``N = 320``, ``FIRM_SR_SD = 0.91``),
     Meucci ENB via Jacobi eigendecomposition, and Almgren-Chriss square-root
     AUM capacity curve (``$100k -> $250M``) with closed-form ``breakeven_aum_usd``.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import re
import statistics
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# 0. Constitutional Safety, Venue & Research Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True

ENGINE_ID: str = "spot_basis_notices_delist_alpha"
WAVE_TAG: str = "WAVE_17_ENGINE_6"
DISPLAY_NAME: str = "Spot-vs-Perp Cash-and-Carry Basis & Exchange Listing/Delisting/Leverage Notice Event Alpha"
SUMMARY_DOMAIN_TAG: str = "APEX_WAVE17_SPOT_BASIS_NOTICES_DELIST_V1"

SLEEVE_IDS: Tuple[str, ...] = (
    "spot_perp_cash_and_carry",
    "delisting_notice_short_event",
    "listing_leverage_tier_event",
)

VALID_EVENT_TYPES: Tuple[str, ...] = (
    "futures_delist",
    "spot_delist",
    "monitoring_tag",
    "perp_listing",
    "spot_listing",
    "leverage_expansion",
    "leverage_compression",
)

# Firm-wide statistical discipline constants (docs/GROUND_TRUTH.md §5)
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0
DAY_MS: int = 86_400_000
BP_DIVISOR: float = 10_000.0

# Venue execution defaults (docs/GROUND_TRUTH.md §1.1–§1.2 & §4; UNVERIFIED)
SPOT_BASE_TAKER_BP: float = 10.0
SPOT_VIP_TAKER_BP: float = 4.0
PERP_TAKER_BP: float = 4.5
BINANCE_PERP_TAKER_BP: float = 5.0
SLIP_LARGE_BP: float = 2.0
SLIP_SMALL_BP: float = 6.0
DELIST_PENALTY_BP: float = 100.0
MIN_ORDER_USD_DEFAULT: float = 10.0
MAX_DATA_AGE_HOURS: float = 48.0
MAX_CLOCK_SKEW_SECONDS: float = 5.0
MAINNET_MAX_COIN_CAP: float = 0.05
MAX_EVENT_CAP_HARD: float = 0.04
MAINNET_MAX_GROSS_CAP: float = 2.0

# Stress, capacity & crisis benchmarks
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
MAX_FINITE_RATIO: float = 100.0
MAX_CAPACITY_AUM_USD: float = 1_000_000_000_000.0

CANONICAL_CRISIS_SCENARIOS: Tuple[str, ...] = (
    "black_thursday_2020",
    "may_2021_liquidation_crash",
    "luna_ust_contagion_2022",
    "ftx_venue_insolvency_2022",
    "usdc_depeg_2023",
    "yen_carry_shock_2024",
    "hl_adl_cascade_2025",
)

# Regex parsers matching real Binance notices in data/notices/ (apex/data/notices.py)
_SYMBOL_PREFIXES: Tuple[str, ...] = ("", "1000", "1000000", "1M")
_RE_USDT_TICKER = re.compile(r"\b((?:1000000|1000|1M)?[A-Z0-9]{2,20}USDT)\b")
_RE_SPOT_DELIST = re.compile(r"Binance Will Delist (.+?)\s+on\s+(\d{4}[-/]\d{2}[-/]\d{2})", re.I)
_RE_FUT_DELIST = re.compile(r"Binance Futures Will Delist\b", re.I)
_RE_DATE_YMD = re.compile(r"\b(20\d{2}[-/]\d{2}[-/]\d{2})\b")
_RE_MON_TAG = re.compile(
    r"Extend (?:the )?Monitoring Tag to (?:Include )?(.+?)(?:,?\s+and Remove\b|,\s*Remove\b|\s+on \d{4}[-/]|\s*\(\d{4}|$)",
    re.I,
)
_RE_SPLIT_COINS = re.compile(r",\s*(?:and\s+)?|\s*&\s*|\s+and\s+")
_RE_COIN_TOKEN = re.compile(r"^[A-Z0-9]{2,15}$")
_RE_PAREN_COIN = re.compile(r"\(([A-Z0-9]{2,15})\)")

_EPS: float = 1e-12
_CENT = Decimal("0.01")
_DEC_ZERO = Decimal("0.00")
_STD_NORM = statistics.NormalDist(0.0, 1.0)


# ---------------------------------------------------------------------------
# 1. Fail-Closed Guards, Validation & Strict RFC-8259 JSON Helpers
# ---------------------------------------------------------------------------
def assert_paper_shadow_only(
    *,
    live: bool = False,
    execution_mode: str = EXECUTION_MODE,
    live_capable: bool = LIVE_ORDER_CAPABLE,
) -> None:
    """Fail closed with PermissionError on any live-execution attempt."""
    if live is not False:
        raise PermissionError(
            f"Fail-closed: {ENGINE_ID} is {EXECUTION_MODE} "
            "(live_order_capable=False); live=True is strictly forbidden."
        )
    if execution_mode != EXECUTION_MODE:
        raise PermissionError(
            f"Fail-closed: execution_mode must be {EXECUTION_MODE!r}, got {execution_mode!r}"
        )
    if live_capable is not False:
        raise PermissionError(
            f"Fail-closed: live_order_capable must be False for {ENGINE_ID}."
        )


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _require_finite(val: Any, name: str) -> float:
    if not _is_finite_number(val):
        raise ValueError(f"{name} must be a finite real number, got {val!r}")
    out = float(val)
    return 0.0 if abs(out) < 1e-15 else out


def _require_positive(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out <= 0.0:
        raise ValueError(f"{name} must be strictly positive, got {out!r}")
    return out


def _require_non_negative(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out < 0.0:
        raise ValueError(f"{name} must be non-negative, got {out!r}")
    return out


def _require_int(val: Any, name: str, *, minimum: Optional[int] = None) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an int, got {val!r}")
    if minimum is not None and val < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {val!r}")
    return val


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = float(val)
    if not math.isfinite(x):
        raise ValueError(f"Non-finite float encountered: {val!r}")
    if abs(x) < 1e-15:
        x = 0.0
    if digits is not None:
        x = round(x, digits)
        if abs(x) < 1e-15:
            x = 0.0
    return x


def _q_cent(val: Union[float, int, Decimal]) -> Decimal:
    """Quantize a USD value to exact cents using Decimal ROUND_HALF_UP."""
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"Non-finite Decimal encountered: {val!r}")
        dec = val.quantize(_CENT, rounding=ROUND_HALF_UP)
    else:
        x = _require_finite(val, "usd_value")
        dec = Decimal(f"{x:.10f}").quantize(_CENT, rounding=ROUND_HALF_UP)
    return _DEC_ZERO if dec == 0 else dec


def _dec_str(dec: Decimal) -> str:
    q = _q_cent(dec)
    return f"{q:.2f}"


def to_json_safe(obj: Any) -> Any:
    """Recursively convert objects into strict RFC-8259 JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal encountered: {obj!r}")
        return _clean_float(float(obj))
    if isinstance(obj, float):
        return _clean_float(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type for strict JSON conversion: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize canonically to strict RFC-8259 JSON with allow_nan=False."""
    clean = to_json_safe(obj)
    if indent is None:
        return json.dumps(clean, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return json.dumps(clean, sort_keys=True, indent=indent, allow_nan=False)


def normalize_funding_annualized(rate_per_interval: float, interval_h: int = 8) -> float:
    """Annualize a funding rate on its venue's clock (GROUND_TRUTH.md §1.2).

    Formula: ``annualized = rate * (24 / interval_h) * 365``.
    Never compare raw rates across venues with different settlement intervals.
    """
    r = _require_finite(rate_per_interval, "rate_per_interval")
    iv = _require_int(interval_h, "interval_h", minimum=1)
    if 24 % iv != 0:
        raise ValueError(f"interval_h must divide 24, got {iv}")
    return r * (24.0 / float(iv)) * DAYS_PER_YEAR


def _date_str_to_open_ts_ms(date_str: str) -> int:
    """Parse YYYY-MM-DD (or ISO UTC string) into naive-UTC 00:00:00 epoch ms."""
    s = date_str.strip()
    if len(s) >= 10:
        s_day = s[:10].replace("/", "-")
        dt = datetime.strptime(s_day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    raise ValueError(f"Invalid UTC date string: {date_str!r}")


def _ts_ms_to_date_str(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# 2. Data Contracts: Causal Notices, Market Panel & Engine Configuration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ExchangeNoticeEvent:
    """Strictly timestamped exchange listing, delisting, tag, or leverage notice.

    Causality invariant:
      At bar ``t`` close (``decision_ts_ms[t]``), an event is visible IF AND ONLY IF:
        ``announcement_ts_ms <= decision_ts_ms[t]``
        AND ``arrival_ts_ms  <= decision_ts_ms[t]``
    """

    event_id: str
    symbol: str
    event_type: str
    announcement_ts_ms: int
    arrival_ts_ms: Optional[int] = None
    effective_ts_ms: Optional[int] = None
    leverage_before: Optional[int] = None
    leverage_after: Optional[int] = None
    source: str = "notices"
    title: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, str) or not self.event_id.strip():
            raise ValueError("event_id must be a non-empty string")
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        if self.event_type not in VALID_EVENT_TYPES:
            raise ValueError(f"event_type must be one of {VALID_EVENT_TYPES}, got {self.event_type!r}")
        ann = _require_int(self.announcement_ts_ms, "announcement_ts_ms", minimum=1)
        arr = ann if self.arrival_ts_ms is None else _require_int(self.arrival_ts_ms, "arrival_ts_ms", minimum=1)
        if arr < ann:
            raise ValueError(
                f"Causal arrival latency violated: arrival_ts_ms ({arr}) < announcement_ts_ms ({ann})"
            )
        object.__setattr__(self, "arrival_ts_ms", arr)
        if self.effective_ts_ms is not None:
            _require_int(self.effective_ts_ms, "effective_ts_ms", minimum=1)
        if self.leverage_before is not None:
            _require_int(self.leverage_before, "leverage_before", minimum=1)
        if self.leverage_after is not None:
            _require_int(self.leverage_after, "leverage_after", minimum=1)

    @property
    def visible_ts_ms(self) -> int:
        assert self.arrival_ts_ms is not None
        return max(self.announcement_ts_ms, self.arrival_ts_ms)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "symbol": self.symbol,
            "event_type": self.event_type,
            "announcement_ts_ms": int(self.announcement_ts_ms),
            "arrival_ts_ms": int(self.visible_ts_ms),
            "effective_ts_ms": None if self.effective_ts_ms is None else int(self.effective_ts_ms),
            "leverage_before": self.leverage_before,
            "leverage_after": self.leverage_after,
            "source": self.source,
            "title": self.title,
        }


@dataclass(frozen=True)
class SpotBasisNoticesPanel:
    """Aligned daily UTC panel of Spot + Perp OHLCV, 8h-summed funding, and causal notices.

    Every series is aligned to ``dates`` (monotonically increasing naive-UTC
    open-labelled daily bars ``YYYY-MM-DD``). Missing observations are ``None``
    (never back-filled or forward-peeked).
    """

    dates: Tuple[str, ...]
    bar_open_ts_ms: Tuple[int, ...]
    bar_close_ts_ms: Tuple[int, ...]
    coins: Tuple[str, ...]
    perp_close: Mapping[str, Tuple[Optional[float], ...]]
    spot_close: Mapping[str, Tuple[Optional[float], ...]]
    perp_qvol: Mapping[str, Tuple[Optional[float], ...]]
    spot_qvol: Mapping[str, Tuple[Optional[float], ...]]
    daily_funding: Mapping[str, Tuple[Optional[float], ...]]
    perp_half_spread_bp: Mapping[str, Tuple[Optional[float], ...]]
    spot_half_spread_bp: Mapping[str, Tuple[Optional[float], ...]]
    notices: Tuple[ExchangeNoticeEvent, ...]
    btc_symbol: str = "BTCUSDT"
    data_arrival_lag_ms: int = 0
    clock_skew_s: float = 0.0
    data_age_hours: float = 1.0
    provenance_tag: str = "OFFLINE_FIXTURE_PANEL"
    metadata: Mapping[str, Any] = None  # type: ignore[assignment]
    bar_arrival_ts_ms: Optional[Tuple[int, ...]] = None

    def __post_init__(self) -> None:
        n_days = len(self.dates)
        if n_days < 2:
            raise ValueError(f"Panel requires at least 2 daily bars, got {n_days}")
        if len(self.bar_open_ts_ms) != n_days or len(self.bar_close_ts_ms) != n_days:
            raise ValueError("bar_open_ts_ms and bar_close_ts_ms must match len(dates)")
        for i in range(n_days):
            if self.bar_close_ts_ms[i] <= self.bar_open_ts_ms[i]:
                raise ValueError(f"bar_close_ts_ms[{i}] must be > bar_open_ts_ms[{i}]")
            if i > 0 and self.bar_open_ts_ms[i] <= self.bar_open_ts_ms[i - 1]:
                raise ValueError(f"Panel timestamps must be strictly monotonic at index {i}")
        if not self.coins:
            raise ValueError("Panel must contain at least one coin")
        _require_int(self.data_arrival_lag_ms, "data_arrival_lag_ms", minimum=0)
        if self.bar_arrival_ts_ms is not None:
            if len(self.bar_arrival_ts_ms) != n_days:
                raise ValueError("bar_arrival_ts_ms must match len(dates)")
            for i in range(n_days):
                arr_i = _require_int(self.bar_arrival_ts_ms[i], f"bar_arrival_ts_ms[{i}]", minimum=1)
                if arr_i < self.bar_close_ts_ms[i]:
                    raise ValueError(
                        f"bar_arrival_ts_ms[{i}] ({arr_i}) cannot precede bar_close_ts_ms[{i}] "
                        f"({self.bar_close_ts_ms[i]})"
                    )
        _require_finite(self.clock_skew_s, "clock_skew_s")
        _require_non_negative(self.data_age_hours, "data_age_hours")
        for mapping_name, mp in (
            ("perp_close", self.perp_close),
            ("spot_close", self.spot_close),
            ("perp_qvol", self.perp_qvol),
            ("spot_qvol", self.spot_qvol),
            ("daily_funding", self.daily_funding),
            ("perp_half_spread_bp", self.perp_half_spread_bp),
            ("spot_half_spread_bp", self.spot_half_spread_bp),
        ):
            for c in self.coins:
                if c not in mp:
                    raise ValueError(f"Coin {c!r} missing from {mapping_name}")
                if len(mp[c]) != n_days:
                    raise ValueError(f"{mapping_name}[{c!r}] length {len(mp[c])} != {n_days}")
        if self.metadata is None:
            object.__setattr__(self, "metadata", {})

    def bar_arrival_ts(self, t: int) -> int:
        """Return causal arrival timestamp (ms) for bar ``t``."""
        if self.bar_arrival_ts_ms is not None:
            return self.bar_arrival_ts_ms[t]
        return self.bar_close_ts_ms[t] + self.data_arrival_lag_ms


@dataclass(frozen=True)
class SpotBasisNoticesConfig:
    """Configuration for Wave 17 Engine #6 (strictly PAPER_SHADOW_ONLY)."""

    # Constitutional safety locks
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    # Fee & execution realism (GROUND_TRUTH.md §1.1–§1.2)
    spot_taker_fee_bp: float = SPOT_BASE_TAKER_BP
    spot_vip_fee_bp: float = SPOT_VIP_TAKER_BP
    use_spot_vip_fee: bool = False
    perp_taker_fee_bp: float = PERP_TAKER_BP
    slip_large_bp: float = SLIP_LARGE_BP
    slip_small_bp: float = SLIP_SMALL_BP
    delist_penalty_bp: float = DELIST_PENALTY_BP
    min_order_usd: float = MIN_ORDER_USD_DEFAULT
    max_daily_pov: float = 0.05

    # Portfolio-level risk & freshness caps (GROUND_TRUTH.md §4)
    max_gross_leverage: float = MAINNET_MAX_GROSS_CAP
    max_coin_weight: float = MAINNET_MAX_COIN_CAP
    max_data_age_hours: float = MAX_DATA_AGE_HOURS
    max_clock_skew_s: float = MAX_CLOCK_SKEW_SECONDS

    # Sleeve 1: Spot-vs-Perp Cash-and-Carry Basis
    enable_cash_and_carry: bool = True
    enable_reverse_carry: bool = True
    carry_top_n: int = 80
    carry_min_perp_qvol_usd: float = 500_000.0
    carry_min_spot_qvol_usd: float = 250_000.0
    carry_scale_window: int = 20
    carry_scale_max_abs_log_basis: float = 0.08
    carry_vol_window: int = 20
    carry_basis_ema_span: int = 5
    carry_funding_ema_span: int = 7
    carry_expected_hold_days: float = 14.0
    carry_basis_conv_frac: float = 0.65
    carry_cost_hurdle_mult: float = 1.60
    carry_exit_hurdle_bp: float = -2.0
    carry_min_ann_yield: float = 0.08
    carry_min_ann_reverse_yield: float = 0.14
    reverse_basis_min_discount: float = 0.0020  # 20 bp perp discount below spot
    short_spot_borrow_ann_large: float = 0.08   # 8%/yr short spot borrow on top-10
    short_spot_borrow_ann_alt: float = 0.16     # 16%/yr short spot borrow on alts
    carry_max_coin_weight: float = 0.05
    carry_max_notional_per_side: float = 0.55   # <= 1.10x total gross across both legs
    carry_delist_blackout_days: int = 14

    # Sleeve 2: Delisting Notice Short Event (BTC-beta hedged)
    enable_delisting_event: bool = True
    include_monitoring_tags: bool = True
    delist_hold_days: int = 5
    delist_pre_exit_buffer_days: int = 1
    delist_min_qvol_usd: float = 1_000_000.0
    delist_base_event_weight: float = 0.035
    delist_max_event_weight: float = 0.04
    delist_max_short_gross: float = 0.24
    delist_max_btc_hedge: float = 0.24
    delist_short_borrow_ann: float = 0.35       # 35%/yr scarcity borrow surcharge
    delist_extra_slip_bp: float = 10.0
    delist_squeeze_stop_pct: float = 0.25       # +25% adverse rally hard stop
    delist_beta_window: int = 30
    delist_beta_clip_min: float = 0.25
    delist_beta_clip_max: float = 2.50

    # Sleeve 3: Listing & Leverage-Tier Event (strictly <= 4% per event)
    enable_listing_leverage_event: bool = True
    listing_min_qvol_usd: float = 1_000_000.0
    listing_reprice_days: int = 2
    listing_fade_end_days: int = 6
    listing_fade_min_runup: float = 0.06
    listing_fade_min_ann_funding: float = 0.18
    listing_max_chase_1d_ret: float = 0.30
    leverage_expansion_hold_days: int = 3
    leverage_compression_hold_days: int = 4
    listing_base_event_weight: float = 0.032
    listing_max_event_weight: float = 0.04      # HARD CAP <= 4% per event
    listing_max_gross: float = 0.28
    listing_max_btc_hedge: float = 0.24
    listing_cost_gate_mult: float = 1.50

    def __post_init__(self) -> None:
        assert_paper_shadow_only(
            live=False,
            execution_mode=self.execution_mode,
            live_capable=self.live_order_capable,
        )
        if not isinstance(self.fee_schedule_verified, bool):
            raise ValueError("fee_schedule_verified must be bool")
        _require_non_negative(self.spot_taker_fee_bp, "spot_taker_fee_bp")
        _require_non_negative(self.spot_vip_fee_bp, "spot_vip_fee_bp")
        _require_non_negative(self.perp_taker_fee_bp, "perp_taker_fee_bp")
        _require_non_negative(self.slip_large_bp, "slip_large_bp")
        _require_non_negative(self.slip_small_bp, "slip_small_bp")
        _require_non_negative(self.delist_penalty_bp, "delist_penalty_bp")
        _require_positive(self.min_order_usd, "min_order_usd")
        pov = _require_positive(self.max_daily_pov, "max_daily_pov")
        if pov > 1.0:
            raise ValueError(f"max_daily_pov must be <= 1.0, got {pov}")
        _require_positive(self.max_gross_leverage, "max_gross_leverage")
        _require_positive(self.max_coin_weight, "max_coin_weight")
        _require_positive(self.max_data_age_hours, "max_data_age_hours")
        _require_positive(self.max_clock_skew_s, "max_clock_skew_s")
        _require_int(self.carry_top_n, "carry_top_n", minimum=2)
        _require_positive(self.carry_expected_hold_days, "carry_expected_hold_days")
        _require_positive(self.carry_cost_hurdle_mult, "carry_cost_hurdle_mult")
        _require_positive(self.carry_max_coin_weight, "carry_max_coin_weight")
        _require_positive(self.carry_max_notional_per_side, "carry_max_notional_per_side")
        _require_int(self.delist_hold_days, "delist_hold_days", minimum=1)
        _require_int(self.delist_pre_exit_buffer_days, "delist_pre_exit_buffer_days", minimum=0)
        _require_positive(self.delist_max_event_weight, "delist_max_event_weight")
        _require_positive(self.delist_squeeze_stop_pct, "delist_squeeze_stop_pct")
        _require_non_negative(self.delist_short_borrow_ann, "delist_short_borrow_ann")
        _require_non_negative(self.short_spot_borrow_ann_large, "short_spot_borrow_ann_large")
        _require_non_negative(self.short_spot_borrow_ann_alt, "short_spot_borrow_ann_alt")
        _require_int(self.listing_reprice_days, "listing_reprice_days", minimum=1)
        _require_int(self.listing_fade_end_days, "listing_fade_end_days", minimum=self.listing_reprice_days)
        _require_int(self.leverage_expansion_hold_days, "leverage_expansion_hold_days", minimum=1)
        _require_int(self.leverage_compression_hold_days, "leverage_compression_hold_days", minimum=1)
        lim_ev = _require_positive(self.listing_max_event_weight, "listing_max_event_weight")
        if lim_ev > MAX_EVENT_CAP_HARD + 1e-12:
            raise ValueError(
                f"listing_max_event_weight ({lim_ev}) exceeds hard 4% event cap ({MAX_EVENT_CAP_HARD})"
            )
        del_ev = _require_positive(self.delist_max_event_weight, "delist_max_event_weight")
        if del_ev > MAINNET_MAX_COIN_CAP + 1e-12:
            raise ValueError(
                f"delist_max_event_weight ({del_ev}) exceeds mainnet 5% coin cap ({MAINNET_MAX_COIN_CAP})"
            )

    @property
    def active_spot_fee_bp(self) -> float:
        return self.spot_vip_fee_bp if self.use_spot_vip_fee else self.spot_taker_fee_bp


# ---------------------------------------------------------------------------
# 3. Pure-Stdlib Quantitative Statistics, Meucci ENB, DSR, PBO & Capacity
# ---------------------------------------------------------------------------
def _sample_mean_std(values: Sequence[float]) -> Tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mean_v = math.fsum(values) / float(n)
    if n < 2:
        return mean_v, 0.0
    var_sum = math.fsum((x - mean_v) ** 2 for x in values)
    return mean_v, math.sqrt(max(var_sum / float(n - 1), 0.0))


def _historical_var_cvar(sorted_losses: Sequence[float], alpha: float) -> Tuple[float, float]:
    """Empirical linear VaR and Acerbi-Tasche (2002) exact discrete CVaR on sorted losses."""
    n = len(sorted_losses)
    if n == 0:
        return 0.0, 0.0
    if n == 1:
        return sorted_losses[0], sorted_losses[0]
    h = alpha * (n - 1)
    k = int(math.floor(h))
    frac = h - k
    k_hi = min(k + 1, n - 1)
    var_v = (1.0 - frac) * sorted_losses[k] + frac * sorted_losses[k_hi]

    tail_mass = (1.0 - alpha) * n
    m = int(math.floor(tail_mass))
    delta = tail_mass - m
    if m == 0:
        cvar_v = sorted_losses[-1]
    else:
        tail_sum = math.fsum(sorted_losses[n - m :])
        if delta > 0.0 and (n - m - 1) >= 0:
            tail_sum += delta * sorted_losses[n - m - 1]
        cvar_v = tail_sum / tail_mass
    if cvar_v < var_v:
        cvar_v = var_v
    return var_v, cvar_v


def _fisher_moments(values: Sequence[float], mean_r: float, std_r: float) -> Tuple[float, float]:
    n = len(values)
    if std_r <= _EPS:
        return 0.0, 0.0
    zs = [(x - mean_r) / std_r for x in values]
    skew = 0.0
    if n >= 3:
        m3 = math.fsum(z * z * z for z in zs)
        skew = (n / ((n - 1.0) * (n - 2.0))) * m3
    kurt = 0.0
    if n >= 4:
        m4 = math.fsum((z * z) * (z * z) for z in zs)
        term1 = (n * (n + 1.0)) / ((n - 1.0) * (n - 2.0) * (n - 3.0)) * m4
        term2 = (3.0 * (n - 1.0) * (n - 1.0)) / ((n - 2.0) * (n - 3.0))
        kurt = term1 - term2
    return skew, kurt


def compute_psr_dsr(
    returns: Sequence[float],
    *,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, float]:
    """Bailey & Lopez de Prado (2012, 2014) PSR and Deflated Sharpe Ratio (DSR)."""
    clean = [_require_finite(r, "return") for r in returns]
    n = len(clean)
    if n_trials <= 1 or firm_sr_sd <= 0.0:
        sr0_period = 0.0
    else:
        p1 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / float(n_trials)))
        p2 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / (float(n_trials) * math.e)))
        z1 = _STD_NORM.inv_cdf(p1)
        z2 = _STD_NORM.inv_cdf(p2)
        sr0_period = math.sqrt((firm_sr_sd * firm_sr_sd) / float(periods_per_year)) * (
            (1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2
        )
    sr0_ann = sr0_period * math.sqrt(float(periods_per_year))

    mean_r, std_r = _sample_mean_std(clean)
    if n < 10 or std_r <= _EPS:
        return {
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_period": _clean_float(sr0_period, 8),
            "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
        }

    sr_period = mean_r / std_r
    skew, ex_kurt = _fisher_moments(clean, mean_r, std_r)
    pearson_kurt = ex_kurt + 3.0
    denom_sq = max(1.0 - skew * sr_period + ((pearson_kurt - 1.0) / 4.0) * (sr_period * sr_period), 1e-12)
    denom = math.sqrt(denom_sq)
    scale = math.sqrt(float(n - 1))
    psr = _STD_NORM.cdf((sr_period * scale) / denom)
    dsr = _STD_NORM.cdf(((sr_period - sr0_period) * scale) / denom)
    return {
        "psr": _clean_float(psr, 6),
        "dsr": _clean_float(dsr, 6),
        "expected_max_sharpe_period": _clean_float(sr0_period, 8),
        "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
    }


def compute_return_metrics(
    returns: Sequence[float],
    *,
    btc_returns: Optional[Sequence[float]] = None,
    periods_per_year: float = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Compute comprehensive institutional return, tail-risk, drawdown & DSR metrics."""
    clean = [_require_finite(r, "return") for r in returns]
    n = len(clean)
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
            "profit_factor": 1.0,
            "hit_rate": 0.0,
            "max_drawdown": 0.0,
            "max_drawdown_duration_bars": 0,
            "ulcer_index": 0.0,
            "var_95": 0.0,
            "var_99": 0.0,
            "cvar_95": 0.0,
            "cvar_99": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
            "btc_beta": 0.0,
        }

    mean_r, std_r = _sample_mean_std(clean)
    ann_ret = mean_r * periods_per_year
    ann_vol = std_r * math.sqrt(periods_per_year)
    sharpe = (mean_r / std_r) * math.sqrt(periods_per_year) if std_r > _EPS else 0.0

    down_sq = math.fsum(r * r for r in clean if r < 0.0)
    down_dev = math.sqrt(down_sq / float(n))
    if down_dev > _EPS:
        sortino = (mean_r / down_dev) * math.sqrt(periods_per_year)
    elif mean_r > _EPS:
        sortino = MAX_FINITE_RATIO
    else:
        sortino = 0.0

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    cur_dur = 0
    max_dur = 0
    dd_sq_sum = 0.0
    for r in clean:
        eq = max(0.0, eq * (1.0 + r))
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > _EPS else 1.0
        dd = min(max(dd, 0.0), 1.0)
        if dd > max_dd:
            max_dd = dd
        if eq < peak - _EPS:
            cur_dur += 1
            if cur_dur > max_dur:
                max_dur = cur_dur
        else:
            cur_dur = 0
        dd_pct = dd * 100.0
        dd_sq_sum += dd_pct * dd_pct

    cum_ret = eq - 1.0
    years = float(n) / float(periods_per_year)
    if eq <= 0.0 or years <= _EPS:
        cagr = -1.0 if eq <= 0.0 else 0.0
    else:
        cagr_raw = math.exp(math.log(eq) / years) - 1.0
        cagr = cagr_raw if math.isfinite(cagr_raw) else (MAX_FINITE_RATIO if eq > 1.0 else -1.0)
    ulcer = math.sqrt(dd_sq_sum / float(n))

    if max_dd > 1e-12:
        calmar = max(-MAX_FINITE_RATIO, min(MAX_FINITE_RATIO, cagr / max_dd))
    elif cagr > _EPS:
        calmar = MAX_FINITE_RATIO
    else:
        calmar = 0.0

    gains = math.fsum(r for r in clean if r > 0.0)
    losses = math.fsum(-r for r in clean if r < 0.0)
    if losses > _EPS:
        pf = min(MAX_FINITE_RATIO, gains / losses)
        omega = pf
    elif gains > _EPS:
        pf = MAX_FINITE_RATIO
        omega = MAX_FINITE_RATIO
    else:
        pf = 1.0
        omega = 1.0

    active = [r for r in clean if abs(r) > 1e-12]
    hit_rate = (sum(1 for r in active if r > 0.0) / float(len(active))) if active else 0.0

    sorted_losses = sorted(-r for r in clean)
    var_95, cvar_95 = _historical_var_cvar(sorted_losses, 0.95)
    var_99, cvar_99 = _historical_var_cvar(sorted_losses, 0.99)
    var_99 = max(var_99, var_95)
    cvar_99 = max(cvar_99, cvar_95, var_99)

    skew, ex_kurt = _fisher_moments(clean, mean_r, std_r)
    psr_dsr = compute_psr_dsr(
        clean,
        n_trials=n_trials,
        firm_sr_sd=firm_sr_sd,
        periods_per_year=periods_per_year,
    )

    btc_beta = 0.0
    if btc_returns is not None and len(btc_returns) == n and n >= 5:
        bm, _ = _sample_mean_std(btc_returns)
        cov = math.fsum((clean[i] - mean_r) * (btc_returns[i] - bm) for i in range(n))
        var_b = math.fsum((btc_returns[i] - bm) ** 2 for i in range(n))
        if var_b > _EPS:
            btc_beta = cov / var_b

    return {
        "n_bars": int(n),
        "cumulative_return": _clean_float(cum_ret, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "annualized_volatility": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 6),
        "sortino": _clean_float(sortino, 6),
        "calmar": _clean_float(calmar, 6),
        "omega_ratio": _clean_float(omega, 6),
        "profit_factor": _clean_float(pf, 6),
        "hit_rate": _clean_float(hit_rate, 6),
        "max_drawdown": _clean_float(max_dd, 6),
        "max_drawdown_duration_bars": int(max_dur),
        "ulcer_index": _clean_float(ulcer, 6),
        "var_95": _clean_float(var_95, 6),
        "var_99": _clean_float(var_99, 6),
        "cvar_95": _clean_float(cvar_95, 6),
        "cvar_99": _clean_float(cvar_99, 6),
        "skewness": _clean_float(skew, 6),
        "excess_kurtosis": _clean_float(ex_kurt, 6),
        "psr": psr_dsr["psr"],
        "dsr": psr_dsr["dsr"],
        "expected_max_sharpe_ann": psr_dsr["expected_max_sharpe_ann"],
        "btc_beta": _clean_float(btc_beta, 6),
    }


def _jacobi_eigen_symmetric(
    matrix: Sequence[Sequence[float]],
    max_sweeps: int = 100,
) -> Tuple[List[float], List[List[float]]]:
    """Deterministic Jacobi eigendecomposition for real symmetric matrices."""
    n = len(matrix)
    if n == 0:
        return [], []
    a = [[float(matrix[i][j]) for j in range(n)] for i in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            avg = 0.5 * (a[i][j] + a[j][i])
            a[i][j] = avg
            a[j][i] = avg
    v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]

    for _ in range(max_sweeps):
        max_off = 0.0
        p_idx, q_idx = 0, 0
        for i in range(n):
            for j in range(i + 1, n):
                val = abs(a[i][j])
                if val > max_off:
                    max_off = val
                    p_idx, q_idx = i, j
        if max_off < 1e-14:
            break
        app = a[p_idx][p_idx]
        aqq = a[q_idx][q_idx]
        apq = a[p_idx][q_idx]
        tau = (aqq - app) / (2.0 * apq)
        t = (1.0 / (tau + math.sqrt(1.0 + tau * tau))) if tau >= 0.0 else (-1.0 / (-tau + math.sqrt(1.0 + tau * tau)))
        c = 1.0 / math.sqrt(1.0 + t * t)
        s = t * c
        a[p_idx][p_idx] = app - t * apq
        a[q_idx][q_idx] = aqq + t * apq
        a[p_idx][q_idx] = 0.0
        a[q_idx][p_idx] = 0.0
        for r in range(n):
            if r != p_idx and r != q_idx:
                arp = a[r][p_idx]
                arq = a[r][q_idx]
                a[r][p_idx] = c * arp - s * arq
                a[p_idx][r] = a[r][p_idx]
                a[r][q_idx] = s * arp + c * arq
                a[q_idx][r] = a[r][q_idx]
        for r in range(n):
            vrp = v[r][p_idx]
            vrq = v[r][q_idx]
            v[r][p_idx] = c * vrp - s * vrq
            v[r][q_idx] = s * vrp + c * vrq

    eigvals = [max(0.0, a[i][i]) for i in range(n)]
    order = sorted(range(n), key=lambda idx: eigvals[idx], reverse=True)
    sorted_vals = [eigvals[idx] for idx in order]
    sorted_vecs = [[v[row][idx] for idx in order] for row in range(n)]
    return sorted_vals, sorted_vecs


def compute_meucci_enb(
    sleeve_returns: Mapping[str, Sequence[float]],
    sleeve_weights: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Compute Meucci (2009) Principal-Component Effective Number of Bets (ENB).

    ENB = exp(-sum_k p_k ln(p_k)), where p_k = (w_tilde_k^2 * lambda_k) / sum_j (...)
    and eigenpairs (lambda_k, v_k) come from deterministic Jacobi eigendecomposition
    of the sleeve return covariance matrix.
    """
    names = sorted(sleeve_returns.keys())
    k_cnt = len(names)
    if k_cnt == 0:
        return {"enb": 0.0, "max_off_diag_corr": 0.0, "eigenvalues": [], "risk_shares": [], "correlation_matrix": {}}
    n_obs = min(len(sleeve_returns[s]) for s in names)
    if n_obs < 3:
        return {
            "enb": 1.0,
            "max_off_diag_corr": 0.0,
            "eigenvalues": [],
            "risk_shares": [1.0],
            "correlation_matrix": {s: {t: (1.0 if s == t else 0.0) for t in names} for s in names},
        }

    series = [[float(sleeve_returns[s][i]) for i in range(n_obs)] for s in names]
    means = [math.fsum(s) / float(n_obs) for s in series]
    stds = [
        math.sqrt(max(math.fsum((x - means[i]) ** 2 for x in series[i]) / float(n_obs - 1), 0.0))
        for i in range(k_cnt)
    ]

    cov = [[0.0 for _ in range(k_cnt)] for _ in range(k_cnt)]
    corr = [[0.0 for _ in range(k_cnt)] for _ in range(k_cnt)]
    max_off = 0.0
    for i in range(k_cnt):
        for j in range(k_cnt):
            c_ij = math.fsum((series[i][t] - means[i]) * (series[j][t] - means[j]) for t in range(n_obs)) / float(
                n_obs - 1
            )
            cov[i][j] = c_ij
            if i == j:
                corr[i][j] = 1.0
            elif stds[i] > _EPS and stds[j] > _EPS:
                r_ij = max(-1.0, min(1.0, c_ij / (stds[i] * stds[j])))
                corr[i][j] = r_ij
                if abs(r_ij) > max_off:
                    max_off = abs(r_ij)
            else:
                corr[i][j] = 0.0

    # Continuous Meucci ENB via eigenvalue entropy of M = diag(w) @ Sigma @ diag(w)
    # (matches apex/fund/benchmark_certifier.py, eliminating degenerate-eigenvector jitter).
    if sleeve_weights is not None:
        raw_w = [max(0.0, float(sleeve_weights.get(s, 0.0))) for s in names]
    else:
        raw_w = [1.0 / max(stds[i], 1e-6) if stds[i] > _EPS else 0.0 for i in range(k_cnt)]
    w_sum = math.fsum(raw_w)
    if w_sum <= _EPS:
        w = [1.0 / float(k_cnt) for _ in range(k_cnt)]
    else:
        w = [x / w_sum for x in raw_w]

    weighted_cov = [[w[i] * w[j] * cov[i][j] for j in range(k_cnt)] for i in range(k_cnt)]
    eigvals, _ = _jacobi_eigen_symmetric(weighted_cov)
    pos_eigs = [max(0.0, ev) for ev in eigvals]
    tot = math.fsum(pos_eigs)
    if tot <= _EPS:
        enb = 1.0
        shares = [1.0 if i == 0 else 0.0 for i in range(k_cnt)]
    else:
        shares = [ev / tot for ev in pos_eigs]
        entropy = -math.fsum(p * math.log(p) for p in shares if p > 1e-15)
        enb = min(max(math.exp(entropy), 1.0), float(k_cnt))

    corr_dict = {
        names[i]: {names[j]: _clean_float(corr[i][j], 4) for j in range(k_cnt)}
        for i in range(k_cnt)
    }
    return {
        "enb": _clean_float(enb, 6),
        "max_possible_enb": float(k_cnt),
        "max_off_diag_corr": _clean_float(max_off, 6),
        "eigenvalues": [_clean_float(ev, 10) for ev in eigvals],
        "risk_shares": [_clean_float(p, 6) for p in shares],
        "correlation_matrix": corr_dict,
    }


def compute_cscv_pbo(
    config_returns: Sequence[Sequence[float]],
    *,
    n_splits: int = 8,
) -> Dict[str, Any]:
    """Bailey et al. (2015) Combinatorially Symmetric Cross-Validation (CSCV) PBO."""
    n_cfg = len(config_returns)
    if n_cfg < 2:
        return {"pbo": 0.5, "n_configs": n_cfg, "n_splits": 0, "n_combinations": 0, "median_logit": 0.0}
    n_obs = min(len(r) for r in config_returns)
    s = _require_int(n_splits, "n_splits", minimum=2)
    if s % 2 != 0:
        raise ValueError(f"n_splits must be even, got {s}")
    block_len = n_obs // s
    if block_len < 4:
        return {"pbo": 0.5, "n_configs": n_cfg, "n_splits": s, "n_combinations": 0, "median_logit": 0.0}

    used = block_len * s
    blocks: List[List[List[float]]] = []
    for c in range(n_cfg):
        seq = config_returns[c][:used]
        blocks.append([list(seq[b * block_len : (b + 1) * block_len]) for b in range(s)])

    half = s // 2
    all_idx = set(range(s))
    logits: List[float] = []
    overfit_cnt = 0
    combos = list(itertools.combinations(range(s), half))
    for is_idx in combos:
        oos_idx = sorted(all_idx - set(is_idx))
        is_srs: List[float] = []
        oos_srs: List[float] = []
        for c in range(n_cfg):
            is_vals = [x for b in is_idx for x in blocks[c][b]]
            oos_vals = [x for b in oos_idx for x in blocks[c][b]]
            m_is, sd_is = _sample_mean_std(is_vals)
            m_oos, sd_oos = _sample_mean_std(oos_vals)
            is_srs.append(m_is / sd_is if sd_is > _EPS else 0.0)
            oos_srs.append(m_oos / sd_oos if sd_oos > _EPS else 0.0)
        best_c = max(range(n_cfg), key=lambda idx: is_srs[idx])
        best_oos = oos_srs[best_c]
        less = sum(1 for v in oos_srs if v < best_oos)
        eq = sum(1 for v in oos_srs if abs(v - best_oos) <= 1e-15)
        rank = (less + 0.5 * eq) / float(n_cfg)
        w_bar = min(1.0 - 1e-6, max(1e-6, rank))
        lam = math.log(w_bar / (1.0 - w_bar))
        logits.append(lam)
        if lam <= 0.0:
            overfit_cnt += 1

    pbo = overfit_cnt / float(len(combos)) if combos else 0.5
    med_logit = statistics.median(logits) if logits else 0.0
    return {
        "pbo": _clean_float(pbo, 6),
        "n_configs": int(n_cfg),
        "n_splits": int(s),
        "n_combinations": int(len(combos)),
        "median_logit": _clean_float(med_logit, 6),
    }


def run_purged_walk_forward_oos(
    labeled_config_returns: Sequence[Tuple[str, Sequence[float]]],
    *,
    n_folds: int = 5,
    min_train_frac: float = 0.35,
    purge_bars: int = 7,
    embargo_bars: int = 5,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, Any]:
    """Chronological expanding Purged Walk-Forward OOS with explicit purge + embargo gaps."""
    if not labeled_config_returns:
        return {"n_folds": 0, "purge_bars": purge_bars, "embargo_bars": embargo_bars, "oos_sharpe": 0.0, "folds": []}
    n_obs = min(len(r) for _, r in labeled_config_returns)
    train_start_end = max(20, int(n_obs * min_train_frac))
    rem = n_obs - train_start_end - purge_bars
    if rem < n_folds * 5:
        n_folds = max(1, rem // 5)
    fold_len = max(5, rem // max(n_folds, 1))

    stitched_oos: List[float] = []
    folds: List[Dict[str, Any]] = []
    for f in range(n_folds):
        test_start = train_start_end + purge_bars + f * fold_len
        test_end = n_obs if f == n_folds - 1 else min(n_obs, test_start + fold_len)
        train_end = max(10, test_start - purge_bars)
        if test_start >= test_end or train_end < 10:
            continue
        best_label = labeled_config_returns[0][0]
        best_sr = -1e9
        best_seq = labeled_config_returns[0][1]
        for label, seq in labeled_config_returns:
            tr = seq[:train_end]
            m, sd = _sample_mean_std(tr)
            sr = (m / sd) * math.sqrt(periods_per_year) if sd > _EPS else -1e6
            if sr > best_sr:
                best_sr = sr
                best_label = label
                best_seq = seq
        oos_slice = list(best_seq[test_start:test_end])
        stitched_oos.extend(oos_slice)
        m_o, sd_o = _sample_mean_std(oos_slice)
        oos_sr = (m_o / sd_o) * math.sqrt(periods_per_year) if sd_o > _EPS else 0.0
        folds.append(
            {
                "fold": int(f + 1),
                "train_end_idx": int(train_end),
                "purge_bars": int(purge_bars),
                "embargo_bars": int(embargo_bars),
                "test_start_idx": int(test_start),
                "test_end_idx": int(test_end),
                "selected_config": best_label,
                "train_sharpe": _clean_float(best_sr, 4),
                "oos_sharpe": _clean_float(oos_sr, 4),
                "oos_bars": int(len(oos_slice)),
            }
        )

    stitched_metrics = compute_return_metrics(stitched_oos, periods_per_year=periods_per_year)
    return {
        "n_folds": int(len(folds)),
        "purge_bars": int(purge_bars),
        "embargo_bars": int(embargo_bars),
        "oos_bars": int(len(stitched_oos)),
        "oos_sharpe": stitched_metrics["sharpe"],
        "oos_cagr": stitched_metrics["cagr"],
        "oos_max_drawdown": stitched_metrics["max_drawdown"],
        "folds": folds,
    }


def compute_almgren_chriss_capacity_curve(
    gross_returns: Sequence[float],
    *,
    annual_turnover: float,
    base_fee_bp: float,
    base_half_spread_bp: float,
    effective_adv_usd: float,
    avg_active_legs: float = 12.0,
    y_temp: float = DEFAULT_IMPACT_Y_TEMP,
    y_perm: float = DEFAULT_IMPACT_Y_PERM,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    target_sharpe: float = 1.0,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, Any]:
    """Almgren-Chriss square-root temporary + permanent impact AUM capacity decay curve.

    Formula:
      daily_traded_notional(AUM) = AUM * (annual_turnover / 365)
      order_size_per_leg(AUM)    = daily_traded_notional / max(avg_active_legs, 1)
      pov(AUM)                   = order_size_per_leg / effective_adv_usd
      impact_bp(AUM)             = 10_000 * (Y_temp + Y_perm) * sigma_daily * sqrt(pov)
      total_one_way_bp(AUM)      = base_fee_bp + base_half_spread_bp + impact_bp(AUM)
      ann_cost_drag(AUM)         = annual_turnover * total_one_way_bp(AUM) * 1e-4
      SR_net(AUM)                = (ann_gross - ann_cost_drag(AUM)) / ann_vol
    """
    clean = [_require_finite(r, "gross_return") for r in gross_returns]
    mean_g, std_g = _sample_mean_std(clean)
    ann_gross = mean_g * periods_per_year
    ann_vol = std_g * math.sqrt(periods_per_year)
    sigma_daily = max(std_g, 0.005)
    adv = max(_require_positive(effective_adv_usd, "effective_adv_usd"), 1.0)
    legs = max(float(avg_active_legs), 1.0)
    turn = max(_require_non_negative(annual_turnover, "annual_turnover"), 0.0)
    y_comb = _require_non_negative(y_temp, "y_temp") + _require_non_negative(y_perm, "y_perm")
    fixed_bp = _require_non_negative(base_fee_bp, "base_fee_bp") + _require_non_negative(
        base_half_spread_bp, "base_half_spread_bp"
    )
    fixed_ann_drag = turn * fixed_bp * 1e-4

    # Closed-form coefficient: impact_ann_drag(AUM) = c_imp * sqrt(AUM)
    # where pov = AUM * (turn / (periods_per_year * legs * adv))
    pov_per_usd = turn / (float(periods_per_year) * legs * adv)
    c_imp = turn * y_comb * sigma_daily * math.sqrt(max(pov_per_usd, 0.0))

    tiers: List[Dict[str, Any]] = []
    pov_10m = 0.0
    for aum in aum_tiers_usd:
        a = _require_positive(aum, "aum_tier_usd")
        pov = a * pov_per_usd
        impact_bp = BP_DIVISOR * y_comb * sigma_daily * math.sqrt(max(pov, 0.0))
        total_cost_bp = fixed_bp + impact_bp
        ann_drag = fixed_ann_drag + c_imp * math.sqrt(a)
        ann_net = ann_gross - ann_drag
        sr_net = (ann_net / ann_vol) if ann_vol > _EPS else 0.0
        if abs(a - 10_000_000.0) < 1.0:
            pov_10m = pov
        tiers.append(
            {
                "aum_usd": _clean_float(a, 2),
                "pov": _clean_float(pov, 6),
                "impact_bp": _clean_float(impact_bp, 4),
                "total_one_way_cost_bp": _clean_float(total_cost_bp, 4),
                "annual_cost_drag": _clean_float(ann_drag, 6),
                "net_annual_return": _clean_float(ann_net, 6),
                "net_sharpe": _clean_float(sr_net, 4),
            }
        )

    # Closed-form breakeven AUM where SR_net(AUM) == target_sharpe
    budget_sr = ann_gross - fixed_ann_drag - target_sharpe * ann_vol
    if budget_sr <= 0.0:
        breakeven_aum = 0.0
    elif c_imp <= _EPS:
        breakeven_aum = MAX_CAPACITY_AUM_USD
    else:
        breakeven_aum = min(MAX_CAPACITY_AUM_USD, (budget_sr / c_imp) ** 2)

    budget_zero = ann_gross - fixed_ann_drag
    if budget_zero <= 0.0:
        zero_alpha_aum = 0.0
    elif c_imp <= _EPS:
        zero_alpha_aum = MAX_CAPACITY_AUM_USD
    else:
        zero_alpha_aum = min(MAX_CAPACITY_AUM_USD, (budget_zero / c_imp) ** 2)

    return {
        "y_temp": _clean_float(y_temp, 4),
        "y_perm": _clean_float(y_perm, 4),
        "y_combined": _clean_float(y_comb, 4),
        "effective_adv_usd": _clean_float(adv, 2),
        "annual_turnover": _clean_float(turn, 4),
        "target_sharpe_breakeven": _clean_float(target_sharpe, 2),
        "breakeven_aum_usd": _clean_float(breakeven_aum, 2),
        "zero_alpha_aum_usd": _clean_float(zero_alpha_aum, 2),
        "pov_at_10m_usd": _clean_float(pov_10m, 6),
        "tiers": tiers,
    }


# ---------------------------------------------------------------------------
# 4. Core Pure Causal Multi-Sleeve Engine & Exact Decimal NAV Simulator
# ---------------------------------------------------------------------------
def _rolling_median(values: Sequence[float]) -> float:
    n = len(values)
    if n == 0:
        return 0.0
    s = sorted(values)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


def _rolling_beta(coin_rets: Sequence[float], btc_rets: Sequence[float], clip_lo: float, clip_hi: float) -> float:
    n = min(len(coin_rets), len(btc_rets))
    if n < 10:
        return 1.0
    rc = coin_rets[-n:]
    rb = btc_rets[-n:]
    mc = math.fsum(rc) / float(n)
    mb = math.fsum(rb) / float(n)
    var_b = math.fsum((x - mb) ** 2 for x in rb)
    if var_b <= 1e-12:
        return 1.0
    cov = math.fsum((rc[i] - mc) * (rb[i] - mb) for i in range(n))
    return max(clip_lo, min(clip_hi, cov / var_b))


def _valid_px(v: Optional[float]) -> bool:
    return v is not None and not isinstance(v, bool) and math.isfinite(v) and v > 0.0


def _valid_nonneg(v: Optional[float]) -> bool:
    return v is not None and not isinstance(v, bool) and math.isfinite(v) and v >= 0.0


def _valid_finite(v: Optional[float]) -> bool:
    return v is not None and not isinstance(v, bool) and math.isfinite(v)


def _generate_causal_sleeve_targets(
    panel: SpotBasisNoticesPanel,
    cfg: SpotBasisNoticesConfig,
    *,
    sign_flips: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Strictly causal day-by-day target weight generator across all 3 sleeves.

    Guarantees:
      - At bar ``t``, ONLY observations at indices ``<= t`` and notices with
        ``max(announcement_ts_ms, arrival_ts_ms) <= bar_close_ts_ms[t]`` are ever read.
      - Zero forward peeks, zero global normalization, bit-for-bit prefix invariance.
    """
    n_days = len(panel.dates)
    coins = panel.coins
    btc = panel.btc_symbol
    has_btc = btc in panel.perp_close

    # Fail-closed freshness/clock check (GROUND_TRUTH.md §2, §6.1)
    freshness_ok = (
        panel.data_age_hours <= cfg.max_data_age_hours
        and abs(panel.clock_skew_s) <= cfg.max_clock_skew_s
    )

    # Index notices ONLY by visibility timestamp when iterating causally:
    # We keep the unsorted/raw notices untouched and check `e.visible_ts_ms <= decision_ts_ms`
    # at each day `t` so inserting/permuting future notices NEVER alters prefix state.
    all_notices = panel.notices

    # Per-coin causal rolling state
    alpha_b = 2.0 / float(cfg.carry_basis_ema_span + 1)
    alpha_f = 2.0 / float(cfg.carry_funding_ema_span + 1)
    log_basis_hist: Dict[str, List[float]] = {c: [] for c in coins}
    perp_qvol_hist: Dict[str, List[float]] = {c: [] for c in coins}
    spot_qvol_hist: Dict[str, List[float]] = {c: [] for c in coins}
    perp_ret_hist: Dict[str, List[float]] = {c: [] for c in coins}
    fund_hist: Dict[str, List[float]] = {c: [] for c in coins}
    basis_ema: Dict[str, Optional[float]] = {c: None for c in coins}
    fund_ema: Dict[str, Optional[float]] = {c: None for c in coins}
    carry_dir: Dict[str, int] = {c: 0 for c in coins}
    last_arrived_perp_close: Dict[str, Optional[float]] = {c: None for c in coins}

    # Event tracking state (purely causal, keyed by event_id)
    delist_entry_px: Dict[str, float] = {}
    delist_stopped: set[str] = set()
    listing_anchor_px: Dict[str, float] = {}

    # Output daily sleeve weight tables
    # Sleeve 1 has BOTH spot and perp legs; Sleeves 2 & 3 trade perp legs (+ BTC perp hedge)
    s1_spot_targets: List[Dict[str, float]] = []
    s1_perp_targets: List[Dict[str, float]] = []
    s2_perp_targets: List[Dict[str, float]] = []
    s3_perp_targets: List[Dict[str, float]] = []
    daily_top10_sets: List[frozenset[str]] = []

    # Diagnostics counters
    scale_rejected_coin_days = 0
    carry_cost_gated_cnt = 0
    delist_squeeze_stops = 0
    arrival_gate_blocked_bars = 0
    delist_events_triggered: set[str] = set()
    listing_events_triggered: set[str] = set()
    leverage_events_triggered: set[str] = set()
    overlap_counts: List[int] = []
    seen_notice_ids: set[str] = set()
    notice_type_counts: Dict[str, int] = {et: 0 for et in VALID_EVENT_TYPES}

    spot_fee_bp = cfg.active_spot_fee_bp
    perp_fee_bp = cfg.perp_taker_fee_bp

    for t in range(n_days):
        decision_ts = panel.bar_close_ts_ms[t]
        data_avail_ts = panel.bar_arrival_ts(t)

        # Strict causal arrival gate (arrival_ts_ms <= decision_ts_ms, ZERO post-decision tolerance):
        # Unarrived bars or failed freshness/clock fail closed BEFORE touching rolling state or targets.
        if not freshness_ok or data_avail_ts > decision_ts:
            if data_avail_ts > decision_ts:
                arrival_gate_blocked_bars += 1
            daily_top10_sets.append(daily_top10_sets[-1] if daily_top10_sets else frozenset())
            s1_spot_targets.append({})
            s1_perp_targets.append({})
            s2_perp_targets.append({})
            s3_perp_targets.append({})
            continue

        # Update causal per-coin rolling histories with arrived bar `t` ONLY.
        # Prior close MUST come from `last_arrived_perp_close` (strictly skipping any unarrived bar).
        btc_ret_t = 0.0
        if has_btc:
            bp0 = last_arrived_perp_close.get(btc)
            bp1 = panel.perp_close[btc][t]
            if _valid_px(bp0) and _valid_px(bp1):
                btc_ret_t = (float(bp1) - float(bp0)) / float(bp0)  # type: ignore[arg-type]
            perp_ret_hist[btc].append(btc_ret_t)
            if len(perp_ret_hist[btc]) > cfg.delist_beta_window + 5:
                del perp_ret_hist[btc][0]

        med_pqvol: Dict[str, float] = {}
        med_sqvol: Dict[str, float] = {}
        raw_basis_t: Dict[str, float] = {}
        scale_ok_t: Dict[str, bool] = {}

        for c in coins:
            pp = panel.perp_close[c][t]
            ps = panel.spot_close[c][t]
            pq = panel.perp_qvol[c][t]
            sq = panel.spot_qvol[c][t]
            fr = panel.daily_funding[c][t]

            if _valid_nonneg(pq):
                perp_qvol_hist[c].append(float(pq))  # type: ignore[arg-type]
                if len(perp_qvol_hist[c]) > cfg.carry_vol_window:
                    del perp_qvol_hist[c][0]
            if _valid_nonneg(sq):
                spot_qvol_hist[c].append(float(sq))  # type: ignore[arg-type]
                if len(spot_qvol_hist[c]) > cfg.carry_vol_window:
                    del spot_qvol_hist[c][0]

            if c != btc:
                r_c = 0.0
                p0 = last_arrived_perp_close.get(c)
                if _valid_px(p0) and _valid_px(pp):
                    r_c = (float(pp) - float(p0)) / float(p0)  # type: ignore[arg-type]
                perp_ret_hist[c].append(r_c)
                if len(perp_ret_hist[c]) > cfg.delist_beta_window + 5:
                    del perp_ret_hist[c][0]

            last_arrived_perp_close[c] = float(pp) if _valid_px(pp) else None

            if _valid_finite(fr):
                f_val = float(fr)  # type: ignore[arg-type]
                fund_hist[c].append(f_val)
                if len(fund_hist[c]) > 14:
                    del fund_hist[c][0]
                fund_ema[c] = f_val if fund_ema[c] is None else (alpha_f * f_val + (1.0 - alpha_f) * fund_ema[c])

            med_pqvol[c] = _rolling_median(perp_qvol_hist[c]) if perp_qvol_hist[c] else 0.0
            med_sqvol[c] = _rolling_median(spot_qvol_hist[c]) if spot_qvol_hist[c] else 0.0

            if _valid_px(pp) and _valid_px(ps):
                ratio = float(pp) / float(ps)  # type: ignore[arg-type]
                lb = math.log(ratio)
                log_basis_hist[c].append(lb)
                if len(log_basis_hist[c]) > cfg.carry_scale_window:
                    del log_basis_hist[c][0]
                rb = max(-0.15, min(0.15, (float(pp) - float(ps)) / float(ps)))  # type: ignore[arg-type]
                raw_basis_t[c] = rb
                basis_ema[c] = rb if basis_ema[c] is None else (alpha_b * rb + (1.0 - alpha_b) * basis_ema[c])
                if len(log_basis_hist[c]) >= 3:
                    med_lb = abs(_rolling_median(log_basis_hist[c]))
                    is_ok = med_lb < cfg.carry_scale_max_abs_log_basis
                    scale_ok_t[c] = is_ok
                    if not is_ok:
                        scale_rejected_coin_days += 1
                else:
                    scale_ok_t[c] = abs(lb) < cfg.carry_scale_max_abs_log_basis
                    if not scale_ok_t[c]:
                        scale_rejected_coin_days += 1
            else:
                scale_ok_t[c] = False

        # Rank coins strictly causally by trailing median perp quote volume at bar `t`
        ranked = sorted(
            (c for c in coins if med_pqvol[c] > 0.0),
            key=lambda sym: (-med_pqvol[sym], sym),
        )
        top10_set = frozenset(ranked[:10])
        daily_top10_sets.append(top10_set)

        # Rank strictly scale-matched, liquid overlapping spot+perp coins so broken ticker
        # collisions or perp-only contracts never steal Top-N cash-and-carry universe slots.
        carry_ranked = sorted(
            (
                c
                for c in coins
                if scale_ok_t.get(c, False)
                and med_pqvol[c] >= cfg.carry_min_perp_qvol_usd
                and med_sqvol[c] >= cfg.carry_min_spot_qvol_usd
            ),
            key=lambda sym: (-med_pqvol[sym], sym),
        )
        carry_rank_map = {sym: idx + 1 for idx, sym in enumerate(carry_ranked)}

        # Collect strictly causal visible notices at `decision_ts`
        visible_notices: List[ExchangeNoticeEvent] = []
        delist_blackout_coins: set[str] = set()
        for ev in all_notices:
            if ev.announcement_ts_ms <= decision_ts and ev.visible_ts_ms <= decision_ts:
                visible_notices.append(ev)
                if ev.event_id not in seen_notice_ids:
                    seen_notice_ids.add(ev.event_id)
                    notice_type_counts[ev.event_type] = notice_type_counts.get(ev.event_type, 0) + 1
                age_d = (decision_ts - ev.announcement_ts_ms) / float(DAY_MS)
                if ev.event_type in ("futures_delist", "spot_delist", "monitoring_tag"):
                    if 0.0 <= age_d <= float(cfg.carry_delist_blackout_days):
                        delist_blackout_coins.add(ev.symbol)
                if ev.event_type in ("perp_listing", "spot_listing") and ev.event_id not in listing_anchor_px:
                    px_now = panel.perp_close.get(ev.symbol, (None,) * n_days)[t]
                    if _valid_px(px_now):
                        listing_anchor_px[ev.event_id] = float(px_now)  # type: ignore[arg-type]

        # ------------------------------------------------------------------
        # SLEEVE 1: Spot-vs-Perp Cash-and-Carry Basis (Long Spot / Short Perp + Reverse)
        # ------------------------------------------------------------------
        s1_spot: Dict[str, float] = {}
        s1_perp: Dict[str, float] = {}
        if cfg.enable_cash_and_carry:
            overlap_elig_count = 0
            candidates: List[Tuple[str, int, float]] = []  # (coin, direction, net_edge_score)
            for c in coins:
                pp = panel.perp_close[c][t]
                ps = panel.spot_close[c][t]
                hs_p = panel.perp_half_spread_bp[c][t]
                hs_s = panel.spot_half_spread_bp[c][t]
                if not (_valid_px(pp) and _valid_px(ps) and _valid_nonneg(hs_p) and _valid_nonneg(hs_s)):
                    carry_dir[c] = 0
                    continue
                if not scale_ok_t.get(c, False):
                    carry_dir[c] = 0
                    continue
                if (
                    med_pqvol[c] < cfg.carry_min_perp_qvol_usd
                    or med_sqvol[c] < cfg.carry_min_spot_qvol_usd
                    or carry_rank_map.get(c, 999999) > cfg.carry_top_n
                ):
                    carry_dir[c] = 0
                    continue
                overlap_elig_count += 1

                is_large = c in top10_set
                slip = cfg.slip_large_bp if is_large else cfg.slip_small_bp
                one_way_2leg_bp = spot_fee_bp + perp_fee_bp + float(hs_s) + float(hs_p) + 2.0 * slip  # type: ignore[arg-type]
                rt_2leg_bp = 2.0 * one_way_2leg_bp

                b_cur = raw_basis_t[c]
                b_sm = basis_ema[c] if basis_ema[c] is not None else b_cur
                f_sm = fund_ema[c] if fund_ema[c] is not None else 0.0
                h_days = cfg.carry_expected_hold_days

                # Positive carry: Long Spot / Short Perp
                exp_pos_bp = (f_sm * h_days + cfg.carry_basis_conv_frac * 0.5 * (b_cur + b_sm)) * BP_DIVISOR
                ann_pos = f_sm * DAYS_PER_YEAR + cfg.carry_basis_conv_frac * b_cur * (DAYS_PER_YEAR / h_days)

                # Reverse carry: Short Spot / Long Perp (explicit short-spot borrow cost!)
                borrow_ann = cfg.short_spot_borrow_ann_large if is_large else cfg.short_spot_borrow_ann_alt
                borrow_daily = borrow_ann / DAYS_PER_YEAR
                exp_rev_bp = (
                    (-f_sm - borrow_daily) * h_days + cfg.carry_basis_conv_frac * (-0.5 * (b_cur + b_sm))
                ) * BP_DIVISOR
                ann_rev = (-f_sm - borrow_daily) * DAYS_PER_YEAR + cfg.carry_basis_conv_frac * (-b_cur) * (
                    DAYS_PER_YEAR / h_days
                )

                prev_d = carry_dir[c]
                new_d = 0
                edge_bp = 0.0
                blocked = c in delist_blackout_coins

                if prev_d == 1:
                    if not blocked and exp_pos_bp > cfg.carry_exit_hurdle_bp:
                        new_d = 1
                        edge_bp = max(exp_pos_bp, 1.0)
                elif prev_d == -1:
                    if cfg.enable_reverse_carry and not blocked and exp_rev_bp > cfg.carry_exit_hurdle_bp:
                        new_d = -1
                        edge_bp = max(exp_rev_bp, 1.0)
                else:
                    if (
                        not blocked
                        and exp_pos_bp > cfg.carry_cost_hurdle_mult * rt_2leg_bp
                        and ann_pos >= cfg.carry_min_ann_yield
                    ):
                        new_d = 1
                        edge_bp = exp_pos_bp - rt_2leg_bp
                    elif (
                        cfg.enable_reverse_carry
                        and not blocked
                        and b_cur <= -cfg.reverse_basis_min_discount
                        and exp_rev_bp > cfg.carry_cost_hurdle_mult * rt_2leg_bp
                        and ann_rev >= cfg.carry_min_ann_reverse_yield
                    ):
                        new_d = -1
                        edge_bp = exp_rev_bp - rt_2leg_bp
                    elif exp_pos_bp > 0.0 or exp_rev_bp > 0.0:
                        carry_cost_gated_cnt += 1

                carry_dir[c] = new_d
                if new_d != 0:
                    candidates.append((c, new_d, max(edge_bp, 1.0)))

            overlap_counts.append(overlap_elig_count)

            if candidates:
                # Score-proportional sizing bounded by per-coin cap and sleeve side notional cap
                candidates.sort(key=lambda item: (-item[2], item[0]))
                score_sum = math.fsum(item[2] for item in candidates)
                raw_u: Dict[str, float] = {}
                for c, d_sign, sc in candidates:
                    w_mag = min(cfg.carry_max_coin_weight, cfg.carry_max_notional_per_side * (sc / score_sum))
                    # Boost toward max_coin_weight when few high-conviction carry trades exist
                    w_mag = min(cfg.carry_max_coin_weight, max(w_mag, min(cfg.carry_max_coin_weight, 0.025)))
                    flip = sign_flips.get(f"s1:{c}", 1.0) if sign_flips else 1.0
                    raw_u[c] = float(d_sign) * w_mag * flip
                tot_u = math.fsum(abs(v) for v in raw_u.values())
                if tot_u > cfg.carry_max_notional_per_side and tot_u > _EPS:
                    scale = cfg.carry_max_notional_per_side / tot_u
                    raw_u = {c: v * scale for c, v in raw_u.items()}
                for c, u in raw_u.items():
                    if abs(u) > 1e-12:
                        s1_spot[c] = u
                        s1_perp[c] = -u

        # ------------------------------------------------------------------
        # SLEEVE 2: Delisting Notice Short Event (Causal, Beta-Hedged)
        # ------------------------------------------------------------------
        s2_perp: Dict[str, float] = {}
        if cfg.enable_delisting_event:
            coin_short_w: Dict[str, float] = {}
            for ev in visible_notices:
                if ev.event_type not in ("futures_delist", "spot_delist", "monitoring_tag"):
                    continue
                if ev.event_type == "monitoring_tag" and not cfg.include_monitoring_tags:
                    continue
                c = ev.symbol
                if c not in panel.perp_close or c == btc:
                    continue
                if ev.event_id in delist_stopped:
                    continue
                age_d = (decision_ts - ev.announcement_ts_ms) / float(DAY_MS)
                if age_d < 0.0 or age_d > float(cfg.delist_hold_days):
                    continue
                # Respect scheduled pre-delist exit window if disclosed in announcement
                if ev.effective_ts_ms is not None:
                    if decision_ts + cfg.delist_pre_exit_buffer_days * DAY_MS > ev.effective_ts_ms:
                        continue
                pp = panel.perp_close[c][t]
                if not _valid_px(pp) or med_pqvol.get(c, 0.0) < cfg.delist_min_qvol_usd:
                    continue

                # Adverse squeeze stop-loss check (strictly causal)
                if ev.event_id in delist_entry_px:
                    adverse_ret = (float(pp) / delist_entry_px[ev.event_id]) - 1.0  # type: ignore[arg-type]
                    if adverse_ret >= cfg.delist_squeeze_stop_pct:
                        delist_stopped.add(ev.event_id)
                        delist_squeeze_stops += 1
                        continue
                else:
                    delist_entry_px[ev.event_id] = float(pp)  # type: ignore[arg-type]

                conv = 1.0 if ev.event_type == "futures_delist" else (0.85 if ev.event_type == "spot_delist" else 0.45)
                w_mag = min(cfg.delist_max_event_weight, cfg.delist_base_event_weight * conv)
                flip = sign_flips.get(f"s2:{ev.event_id}", 1.0) if sign_flips else 1.0
                cand_w = -w_mag * flip
                # Keep strongest conviction if multiple notices hit the same coin
                if c not in coin_short_w or abs(cand_w) > abs(coin_short_w[c]):
                    coin_short_w[c] = cand_w
                    delist_events_triggered.add(ev.event_id)

            if coin_short_w:
                tot_s2 = math.fsum(abs(v) for v in coin_short_w.values())
                if tot_s2 > cfg.delist_max_short_gross and tot_s2 > _EPS:
                    sc2 = cfg.delist_max_short_gross / tot_s2
                    coin_short_w = {c: v * sc2 for c, v in coin_short_w.items()}
                btc_hedge = 0.0
                for c, w_c in coin_short_w.items():
                    s2_perp[c] = w_c
                    if has_btc:
                        beta_c = _rolling_beta(
                            perp_ret_hist[c],
                            perp_ret_hist[btc],
                            cfg.delist_beta_clip_min,
                            cfg.delist_beta_clip_max,
                        )
                        btc_hedge += -beta_c * w_c
                if has_btc and abs(btc_hedge) > 1e-12:
                    s2_perp[btc] = max(-cfg.delist_max_btc_hedge, min(cfg.delist_max_btc_hedge, btc_hedge))

        # ------------------------------------------------------------------
        # SLEEVE 3: New Listing & Leverage-Tier Event (Causal, <= 4% per event)
        # ------------------------------------------------------------------
        s3_perp: Dict[str, float] = {}
        if cfg.enable_listing_leverage_event:
            coin_ev_w: Dict[str, float] = {}
            for ev in visible_notices:
                if ev.event_type not in (
                    "perp_listing",
                    "spot_listing",
                    "leverage_expansion",
                    "leverage_compression",
                ):
                    continue
                c = ev.symbol
                if c not in panel.perp_close or c == btc:
                    continue
                pp = panel.perp_close[c][t]
                hs_p = panel.perp_half_spread_bp[c][t]
                if not (_valid_px(pp) and _valid_nonneg(hs_p)):
                    continue
                q_ok = med_pqvol.get(c, 0.0) >= cfg.listing_min_qvol_usd
                if not q_ok:
                    # Freshly listed coins may have only 1-2 bars of volume history
                    pq_now = panel.perp_qvol[c][t]
                    if not (_valid_nonneg(pq_now) and float(pq_now) >= cfg.listing_min_qvol_usd):  # type: ignore[arg-type]
                        continue

                age_d = (decision_ts - ev.announcement_ts_ms) / float(DAY_MS)
                if age_d < 0.0:
                    continue

                is_large = c in top10_set
                slip = cfg.slip_large_bp if is_large else cfg.slip_small_bp
                rt_perp_bp = 2.0 * (perp_fee_bp + float(hs_p) + slip)  # type: ignore[arg-type]

                direction = 0
                conv = 0.0
                expected_edge_bp = 0.0

                if ev.event_type in ("perp_listing", "spot_listing"):
                    if age_d < float(cfg.listing_reprice_days):
                        ret_1d = perp_ret_hist[c][-1] if perp_ret_hist[c] else 0.0
                        ann_f = (fund_ema[c] or 0.0) * DAYS_PER_YEAR
                        if ret_1d < cfg.listing_max_chase_1d_ret and ann_f < 0.45:
                            direction = 1
                            conv = 1.0 if ev.event_type == "spot_listing" else 0.85
                            expected_edge_bp = 110.0 * conv
                    elif age_d <= float(cfg.listing_fade_end_days):
                        anchor = listing_anchor_px.get(ev.event_id, float(pp))  # type: ignore[arg-type]
                        cum_runup = (float(pp) / anchor - 1.0) if anchor > _EPS else 0.0  # type: ignore[arg-type]
                        f3 = (
                            (math.fsum(fund_hist[c][-3:]) / float(len(fund_hist[c][-3:])))
                            if fund_hist[c]
                            else 0.0
                        )
                        ann_f3 = f3 * DAYS_PER_YEAR
                        if cum_runup >= cfg.listing_fade_min_runup or ann_f3 >= cfg.listing_fade_min_ann_funding:
                            direction = -1
                            conv = min(1.0, max(0.6, cum_runup / 0.15))
                            expected_edge_bp = 95.0 * conv
                elif ev.event_type == "leverage_expansion":
                    if age_d < float(cfg.leverage_expansion_hold_days):
                        lb_val = ev.leverage_before or 20
                        la_val = ev.leverage_after or 50
                        if la_val > lb_val:
                            ratio_step = float(la_val - lb_val) / float(max(lb_val, 1))
                            direction = 1
                            conv = min(1.0, max(0.55, 1.2 * ratio_step))
                            expected_edge_bp = 85.0 * conv
                elif ev.event_type == "leverage_compression":
                    if age_d < float(cfg.leverage_compression_hold_days):
                        lb_val = ev.leverage_before or 25
                        la_val = ev.leverage_after or 10
                        if la_val < lb_val:
                            ratio_step = float(lb_val - la_val) / float(max(lb_val, 1))
                            direction = -1
                            conv = min(1.0, max(0.60, 1.4 * ratio_step))
                            expected_edge_bp = 100.0 * conv

                if direction == 0 or expected_edge_bp <= cfg.listing_cost_gate_mult * rt_perp_bp:
                    continue

                w_mag = min(cfg.listing_max_event_weight, cfg.listing_base_event_weight * conv)
                # Enforce hard <= 4% per-event cap
                w_mag = min(w_mag, MAX_EVENT_CAP_HARD)
                flip = sign_flips.get(f"s3:{ev.event_id}", 1.0) if sign_flips else 1.0
                cand_w = float(direction) * w_mag * flip
                if c not in coin_ev_w or abs(cand_w) > abs(coin_ev_w[c]):
                    coin_ev_w[c] = cand_w
                    if ev.event_type in ("perp_listing", "spot_listing"):
                        listing_events_triggered.add(ev.event_id)
                    else:
                        leverage_events_triggered.add(ev.event_id)

            if coin_ev_w:
                tot_s3 = math.fsum(abs(v) for v in coin_ev_w.values())
                if tot_s3 > cfg.listing_max_gross and tot_s3 > _EPS:
                    sc3 = cfg.listing_max_gross / tot_s3
                    coin_ev_w = {c: v * sc3 for c, v in coin_ev_w.items()}
                btc_hedge3 = 0.0
                for c, w_c in coin_ev_w.items():
                    s3_perp[c] = w_c
                    if has_btc:
                        beta_c = _rolling_beta(
                            perp_ret_hist[c],
                            perp_ret_hist[btc],
                            cfg.delist_beta_clip_min,
                            cfg.delist_beta_clip_max,
                        )
                        btc_hedge3 += -beta_c * w_c
                if has_btc and abs(btc_hedge3) > 1e-12:
                    s3_perp[btc] = max(-cfg.listing_max_btc_hedge, min(cfg.listing_max_btc_hedge, btc_hedge3))

        # ------------------------------------------------------------------
        # Portfolio-level gross leverage cap (<= max_gross_leverage = 2.0x)
        # ------------------------------------------------------------------
        total_gross = (
            math.fsum(abs(v) for v in s1_spot.values())
            + math.fsum(abs(v) for v in s1_perp.values())
            + math.fsum(abs(v) for v in s2_perp.values())
            + math.fsum(abs(v) for v in s3_perp.values())
        )
        if total_gross > cfg.max_gross_leverage and total_gross > _EPS:
            g_scale = cfg.max_gross_leverage / total_gross
            s1_spot = {c: v * g_scale for c, v in s1_spot.items()}
            s1_perp = {c: v * g_scale for c, v in s1_perp.items()}
            s2_perp = {c: v * g_scale for c, v in s2_perp.items()}
            s3_perp = {c: v * g_scale for c, v in s3_perp.items()}

        s1_spot_targets.append(s1_spot)
        s1_perp_targets.append(s1_perp)
        s2_perp_targets.append(s2_perp)
        s3_perp_targets.append(s3_perp)

    return {
        "s1_spot": s1_spot_targets,
        "s1_perp": s1_perp_targets,
        "s2_perp": s2_perp_targets,
        "s3_perp": s3_perp_targets,
        "daily_top10": daily_top10_sets,
        "freshness_ok": freshness_ok,
        "diagnostics": {
            "scale_rejected_coin_days": int(scale_rejected_coin_days),
            "carry_cost_gated_decisions": int(carry_cost_gated_cnt),
            "delist_squeeze_stops": int(delist_squeeze_stops),
            "arrival_gate_blocked_bars": int(arrival_gate_blocked_bars),
            "delist_events_triggered": int(len(delist_events_triggered)),
            "listing_events_triggered": int(len(listing_events_triggered)),
            "leverage_events_triggered": int(len(leverage_events_triggered)),
            "avg_eligible_overlap_coins": _clean_float(
                (math.fsum(overlap_counts) / float(len(overlap_counts))) if overlap_counts else 0.0,
                2,
            ),
            "max_eligible_overlap_coins": int(max(overlap_counts) if overlap_counts else 0),
            "visible_notices_by_type": notice_type_counts,
        },
    }


def _apply_order_execution_realism(
    prev_held: Mapping[str, float],
    target: Mapping[str, float],
    *,
    nav_usd: float,
    qvol_map: Mapping[str, Tuple[Optional[float], ...]],
    px_map: Mapping[str, Tuple[Optional[float], ...]],
    t_exec: int,
    min_order_usd: float,
    max_daily_pov: float,
) -> Tuple[Dict[str, float], Dict[str, float], int, int]:
    """Apply $10 minimum notional (never blocking reductions!), zero-liquidity opening
    rejection, and POV partial-fill caps.

    Returns ``(new_held, traded_delta, partial_fills, min_order_skips)``.
    """
    all_syms = sorted(set(prev_held.keys()) | set(target.keys()))
    new_held: Dict[str, float] = {}
    traded: Dict[str, float] = {}
    partial_fills = 0
    min_order_skips = 0

    for c in all_syms:
        w0 = prev_held.get(c, 0.0)
        wt = target.get(c, 0.0)
        dw = wt - w0
        if abs(dw) <= 1e-12:
            if abs(w0) > 1e-12:
                new_held[c] = w0
            continue
        is_reduction = abs(wt) < abs(w0) - 1e-12 and (wt == 0.0 or (wt * w0 >= 0.0))
        notional = abs(dw) * nav_usd

        # $10 min order check: NEVER blocks risk-reducing closes (GROUND_TRUTH.md §1.1, §4)
        if not is_reduction and notional < min_order_usd:
            min_order_skips += 1
            if abs(w0) > 1e-12:
                new_held[c] = w0
            continue

        # If target market has no valid price at exec bar, reject new openings / risk increases
        px_val = px_map[c][t_exec] if c in px_map else None
        if not _valid_px(px_val) and not is_reduction:
            if abs(w0) > 1e-12:
                new_held[c] = w0
            continue

        # Executable liquidity gate & participation cap:
        # Reject NEW openings / risk increases whenever quote volume is missing, non-finite, or <= 0.
        # Risk-reducing closes remain permitted (or carry explicit POV-capped residual).
        q_val = qvol_map[c][t_exec] if c in qvol_map else None
        has_exec_qvol = _valid_nonneg(q_val) and float(q_val) > 0.0  # type: ignore[arg-type]
        if not has_exec_qvol:
            if not is_reduction:
                if w0 * wt < 0.0:
                    # Sign flip on zero liquidity: permit ONLY the risk-reducing close to 0.0,
                    # rejecting the new opposite-side opening.
                    wt = 0.0
                    dw = -w0
                    is_reduction = True
                else:
                    if abs(w0) > 1e-12:
                        new_held[c] = w0
                    continue
        elif nav_usd > _EPS:
            max_dw_notional = max_daily_pov * float(q_val)  # type: ignore[arg-type]
            if is_reduction:
                # Allow up to 3x POV on urgent risk reductions
                max_dw_notional *= 3.0
            if notional > max_dw_notional:
                fill_frac = max_dw_notional / notional
                dw *= fill_frac
                wt = w0 + dw
                partial_fills += 1
                if not is_reduction and abs(dw) * nav_usd < min_order_usd:
                    min_order_skips += 1
                    if abs(w0) > 1e-12:
                        new_held[c] = w0
                    continue

        if abs(wt) > 1e-12:
            new_held[c] = wt
        if abs(dw) > 1e-12:
            traded[c] = dw

    return new_held, traded, partial_fills, min_order_skips


def simulate_spot_basis_notices_engine(
    panel: SpotBasisNoticesPanel,
    config: Optional[SpotBasisNoticesConfig] = None,
    *,
    starting_capital_usd: float = 200_000.0,
    cost_mult: float = 1.0,
    signal_lag: int = 0,
    live: bool = False,
    _sign_flips: Optional[Mapping[str, float]] = None,
    _precomputed_targets: Optional[Dict[str, Any]] = None,
    _extra_basis_shock_by_day: Optional[Mapping[int, float]] = None,
    _extra_margin_squeeze_bp_by_day: Optional[Mapping[int, float]] = None,
    _borrow_mult: float = 1.0,
) -> Dict[str, Any]:
    """Run strictly causal multi-sleeve simulation with exact Decimal NAV accounting.

    Returns complete performance metrics, exact ``$0.00``-residual Decimal NAV
    accounting, per-sleeve attribution, basis vs funding PnL breakdown,
    Meucci ENB, and deterministic ``prefix_sha256_16``.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or SpotBasisNoticesConfig()
    cap0 = _require_positive(starting_capital_usd, "starting_capital_usd")
    cmult = _require_positive(cost_mult, "cost_mult")
    lag = _require_int(signal_lag, "signal_lag", minimum=0)
    bmult = _require_positive(_borrow_mult, "_borrow_mult")

    targets = (
        _precomputed_targets
        if _precomputed_targets is not None
        else _generate_causal_sleeve_targets(panel, cfg, sign_flips=_sign_flips)
    )

    n_days = len(panel.dates)
    btc = panel.btc_symbol
    has_btc = btc in panel.perp_close
    spot_fee_bp = cfg.active_spot_fee_bp
    perp_fee_bp = cfg.perp_taker_fee_bp

    # Exact Decimal NAV & additive conservation accumulators
    start_nav_dec = _q_cent(cap0)
    nav_dec = start_nav_dec
    cum_price_basis_dec = _DEC_ZERO
    cum_basis_only_dec = _DEC_ZERO
    cum_event_price_dec = _DEC_ZERO
    cum_funding_dec = _DEC_ZERO
    cum_borrow_dec = _DEC_ZERO
    cum_exec_dec = _DEC_ZERO
    cum_delist_pen_dec = _DEC_ZERO

    sleeve_cum_net_dec: Dict[str, Decimal] = {s: _DEC_ZERO for s in SLEEVE_IDS}
    sleeve_cum_price_dec: Dict[str, Decimal] = {s: _DEC_ZERO for s in SLEEVE_IDS}
    sleeve_cum_fund_dec: Dict[str, Decimal] = {s: _DEC_ZERO for s in SLEEVE_IDS}
    sleeve_cum_borrow_dec: Dict[str, Decimal] = {s: _DEC_ZERO for s in SLEEVE_IDS}
    sleeve_cum_exec_dec: Dict[str, Decimal] = {s: _DEC_ZERO for s in SLEEVE_IDS}
    sleeve_daily_rets: Dict[str, List[float]] = {s: [] for s in SLEEVE_IDS}
    sleeve_gross_sum: Dict[str, float] = {s: 0.0 for s in SLEEVE_IDS}
    sleeve_active_days: Dict[str, int] = {s: 0 for s in SLEEVE_IDS}
    sleeve_trade_counts: Dict[str, int] = {s: 0 for s in SLEEVE_IDS}

    daily_net_returns: List[float] = []
    daily_gross_returns: List[float] = []
    btc_daily_returns: List[float] = []
    equity_curve_usd: List[float] = []
    daily_gross_series: List[float] = []
    daily_turnover_series: List[float] = []

    # Held positions entering bar `t`
    held_s1_spot: Dict[str, float] = {}
    held_s1_perp: Dict[str, float] = {}
    held_s2_perp: Dict[str, float] = {}
    held_s3_perp: Dict[str, float] = {}

    total_partial_fills = 0
    total_min_order_skips = 0
    total_delist_force_closes = 0
    max_observed_event_weight = 0.0
    max_observed_gross = 0.0
    max_carry_delta_imbalance = 0.0
    unhedged_carry_bar_coins = 0
    exec_arrival_gate_skips = 0

    # Strictly causal last-arrived price memory (never populated by unarrived bars!)
    last_arrived_spot_close: Dict[str, Optional[float]] = {c: None for c in panel.coins}
    last_arrived_perp_close: Dict[str, Optional[float]] = {c: None for c in panel.coins}

    # Prefix hash material (strictly causal bar-by-bar ledger)
    prefix_trace: List[Dict[str, Any]] = []

    for t in range(n_days):
        nav_prev_dec = nav_dec
        nav_prev_f = float(nav_prev_dec)

        # Strict causal arrival gate FIRST — BEFORE marks, PnL, funding, forced-close,
        # BTC benchmark reads, or rebalance! Unarrived bars are completely invisible at decision_ts[t].
        bar_arrived_t = panel.bar_arrival_ts(t) <= panel.bar_close_ts_ms[t]

        # BTC benchmark return on day t (strictly over arrived bars only)
        btc_r = 0.0
        if bar_arrived_t and has_btc:
            bp0 = last_arrived_perp_close.get(btc)
            bp1 = panel.perp_close[btc][t]
            if _valid_px(bp0) and _valid_px(bp1):
                btc_r = (float(bp1) - float(bp0)) / float(bp0)  # type: ignore[arg-type]
        btc_daily_returns.append(btc_r)

        top10 = targets["daily_top10"][t]
        basis_shock_t = _extra_basis_shock_by_day.get(t, 0.0) if _extra_basis_shock_by_day else 0.0
        squeeze_bp_t = _extra_margin_squeeze_bp_by_day.get(t, 0.0) if _extra_margin_squeeze_bp_by_day else 0.0

        # ------------------------------------------------------------------
        # 1. Realize PnL on held positions across day `t` (ONLY if bar `t` has arrived!)
        # ------------------------------------------------------------------
        s_price_ret = {s: 0.0 for s in SLEEVE_IDS}
        s_fund_ret = {s: 0.0 for s in SLEEVE_IDS}
        s_borrow_ret = {s: 0.0 for s in SLEEVE_IDS}
        s_exec_ret = {s: 0.0 for s in SLEEVE_IDS}
        day_delist_pen_ret = 0.0

        if bar_arrived_t:
            # Sleeve 1 realized PnL (spot leg + perp leg = basis + any carried residual unhedged leg)
            s1_coins = sorted(set(held_s1_spot.keys()) | set(held_s1_perp.keys()))
            s1_force_remove: List[Tuple[str, bool, bool]] = []
            for c in s1_coins:
                ws = held_s1_spot.get(c, 0.0)
                wp = held_s1_perp.get(c, 0.0)
                has_s = abs(ws) > 1e-12
                has_p = abs(wp) > 1e-12
                if t > 0:
                    sp0, sp1 = last_arrived_spot_close.get(c), panel.spot_close[c][t]
                    pp0, pp1 = last_arrived_perp_close.get(c), panel.perp_close[c][t]
                    spot_ok = (not has_s) or (_valid_px(sp0) and _valid_px(sp1))
                    perp_ok = (not has_p) or (_valid_px(pp0) and _valid_px(pp1))
                    if spot_ok and perp_ok:
                        if has_s:
                            rs = (float(sp1) - float(sp0)) / float(sp0)  # type: ignore[arg-type]
                            s_price_ret["spot_perp_cash_and_carry"] += ws * rs + ws * basis_shock_t
                            if ws < 0.0:
                                b_ann = cfg.short_spot_borrow_ann_large if c in top10 else cfg.short_spot_borrow_ann_alt
                                s_borrow_ret["spot_perp_cash_and_carry"] += (-ws) * (b_ann * bmult / DAYS_PER_YEAR)
                        if has_p:
                            rp = (float(pp1) - float(pp0)) / float(pp0)  # type: ignore[arg-type]
                            s_price_ret["spot_perp_cash_and_carry"] += wp * rp
                            fr = panel.daily_funding[c][t]
                            if _valid_finite(fr):
                                s_fund_ret["spot_perp_cash_and_carry"] += -wp * float(fr)  # type: ignore[arg-type]
                        if squeeze_bp_t > 0.0:
                            s_exec_ret["spot_perp_cash_and_carry"] += (abs(ws) + abs(wp)) * (squeeze_bp_t / BP_DIVISOR)
                    else:
                        # Active leg disappeared/halted on arrived bar -> force-close active legs with delist penalty
                        pen = (abs(ws) + abs(wp)) * (cfg.delist_penalty_bp * cmult / BP_DIVISOR)
                        s_exec_ret["spot_perp_cash_and_carry"] += pen
                        day_delist_pen_ret += pen
                        total_delist_force_closes += 1
                        s1_force_remove.append((c, has_s, has_p))
            for c, rm_s, rm_p in s1_force_remove:
                if rm_s:
                    held_s1_spot.pop(c, None)
                if rm_p:
                    held_s1_perp.pop(c, None)

            # Sleeve 2 realized PnL (delisting shorts + BTC beta hedge)
            s2_force_remove: List[str] = []
            for c, wp in sorted(held_s2_perp.items()):
                if t > 0:
                    pp0, pp1 = last_arrived_perp_close.get(c), panel.perp_close[c][t]
                    if _valid_px(pp0) and _valid_px(pp1):
                        rp = (float(pp1) - float(pp0)) / float(pp0)  # type: ignore[arg-type]
                        s_price_ret["delisting_notice_short_event"] += wp * rp
                        fr = panel.daily_funding[c][t]
                        if _valid_finite(fr):
                            s_fund_ret["delisting_notice_short_event"] += -wp * float(fr)  # type: ignore[arg-type]
                        if wp < 0.0 and c != btc:
                            s_borrow_ret["delisting_notice_short_event"] += (-wp) * (
                                cfg.delist_short_borrow_ann * bmult / DAYS_PER_YEAR
                            )
                        if squeeze_bp_t > 0.0:
                            s_exec_ret["delisting_notice_short_event"] += abs(wp) * (squeeze_bp_t / BP_DIVISOR)
                    else:
                        pen = abs(wp) * (cfg.delist_penalty_bp * cmult / BP_DIVISOR)
                        s_exec_ret["delisting_notice_short_event"] += pen
                        day_delist_pen_ret += pen
                        total_delist_force_closes += 1
                        s2_force_remove.append(c)
            for c in s2_force_remove:
                held_s2_perp.pop(c, None)

            # Sleeve 3 realized PnL (listing & leverage-tier events + BTC beta hedge)
            s3_force_remove: List[str] = []
            for c, wp in sorted(held_s3_perp.items()):
                if t > 0:
                    pp0, pp1 = last_arrived_perp_close.get(c), panel.perp_close[c][t]
                    if _valid_px(pp0) and _valid_px(pp1):
                        rp = (float(pp1) - float(pp0)) / float(pp0)  # type: ignore[arg-type]
                        s_price_ret["listing_leverage_tier_event"] += wp * rp
                        fr = panel.daily_funding[c][t]
                        if _valid_finite(fr):
                            s_fund_ret["listing_leverage_tier_event"] += -wp * float(fr)  # type: ignore[arg-type]
                        if squeeze_bp_t > 0.0:
                            s_exec_ret["listing_leverage_tier_event"] += abs(wp) * (squeeze_bp_t / BP_DIVISOR)
                    else:
                        pen = abs(wp) * (cfg.delist_penalty_bp * cmult / BP_DIVISOR)
                        s_exec_ret["listing_leverage_tier_event"] += pen
                        day_delist_pen_ret += pen
                        total_delist_force_closes += 1
                        s3_force_remove.append(c)
            for c in s3_force_remove:
                held_s3_perp.pop(c, None)

            # Advance causal last-arrived price memory strictly on arrived bars only
            for c in panel.coins:
                sp_cur = panel.spot_close[c][t]
                pp_cur = panel.perp_close[c][t]
                last_arrived_spot_close[c] = float(sp_cur) if _valid_px(sp_cur) else None
                last_arrived_perp_close[c] = float(pp_cur) if _valid_px(pp_cur) else None

        # Record held gross exposure during day `t`
        g1 = math.fsum(abs(v) for v in held_s1_spot.values()) + math.fsum(abs(v) for v in held_s1_perp.values())
        g2 = math.fsum(abs(v) for v in held_s2_perp.values())
        g3 = math.fsum(abs(v) for v in held_s3_perp.values())
        sleeve_gross_sum["spot_perp_cash_and_carry"] += g1
        sleeve_gross_sum["delisting_notice_short_event"] += g2
        sleeve_gross_sum["listing_leverage_tier_event"] += g3
        if g1 > 1e-9:
            sleeve_active_days["spot_perp_cash_and_carry"] += 1
        if g2 > 1e-9:
            sleeve_active_days["delisting_notice_short_event"] += 1
        if g3 > 1e-9:
            sleeve_active_days["listing_leverage_tier_event"] += 1
        tot_g = g1 + g2 + g3
        daily_gross_series.append(tot_g)
        if tot_g > max_observed_gross:
            max_observed_gross = tot_g

        # Track delta-neutrality / explicit residual unhedged exposure of cash-and-carry sleeve
        for c in set(held_s1_spot.keys()) | set(held_s1_perp.keys()):
            imb = abs(held_s1_spot.get(c, 0.0) + held_s1_perp.get(c, 0.0))
            if imb > 1e-12:
                unhedged_carry_bar_coins += 1
            if imb > max_carry_delta_imbalance:
                max_carry_delta_imbalance = imb

        # ------------------------------------------------------------------
        # 2. Execute end-of-day `t` rebalance toward target[t - lag]
        #    (becomes held[t + 1]; crossing fees & spread charged at bar `t` close)
        # ------------------------------------------------------------------
        src_idx = t - lag
        if not bar_arrived_t or not targets["freshness_ok"]:
            # Fail closed: unarrived or stale bar CANNOT drive a fill at decision_ts_ms[t].
            if not bar_arrived_t:
                exec_arrival_gate_skips += 1
            new_s1_s, tr_s1_s, pf1s, sk1s = dict(held_s1_spot), {}, 0, 0
            new_s1_p, tr_s1_p, pf1p, sk1p = dict(held_s1_perp), {}, 0, 0
            new_s2_p, tr_s2_p, pf2, sk2 = dict(held_s2_perp), {}, 0, 0
            new_s3_p, tr_s3_p, pf3, sk3 = dict(held_s3_perp), {}, 0, 0
        else:
            if src_idx >= 0 and nav_prev_f > 0.0:
                tgt_s1_s = targets["s1_spot"][src_idx]
                tgt_s1_p = targets["s1_perp"][src_idx]
                tgt_s2_p = targets["s2_perp"][src_idx]
                tgt_s3_p = targets["s3_perp"][src_idx]
            else:
                tgt_s1_s, tgt_s1_p, tgt_s2_p, tgt_s3_p = {}, {}, {}, {}

            # Track per-event cap compliance on Sleeves 2 & 3 (excluding BTC hedge leg)
            for c, v in tgt_s3_p.items():
                if c != btc and abs(v) > max_observed_event_weight:
                    max_observed_event_weight = abs(v)

            # Independent executable fills per leg for Sleeve 1:
            # NEVER overwrite a thin leg's actual volume-capped fill to fabricate matched books!
            # Preserve each leg's actual executable fill and carry any residual unhedged exposure forward.
            new_s1_s, tr_s1_s, pf1s, sk1s = _apply_order_execution_realism(
                held_s1_spot,
                tgt_s1_s,
                nav_usd=nav_prev_f,
                qvol_map=panel.spot_qvol,
                px_map=panel.spot_close,
                t_exec=t,
                min_order_usd=cfg.min_order_usd,
                max_daily_pov=cfg.max_daily_pov,
            )
            new_s1_p, tr_s1_p, pf1p, sk1p = _apply_order_execution_realism(
                held_s1_perp,
                tgt_s1_p,
                nav_usd=nav_prev_f,
                qvol_map=panel.perp_qvol,
                px_map=panel.perp_close,
                t_exec=t,
                min_order_usd=cfg.min_order_usd,
                max_daily_pov=cfg.max_daily_pov,
            )

            new_s2_p, tr_s2_p, pf2, sk2 = _apply_order_execution_realism(
                held_s2_perp,
                tgt_s2_p,
                nav_usd=nav_prev_f,
                qvol_map=panel.perp_qvol,
                px_map=panel.perp_close,
                t_exec=t,
                min_order_usd=cfg.min_order_usd,
                max_daily_pov=cfg.max_daily_pov,
            )
            new_s3_p, tr_s3_p, pf3, sk3 = _apply_order_execution_realism(
                held_s3_perp,
                tgt_s3_p,
                nav_usd=nav_prev_f,
                qvol_map=panel.perp_qvol,
                px_map=panel.perp_close,
                t_exec=t,
                min_order_usd=cfg.min_order_usd,
                max_daily_pov=cfg.max_daily_pov,
            )

        total_partial_fills += pf1s + pf1p + pf2 + pf3
        total_min_order_skips += sk1s + sk1p + sk2 + sk3

        # Explicit crossing execution costs (NO mid fills!)
        day_turn = 0.0
        s1_traded_coins: set[str] = set()
        for c, dw in tr_s1_s.items():
            mag = abs(dw)
            if mag <= 1e-12:
                continue
            day_turn += mag
            s1_traded_coins.add(c)
            hs = panel.spot_half_spread_bp[c][t]
            hs_v = float(hs) if _valid_nonneg(hs) else 3.0  # type: ignore[arg-type]
            slip = cfg.slip_large_bp if c in top10 else cfg.slip_small_bp
            s_exec_ret["spot_perp_cash_and_carry"] += mag * ((spot_fee_bp + hs_v + slip) * cmult / BP_DIVISOR)

        for c, dw in tr_s1_p.items():
            mag = abs(dw)
            if mag <= 1e-12:
                continue
            day_turn += mag
            s1_traded_coins.add(c)
            hs = panel.perp_half_spread_bp[c][t]
            hs_v = float(hs) if _valid_nonneg(hs) else 2.5  # type: ignore[arg-type]
            slip = cfg.slip_large_bp if c in top10 else cfg.slip_small_bp
            s_exec_ret["spot_perp_cash_and_carry"] += mag * ((perp_fee_bp + hs_v + slip) * cmult / BP_DIVISOR)
        sleeve_trade_counts["spot_perp_cash_and_carry"] += len(s1_traded_coins)

        for c, dw in tr_s2_p.items():
            mag = abs(dw)
            if mag <= 1e-12:
                continue
            day_turn += mag
            sleeve_trade_counts["delisting_notice_short_event"] += 1
            hs = panel.perp_half_spread_bp[c][t]
            hs_v = float(hs) if _valid_nonneg(hs) else 4.0  # type: ignore[arg-type]
            slip = cfg.slip_large_bp if c in top10 else cfg.slip_small_bp
            extra = 0.0 if c == btc else cfg.delist_extra_slip_bp
            s_exec_ret["delisting_notice_short_event"] += mag * (
                (perp_fee_bp + hs_v + slip + extra) * cmult / BP_DIVISOR
            )

        for c, dw in tr_s3_p.items():
            mag = abs(dw)
            if mag <= 1e-12:
                continue
            day_turn += mag
            sleeve_trade_counts["listing_leverage_tier_event"] += 1
            hs = panel.perp_half_spread_bp[c][t]
            hs_v = float(hs) if _valid_nonneg(hs) else 3.5  # type: ignore[arg-type]
            slip = cfg.slip_large_bp if c in top10 else cfg.slip_small_bp
            s_exec_ret["listing_leverage_tier_event"] += mag * ((perp_fee_bp + hs_v + slip) * cmult / BP_DIVISOR)

        daily_turnover_series.append(day_turn)

        # Advance held books for bar `t + 1`
        held_s1_spot = new_s1_s
        held_s1_perp = new_s1_p
        held_s2_perp = new_s2_p
        held_s3_perp = new_s3_p
        for c in set(held_s1_spot.keys()) | set(held_s1_perp.keys()):
            imb_post = abs(held_s1_spot.get(c, 0.0) + held_s1_perp.get(c, 0.0))
            if imb_post > max_carry_delta_imbalance:
                max_carry_delta_imbalance = imb_post

        # ------------------------------------------------------------------
        # 3. Exact Decimal NAV Accounting (Exact $0.00 conservation residual!)
        # ------------------------------------------------------------------
        day_price_dec = _DEC_ZERO
        day_fund_dec = _DEC_ZERO
        day_borrow_dec = _DEC_ZERO
        day_exec_dec = _DEC_ZERO
        day_net_dec = _DEC_ZERO

        for s in SLEEVE_IDS:
            sp_dec = _q_cent(nav_prev_f * s_price_ret[s])
            sf_dec = _q_cent(nav_prev_f * s_fund_ret[s])
            sb_dec = _q_cent(nav_prev_f * s_borrow_ret[s])
            se_dec = _q_cent(nav_prev_f * s_exec_ret[s])
            sn_dec = sp_dec + sf_dec - sb_dec - se_dec

            sleeve_cum_price_dec[s] += sp_dec
            sleeve_cum_fund_dec[s] += sf_dec
            sleeve_cum_borrow_dec[s] += sb_dec
            sleeve_cum_exec_dec[s] += se_dec
            sleeve_cum_net_dec[s] += sn_dec
            sleeve_daily_rets[s].append(float(sn_dec) / nav_prev_f if nav_prev_f > _EPS else 0.0)

            day_price_dec += sp_dec
            day_fund_dec += sf_dec
            day_borrow_dec += sb_dec
            day_exec_dec += se_dec
            day_net_dec += sn_dec
            if s == "spot_perp_cash_and_carry":
                cum_basis_only_dec += sp_dec
            else:
                cum_event_price_dec += sp_dec

        cum_price_basis_dec += day_price_dec
        cum_funding_dec += day_fund_dec
        cum_borrow_dec += day_borrow_dec
        cum_exec_dec += day_exec_dec
        cum_delist_pen_dec += _q_cent(nav_prev_f * day_delist_pen_ret)

        nav_dec = nav_prev_dec + day_net_dec
        if nav_dec < _DEC_ZERO:
            # Cap insolvency loss cleanly at 0 while recording exact residual
            nav_dec = _DEC_ZERO

        day_gross_r = (float(day_price_dec + day_fund_dec) / nav_prev_f) if nav_prev_f > _EPS else 0.0
        day_net_r = (float(day_net_dec) / nav_prev_f) if nav_prev_f > _EPS else 0.0
        daily_gross_returns.append(day_gross_r)
        daily_net_returns.append(day_net_r)
        equity_curve_usd.append(float(nav_dec))

        prefix_trace.append(
            {
                "d": panel.dates[t],
                "s1": {k: _clean_float(v, 6) for k, v in sorted(held_s1_spot.items())},
                "s1p": {k: _clean_float(v, 6) for k, v in sorted(held_s1_perp.items())},
                "s2": {k: _clean_float(v, 6) for k, v in sorted(held_s2_perp.items())},
                "s3": {k: _clean_float(v, 6) for k, v in sorted(held_s3_perp.items())},
                "r": _clean_float(day_net_r, 8),
                "nav": _dec_str(nav_dec),
            }
        )

    # Exact conservation check (both component-wise and sleeve-wise MUST be $0.00!)
    net_pnl_dec = nav_dec - start_nav_dec
    comp_sum_dec = cum_price_basis_dec + cum_funding_dec - cum_borrow_dec - cum_exec_dec
    sleeve_sum_dec = sum(sleeve_cum_net_dec.values(), _DEC_ZERO)
    comp_residual_dec = net_pnl_dec - comp_sum_dec
    sleeve_residual_dec = net_pnl_dec - sleeve_sum_dec

    # Prefix SHA-256 (16-hex) over deterministic bar-by-bar ledger
    prefix_sha256_16 = hashlib.sha256(dumps_strict_json(prefix_trace).encode("utf-8")).hexdigest()[:16]

    net_metrics = compute_return_metrics(
        daily_net_returns,
        btc_returns=btc_daily_returns,
        periods_per_year=DAYS_PER_YEAR,
        n_trials=FIRM_REGISTRY_TRIALS,
        firm_sr_sd=FIRM_SR_SD,
    )
    gross_metrics = compute_return_metrics(
        daily_gross_returns,
        btc_returns=btc_daily_returns,
        periods_per_year=DAYS_PER_YEAR,
        n_trials=FIRM_REGISTRY_TRIALS,
        firm_sr_sd=FIRM_SR_SD,
    )

    meucci_enb = compute_meucci_enb(sleeve_daily_rets)

    sleeve_attribution: Dict[str, Any] = {}
    for s in SLEEVE_IDS:
        sm = compute_return_metrics(
            sleeve_daily_rets[s],
            btc_returns=btc_daily_returns,
            periods_per_year=DAYS_PER_YEAR,
        )
        sleeve_attribution[s] = {
            "net_pnl_usd": float(sleeve_cum_net_dec[s]),
            "net_pnl_usd_str": _dec_str(sleeve_cum_net_dec[s]),
            "price_basis_pnl_usd": float(sleeve_cum_price_dec[s]),
            "price_basis_pnl_usd_str": _dec_str(sleeve_cum_price_dec[s]),
            "funding_pnl_usd": float(sleeve_cum_fund_dec[s]),
            "funding_pnl_usd_str": _dec_str(sleeve_cum_fund_dec[s]),
            "borrow_cost_usd": float(sleeve_cum_borrow_dec[s]),
            "borrow_cost_usd_str": _dec_str(sleeve_cum_borrow_dec[s]),
            "exec_cost_usd": float(sleeve_cum_exec_dec[s]),
            "exec_cost_usd_str": _dec_str(sleeve_cum_exec_dec[s]),
            "sharpe": sm["sharpe"],
            "cumulative_return": sm["cumulative_return"],
            "max_drawdown": sm["max_drawdown"],
            "btc_beta": sm["btc_beta"],
            "active_days": int(sleeve_active_days[s]),
            "trade_count": int(sleeve_trade_counts[s]),
            "avg_gross_leverage": _clean_float(sleeve_gross_sum[s] / float(max(n_days, 1)), 4),
        }

    total_turnover = math.fsum(daily_turnover_series)
    annual_turnover = (total_turnover / float(max(n_days, 1))) * DAYS_PER_YEAR
    avg_gross = math.fsum(daily_gross_series) / float(max(n_days, 1))

    return {
        "engine": ENGINE_ID,
        "wave": WAVE_TAG,
        "display_name": DISPLAY_NAME,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": bool(cfg.fee_schedule_verified),
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "provenance_tag": panel.provenance_tag,
        "cost_mult": _clean_float(cmult, 4),
        "signal_lag": int(lag),
        "daily_dates": list(panel.dates),
        "daily_net_returns": [_clean_float(r, 8) for r in daily_net_returns],
        "daily_gross_returns": [_clean_float(r, 8) for r in daily_gross_returns],
        "equity_curve_usd": [_clean_float(e, 2) for e in equity_curve_usd],
        "nav_accounting": {
            "starting_nav_usd": float(start_nav_dec),
            "starting_nav_usd_str": _dec_str(start_nav_dec),
            "final_nav_usd": float(nav_dec),
            "final_nav_usd_str": _dec_str(nav_dec),
            "net_pnl_usd": float(net_pnl_dec),
            "net_pnl_usd_str": _dec_str(net_pnl_dec),
            "cum_price_basis_pnl_usd": float(cum_price_basis_dec),
            "cum_price_basis_pnl_usd_str": _dec_str(cum_price_basis_dec),
            "cum_funding_pnl_usd": float(cum_funding_dec),
            "cum_funding_pnl_usd_str": _dec_str(cum_funding_dec),
            "cum_borrow_cost_usd": float(cum_borrow_dec),
            "cum_borrow_cost_usd_str": _dec_str(cum_borrow_dec),
            "cum_exec_cost_usd": float(cum_exec_dec),
            "cum_exec_cost_usd_str": _dec_str(cum_exec_dec),
            "conservation_residual_usd": float(comp_residual_dec),
            "conservation_residual_usd_str": _dec_str(comp_residual_dec),
            "sleeve_conservation_residual_usd": float(sleeve_residual_dec),
            "sleeve_conservation_residual_usd_str": _dec_str(sleeve_residual_dec),
        },
        "pnl_breakdown": {
            "basis_carry_price_pnl_usd": float(cum_basis_only_dec),
            "basis_carry_price_pnl_usd_str": _dec_str(cum_basis_only_dec),
            "event_price_pnl_usd": float(cum_event_price_dec),
            "event_price_pnl_usd_str": _dec_str(cum_event_price_dec),
            "funding_pnl_usd": float(cum_funding_dec),
            "funding_pnl_usd_str": _dec_str(cum_funding_dec),
            "short_borrow_cost_usd": float(cum_borrow_dec),
            "short_borrow_cost_usd_str": _dec_str(cum_borrow_dec),
            "crossing_exec_cost_usd": float(cum_exec_dec - cum_delist_pen_dec),
            "crossing_exec_cost_usd_str": _dec_str(cum_exec_dec - cum_delist_pen_dec),
            "delist_settlement_penalty_usd": float(cum_delist_pen_dec),
            "delist_settlement_penalty_usd_str": _dec_str(cum_delist_pen_dec),
        },
        "sleeve_attribution": sleeve_attribution,
        "meucci_enb": meucci_enb,
        "net_metrics": net_metrics,
        "gross_metrics": gross_metrics,
        "total_turnover": _clean_float(total_turnover, 4),
        "annual_turnover": _clean_float(annual_turnover, 4),
        "avg_gross_leverage": _clean_float(avg_gross, 4),
        "max_gross_leverage_observed": _clean_float(max_observed_gross, 4),
        "prefix_sha256_16": prefix_sha256_16,
        "_prefix_trace": prefix_trace,
        "diagnostics": {
            **targets["diagnostics"],
            "freshness_ok": bool(targets["freshness_ok"]),
            "exec_arrival_gate_skips": int(exec_arrival_gate_skips),
            "partial_fills": int(total_partial_fills),
            "min_order_skips": int(total_min_order_skips),
            "delist_force_closes": int(total_delist_force_closes),
            "max_observed_event_weight": _clean_float(max_observed_event_weight, 6),
            "max_carry_delta_imbalance": _clean_float(max_carry_delta_imbalance, 10),
            "unhedged_carry_bar_coins": int(unhedged_carry_bar_coins),
            "total_trades": int(sum(sleeve_trade_counts.values())),
            "spot_fee_bp_applied": _clean_float(spot_fee_bp, 2),
            "perp_fee_bp_applied": _clean_float(perp_fee_bp, 2),
        },
    }


# ---------------------------------------------------------------------------
# 5. Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control
# ---------------------------------------------------------------------------
def verify_spot_basis_lookahead_invariance(
    panel: SpotBasisNoticesPanel,
    config: Optional[SpotBasisNoticesConfig] = None,
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261123,
    n_null_draws: int = 5,
    starting_capital_usd: float = 200_000.0,
    live: bool = False,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix invariance under future bar & notice mutations + null control.

    Tests:
      1) Mutates & row-permutes ALL market bars strictly after ``cutoff_idx``
         (prices, volumes, spreads, funding) AND mutates/permutes all notices
         with ``announcement_ts_ms > bar_close_ts_ms[cutoff_idx]``, PLUS injects
         a synthetic delisting notice at ``bar_close_ts_ms[cutoff_idx] + 1 ms``.
      2) Asserts bit-for-bit equality of ``prefix_sha256_16`` across bars ``0..cutoff_idx``,
         zero weight mismatches, zero return mismatches, and zero NAV mismatches.
      3) Runs ``n_null_draws`` deterministic sign-randomized controls to confirm
         randomized event/carry directions produce no spurious alpha net of costs.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or SpotBasisNoticesConfig()
    n_days = len(panel.dates)
    cut = (n_days // 2) if cutoff_idx is None else _require_int(cutoff_idx, "cutoff_idx", minimum=10)
    if cut >= n_days - 2:
        cut = n_days - 3

    base_sim = simulate_spot_basis_notices_engine(
        panel, cfg, starting_capital_usd=starting_capital_usd, live=False
    )
    base_prefix = base_sim["_prefix_trace"][: cut + 1]
    base_prefix_hash = hashlib.sha256(dumps_strict_json(base_prefix).encode("utf-8")).hexdigest()[:16]

    rng = random.Random(seed)
    cut_decision_ts = panel.bar_close_ts_ms[cut]
    tail_len = n_days - (cut + 1)
    tail_perm = list(range(cut + 1, n_days))
    rng.shuffle(tail_perm)

    # Arbitrarily mutate and permute EVERY future bar > cutoff
    mut_pp: Dict[str, Tuple[Optional[float], ...]] = {}
    mut_ps: Dict[str, Tuple[Optional[float], ...]] = {}
    mut_pq: Dict[str, Tuple[Optional[float], ...]] = {}
    mut_sq: Dict[str, Tuple[Optional[float], ...]] = {}
    mut_fr: Dict[str, Tuple[Optional[float], ...]] = {}
    mut_hp: Dict[str, Tuple[Optional[float], ...]] = {}
    mut_hs: Dict[str, Tuple[Optional[float], ...]] = {}

    for c in panel.coins:
        pp_l = list(panel.perp_close[c][: cut + 1])
        ps_l = list(panel.spot_close[c][: cut + 1])
        pq_l = list(panel.perp_qvol[c][: cut + 1])
        sq_l = list(panel.spot_qvol[c][: cut + 1])
        fr_l = list(panel.daily_funding[c][: cut + 1])
        hp_l = list(panel.perp_half_spread_bp[c][: cut + 1])
        hs_l = list(panel.spot_half_spread_bp[c][: cut + 1])
        for idx_p in tail_perm:
            mult_p = rng.uniform(0.35, 2.80)
            mult_s = mult_p * rng.uniform(0.92, 1.09)
            orig_pp = panel.perp_close[c][idx_p]
            orig_ps = panel.spot_close[c][idx_p]
            orig_pq = panel.perp_qvol[c][idx_p]
            orig_sq = panel.spot_qvol[c][idx_p]
            orig_hp = panel.perp_half_spread_bp[c][idx_p]
            orig_hs = panel.spot_half_spread_bp[c][idx_p]
            pp_l.append(None if orig_pp is None else max(1e-6, orig_pp * mult_p))
            ps_l.append(None if orig_ps is None else max(1e-6, orig_ps * mult_s))
            pq_l.append(None if orig_pq is None else orig_pq * rng.uniform(0.1, 4.0))
            sq_l.append(None if orig_sq is None else orig_sq * rng.uniform(0.1, 4.0))
            fr_l.append(rng.uniform(-0.008, 0.012))
            hp_l.append(None if orig_hp is None else max(0.5, orig_hp * rng.uniform(0.5, 3.5)))
            hs_l.append(None if orig_hs is None else max(0.5, orig_hs * rng.uniform(0.5, 3.5)))
        mut_pp[c] = tuple(pp_l)
        mut_ps[c] = tuple(ps_l)
        mut_pq[c] = tuple(pq_l)
        mut_sq[c] = tuple(sq_l)
        mut_fr[c] = tuple(fr_l)
        mut_hp[c] = tuple(hp_l)
        mut_hs[c] = tuple(hs_l)

    # Keep notices visible <= cutoff untouched; mutate/shuffle future notices + inject a +1 ms notice!
    past_notices = [ev for ev in panel.notices if ev.visible_ts_ms <= cut_decision_ts]
    future_notices: List[ExchangeNoticeEvent] = []
    alt_coins = [c for c in panel.coins if c != panel.btc_symbol]
    for k in range(max(1, min(12, tail_len))):
        sym = alt_coins[(k * 3) % len(alt_coins)] if alt_coins else panel.coins[0]
        ev_type = VALID_EVENT_TYPES[k % len(VALID_EVENT_TYPES)]
        ts_offset = 1 if k == 0 else rng.randint(2, max(2, tail_len * DAY_MS - 1))
        future_notices.append(
            ExchangeNoticeEvent(
                event_id=f"injected_future_{k}",
                symbol=sym,
                event_type=ev_type,
                announcement_ts_ms=cut_decision_ts + ts_offset,
                arrival_ts_ms=cut_decision_ts + ts_offset,
                leverage_before=25 if "leverage" in ev_type else None,
                leverage_after=(50 if ev_type == "leverage_expansion" else 8) if "leverage" in ev_type else None,
                source="lookahead_mutation_test",
                title=f"Injected future {ev_type} for {sym}",
            )
        )
    rng.shuffle(future_notices)

    mut_panel = SpotBasisNoticesPanel(
        dates=panel.dates,
        bar_open_ts_ms=panel.bar_open_ts_ms,
        bar_close_ts_ms=panel.bar_close_ts_ms,
        coins=panel.coins,
        perp_close=mut_pp,
        spot_close=mut_ps,
        perp_qvol=mut_pq,
        spot_qvol=mut_sq,
        daily_funding=mut_fr,
        perp_half_spread_bp=mut_hp,
        spot_half_spread_bp=mut_hs,
        notices=tuple(past_notices + future_notices),
        btc_symbol=panel.btc_symbol,
        data_arrival_lag_ms=panel.data_arrival_lag_ms,
        clock_skew_s=panel.clock_skew_s,
        data_age_hours=panel.data_age_hours,
        provenance_tag=panel.provenance_tag,
        metadata=panel.metadata,
        bar_arrival_ts_ms=panel.bar_arrival_ts_ms,
    )

    mut_sim = simulate_spot_basis_notices_engine(
        mut_panel, cfg, starting_capital_usd=starting_capital_usd, live=False
    )
    mut_prefix = mut_sim["_prefix_trace"][: cut + 1]
    mut_prefix_hash = hashlib.sha256(dumps_strict_json(mut_prefix).encode("utf-8")).hexdigest()[:16]

    weight_mismatches = 0
    return_mismatches = 0
    nav_mismatches = 0
    for i in range(cut + 1):
        bp = base_prefix[i]
        mp = mut_prefix[i]
        if bp["s1"] != mp["s1"] or bp["s1p"] != mp["s1p"] or bp["s2"] != mp["s2"] or bp["s3"] != mp["s3"]:
            weight_mismatches += 1
        if bp["r"] != mp["r"]:
            return_mismatches += 1
        if bp["nav"] != mp["nav"]:
            nav_mismatches += 1

    # Sign-randomized null control (flip signs of carry coins & notice events deterministically)
    null_sharpes: List[float] = []
    null_returns: List[float] = []
    for draw in range(max(1, n_null_draws)):
        drng = random.Random(seed + 10_007 * (draw + 1))
        flips: Dict[str, float] = {}
        for c in panel.coins:
            flips[f"s1:{c}"] = -1.0 if drng.random() < 0.5 else 1.0
        for ev in panel.notices:
            flips[f"s2:{ev.event_id}"] = -1.0 if drng.random() < 0.5 else 1.0
            flips[f"s3:{ev.event_id}"] = -1.0 if drng.random() < 0.5 else 1.0
        null_sim = simulate_spot_basis_notices_engine(
            panel, cfg, starting_capital_usd=starting_capital_usd, live=False, _sign_flips=flips
        )
        null_sharpes.append(null_sim["net_metrics"]["sharpe"])
        null_returns.append(null_sim["net_metrics"]["cumulative_return"])

    null_mean_sr, null_std_sr = _sample_mean_std(null_sharpes)
    null_mean_ret, _ = _sample_mean_std(null_returns)
    base_sr = base_sim["net_metrics"]["sharpe"]

    prefix_equal = (
        base_prefix_hash == mut_prefix_hash
        and weight_mismatches == 0
        and return_mismatches == 0
        and nav_mismatches == 0
    )
    null_control_passed = base_sr > null_mean_sr

    return {
        "passed": bool(prefix_equal and null_control_passed),
        "prefix_invariance_passed": bool(prefix_equal),
        "null_control_passed": bool(null_control_passed),
        "cutoff_idx": int(cut),
        "cutoff_date": panel.dates[cut],
        "checked_prefix_bars": int(cut + 1),
        "baseline_prefix_sha256_16": base_prefix_hash,
        "mutated_prefix_sha256_16": mut_prefix_hash,
        "weight_mismatches": int(weight_mismatches),
        "return_mismatches": int(return_mismatches),
        "nav_mismatches": int(nav_mismatches),
        "one_ms_future_notice_blocked": bool(prefix_equal),
        "baseline_sharpe": _clean_float(base_sr, 4),
        "null_control_draws": int(len(null_sharpes)),
        "null_control_mean_sharpe": _clean_float(null_mean_sr, 4),
        "null_control_std_sharpe": _clean_float(null_std_sr, 4),
        "null_control_mean_return": _clean_float(null_mean_ret, 6),
    }


# ---------------------------------------------------------------------------
# 6. 7-Crisis Stress Replay (Including Spot-Perp Basis Blowout & Margin Squeeze)
# ---------------------------------------------------------------------------
CRISIS_SCENARIO_PARAMS: Mapping[str, Mapping[str, Any]] = {
    "black_thursday_2020": {
        "label": "2020-03 Black Thursday Liquidity & Basis Blowout",
        "btc_crash_pct": -0.48,
        "basis_blowout_bp": -380.0,
        "margin_squeeze_bp": 45.0,
        "spread_mult": 4.5,
        "borrow_mult": 2.5,
        "funding_shock_daily": -0.0045,
        "delist_cascade": 2,
    },
    "may_2021_liquidation_crash": {
        "label": "2021-05 Leverage Liquidation Cascade",
        "btc_crash_pct": -0.36,
        "basis_blowout_bp": -260.0,
        "margin_squeeze_bp": 35.0,
        "spread_mult": 3.5,
        "borrow_mult": 2.0,
        "funding_shock_daily": -0.0030,
        "delist_cascade": 2,
    },
    "luna_ust_contagion_2022": {
        "label": "2022-05 LUNA/UST Depeg & Delisting Contagion",
        "btc_crash_pct": -0.28,
        "basis_blowout_bp": -220.0,
        "margin_squeeze_bp": 40.0,
        "spread_mult": 4.0,
        "borrow_mult": 3.5,
        "funding_shock_daily": -0.0040,
        "delist_cascade": 4,
    },
    "ftx_venue_insolvency_2022": {
        "label": "2022-11 FTX Venue Insolvency & Exchange Margin Squeeze",
        "btc_crash_pct": -0.25,
        "basis_blowout_bp": -320.0,
        "margin_squeeze_bp": 65.0,
        "spread_mult": 5.0,
        "borrow_mult": 4.0,
        "funding_shock_daily": -0.0050,
        "delist_cascade": 3,
    },
    "usdc_depeg_2023": {
        "label": "2023-03 USDC Stablecoin Depeg & Spot-Perp Dislocation",
        "btc_crash_pct": -0.14,
        "basis_blowout_bp": -190.0,
        "margin_squeeze_bp": 25.0,
        "spread_mult": 3.0,
        "borrow_mult": 2.0,
        "funding_shock_daily": -0.0020,
        "delist_cascade": 1,
    },
    "yen_carry_shock_2024": {
        "label": "2024-08 Yen Carry Unwind Cross-Asset Gap",
        "btc_crash_pct": -0.22,
        "basis_blowout_bp": -175.0,
        "margin_squeeze_bp": 30.0,
        "spread_mult": 3.2,
        "borrow_mult": 2.2,
        "funding_shock_daily": -0.0025,
        "delist_cascade": 2,
    },
    "hl_adl_cascade_2025": {
        "label": "2025-10 Perp ADL Cascade & Short-Squeeze Basis Blowout",
        "btc_crash_pct": -0.32,
        "basis_blowout_bp": -420.0,
        "margin_squeeze_bp": 75.0,
        "spread_mult": 5.5,
        "borrow_mult": 4.5,
        "funding_shock_daily": -0.0060,
        "delist_cascade": 3,
    },
}


def run_seven_crisis_stress_replay(
    config: Optional[SpotBasisNoticesConfig] = None,
    *,
    starting_capital_usd: float = 200_000.0,
    seed: int = 20261123,
    live: bool = False,
) -> Dict[str, Any]:
    """Replay all 7 mandatory historical crypto crises with basis blowout & margin squeeze."""
    assert_paper_shadow_only(live=live)
    cfg = config or SpotBasisNoticesConfig()
    cap0 = _require_positive(starting_capital_usd, "starting_capital_usd")

    # Compact deterministic 28-coin x 75-day base window for fast, high-fidelity crisis replay
    base_panel = build_spot_basis_notices_fixture_panel(n_days=75, n_coins=28, seed=seed + 700)
    n_days = len(base_panel.dates)
    shock_start = 42
    shock_len = 6

    rows: List[Dict[str, Any]] = []
    insolvency_count = 0
    worst_dd = 0.0

    for idx, cid in enumerate(CANONICAL_CRISIS_SCENARIOS):
        spec = CRISIS_SCENARIO_PARAMS[cid]
        rng = random.Random(seed + 1009 * (idx + 1))
        btc_crash = float(spec["btc_crash_pct"])
        basis_bp = float(spec["basis_blowout_bp"])
        squeeze_bp = float(spec["margin_squeeze_bp"])
        sp_mult = float(spec["spread_mult"])
        b_mult = float(spec["borrow_mult"])
        f_shock = float(spec["funding_shock_daily"])
        n_delist = int(spec["delist_cascade"])

        daily_crash_mult = (1.0 + btc_crash) ** (1.0 / float(shock_len))
        pp_map: Dict[str, Tuple[Optional[float], ...]] = {}
        ps_map: Dict[str, Tuple[Optional[float], ...]] = {}
        pq_map: Dict[str, Tuple[Optional[float], ...]] = {}
        sq_map: Dict[str, Tuple[Optional[float], ...]] = {}
        fr_map: Dict[str, Tuple[Optional[float], ...]] = {}
        hp_map: Dict[str, Tuple[Optional[float], ...]] = {}
        hs_map: Dict[str, Tuple[Optional[float], ...]] = {}

        alt_coins = [c for c in base_panel.coins if c != base_panel.btc_symbol and not c.startswith("1000")]
        shock_delist_coins = alt_coins[-n_delist:] if n_delist > 0 else []

        for c in base_panel.coins:
            pp = list(base_panel.perp_close[c])
            ps = list(base_panel.spot_close[c])
            pq = list(base_panel.perp_qvol[c])
            sq = list(base_panel.spot_qvol[c])
            fr = list(base_panel.daily_funding[c])
            hp = list(base_panel.perp_half_spread_bp[c])
            hs = list(base_panel.spot_half_spread_bp[c])

            beta_c = 1.0 if c == base_panel.btc_symbol else rng.uniform(1.05, 1.55)
            cum_s = 1.0
            for t in range(shock_start, n_days):
                if t < shock_start + shock_len:
                    day_drop = max(0.55, 1.0 + (daily_crash_mult - 1.0) * beta_c)
                    if c in shock_delist_coins:
                        day_drop *= 0.88
                    cum_s *= day_drop
                    # During shock: perp drops MORE than spot (basis blowout), spreads explode, funding flips
                    basis_disloc = (basis_bp / BP_DIVISOR) * (1.0 - (t - shock_start) / float(shock_len + 1))
                    if ps[t] is not None:
                        ps[t] = max(1e-6, float(ps[t]) * cum_s)
                    if pp[t] is not None:
                        pp[t] = max(1e-6, float(ps[t] or pp[t]) * (1.0 + basis_disloc))
                    if pq[t] is not None:
                        pq[t] = float(pq[t]) * 0.45
                    if sq[t] is not None:
                        sq[t] = float(sq[t]) * 0.45
                    fr[t] = f_shock * rng.uniform(0.7, 1.4)
                    if hp[t] is not None:
                        hp[t] = float(hp[t]) * sp_mult
                    if hs[t] is not None:
                        hs[t] = float(hs[t]) * sp_mult
                else:
                    # Post-shock partial basis recovery
                    if ps[t] is not None:
                        ps[t] = max(1e-6, float(ps[t]) * cum_s)
                    if pp[t] is not None:
                        pp[t] = max(1e-6, float(pp[t]) * cum_s)

            pp_map[c] = tuple(pp)
            ps_map[c] = tuple(ps)
            pq_map[c] = tuple(pq)
            sq_map[c] = tuple(sq)
            fr_map[c] = tuple(fr)
            hp_map[c] = tuple(hp)
            hs_map[c] = tuple(hs)

        extra_notices = list(base_panel.notices)
        for k, sym in enumerate(shock_delist_coins):
            ann_ts = base_panel.bar_open_ts_ms[shock_start] + 6 * 3_600_000
            extra_notices.append(
                ExchangeNoticeEvent(
                    event_id=f"crisis_{cid}_delist_{k}",
                    symbol=sym,
                    event_type="futures_delist",
                    announcement_ts_ms=ann_ts,
                    arrival_ts_ms=ann_ts + 5_000,
                    effective_ts_ms=base_panel.bar_open_ts_ms[min(n_days - 1, shock_start + 7)],
                    source=f"crisis_{cid}",
                    title=f"Crisis emergency delisting {sym}",
                )
            )
        # Emergency leverage cut notice on shock day 0
        if alt_coins:
            lev_sym = alt_coins[0]
            ann_ts = base_panel.bar_open_ts_ms[shock_start] + 4 * 3_600_000
            extra_notices.append(
                ExchangeNoticeEvent(
                    event_id=f"crisis_{cid}_levcut",
                    symbol=lev_sym,
                    event_type="leverage_compression",
                    announcement_ts_ms=ann_ts,
                    arrival_ts_ms=ann_ts + 5_000,
                    leverage_before=50,
                    leverage_after=10,
                    source=f"crisis_{cid}",
                    title=f"Crisis leverage compression {lev_sym} 50x->10x",
                )
            )

        crisis_panel = SpotBasisNoticesPanel(
            dates=base_panel.dates,
            bar_open_ts_ms=base_panel.bar_open_ts_ms,
            bar_close_ts_ms=base_panel.bar_close_ts_ms,
            coins=base_panel.coins,
            perp_close=pp_map,
            spot_close=ps_map,
            perp_qvol=pq_map,
            spot_qvol=sq_map,
            daily_funding=fr_map,
            perp_half_spread_bp=hp_map,
            spot_half_spread_bp=hs_map,
            notices=tuple(extra_notices),
            btc_symbol=base_panel.btc_symbol,
            provenance_tag=f"OFFLINE_CRISIS_REPLAY:{cid}",
        )

        # Apply transient basis blowout shock & exchange margin squeeze across shock window
        basis_shock_map = {
            shock_start: basis_bp / BP_DIVISOR * 0.35,
            shock_start + 1: basis_bp / BP_DIVISOR * 0.25,
            shock_start + 2: -(basis_bp / BP_DIVISOR) * 0.30,  # partial snapback
        }
        squeeze_map = {
            shock_start: squeeze_bp,
            shock_start + 1: squeeze_bp * 0.60,
        }

        sim = simulate_spot_basis_notices_engine(
            crisis_panel,
            cfg,
            starting_capital_usd=cap0,
            cost_mult=1.5,
            live=False,
            _extra_basis_shock_by_day=basis_shock_map,
            _extra_margin_squeeze_bp_by_day=squeeze_map,
            _borrow_mult=b_mult,
        )
        nm = sim["net_metrics"]
        shock_slice = sim["daily_net_returns"][shock_start : shock_start + shock_len + 4]
        worst_day = min(shock_slice) if shock_slice else 0.0
        dd = nm["max_drawdown"]
        survived = dd < 0.50
        if not survived:
            insolvency_count += 1
        if dd > worst_dd:
            worst_dd = dd

        rows.append(
            {
                "crisis_id": cid,
                "label": spec["label"],
                "btc_shock_pct": _clean_float(btc_crash, 4),
                "basis_blowout_bp": _clean_float(basis_bp, 2),
                "margin_squeeze_bp": _clean_float(squeeze_bp, 2),
                "borrow_mult": _clean_float(b_mult, 2),
                "cumulative_return": nm["cumulative_return"],
                "max_drawdown": dd,
                "worst_day_return": _clean_float(worst_day, 6),
                "final_nav_usd": sim["nav_accounting"]["final_nav_usd"],
                "survived": bool(survived),
            }
        )

    return {
        "total_scenarios": int(len(CANONICAL_CRISIS_SCENARIOS)),
        "survived_count": int(len(rows) - insolvency_count),
        "insolvency_count": int(insolvency_count),
        "all_seven_covered": len(rows) == 7,
        "worst_crisis_drawdown": _clean_float(worst_dd, 6),
        "scenarios": rows,
    }


# ---------------------------------------------------------------------------
# 7. Deterministic Offline Fixture Generator (84 Coins x 260 Days)
# ---------------------------------------------------------------------------
def build_spot_basis_notices_fixture_panel(
    *,
    n_days: int = 260,
    n_coins: int = 84,
    seed: int = 20261123,
    start_date: str = "2025-01-01",
) -> SpotBasisNoticesPanel:
    """Build a deterministic, realistic offline Top-80+ Spot+Perp+Funding+Notices panel.

    Features:
      - ``BTCUSDT`` + ``n_coins - 1`` altcoins (including 2 intentional 1000x
        ticker-collision symbols ``1000COLLIDE1USDT`` / ``1000COLLIDE2USDT`` to
        verify the causal scale-mismatch filter rejects collisions without peeking).
      - Correlated crypto returns (BTC factor + idiosyncratic vol), realistic
        spot-vs-perp basis cycles (positive carry regimes + reverse-carry steep
        discount episodes), and 8h-summed daily funding aligned with basis.
      - Full causal notice stream covering ``futures_delist``, ``spot_delist``,
        ``monitoring_tag``, ``perp_listing``, ``spot_listing``,
        ``leverage_expansion``, and ``leverage_compression`` with realistic
        post-announcement price/liquidity dynamics (including an adverse short
        squeeze so the delist stop-loss is exercised!).
    """
    n_d = _require_int(n_days, "n_days", minimum=40)
    n_c = _require_int(n_coins, "n_coins", minimum=12)
    rng = random.Random(seed)

    start_dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    dates: List[str] = []
    open_ts: List[int] = []
    close_ts: List[int] = []
    for t in range(n_d):
        dt = start_dt + timedelta(days=t)
        dates.append(dt.strftime("%Y-%m-%d"))
        o_ms = int(dt.timestamp() * 1000)
        open_ts.append(o_ms)
        close_ts.append(o_ms + DAY_MS)

    majors = [
        "BTCUSDT",
        "ETHUSDT",
        "SOLUSDT",
        "BNBUSDT",
        "XRPUSDT",
        "DOGEUSDT",
        "ADAUSDT",
        "AVAXUSDT",
        "LINKUSDT",
        "SUIUSDT",
    ]
    coins_list: List[str] = list(majors[: min(len(majors), n_c)])
    # Reserve last 2 slots (when n_c >= 16) for intentional 1000x scale-collision test symbols
    n_collide = 2 if n_c >= 16 else 0
    alt_idx = 1
    while len(coins_list) < n_c - n_collide:
        coins_list.append(f"ALT{alt_idx:03d}USDT")
        alt_idx += 1
    for k in range(1, n_collide + 1):
        coins_list.append(f"1000COLLIDE{k}USDT")
    coins = tuple(coins_list)

    # Generate BTC market factor returns + common market-wide crypto basis risk factor
    # (in live crypto markets, perp basis widens/compresses across all alts together during vol spikes).
    btc_rets: List[float] = [0.0]
    common_basis_factor: List[float] = [0.0]
    cb = 0.0
    for t in range(1, n_d):
        regime_drift = 0.0005 if (t // 45) % 2 == 0 else -0.0003
        br = max(-0.18, min(0.18, regime_drift + rng.gauss(0.0, 0.024)))
        btc_rets.append(br)
        # Market-wide basis factor (~135 bp daily innovations with occasional funding-squeeze jumps)
        jump = rng.gauss(0.0, 0.018) if rng.random() < 0.06 else 0.0
        cb = 0.78 * cb + 0.14 * br + rng.gauss(0.0, 0.0115) + jump
        cb = max(-0.045, min(0.045, cb))
        common_basis_factor.append(cb)

    # Pre-plan causal exchange notices across distinct mid-cap altcoins
    tradeable_alts = [c for c in coins if c not in majors[:4] and not c.startswith("1000COLLIDE")]
    notices: List[ExchangeNoticeEvent] = []
    event_effects: Dict[str, Dict[int, Tuple[float, float]]] = {}  # coin -> {day_t: (extra_ret, extra_fund)}

    def _add_effect(sym: str, day_t: int, ex_ret: float, ex_fund: float = 0.0) -> None:
        if 0 <= day_t < n_d:
            d = event_effects.setdefault(sym, {})
            pr, pf = d.get(day_t, (0.0, 0.0))
            d[day_t] = (pr + ex_ret, pf + ex_fund)

    ev_cursor = 0
    # 1) Futures & Spot Delisting events (spread across the full timeline)
    delist_days = list(range(38, n_d - 12, max(12, (n_d - 55) // 12)))
    for i, d_day in enumerate(delist_days):
        sym = tradeable_alts[ev_cursor % len(tradeable_alts)]
        ev_cursor += 1
        ev_type = "futures_delist" if i % 3 != 2 else "spot_delist"
        ann_ts = open_ts[d_day] + rng.randint(2, 16) * 3_600_000
        eff_day = min(n_d - 1, d_day + 8)
        notices.append(
            ExchangeNoticeEvent(
                event_id=f"fx_delist_{i:02d}",
                symbol=sym,
                event_type=ev_type,
                announcement_ts_ms=ann_ts,
                arrival_ts_ms=ann_ts + 5_000,
                effective_ts_ms=open_ts[eff_day],
                source="fixture_notices",
                title=f"Binance Will Delist {sym} on {dates[eff_day]}",
            )
        )
        # Inject one adverse short squeeze (i == 3) to test squeeze stop-loss; others drift down realistically
        if i == 3:
            _add_effect(sym, d_day + 1, 0.32, -0.0018)
            _add_effect(sym, d_day + 2, 0.10, -0.0012)
        else:
            for k in range(1, 6):
                drift = -0.028 * (0.85 ** (k - 1)) + rng.gauss(0.0, 0.008)
                _add_effect(sym, d_day + k, drift, -0.0004)

    # 2) Monitoring tag notices
    tag_days = list(range(44, n_d - 14, max(24, (n_d - 60) // 6)))
    for i, t_day in enumerate(tag_days):
        sym = tradeable_alts[ev_cursor % len(tradeable_alts)]
        ev_cursor += 1
        ann_ts = open_ts[t_day] + rng.randint(3, 12) * 3_600_000
        notices.append(
            ExchangeNoticeEvent(
                event_id=f"fx_tag_{i:02d}",
                symbol=sym,
                event_type="monitoring_tag",
                announcement_ts_ms=ann_ts,
                arrival_ts_ms=ann_ts + 5_000,
                source="fixture_notices",
                title=f"Binance Will Extend Monitoring Tag to {sym}",
            )
        )
        for k in range(1, 5):
            _add_effect(sym, t_day + k, -0.015 * (0.85 ** (k - 1)) + rng.gauss(0.0, 0.007), -0.0002)

    # 3) New Listing notices (initial repricing + post-hype fade)
    list_days = list(range(36, n_d - 12, max(16, (n_d - 52) // 10)))
    for i, l_day in enumerate(list_days):
        sym = tradeable_alts[ev_cursor % len(tradeable_alts)]
        ev_cursor += 1
        ev_type = "spot_listing" if i % 2 == 0 else "perp_listing"
        ann_ts = open_ts[l_day] + rng.randint(1, 14) * 3_600_000
        notices.append(
            ExchangeNoticeEvent(
                event_id=f"fx_listing_{i:02d}",
                symbol=sym,
                event_type=ev_type,
                announcement_ts_ms=ann_ts,
                arrival_ts_ms=ann_ts + 5_000,
                source="fixture_listings",
                title=f"Binance Will List {sym}",
            )
        )
        # Day +1/+2 liquidity repricing pop, then Day +3..+6 post-hype mean reversion
        _add_effect(sym, l_day + 1, 0.036 + rng.gauss(0.0, 0.022), 0.0011)
        _add_effect(sym, l_day + 2, 0.020 + rng.gauss(0.0, 0.018), 0.0010)
        for k in range(3, 7):
            _add_effect(sym, l_day + k, -0.014 * (0.9 ** (k - 3)) + rng.gauss(0.0, 0.016), 0.0004)

    # 4) Leverage-Tier Expansion & Compression notices
    lev_days = list(range(40, n_d - 10, max(14, (n_d - 54) // 12)))
    for i, lv_day in enumerate(lev_days):
        sym = tradeable_alts[ev_cursor % len(tradeable_alts)]
        ev_cursor += 1
        is_comp = (i % 2 == 0)
        ev_type = "leverage_compression" if is_comp else "leverage_expansion"
        lb_v, la_v = (25, 8) if is_comp else (20, 50)
        ann_ts = open_ts[lv_day] + rng.randint(2, 18) * 3_600_000
        notices.append(
            ExchangeNoticeEvent(
                event_id=f"fx_lev_{i:02d}",
                symbol=sym,
                event_type=ev_type,
                announcement_ts_ms=ann_ts,
                arrival_ts_ms=ann_ts + 5_000,
                leverage_before=lb_v,
                leverage_after=la_v,
                source="fixture_leverage",
                title=f"Updates on Leverage and Margin Tiers of {sym} ({lb_v}x->{la_v}x)",
            )
        )
        if is_comp:
            for k in range(1, 5):
                _add_effect(sym, lv_day + k, -0.016 * (0.85 ** (k - 1)) + rng.gauss(0.0, 0.015), -0.0002)
        else:
            for k in range(1, 4):
                _add_effect(sym, lv_day + k, 0.015 * (0.85 ** (k - 1)) + rng.gauss(0.0, 0.015), 0.0003)

    # Simulate realistic Spot, Perp, Volume, Spread & 8h-summed Funding series for all coins
    perp_close: Dict[str, Tuple[Optional[float], ...]] = {}
    spot_close: Dict[str, Tuple[Optional[float], ...]] = {}
    perp_qvol: Dict[str, Tuple[Optional[float], ...]] = {}
    spot_qvol: Dict[str, Tuple[Optional[float], ...]] = {}
    daily_funding: Dict[str, Tuple[Optional[float], ...]] = {}
    perp_hs: Dict[str, Tuple[Optional[float], ...]] = {}
    spot_hs: Dict[str, Tuple[Optional[float], ...]] = {}

    for idx, c in enumerate(coins):
        is_btc = c == "BTCUSDT"
        is_large = idx < 10
        is_collide = c.startswith("1000COLLIDE")

        spot_px = 68_000.0 if is_btc else (3_200.0 if c == "ETHUSDT" else rng.uniform(0.4, 240.0))
        beta = 1.0 if is_btc else rng.uniform(0.75, 1.45)
        idio_vol = 0.0 if is_btc else (0.018 if is_large else rng.uniform(0.026, 0.044))
        base_pqvol = (
            8_000_000_000.0
            if is_btc
            else (rng.uniform(400_000_000.0, 2_500_000_000.0) if is_large else rng.uniform(4_000_000.0, 95_000_000.0))
        )
        base_sqvol = base_pqvol * rng.uniform(0.35, 0.70)
        base_hp = 1.2 if is_large else rng.uniform(2.5, 4.5)
        base_hs = 1.8 if is_large else rng.uniform(3.0, 5.5)

        # Coin-specific carry regime phase (creates positive carry + reverse-carry discount pockets)
        phase = rng.uniform(0.0, 2.0 * math.pi)
        has_rich_carry = (idx % 3 == 0)
        has_reverse_pocket = (idx % 7 == 1)

        basis = 0.0015 if has_rich_carry else 0.0003
        pp_list: List[Optional[float]] = []
        ps_list: List[Optional[float]] = []
        pq_list: List[Optional[float]] = []
        sq_list: List[Optional[float]] = []
        fr_list: List[Optional[float]] = []
        hp_list: List[Optional[float]] = []
        hs_list: List[Optional[float]] = []

        eff_map = event_effects.get(c, {})
        for t in range(n_d):
            ex_ret, ex_fund = eff_map.get(t, (0.0, 0.0))
            if t > 0:
                r_spot = beta * btc_rets[t] + rng.gauss(0.0, idio_vol) + ex_ret
                r_spot = max(-0.45, min(0.65, r_spot))
                spot_px = max(1e-4, spot_px * (1.0 + r_spot))

            # Mean-reverting basis + common market basis factor + cyclical funding regime
            cyc = math.sin(2.0 * math.pi * float(t) / 90.0 + phase)
            if has_rich_carry and cyc > 0.15:
                eq_basis = 0.0038 + 0.0024 * cyc
                base_fund = 0.00062 + 0.00042 * cyc
            elif has_reverse_pocket and cyc < -0.35:
                eq_basis = -0.0052 + 0.0020 * cyc
                base_fund = -0.00088 + 0.00040 * cyc
            else:
                eq_basis = 0.0004 + 0.0007 * cyc
                base_fund = 0.00022 + 0.00018 * cyc

            basis_loading = 0.70 if is_large else 1.15
            basis = 0.70 * basis + 0.30 * eq_basis + 0.55 * basis_loading * (
                common_basis_factor[t] - (0.78 * common_basis_factor[t - 1] if t > 0 else 0.0)
            ) + rng.gauss(0.0, 0.0032)
            basis = max(-0.055, min(0.065, basis))

            # Intentional 1000x ticker collision on `1000COLLIDE*` to verify causal scale filter
            perp_px = (spot_px * 1000.0 if is_collide else spot_px) * (1.0 + basis)
            f_day = max(-0.006, min(0.008, base_fund + 0.10 * basis + rng.gauss(0.0, 0.00018) + ex_fund))

            vol_jitter = math.exp(rng.gauss(0.0, 0.22))
            pp_list.append(perp_px)
            ps_list.append(spot_px)
            pq_list.append(base_pqvol * vol_jitter)
            sq_list.append(base_sqvol * vol_jitter)
            fr_list.append(f_day)
            hp_list.append(base_hp * rng.uniform(0.85, 1.25))
            hs_list.append(base_hs * rng.uniform(0.85, 1.25))

        perp_close[c] = tuple(pp_list)
        spot_close[c] = tuple(ps_list)
        perp_qvol[c] = tuple(pq_list)
        spot_qvol[c] = tuple(sq_list)
        daily_funding[c] = tuple(fr_list)
        perp_hs[c] = tuple(hp_list)
        spot_hs[c] = tuple(hs_list)

    notices.sort(key=lambda e: (e.announcement_ts_ms, e.event_id))
    return SpotBasisNoticesPanel(
        dates=tuple(dates),
        bar_open_ts_ms=tuple(open_ts),
        bar_close_ts_ms=tuple(close_ts),
        coins=coins,
        perp_close=perp_close,
        spot_close=spot_close,
        perp_qvol=perp_qvol,
        spot_qvol=spot_qvol,
        daily_funding=daily_funding,
        perp_half_spread_bp=perp_hs,
        spot_half_spread_bp=spot_hs,
        notices=tuple(notices),
        btc_symbol="BTCUSDT",
        provenance_tag="OFFLINE_FIXTURE_PANEL",
        metadata={
            "seed": int(seed),
            "n_days": int(n_d),
            "n_coins": int(n_c),
            "collision_symbols": int(n_collide),
            "notice_count": int(len(notices)),
        },
    )


# ---------------------------------------------------------------------------
# 8. Isolated Real On-Disk Loader (Lazy pandas Import Strictly Scoped Here)
# ---------------------------------------------------------------------------
def _map_bare_coin_to_perp_symbol(bare_coin: str, available_symbols: Mapping[str, Any]) -> Optional[str]:
    token = bare_coin.strip().upper()
    if not token:
        return None
    if token.endswith("USDT") and token in available_symbols:
        return token
    base = token[:-4] if token.endswith("USDT") else token
    for pref in _SYMBOL_PREFIXES:
        cand = f"{pref}{base}USDT"
        if cand in available_symbols:
            return cand
    return None


def _extract_coins_from_segment(segment: str) -> List[str]:
    out: List[str] = []
    for part in _RE_SPLIT_COINS.split(segment.strip()):
        named = _RE_PAREN_COIN.search(part)
        tok = named.group(1) if named else part.strip().upper()
        if _RE_COIN_TOKEN.match(tok) and tok not in out:
            out.append(tok)
    return out


def _extract_body_text(raw_body: str) -> str:
    """Walk Binance CMS JSON article tree to collect plain text tokens."""
    parts: List[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("node") == "text" and "text" in node:
                txt = str(node["text"]).replace("\xa0", " ").strip()
                if txt:
                    parts.append(txt)
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for val in node:
                _walk(val)

    try:
        parsed = json.loads(raw_body)
    except (ValueError, TypeError):
        return raw_body
    _walk(parsed)
    return " ".join(parts)


def parse_futures_delist_rows(
    rows: Sequence[Mapping[str, Any]],
    available_symbols: Mapping[str, Any],
    *,
    bodies_dir: Optional[Path] = None,
    default_latency_ms: int = 5_000,
) -> List[ExchangeNoticeEvent]:
    """Parse ``data/notices/futures_delist_rows.json`` strictly using causal ``release_ms``."""
    out: List[ExchangeNoticeEvent] = []
    seen: set[Tuple[str, str, int]] = set()
    for row in rows:
        title = str(row.get("title") or "").strip()
        rel_raw = row.get("release_ms")
        if not title or not _is_finite_number(rel_raw):
            continue
        rel_ms = int(float(rel_raw))
        if rel_ms <= 0:
            continue
        code = str(row.get("code") or "")

        # Extract scheduled effective date ONLY from the notice's own published title
        eff_ts_ms: Optional[int] = None
        m_dates = _RE_DATE_YMD.findall(title)
        if m_dates:
            try:
                eff_ts_ms = _date_str_to_open_ts_ms(m_dates[0])
            except ValueError:
                eff_ts_ms = None

        # 1) Futures USD-M Perpetual Delisting notices
        if _RE_FUT_DELIST.search(title) and ("Perpetual" in title or "USD" in title):
            tickers = _RE_USDT_TICKER.findall(title)
            if not tickers and "Multiple" in title and bodies_dir is not None and code:
                bpath = bodies_dir / f"{code}.json"
                if bpath.is_file():
                    body_txt = _extract_body_text(bpath.read_text(encoding="utf-8", errors="replace"))
                    tickers = _RE_USDT_TICKER.findall(body_txt)
            for tk in dict.fromkeys(tickers):
                sym = _map_bare_coin_to_perp_symbol(tk, available_symbols)
                if sym is None:
                    continue
                key = ("futures_delist", sym, rel_ms)
                if key in seen:
                    continue
                seen.add(key)
                out.append(
                    ExchangeNoticeEvent(
                        event_id=f"fdr_fut_{sym}_{rel_ms}",
                        symbol=sym,
                        event_type="futures_delist",
                        announcement_ts_ms=rel_ms,
                        arrival_ts_ms=rel_ms + default_latency_ms,
                        effective_ts_ms=eff_ts_ms,
                        source="futures_delist_rows.json",
                        title=title,
                    )
                )
            continue

        # 2) Spot Delisting notices
        m_spot = _RE_SPOT_DELIST.match(title)
        if m_spot:
            try:
                eff_ts_ms = _date_str_to_open_ts_ms(m_spot.group(2))
            except ValueError:
                eff_ts_ms = None
            for bare in _extract_coins_from_segment(m_spot.group(1)):
                sym = _map_bare_coin_to_perp_symbol(bare, available_symbols)
                if sym is None:
                    continue
                key = ("spot_delist", sym, rel_ms)
                if key in seen:
                    continue
                seen.add(key)
                out.append(
                    ExchangeNoticeEvent(
                        event_id=f"fdr_spot_{sym}_{rel_ms}",
                        symbol=sym,
                        event_type="spot_delist",
                        announcement_ts_ms=rel_ms,
                        arrival_ts_ms=rel_ms + default_latency_ms,
                        effective_ts_ms=eff_ts_ms,
                        source="futures_delist_rows.json",
                        title=title,
                    )
                )
            continue

        # 3) Monitoring tag extensions
        m_tag = _RE_MON_TAG.search(title)
        if m_tag:
            for bare in _extract_coins_from_segment(m_tag.group(1)):
                sym = _map_bare_coin_to_perp_symbol(bare, available_symbols)
                if sym is None:
                    continue
                key = ("monitoring_tag", sym, rel_ms)
                if key in seen:
                    continue
                seen.add(key)
                out.append(
                    ExchangeNoticeEvent(
                        event_id=f"fdr_tag_{sym}_{rel_ms}",
                        symbol=sym,
                        event_type="monitoring_tag",
                        announcement_ts_ms=rel_ms,
                        arrival_ts_ms=rel_ms + default_latency_ms,
                        source="futures_delist_rows.json",
                        title=title,
                    )
                )
    return out


def load_spot_basis_notices_panel_from_disk(
    root: Union[str, Path],
    *,
    max_coins: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    min_overlap_days: int = 35,
    as_of_utc: Optional[str] = None,
    default_notice_latency_ms: int = 5_000,
) -> SpotBasisNoticesPanel:
    """Isolated on-disk loader matching APEX's real Binance Spot/Perp/Funding/Notices schema.

    Reads:
      - ``<root>/data/binance_spot/*USDT.parquet``   (``close``, ``qvol``)
      - ``<root>/data/universe_ohlcv/*USDT.parquet`` (``close``, ``qvol``)
      - ``<root>/data/funding_raw/*USDT.parquet``    (8h ``t``, ``rate`` summed per UTC day)
      - ``<root>/data/notices/listings.parquet``     (``released``, ``arm``, ``coin``, ``title``)
      - ``<root>/data/notices/notices.parquet``      (``date``, ``released``, ``kind``, ``coin``, ``title``)
      - ``<root>/data/notices/leverage.parquet``     (``date``, ``released``, ``coin``, ``before``, ``after``)
      - ``<root>/data/notices/futures_delist_rows.json`` (+ optional ``bodies/<code>.json``)

    Lazy-imports ``pandas`` strictly inside this function so top-level module
    purity remains 100% Python standard library.
    """
    try:
        import pandas as pd  # Lazy import strictly confined to isolated disk loader
    except ImportError as exc:
        raise ImportError(
            "pandas (with parquet engine) is required to read on-disk parquet files in "
            "load_spot_basis_notices_panel_from_disk"
        ) from exc

    root_path = Path(root)
    data_dir = root_path / "data" if (root_path / "data").is_dir() else root_path
    spot_dir = data_dir / "binance_spot"
    perp_dir = data_dir / "universe_ohlcv"
    fund_dir = data_dir / "funding_raw"
    notices_dir = data_dir / "notices"

    if not perp_dir.is_dir():
        raise FileNotFoundError(f"Perp OHLCV directory not found: {perp_dir}")

    perp_files = {p.stem.upper(): p for p in sorted(perp_dir.glob("*USDT.parquet"))}
    spot_files = {p.stem.upper(): p for p in sorted(spot_dir.glob("*USDT.parquet"))} if spot_dir.is_dir() else {}
    fund_files = {p.stem.upper(): p for p in sorted(fund_dir.glob("*USDT.parquet"))} if fund_dir.is_dir() else {}

    if not perp_files:
        raise ValueError(f"No *USDT.parquet files found in {perp_dir}")

    as_of_ts = pd.Timestamp(as_of_utc).tz_localize(None) if as_of_utc else None
    start_ts = pd.Timestamp(start_date).tz_localize(None).normalize() if start_date else None
    end_ts = pd.Timestamp(end_date).tz_localize(None).normalize() if end_date else None

    def _norm_daily_df(df: Any) -> Any:
        idx = pd.to_datetime(df.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_convert("UTC").tz_localize(None)
        df = df.copy()
        df.index = idx.normalize()
        df = df[~df.index.duplicated(keep="last")].sort_index()
        # Drop still-forming daily bar if as_of_utc provided (GROUND_TRUTH.md §2)
        if as_of_ts is not None:
            df = df[df.index + pd.Timedelta(days=1) <= as_of_ts]
        if start_ts is not None:
            df = df[df.index >= start_ts]
        if end_ts is not None:
            df = df[df.index <= end_ts]
        return df

    # Prioritize overlapping spot+perp coins (plus BTCUSDT and any perp coins with notices)
    overlap_syms = sorted(set(perp_files.keys()) & set(spot_files.keys()))
    perp_only_syms = sorted(set(perp_files.keys()) - set(spot_files.keys()))
    candidate_syms = overlap_syms + perp_only_syms
    if max_coins is not None:
        m_c = _require_int(max_coins, "max_coins", minimum=2)
        prioritized: List[str] = []
        if "BTCUSDT" in perp_files:
            prioritized.append("BTCUSDT")
        for s in overlap_syms:
            if s not in prioritized:
                prioritized.append(s)
        for s in perp_only_syms:
            if s not in prioritized:
                prioritized.append(s)
        candidate_syms = prioritized[:m_c]

    pp_series: Dict[str, Any] = {}
    pq_series: Dict[str, Any] = {}
    ps_series: Dict[str, Any] = {}
    sq_series: Dict[str, Any] = {}
    fr_series: Dict[str, Any] = {}
    all_dates_set: set[Any] = set()

    for sym in candidate_syms:
        dp = pd.read_parquet(perp_files[sym])
        if dp.empty or "close" not in dp.columns:
            continue
        dp = _norm_daily_df(dp)
        if len(dp) < min_overlap_days and sym != "BTCUSDT":
            continue
        pp_series[sym] = dp["close"].astype(float)
        pq_series[sym] = dp["qvol"].astype(float) if "qvol" in dp.columns else pd.Series(0.0, index=dp.index)
        all_dates_set.update(dp.index.tolist())

        if sym in spot_files:
            ds = pd.read_parquet(spot_files[sym])
            if not ds.empty and "close" in ds.columns:
                ds = _norm_daily_df(ds)
                ps_series[sym] = ds["close"].astype(float)
                sq_series[sym] = ds["qvol"].astype(float) if "qvol" in ds.columns else pd.Series(0.0, index=ds.index)

        if sym in fund_files:
            df_f = pd.read_parquet(fund_files[sym])
            if not df_f.empty and "rate" in df_f.columns:
                if "t" in df_f.columns:
                    ft = pd.to_datetime(df_f["t"])
                else:
                    ft = pd.to_datetime(df_f.index)
                if getattr(ft, "tz", None) is not None:
                    ft = ft.tz_convert("UTC").tz_localize(None)
                f_raw = pd.Series(df_f["rate"].astype(float).to_numpy(), index=ft.to_numpy())
                f_raw = f_raw[~f_raw.index.duplicated(keep="last")].sort_index()
                # Sum 8h/4h/1h settlements per naive-UTC day (GROUND_TRUTH.md §2)
                f_daily = f_raw.groupby(f_raw.index.floor("D")).sum()
                if as_of_ts is not None:
                    f_daily = f_daily[f_daily.index + pd.Timedelta(days=1) <= as_of_ts]
                if start_ts is not None:
                    f_daily = f_daily[f_daily.index >= start_ts]
                if end_ts is not None:
                    f_daily = f_daily[f_daily.index <= end_ts]
                fr_series[sym] = f_daily

    if not pp_series or len(all_dates_set) < 2:
        raise ValueError("Insufficient aligned market history found on disk")

    sorted_idx = pd.DatetimeIndex(sorted(all_dates_set))
    dates = tuple(ts.strftime("%Y-%m-%d") for ts in sorted_idx)
    open_ts_ms = tuple(int(ts.replace(tzinfo=timezone.utc).timestamp() * 1000) for ts in sorted_idx)
    close_ts_ms = tuple(o + DAY_MS for o in open_ts_ms)
    coins = tuple(sorted(pp_series.keys()))
    avail_map = {c: True for c in coins}

    def _to_opt_tuple(s: Optional[Any], fallback: Optional[float] = None) -> Tuple[Optional[float], ...]:
        if s is None:
            return tuple(fallback for _ in range(len(sorted_idx)))
        aligned = s.reindex(sorted_idx)
        out_l: List[Optional[float]] = []
        for val in aligned.to_numpy():
            if val is None or not math.isfinite(float(val)):
                out_l.append(fallback)
            else:
                out_l.append(float(val))
        return tuple(out_l)

    perp_close_d: Dict[str, Tuple[Optional[float], ...]] = {}
    spot_close_d: Dict[str, Tuple[Optional[float], ...]] = {}
    perp_qvol_d: Dict[str, Tuple[Optional[float], ...]] = {}
    spot_qvol_d: Dict[str, Tuple[Optional[float], ...]] = {}
    daily_fund_d: Dict[str, Tuple[Optional[float], ...]] = {}
    perp_hs_d: Dict[str, Tuple[Optional[float], ...]] = {}
    spot_hs_d: Dict[str, Tuple[Optional[float], ...]] = {}

    majors_hint = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"}
    for c in coins:
        perp_close_d[c] = _to_opt_tuple(pp_series.get(c))
        spot_close_d[c] = _to_opt_tuple(ps_series.get(c))
        perp_qvol_d[c] = _to_opt_tuple(pq_series.get(c))
        spot_qvol_d[c] = _to_opt_tuple(sq_series.get(c))
        daily_fund_d[c] = _to_opt_tuple(fr_series.get(c), fallback=0.0)
        hp_val = 1.5 if c in majors_hint else 3.5
        hs_val = 2.0 if c in majors_hint else 4.5
        perp_hs_d[c] = tuple(hp_val for _ in range(len(sorted_idx)))
        spot_hs_d[c] = tuple(hs_val for _ in range(len(sorted_idx)))

    # Parse all 4 notice files strictly by causal announcement timestamp (`released` / `release_ms`)
    notices: List[ExchangeNoticeEvent] = []
    dedup_keys: set[Tuple[str, str, int]] = set()

    def _ts_to_ms(val: Any) -> Optional[int]:
        if val is None:
            return None
        try:
            t = pd.Timestamp(val)
            if pd.isna(t):
                return None
            if t.tzinfo is not None:
                t = t.tz_convert("UTC").tz_localize(None)
            return int(t.replace(tzinfo=timezone.utc).timestamp() * 1000)
        except (TypeError, ValueError):
            return None

    def _add_notice(ev: ExchangeNoticeEvent) -> None:
        key = (ev.event_type, ev.symbol, ev.announcement_ts_ms)
        if key not in dedup_keys:
            dedup_keys.add(key)
            notices.append(ev)

    if notices_dir.is_dir():
        # 1) notices.parquet (kind: 'delist' | 'tag')
        np_path = notices_dir / "notices.parquet"
        if np_path.is_file():
            df_n = pd.read_parquet(np_path)
            for idx_r, row in df_n.iterrows():
                rel_ms = _ts_to_ms(row.get("released", row.get("date")))
                if rel_ms is None or rel_ms <= 0:
                    continue
                sym = _map_bare_coin_to_perp_symbol(str(row.get("coin") or ""), avail_map)
                if sym is None:
                    continue
                kind = str(row.get("kind") or "").strip().lower()
                ev_type = "spot_delist" if kind == "delist" else ("monitoring_tag" if kind == "tag" else "")
                if not ev_type:
                    continue
                title = str(row.get("title") or "")
                eff_ms: Optional[int] = None
                m_d = _RE_DATE_YMD.findall(title)
                if m_d and ev_type == "spot_delist":
                    try:
                        eff_ms = _date_str_to_open_ts_ms(m_d[0])
                    except ValueError:
                        eff_ms = None
                _add_notice(
                    ExchangeNoticeEvent(
                        event_id=f"np_{idx_r}_{sym}_{rel_ms}",
                        symbol=sym,
                        event_type=ev_type,
                        announcement_ts_ms=rel_ms,
                        arrival_ts_ms=rel_ms + default_notice_latency_ms,
                        effective_ts_ms=eff_ms,
                        source="notices.parquet",
                        title=title,
                    )
                )

        # 2) listings.parquet (arm: 'perp' | 'spot')
        lp_path = notices_dir / "listings.parquet"
        if lp_path.is_file():
            df_l = pd.read_parquet(lp_path)
            for idx_r, row in df_l.iterrows():
                rel_ms = _ts_to_ms(row.get("released"))
                if rel_ms is None or rel_ms <= 0:
                    continue
                sym = _map_bare_coin_to_perp_symbol(str(row.get("coin") or ""), avail_map)
                if sym is None:
                    continue
                arm = str(row.get("arm") or "").strip().lower()
                ev_type = "perp_listing" if arm == "perp" else ("spot_listing" if arm == "spot" else "")
                if not ev_type:
                    continue
                _add_notice(
                    ExchangeNoticeEvent(
                        event_id=f"lp_{idx_r}_{sym}_{rel_ms}",
                        symbol=sym,
                        event_type=ev_type,
                        announcement_ts_ms=rel_ms,
                        arrival_ts_ms=rel_ms + default_notice_latency_ms,
                        source="listings.parquet",
                        title=str(row.get("title") or ""),
                    )
                )

        # 3) leverage.parquet (before vs after)
        lev_path = notices_dir / "leverage.parquet"
        if lev_path.is_file():
            df_lv = pd.read_parquet(lev_path)
            for idx_r, row in df_lv.iterrows():
                rel_ms = _ts_to_ms(row.get("released", row.get("date")))
                if rel_ms is None or rel_ms <= 0:
                    continue
                sym = _map_bare_coin_to_perp_symbol(str(row.get("coin") or ""), avail_map)
                if sym is None:
                    continue
                bef = row.get("before")
                aft = row.get("after")
                if not (_is_finite_number(bef) and _is_finite_number(aft)):
                    continue
                b_i, a_i = int(bef), int(aft)
                if b_i <= 0 or a_i <= 0 or b_i == a_i:
                    continue
                ev_type = "leverage_expansion" if a_i > b_i else "leverage_compression"
                _add_notice(
                    ExchangeNoticeEvent(
                        event_id=f"lev_{idx_r}_{sym}_{rel_ms}",
                        symbol=sym,
                        event_type=ev_type,
                        announcement_ts_ms=rel_ms,
                        arrival_ts_ms=rel_ms + default_notice_latency_ms,
                        leverage_before=b_i,
                        leverage_after=a_i,
                        source="leverage.parquet",
                        title=str(row.get("title") or ""),
                    )
                )

        # 4) futures_delist_rows.json (+ optional bodies/)
        fdr_path = notices_dir / "futures_delist_rows.json"
        if fdr_path.is_file():
            raw_rows = json.loads(fdr_path.read_text(encoding="utf-8"))
            if isinstance(raw_rows, list):
                bodies_dir = notices_dir / "bodies" if (notices_dir / "bodies").is_dir() else None
                for ev in parse_futures_delist_rows(
                    raw_rows,
                    avail_map,
                    bodies_dir=bodies_dir,
                    default_latency_ms=default_notice_latency_ms,
                ):
                    _add_notice(ev)

    notices.sort(key=lambda e: (e.announcement_ts_ms, e.event_id))
    return SpotBasisNoticesPanel(
        dates=dates,
        bar_open_ts_ms=open_ts_ms,
        bar_close_ts_ms=close_ts_ms,
        coins=coins,
        perp_close=perp_close_d,
        spot_close=spot_close_d,
        perp_qvol=perp_qvol_d,
        spot_qvol=spot_qvol_d,
        daily_funding=daily_fund_d,
        perp_half_spread_bp=perp_hs_d,
        spot_half_spread_bp=spot_hs_d,
        notices=tuple(notices),
        btc_symbol="BTCUSDT",
        provenance_tag="ON_DISK_BINANCE_SPOT_PERP_NOTICES",
        metadata={
            "perp_files_available": int(len(perp_files)),
            "spot_files_available": int(len(spot_files)),
            "funding_files_available": int(len(fund_files)),
            "loaded_coins": int(len(coins)),
            "loaded_spot_overlap_coins": int(len(ps_series)),
            "loaded_notices": int(len(notices)),
        },
    )


# ---------------------------------------------------------------------------
# 9. Full Institutional Benchmark Summary Builder
# ---------------------------------------------------------------------------
def build_spot_basis_notices_summary(
    panel: Optional[SpotBasisNoticesPanel] = None,
    config: Optional[SpotBasisNoticesConfig] = None,
    *,
    starting_capital_usd: float = 200_000.0,
    seed: int = 20261123,
    n_days: int = 260,
    n_coins: int = 84,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete institutional benchmark certification summary for Wave 17 Engine #6.

    Runs:
      - Baseline 1.0x lagged simulation with exact Decimal NAV accounting ($0.00 residual),
        3-sleeve attribution, basis vs funding PnL breakdown, and Meucci ENB.
      - Execution cost stress across 1.0x / 1.5x / 2.0x / 3.0x + exact cost_breakeven_mult.
      - +1 day delayed-execution Sharpe survival check.
      - Lookahead shuffling invariance proof (prefix_sha256_16 + 1ms future notice guard
        + sign-randomized null control).
      - 7-Crisis Stress Replay (all 7 mandatory crises incl. basis blowout & margin squeeze).
      - Purged Walk-Forward OOS (purge=7, embargo=5) & CSCV PBO (8 configs, 70 splits).
      - Bailey-Lopez de Prado PSR & DSR (N=320, FIRM_SR_SD=0.91).
      - Almgren-Chriss square-root AUM capacity curve ($100k -> $250M) + breakeven_aum_usd.
      - Tamper-evident 64-hex SHA-256 summary seal over canonical RFC-8259 strict JSON.
    """
    assert_paper_shadow_only(live=live)
    cap0 = _require_positive(starting_capital_usd, "starting_capital_usd")
    cfg = config or SpotBasisNoticesConfig()
    ds = panel if panel is not None else build_spot_basis_notices_fixture_panel(n_days=n_days, n_coins=n_coins, seed=seed)

    # 1. Precompute causal targets once and evaluate 1x/1.5x/2x/3x cost stress & +1d lag
    base_targets = _generate_causal_sleeve_targets(ds, cfg)
    base_sim = simulate_spot_basis_notices_engine(
        ds, cfg, starting_capital_usd=cap0, cost_mult=1.0, signal_lag=0, live=False, _precomputed_targets=base_targets
    )

    cost_stress_rows: List[Dict[str, Any]] = []
    for mult in DEFAULT_COST_MULTIPLIERS:
        sim_m = (
            base_sim
            if abs(mult - 1.0) < 1e-12
            else simulate_spot_basis_notices_engine(
                ds,
                cfg,
                starting_capital_usd=cap0,
                cost_mult=mult,
                signal_lag=0,
                live=False,
                _precomputed_targets=base_targets,
            )
        )
        nm = sim_m["net_metrics"]
        cost_stress_rows.append(
            {
                "cost_mult": _clean_float(mult, 2),
                "net_return": nm["cumulative_return"],
                "cagr": nm["cagr"],
                "net_sharpe": nm["sharpe"],
                "max_drawdown": nm["max_drawdown"],
                "exec_cost_usd": sim_m["nav_accounting"]["cum_exec_cost_usd"],
                "final_nav_usd": sim_m["nav_accounting"]["final_nav_usd"],
                "positive_net_return": bool(nm["cumulative_return"] > 0.0),
            }
        )

    gross_ann = base_sim["gross_metrics"]["annualized_return"]
    base_exec_ann = (
        (base_sim["nav_accounting"]["cum_exec_cost_usd"] / cap0) / float(max(len(ds.dates), 1))
    ) * DAYS_PER_YEAR
    base_borrow_ann = (
        (base_sim["nav_accounting"]["cum_borrow_cost_usd"] / cap0) / float(max(len(ds.dates), 1))
    ) * DAYS_PER_YEAR
    gross_ex_borrow = gross_ann - base_borrow_ann
    if gross_ex_borrow <= 0.0:
        cost_breakeven_mult = 0.0
    elif base_exec_ann <= _EPS:
        cost_breakeven_mult = MAX_FINITE_RATIO
    else:
        cost_breakeven_mult = min(MAX_FINITE_RATIO, gross_ex_borrow / base_exec_ann)

    cost_monotonic = all(
        cost_stress_rows[i]["net_return"] >= cost_stress_rows[i + 1]["net_return"] - 1e-9
        and cost_stress_rows[i]["exec_cost_usd"] <= cost_stress_rows[i + 1]["exec_cost_usd"] + 0.01
        for i in range(len(cost_stress_rows) - 1)
    )

    # 2. +1 day delayed execution survival check
    lag1_sim = simulate_spot_basis_notices_engine(
        ds, cfg, starting_capital_usd=cap0, cost_mult=1.0, signal_lag=1, live=False, _precomputed_targets=base_targets
    )

    # 3. Almgren-Chriss AUM capacity curve ($100k -> $250M)
    median_advs: List[float] = []
    for c in ds.coins:
        if c.startswith("1000COLLIDE"):
            continue
        vals = [float(v) for v in ds.perp_qvol[c] if _valid_nonneg(v) and float(v) > 0.0]  # type: ignore[arg-type]
        if vals:
            median_advs.append(_rolling_median(vals))
    eff_adv_usd = _rolling_median(median_advs) if median_advs else 35_000_000.0
    avg_fee_bp = 0.5 * (cfg.active_spot_fee_bp + cfg.perp_taker_fee_bp)
    capacity_curve = compute_almgren_chriss_capacity_curve(
        base_sim["daily_gross_returns"],
        annual_turnover=base_sim["annual_turnover"],
        base_fee_bp=avg_fee_bp,
        base_half_spread_bp=3.0,
        effective_adv_usd=eff_adv_usd,
        avg_active_legs=14.0,
        aum_tiers_usd=DEFAULT_AUM_TIERS_USD,
    )

    # 4. Pre-specified 8-config parameter grid for CSCV PBO & Purged Walk-Forward OOS
    grid_labeled: List[Tuple[str, List[float]]] = []
    for hurdle in (1.35, 1.60, 1.90, 2.20):
        for delist_hold in (4, 6):
            cfg_g = replace(
                cfg,
                carry_cost_hurdle_mult=hurdle,
                delist_hold_days=delist_hold,
            )
            sim_g = simulate_spot_basis_notices_engine(ds, cfg_g, starting_capital_usd=cap0, live=False)
            grid_labeled.append((f"hurdle={hurdle:.2f}_dhold={delist_hold}", sim_g["daily_net_returns"]))

    cscv_pbo = compute_cscv_pbo([seq for _, seq in grid_labeled], n_splits=8)
    purged_wf_oos = run_purged_walk_forward_oos(
        grid_labeled,
        n_folds=5,
        min_train_frac=0.35,
        purge_bars=7,
        embargo_bars=5,
        periods_per_year=DAYS_PER_YEAR,
    )

    # 5. Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control
    lookahead_proof = verify_spot_basis_lookahead_invariance(
        ds, cfg, seed=seed, n_null_draws=5, starting_capital_usd=cap0, live=False
    )

    # 6. All 7 Mandatory Historical Crypto Crises Replay
    seven_crisis = run_seven_crisis_stress_replay(cfg, starting_capital_usd=cap0, seed=seed, live=False)

    # Strip internal trace before sealing canonical JSON payload
    payload_without_hash: Dict[str, Any] = {
        "engine": ENGINE_ID,
        "wave": WAVE_TAG,
        "display_name": DISPLAY_NAME,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": bool(cfg.fee_schedule_verified),
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "provenance_tag": ds.provenance_tag,
        "sleeves": list(SLEEVE_IDS),
        "universe": {
            "n_days": int(len(ds.dates)),
            "start_date": ds.dates[0],
            "end_date": ds.dates[-1],
            "n_coins": int(len(ds.coins)),
            "n_notices": int(len(ds.notices)),
            "avg_eligible_overlap_coins": base_sim["diagnostics"]["avg_eligible_overlap_coins"],
            "max_eligible_overlap_coins": base_sim["diagnostics"]["max_eligible_overlap_coins"],
        },
        "nav_accounting": base_sim["nav_accounting"],
        "pnl_breakdown": base_sim["pnl_breakdown"],
        "sleeve_attribution": base_sim["sleeve_attribution"],
        "meucci_enb": base_sim["meucci_enb"],
        "baseline": {
            "net_metrics": base_sim["net_metrics"],
            "gross_metrics": base_sim["gross_metrics"],
            "total_turnover": base_sim["total_turnover"],
            "annual_turnover": base_sim["annual_turnover"],
            "avg_gross_leverage": base_sim["avg_gross_leverage"],
            "max_gross_leverage_observed": base_sim["max_gross_leverage_observed"],
            "prefix_sha256_16": base_sim["prefix_sha256_16"],
            "day_late_sharpe": lag1_sim["net_metrics"]["sharpe"],
            "day_late_return": lag1_sim["net_metrics"]["cumulative_return"],
            "diagnostics": base_sim["diagnostics"],
        },
        "cost_stress": {
            "multipliers": list(DEFAULT_COST_MULTIPLIERS),
            "monotonic": bool(cost_monotonic),
            "cost_breakeven_mult": _clean_float(cost_breakeven_mult, 4),
            "rows": cost_stress_rows,
        },
        "capacity_curve": capacity_curve,
        "purged_walk_forward_oos": purged_wf_oos,
        "cscv_pbo": cscv_pbo,
        "dsr_discipline": {
            "n_trials": FIRM_REGISTRY_TRIALS,
            "firm_sr_sd": FIRM_SR_SD,
            "net_sharpe": base_sim["net_metrics"]["sharpe"],
            "psr": base_sim["net_metrics"]["psr"],
            "dsr": base_sim["net_metrics"]["dsr"],
            "expected_max_sharpe_ann": base_sim["net_metrics"]["expected_max_sharpe_ann"],
        },
        "seven_crisis_stress": seven_crisis,
        "lookahead_invariance": lookahead_proof,
    }

    digest = hashlib.sha256(
        dumps_strict_json({"domain": SUMMARY_DOMAIN_TAG, "payload": payload_without_hash}).encode("utf-8")
    ).hexdigest()
    payload = to_json_safe(payload_without_hash)
    payload["summary_sha256"] = digest
    return payload


__all__ = [
    "EXECUTION_MODE",
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "live_order_capable",
    "FEE_SCHEDULE_VERIFIED",
    "CANDIDATE_STATUS",
    "ADVISORY_ONLY",
    "ENGINE_ID",
    "WAVE_TAG",
    "DISPLAY_NAME",
    "SLEEVE_IDS",
    "VALID_EVENT_TYPES",
    "FIRM_REGISTRY_TRIALS",
    "FIRM_SR_SD",
    "SPOT_BASE_TAKER_BP",
    "SPOT_VIP_TAKER_BP",
    "PERP_TAKER_BP",
    "DEFAULT_COST_MULTIPLIERS",
    "DEFAULT_AUM_TIERS_USD",
    "CANONICAL_CRISIS_SCENARIOS",
    "CRISIS_SCENARIO_PARAMS",
    "ExchangeNoticeEvent",
    "SpotBasisNoticesPanel",
    "SpotBasisNoticesConfig",
    "assert_paper_shadow_only",
    "to_json_safe",
    "dumps_strict_json",
    "normalize_funding_annualized",
    "compute_psr_dsr",
    "compute_return_metrics",
    "compute_meucci_enb",
    "compute_cscv_pbo",
    "run_purged_walk_forward_oos",
    "compute_almgren_chriss_capacity_curve",
    "simulate_spot_basis_notices_engine",
    "verify_spot_basis_lookahead_invariance",
    "run_seven_crisis_stress_replay",
    "build_spot_basis_notices_fixture_panel",
    "parse_futures_delist_rows",
    "load_spot_basis_notices_panel_from_disk",
    "build_spot_basis_notices_summary",
]
