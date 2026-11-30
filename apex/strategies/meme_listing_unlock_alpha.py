"""APEX Wave 17 Engine #2 — Meme Velocity, New-Listing Lifecycle Decay & Cliff Token-Unlock Event Alpha Engine.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §5, §6)
================================================================================

1. Economic Scope & Constitutional Safety Boundaries
----------------------------------------------------
Captures three strictly causal, structurally distinct crypto alpha mechanisms
concentrated in high-dispersion meme perpetuals, scheduled cliff token unlocks,
and post-listing supply-overhang lifecycles:

  * **Sleeve 1 — ``meme_basket_carry_trend_fade``**:
    Causal cross-sectional carry + volatility-targeted multi-horizon trend +
    parabolic blowoff-top overextension fade across liquid meme perpetuals
    (canonical 22-coin meme universe plus dynamic sector-mapped memes from
    ``data/events/sectors.json`` passing lagged 7-day median dollar volume
    ``>= $5M`` and ``>= 30`` completed closed daily bars).
  * **Sleeve 2 — ``cliff_unlock_hedged_short``**:
    Causal pre/post cliff token-unlock short overlay (``T-10d`` entry through
    ``T+3d`` exit, flat on ``T+4d``) for publicly pre-announced cliff unlocks
    ``>= 1.0%`` of circulating supply (strictly gated on
    ``announced_date <= decision_date``), beta-hedged 1:1 against an equal-weight
    BTC/ETH benchmark so causal market beta equals ``0.0`` identically on every
    active bar.
  * **Sleeve 3 — ``new_listing_post_hype_cycle``**:
    Causal listing-age lifecycle strategy: observes newly listed tokens during
    age ``1..3d`` (filtering out illiquid sub-``$3M`` traps and recording causal
    launch velocity/overextension), then harvests post-listing supply-overhang
    mean-reversion over age ``7..30d`` against a causal 1:1 BTC beta hedge
    (exiting flat on age ``> 30d`` or immediately if lagged liquidity drops
    below ``$3M``).

Constitutional Execution & Purity Locks:
  - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
  - ``LIVE_ORDER_CAPABLE = False`` (``live_order_capable = False``)
  - ``FEE_SCHEDULE_VERIFIED = False`` (``fee_schedule_verified = False``;
    base-tier HL ``4.5 bp`` / Binance ``5.0 bp`` taker rates remain unverified
    per ``apex/venue_profiles.py`` and ``docs/GROUND_TRUTH.md`` §1.1-1.2)
  - ``CANDIDATE_STATUS = "UNREGISTERED_RESEARCH_CANDIDATE"``
  - ``ADVISORY_ONLY = True``
  - Any call with ``live=True`` fails closed immediately with ``PermissionError``.
  - Pure Python stdlib ONLY at top-level (optional lazy ``pandas`` import
    strictly isolated inside ``load_meme_event_panel_from_disk(root)``).
  - Zero network calls, zero ``datetime.now()`` wall-clock reads in pure signal
    or simulation code, zero credential references, and strict RFC-8259 JSON
    (``allow_nan=False``).

2. Timestamp, Open-Labelled Bar & Causal Arrival Conventions (§0.2, §2, §6.1)
-----------------------------------------------------------------------------
  - All panel dates are strictly increasing naive UTC calendar dates
    (``YYYY-MM-DD``), representing open-labelled daily bars (bar ``d`` opens
    ``d 00:00 UTC`` and closes ``(d + 1d) 00:00 UTC``).
  - Decision at bar ``t`` uses ONLY closed bar data with index
    ``s <= t - arrival_lag_days`` and unlock schedules with
    ``announced_date <= date[t]``.
  - Target weights ``w(t)`` decided at bar ``t`` close execute at bar ``t``
    close (shifted by ``signal_lag`` bars under delayed-execution stress) to
    become held positions ``h(t+1)``, earning bar ``t+1`` price return and
    funding settlement.
  - Lagged 7-day median dollar volume at bar ``t``:
        ADV_7(c, t) = median({ qvol_usd[c, s] : t - 7 <= s <= t - 1 })
    requiring ``>= 5`` finite positive observations (strictly prior to bar ``t``).
  - Funding sign convention (``docs/GROUND_TRUTH.md`` §1.1 & §2):
    Positive daily funding ``f_{c,t} > 0`` means longs pay shorts:
        funding_pnl_{c,t} = -h_{c,t} * f_{c,t}.

3. Authentic Thin-Market & Tail-Event Execution Realism (§1.1, §4, §6.2)
----------------------------------------------------------------------
  - **No mid fills / Inverse-liquidity slippage curve**:
        slip_bp(c, t) = clamp(2.0 * (100_000_000 / ADV_7(c, t)), 2.0, 30.0)
    (falling back fail-closed to ``30.0 bp`` when lagged volume is missing or
    non-positive). Total one-way transaction cost per unit weight turnover
    ``|dw|`` is:
        oneway_bp(c, t) = (taker_fee_bp + slip_bp(c, t)) * cost_mult
    with ``taker_fee_bp = 4.5 bp`` (Hyperliquid) or ``5.0 bp`` (Binance).
  - **Delisting & ADL Haircut Guard**:
    - If a held coin ``h_{c,t} != 0`` disappears mid-position without warning
      (missing or non-positive close at bar ``t``), the simulator never peeks
      ahead to avoid it: it forcibly liquidates the position at bar ``t`` with
      an explicit ``-15.0%`` delisting exit haircut:
          delist_haircut_{c,t} = |h_{c,t}| * 0.15 * NAV_{t-1}.
    - On extreme single-day liquidation cascades (``|r_{c,t}| >= 35%``) where
      a held leg captures windfall tail profit, a conservative ADL tail haircut
      (``15%`` of gain above the ``35%`` threshold) is applied to reflect venue
      auto-deleveraging clipping.
    - Hard caps enforced on every bar: single meme/alt coin ``|w_c| <= 0.05``
      (``5%``), total meme sleeve gross ``sum_{c in memes} |w_c| <= 1.25``,
      total portfolio gross ``sum_c |w_c| <= 2.0``.
  - **Exact Decimal NAV Conservation (``ROUND_HALF_UP``, ``$0.00`` residual)**:
    Every bar quantizes price PnL, funding PnL, fee cost, slippage cost,
    delisting haircut, and ADL haircut to exact ``Decimal("0.01")`` cents and
    updates ``NAV_t = NAV_{t-1} + PricePnL_t + FundingPnL_t - Fee_t - Slip_t
    - DelistHaircut_t - AdlHaircut_t``, guaranteeing exact ``$0.00`` cumulative
    accounting conservation residual.

4. Statistical Skepticism & Institutional Proof Suite (§5, §6.3, §6.5)
----------------------------------------------------------------------
  - Mandatory Lookahead Shuffling Proof (``verify_meme_lookahead_invariance``):
    mutates and row-permutes all bars strictly ``> cutoff_idx`` plus injects
    post-cutoff delistings and unlock events, proving bit-for-bit
    ``prefix_sha256_16`` equality for all bars ``<= cutoff_idx``, alongside a
    spell-sign-randomized null control.
  - Execution cost stress across ``1.0x / 1.5x / 2.0x / 3.0x`` with exact
    ``cost_breakeven_mult``, 1-bar-late execution stress, all 7 historical
    crypto crises replay (including meme liquidation cascades), Purged
    Walk-Forward OOS (``purge=5, embargo=5``), CSCV PBO, Bailey-Lopez de Prado
    DSR (``N=320``, ``FIRM_SR_SD=0.91``), Meucci ENB via deterministic Jacobi
    eigendecomposition, and Almgren-Chriss AUM capacity decay
    (``$100k -> $250M``).
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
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
# 0. Constitutional Safety, Venue & Institutional Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
fee_schedule_verified: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True
SCHEMA_VERSION: str = "APEX_WAVE17_MEME_LISTING_UNLOCK_V1"

# Firm statistical discipline constants (docs/GROUND_TRUTH.md §5; apex/trials.py)
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0
BP_DIVISOR: float = 10_000.0

# Venue base-tier taker fees (UNVERIFIED per apex/venue_profiles.py & GROUND_TRUTH.md §1.1-1.2)
HL_PERP_TAKER_BP: float = 4.5
BINANCE_PERP_TAKER_BP: float = 5.0
VENUE_TAKER_BP: Mapping[str, float] = {
    "hyperliquid": HL_PERP_TAKER_BP,
    "binance": BINANCE_PERP_TAKER_BP,
}

# Inverse-liquidity slippage curve constants (matching apex/meme_perps.py)
SLIP_REF_BP: float = 2.0
SLIP_REF_USD: float = 100_000_000.0
SLIP_MIN_BP: float = 2.0
SLIP_MAX_BP: float = 30.0

# Tail-event & risk cap constants
DELIST_HAIRCUT_FRAC: float = 0.15       # -15% exit haircut on abrupt mid-position delisting
ADL_SHOCK_THRESHOLD: float = 0.35       # 35% single-day cascade threshold for ADL clipping
ADL_HAIRCUT_FRAC: float = 0.15          # 15% windfall haircut above cascade threshold
HARD_MAX_MEME_COIN_CAP: float = 0.05    # <= 5% single-coin cap (GROUND_TRUTH.md §4)
HARD_MAX_MEME_GROSS_CAP: float = 1.25   # <= 1.25x meme sleeve gross cap
HARD_MAX_TOTAL_GROSS_CAP: float = 2.00  # <= 2.0x total book gross cap

# Almgren-Chriss AUM capacity & cost stress constants
DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    1_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)
DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
DEFAULT_IMPACT_Y_TEMP: float = 0.50
DEFAULT_IMPACT_Y_PERM: float = 0.20
MAX_FINITE_RATIO: float = 100.0
MAX_CAPACITY_AUM_USD: float = 1_000_000_000_000.0

# Canonical 22-coin liquid meme universe
CANONICAL_MEME_COINS: Tuple[str, ...] = (
    "DOGE",
    "SHIB",
    "PEPE",
    "WIF",
    "BONK",
    "FARTCOIN",
    "PENGU",
    "PUMP",
    "FLOKI",
    "POPCAT",
    "TRUMP",
    "BRETT",
    "SPX",
    "PNUT",
    "MEW",
    "TURBO",
    "BOME",
    "PEOPLE",
    "NEIRO",
    "GOAT",
    "MOODENG",
    "MOG",
)

SLEEVE_NAMES: Tuple[str, ...] = (
    "meme_basket_carry_trend_fade",
    "cliff_unlock_hedged_short",
    "new_listing_post_hype_cycle",
)

HEDGE_COINS: frozenset[str] = frozenset({"BTC", "ETH"})

_EPS: float = 1e-12
_CENT: Decimal = Decimal("0.01")
_ZERO_DEC: Decimal = Decimal("0.00")
_ONE_DEC: Decimal = Decimal("1")
_STD_NORM = statistics.NormalDist(0.0, 1.0)
_CAP_GUARD: float = 1.0 - 1e-12


# ---------------------------------------------------------------------------
# 1. Fail-Closed Guards, Strict JSON & Exact Decimal Helpers
# ---------------------------------------------------------------------------
def assert_paper_shadow_only(*, live: bool = False, execution_mode: str = EXECUTION_MODE) -> None:
    """Fail-closed constitutional guard preventing any live order execution."""
    if live or execution_mode != EXECUTION_MODE:
        raise PermissionError(
            "LIVE_ORDER_CAPABLE=False: meme_listing_unlock_alpha operates strictly in "
            "PAPER_SHADOW_ONLY mode and cannot submit live orders or touch funded accounts."
        )


def _ensure_finite(val: Any, name: str) -> float:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite numeric value, got {val!r}")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"{name} must be finite, got {val!r}")
        out = float(val)
    else:
        try:
            out = float(val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be a finite numeric value, got {val!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite (no NaN/Inf), got {val!r}")
    return 0.0 if out == 0.0 else out


def _ensure_positive(val: Any, name: str) -> float:
    out = _ensure_finite(val, name)
    if out <= 0.0:
        raise ValueError(f"{name} must be > 0, got {out!r}")
    return out


def _ensure_non_negative(val: Any, name: str) -> float:
    out = _ensure_finite(val, name)
    if out < 0.0:
        raise ValueError(f"{name} must be >= 0, got {out!r}")
    return out


def _is_valid_pos(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    try:
        f = float(val)
    except (TypeError, ValueError):
        return False
    return math.isfinite(f) and f > 0.0


def _is_valid_finite(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    try:
        f = float(val)
    except (TypeError, ValueError):
        return False
    return math.isfinite(f)


def _clean_float(val: Any, ndigits: int = 6) -> float:
    f = _ensure_finite(val, "value")
    r = round(f, ndigits)
    return 0.0 if r == 0.0 else r


def _to_decimal(val: Union[Decimal, int, float, str], name: str = "value") -> Decimal:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be finite numeric, got {val!r}")
    if isinstance(val, Decimal):
        dec = val
    elif isinstance(val, int):
        dec = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name} must be finite, got {val!r}")
        dec = Decimal(repr(0.0 if val == 0.0 else val))
    elif isinstance(val, str):
        try:
            dec = Decimal(val.strip())
        except InvalidOperation as exc:
            raise ValueError(f"{name} invalid Decimal literal: {val!r}") from exc
    else:
        raise ValueError(f"{name} unsupported type: {type(val).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {val!r}")
    return _ZERO_DEC if dec == 0 else dec


def _q_cent(val: Decimal) -> Decimal:
    if not val.is_finite():
        raise ValueError(f"Non-finite Decimal value: {val!r}")
    q = val.quantize(_CENT, rounding=ROUND_HALF_UP)
    return _ZERO_DEC if q == 0 else q


def _sanitize_json(obj: Any) -> Any:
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
        return _sanitize_json(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(x) for x in obj]
    raise TypeError(f"Unsupported type for strict RFC-8259 JSON: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize strictly to RFC-8259 JSON (`allow_nan=False`, sorted keys)."""
    clean = _sanitize_json(obj)
    if indent is None:
        return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return json.dumps(clean, sort_keys=True, indent=indent, ensure_ascii=True, allow_nan=False)


def _parse_symbol_and_multiplier(raw: str) -> Tuple[str, float, bool]:
    """Deterministically parse canonical ticker and explicit contract unit multiplier.

    Explicit prefix rules (100% deterministic, zero future-data inspection):
      - Hyperliquid lowercase ``k`` prefix (`kPEPE`, `kSHIB`, `kBONK`, ...) -> `1000.0`
      - Numeric prefixes `1000000` (`1000000MOG`), `100000`, `10000`, `1000` (`1000PEPEUSDT`)
        -> exact numeric contract unit multiplier
      - Unprefixed tickers -> `1.0`
    """
    s = str(raw).strip()
    if not s:
        return "", 1.0, False
    mult = 1.0
    has_prefix = False
    if len(s) > 1 and s[0] == "k" and s[1:].isupper():
        s = s[1:]
        mult = 1_000.0
        has_prefix = True
    u = s.upper()
    for sep in ("-PERP", "_PERP", "/USDC", "/USDT", "/USD"):
        if u.endswith(sep):
            u = u[: -len(sep)]
            break
    for q_suf in ("USDT", "USDC", "BUSD"):
        if u.endswith(q_suf) and len(u) > len(q_suf):
            u = u[: -len(q_suf)]
            break
    for mult_pref, mult_val in (
        ("1000000", 1_000_000.0),
        ("100000", 100_000.0),
        ("10000", 10_000.0),
        ("1000", 1_000.0),
    ):
        if u.startswith(mult_pref) and len(u) > len(mult_pref):
            u = u[len(mult_pref) :]
            mult *= mult_val
            has_prefix = True
            break
    return u, mult, has_prefix


def contract_unit_multiplier(raw: str) -> float:
    """Return deterministic contract unit multiplier (`kPEPE`/`1000PEPE` -> 1000.0, `1000000MOG` -> 1e6)."""
    _, mult, _ = _parse_symbol_and_multiplier(raw)
    return mult


def canonical_symbol(raw: str) -> str:
    """Normalize venue symbol variants (`kPEPE`, `1000PEPEUSDT`, `DOGEUSDT`) to canonical ticker."""
    sym, _, _ = _parse_symbol_and_multiplier(raw)
    return sym


def _iso_date_close_ms(d_str: str, name: str = "date") -> int:
    """Return exact UTC close timestamp in ms (`(YYYY-MM-DD + 1 day) 00:00:00Z`) for an open-labelled daily bar."""
    if not isinstance(d_str, str) or len(d_str.strip()) < 10:
        raise ValueError(f"{name} must be an ISO YYYY-MM-DD string, got {d_str!r}")
    try:
        d_obj = date.fromisoformat(d_str.strip()[:10])
    except ValueError as exc:
        raise ValueError(f"{name} is not a valid ISO YYYY-MM-DD date: {d_str!r}") from exc
    close_dt = datetime(d_obj.year, d_obj.month, d_obj.day, tzinfo=timezone.utc) + timedelta(days=1)
    return int(close_dt.timestamp() * 1000)


def _parse_iso_date_ordinal(d_str: str, name: str = "date") -> int:
    if not isinstance(d_str, str) or len(d_str.strip()) < 10:
        raise ValueError(f"{name} must be an ISO YYYY-MM-DD string, got {d_str!r}")
    try:
        return date.fromisoformat(d_str.strip()[:10]).toordinal()
    except ValueError as exc:
        raise ValueError(f"{name} is not a valid ISO YYYY-MM-DD date: {d_str!r}") from exc


def _median_sorted(vals: Sequence[float]) -> float:
    n = len(vals)
    if n == 0:
        return 0.0
    s = sorted(vals)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


def _sample_mean_std(vals: Sequence[float]) -> Tuple[float, float]:
    n = len(vals)
    if n == 0:
        return 0.0, 0.0
    mu = math.fsum(vals) / n
    if n < 2:
        return mu, 0.0
    var = math.fsum((x - mu) ** 2 for x in vals) / (n - 1)
    return mu, math.sqrt(max(var, 0.0))


def _clamp(x: float, lo: float, hi: float) -> float:
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x


# ---------------------------------------------------------------------------
# 2. Data Contracts & Configuration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class UnlockScheduleEvent:
    """Cliff token-unlock event with strict point-in-time `announced_ts_ms` causality.

    - Genuine pre-announced schedules have ``announced_ts_ms < unlock_ts_ms`` and
      ``is_realized_ex_post = False``.
    - Ex-post realized ``cumulative_unlock`` jumps observed only on ``unlock_date``
      MUST carry ``announced_ts_ms = unlock_date_close_ms`` and
      ``is_realized_ex_post = True`` (post-observation ONLY, never visible prior
      to ``unlock_date`` and NEVER eligible for pre-unlock shorts).
    """

    coin: str
    unlock_date: str               # YYYY-MM-DD UTC date of cliff unlock
    announced_date: str            # YYYY-MM-DD UTC date schedule became publicly known
    unlock_pct_circulating: float  # % of circulating supply (e.g. 2.5 = 2.5%)
    is_insider: bool = True
    source: str = "unlock_schedule"
    announced_ts_ms: Optional[int] = None
    unlock_ts_ms: Optional[int] = None
    is_realized_ex_post: bool = False

    def resolved_announced_ts_ms(self) -> int:
        if self.announced_ts_ms is not None:
            if isinstance(self.announced_ts_ms, bool) or not isinstance(self.announced_ts_ms, int):
                raise ValueError(f"announced_ts_ms must be int, got {self.announced_ts_ms!r}")
            return int(self.announced_ts_ms)
        return _iso_date_close_ms(self.announced_date, "announced_date")

    def resolved_unlock_ts_ms(self) -> int:
        if self.unlock_ts_ms is not None:
            if isinstance(self.unlock_ts_ms, bool) or not isinstance(self.unlock_ts_ms, int):
                raise ValueError(f"unlock_ts_ms must be int, got {self.unlock_ts_ms!r}")
            return int(self.unlock_ts_ms)
        return _iso_date_close_ms(self.unlock_date, "unlock_date")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "coin": self.coin,
            "unlock_date": self.unlock_date,
            "announced_date": self.announced_date,
            "unlock_pct_circulating": _clean_float(self.unlock_pct_circulating, 4),
            "is_insider": bool(self.is_insider),
            "source": self.source,
            "announced_ts_ms": self.resolved_announced_ts_ms(),
            "unlock_ts_ms": self.resolved_unlock_ts_ms(),
            "is_realized_ex_post": bool(self.is_realized_ex_post),
        }


@dataclass(frozen=True)
class MemeEventPanel:
    """Pure-stdlib daily panel for meme velocity, cliff unlocks, and new-listing lifecycles."""

    dates: Tuple[str, ...]
    coins: Tuple[str, ...]
    closes: Mapping[str, Tuple[Optional[float], ...]]
    qvol_usd: Mapping[str, Tuple[Optional[float], ...]]
    funding_daily: Mapping[str, Tuple[Optional[float], ...]]
    unlock_events: Tuple[UnlockScheduleEvent, ...] = ()
    meme_coins: Tuple[str, ...] = ()
    highs: Optional[Mapping[str, Tuple[Optional[float], ...]]] = None
    lows: Optional[Mapping[str, Tuple[Optional[float], ...]]] = None
    listing_dates: Optional[Mapping[str, str]] = None
    venue: str = "hyperliquid"
    provenance: str = "OFFLINE_CERTIFICATION_PREVIEW"
    arrival_lag_days: int = 0
    sector_source: str = "canonical_hand_list"
    skipped_unverified_vintage_unlocks: int = 0

    def __post_init__(self) -> None:
        if self.venue not in VENUE_TAKER_BP:
            raise ValueError(f"Unsupported venue {self.venue!r}; expected one of {sorted(VENUE_TAKER_BP)}")
        if self.arrival_lag_days < 0:
            raise ValueError(f"arrival_lag_days must be >= 0, got {self.arrival_lag_days}")
        n = len(self.dates)
        prev_ord = -1
        for idx, d in enumerate(self.dates):
            cur_ord = _parse_iso_date_ordinal(d, f"dates[{idx}]")
            if cur_ord <= prev_ord:
                raise ValueError(f"dates must be strictly monotonically increasing UTC dates; failed at {idx}: {d!r}")
            prev_ord = cur_ord
        for c in self.coins:
            if c not in self.closes or len(self.closes[c]) != n:
                raise ValueError(f"closes[{c!r}] must have length {n}")
            if c not in self.qvol_usd or len(self.qvol_usd[c]) != n:
                raise ValueError(f"qvol_usd[{c!r}] must have length {n}")
            if c not in self.funding_daily or len(self.funding_daily[c]) != n:
                raise ValueError(f"funding_daily[{c!r}] must have length {n}")
            if self.highs is not None and c in self.highs and len(self.highs[c]) != n:
                raise ValueError(f"highs[{c!r}] must have length {n}")
            if self.lows is not None and c in self.lows and len(self.lows[c]) != n:
                raise ValueError(f"lows[{c!r}] must have length {n}")


@dataclass(frozen=True)
class MemeEventConfig:
    """Pre-registered risk, liquidity, execution, and sleeve parameters."""

    # Capital & execution venue
    starting_capital_usd: float = 100_000.0
    venue: str = "hyperliquid"
    taker_fee_bp: Optional[float] = None  # None -> venue default (4.5 bp HL / 5.0 bp Binance)
    slip_ref_bp: float = SLIP_REF_BP
    slip_ref_usd: float = SLIP_REF_USD
    slip_min_bp: float = SLIP_MIN_BP
    slip_max_bp: float = SLIP_MAX_BP

    # Tail-event & risk cap guards (hard upper-bounded)
    delist_haircut_frac: float = DELIST_HAIRCUT_FRAC
    adl_shock_threshold: float = ADL_SHOCK_THRESHOLD
    adl_haircut_frac: float = ADL_HAIRCUT_FRAC
    max_meme_coin_weight: float = HARD_MAX_MEME_COIN_CAP
    max_alt_coin_weight: float = HARD_MAX_MEME_COIN_CAP
    max_meme_gross: float = HARD_MAX_MEME_GROSS_CAP
    max_total_gross: float = HARD_MAX_TOTAL_GROSS_CAP
    hedge_leg_cap: float = 0.45

    # Sleeve 1: meme_basket_carry_trend_fade
    min_meme_adv_usd: float = 5_000_000.0
    min_meme_closed_bars: int = 30
    meme_adv_window: int = 7
    meme_adv_min_periods: int = 5
    meme_vol_window: int = 20
    meme_carry_window: int = 7
    meme_trend_fast: int = 10
    meme_trend_slow: int = 25
    meme_blowoff_window: int = 3
    meme_blowoff_z: float = 1.85
    meme_blowoff_vol_mult: float = 1.45
    meme_carry_weight: float = 0.40
    meme_trend_weight: float = 0.30
    meme_fade_weight: float = 0.30
    meme_sleeve_target_gross: float = 0.65
    meme_rebalance_deadband: float = 0.005

    # Sleeve 2: cliff_unlock_hedged_short
    min_unlock_pct_circulating: float = 1.0
    ref_unlock_pct_circulating: float = 4.0
    unlock_entry_days_before: int = 10
    unlock_exit_days_after: int = 3
    min_unlock_adv_usd: float = 3_000_000.0
    unlock_coin_weight: float = 0.045
    unlock_sleeve_max_gross: float = 0.55
    beta_window_days: int = 30
    beta_min_periods: int = 10
    beta_min_clip: float = 0.30
    beta_max_clip: float = 2.50

    # Sleeve 3: new_listing_post_hype_cycle
    listing_obs_min_age: int = 1
    listing_obs_max_age: int = 3
    listing_trade_min_age: int = 7
    listing_trade_max_age: int = 30
    min_listing_adv_usd: float = 3_000_000.0
    listing_coin_weight: float = 0.042
    listing_sleeve_max_gross: float = 0.45
    listing_exhaustion_stop_drawdown: float = -0.55
    listing_exhaustion_funding_daily: float = -0.0020

    # Multi-sleeve combination scales
    sleeve_scale_meme_basket: float = 1.0
    sleeve_scale_cliff_unlock: float = 1.0
    sleeve_scale_new_listing: float = 1.0

    def __post_init__(self) -> None:
        _ensure_positive(self.starting_capital_usd, "starting_capital_usd")
        if self.venue not in VENUE_TAKER_BP:
            raise ValueError(f"Unsupported venue {self.venue!r}")
        if self.max_meme_coin_weight <= 0.0 or self.max_meme_coin_weight > HARD_MAX_MEME_COIN_CAP + _EPS:
            raise ValueError(
                f"max_meme_coin_weight must be in (0, {HARD_MAX_MEME_COIN_CAP}], got {self.max_meme_coin_weight}"
            )
        if self.max_alt_coin_weight <= 0.0 or self.max_alt_coin_weight > HARD_MAX_MEME_COIN_CAP + _EPS:
            raise ValueError(
                f"max_alt_coin_weight must be in (0, {HARD_MAX_MEME_COIN_CAP}], got {self.max_alt_coin_weight}"
            )
        if self.max_meme_gross <= 0.0 or self.max_meme_gross > HARD_MAX_MEME_GROSS_CAP + _EPS:
            raise ValueError(
                f"max_meme_gross must be in (0, {HARD_MAX_MEME_GROSS_CAP}], got {self.max_meme_gross}"
            )
        if self.max_total_gross <= 0.0 or self.max_total_gross > HARD_MAX_TOTAL_GROSS_CAP + _EPS:
            raise ValueError(
                f"max_total_gross must be in (0, {HARD_MAX_TOTAL_GROSS_CAP}], got {self.max_total_gross}"
            )
        if not (0.0 <= self.delist_haircut_frac <= 1.0):
            raise ValueError(f"delist_haircut_frac must be in [0, 1], got {self.delist_haircut_frac}")
        if not (0.0 <= self.adl_haircut_frac <= 1.0):
            raise ValueError(f"adl_haircut_frac must be in [0, 1], got {self.adl_haircut_frac}")
        if self.min_unlock_pct_circulating <= 0.0:
            raise ValueError("min_unlock_pct_circulating must be > 0")
        if self.min_meme_closed_bars < 10:
            raise ValueError("min_meme_closed_bars must be >= 10")
        if self.slip_min_bp <= 0.0 or self.slip_max_bp < self.slip_min_bp:
            raise ValueError("Invalid slippage bounds")

    def resolved_taker_fee_bp(self, panel_venue: Optional[str] = None) -> float:
        if self.taker_fee_bp is not None:
            return _ensure_non_negative(self.taker_fee_bp, "taker_fee_bp")
        v = panel_venue if panel_venue in VENUE_TAKER_BP else self.venue
        return float(VENUE_TAKER_BP[v])


def inverse_liquidity_slippage_bp(
    adv_usd: Optional[float],
    *,
    slip_ref_bp: float = SLIP_REF_BP,
    slip_ref_usd: float = SLIP_REF_USD,
    slip_min_bp: float = SLIP_MIN_BP,
    slip_max_bp: float = SLIP_MAX_BP,
) -> float:
    """Compute one-way inverse-liquidity slippage (bp), fail-closed to `slip_max_bp`."""
    if not _is_valid_pos(adv_usd):
        return float(slip_max_bp)
    raw = float(slip_ref_bp) * (float(slip_ref_usd) / float(adv_usd))
    if not math.isfinite(raw):
        return float(slip_max_bp)
    return _clamp(raw, float(slip_min_bp), float(slip_max_bp))


# ---------------------------------------------------------------------------
# 3. Strictly Causal Feature & Signal Computation Across All 3 Sleeves
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _CausalSeriesCache:
    """Strictly causal precomputed per-bar state (every entry at t uses ONLY bars <= t)."""

    ordinals: Tuple[int, ...]
    adv_lagged: Dict[str, List[Optional[float]]]
    closed_bars_prior: Dict[str, List[int]]
    log_rets: Dict[str, List[Optional[float]]]
    dvol_20: Dict[str, List[Optional[float]]]
    mkt_ret: List[Optional[float]]
    btc_ret: List[Optional[float]]
    first_seen_idx: Dict[str, Optional[int]]
    explicit_list_ord: Dict[str, int]
    meme_set: frozenset[str]


def _build_causal_cache(panel: MemeEventPanel, cfg: MemeEventConfig) -> _CausalSeriesCache:
    """Compute strictly causal rolling statistics where value at index t depends ONLY on bars <= t."""
    n = len(panel.dates)
    ordinals = tuple(_parse_iso_date_ordinal(d) for d in panel.dates)
    lag = int(panel.arrival_lag_days)

    adv_lagged: Dict[str, List[Optional[float]]] = {}
    closed_bars_prior: Dict[str, List[int]] = {}
    log_rets: Dict[str, List[Optional[float]]] = {}
    dvol_20: Dict[str, List[Optional[float]]] = {}
    first_seen_idx: Dict[str, Optional[int]] = {}

    w_adv = max(1, int(cfg.meme_adv_window))
    min_adv = max(1, min(int(cfg.meme_adv_min_periods), w_adv))
    w_vol = max(5, int(cfg.meme_vol_window))

    for c in panel.coins:
        px = panel.closes[c]
        qv = panel.qvol_usd[c]
        adv_c: List[Optional[float]] = [None] * n
        age_c: List[int] = [0] * n
        lr_c: List[Optional[float]] = [None] * n
        dv_c: List[Optional[float]] = [None] * n

        valid_count = 0
        first_idx: Optional[int] = None
        for t in range(n):
            eff_t = t - lag
            # Closed bars count strictly up to eff_t (inclusive of completed bar eff_t)
            if eff_t >= 0 and _is_valid_pos(px[eff_t]):
                if first_idx is None:
                    first_idx = eff_t
                valid_count += 1
            age_c[t] = valid_count

            # Lagged 7d median dollar volume strictly BEFORE eff_t: [eff_t - w_adv .. eff_t - 1]
            if eff_t >= 1:
                lo_i = max(0, eff_t - w_adv)
                win_q = [float(qv[s]) for s in range(lo_i, eff_t) if _is_valid_pos(qv[s])]
                if len(win_q) >= min_adv:
                    adv_c[t] = _median_sorted(win_q)

            # Single-bar log return at eff_t
            if eff_t >= 1 and _is_valid_pos(px[eff_t]) and _is_valid_pos(px[eff_t - 1]):
                lr_c[t] = math.log(float(px[eff_t]) / float(px[eff_t - 1]))

            # Trailing 20d realized volatility strictly using lr_c[s] for s <= t
            lo_v = max(0, t - w_vol + 1)
            win_lr = [lr_c[s] for s in range(lo_v, t + 1) if lr_c[s] is not None]
            if len(win_lr) >= 10:
                _, sd = _sample_mean_std(win_lr)
                if sd > _EPS:
                    dv_c[t] = sd

        adv_lagged[c] = adv_c
        closed_bars_prior[c] = age_c
        log_rets[c] = lr_c
        dvol_20[c] = dv_c
        first_seen_idx[c] = first_idx

    # Causal simple returns for BTC/ETH market benchmark
    has_btc = "BTC" in panel.closes
    has_eth = "ETH" in panel.closes
    btc_ret: List[Optional[float]] = [None] * n
    mkt_ret: List[Optional[float]] = [None] * n
    for t in range(n):
        eff_t = t - lag
        rb: Optional[float] = None
        re_: Optional[float] = None
        if has_btc and eff_t >= 1 and _is_valid_pos(panel.closes["BTC"][eff_t]) and _is_valid_pos(panel.closes["BTC"][eff_t - 1]):
            rb = (float(panel.closes["BTC"][eff_t]) / float(panel.closes["BTC"][eff_t - 1])) - 1.0
        if has_eth and eff_t >= 1 and _is_valid_pos(panel.closes["ETH"][eff_t]) and _is_valid_pos(panel.closes["ETH"][eff_t - 1]):
            re_ = (float(panel.closes["ETH"][eff_t]) / float(panel.closes["ETH"][eff_t - 1])) - 1.0
        btc_ret[t] = rb
        if has_btc and has_eth:
            if rb is not None and re_ is not None:
                mkt_ret[t] = 0.5 * rb + 0.5 * re_
        elif has_btc:
            mkt_ret[t] = rb
        elif has_eth:
            mkt_ret[t] = re_

    explicit_list_ord: Dict[str, int] = {}
    if panel.listing_dates:
        for k, v in panel.listing_dates.items():
            explicit_list_ord[canonical_symbol(k)] = _parse_iso_date_ordinal(v, f"listing_dates[{k!r}]")

    meme_pool = set(panel.meme_coins) if panel.meme_coins else set(CANONICAL_MEME_COINS)
    meme_set = frozenset(c for c in panel.coins if c in meme_pool and c not in HEDGE_COINS)

    return _CausalSeriesCache(
        ordinals=ordinals,
        adv_lagged=adv_lagged,
        closed_bars_prior=closed_bars_prior,
        log_rets=log_rets,
        dvol_20=dvol_20,
        mkt_ret=mkt_ret,
        btc_ret=btc_ret,
        first_seen_idx=first_seen_idx,
        explicit_list_ord=explicit_list_ord,
        meme_set=meme_set,
    )


def _causal_simple_ret(px: Tuple[Optional[float], ...], idx: int) -> Optional[float]:
    if idx < 1 or not _is_valid_pos(px[idx]) or not _is_valid_pos(px[idx - 1]):
        return None
    return (float(px[idx]) / float(px[idx - 1])) - 1.0


def _causal_beta_against_series(
    coin_px: Tuple[Optional[float], ...],
    bench_ret: Sequence[Optional[float]],
    t: int,
    lag: int,
    window: int,
    min_periods: int,
    beta_min: float,
    beta_max: float,
) -> float:
    """Strictly causal rolling OLS beta of coin simple returns against benchmark using ONLY bars <= t."""
    xs: List[float] = []
    ys: List[float] = []
    lo = max(1, t - window + 1)
    for s in range(lo, t + 1):
        br = bench_ret[s]
        if br is None:
            continue
        cr = _causal_simple_ret(coin_px, s - lag)
        if cr is None:
            continue
        xs.append(br)
        ys.append(cr)
    m = len(xs)
    if m < min_periods:
        return 1.0
    mx = math.fsum(xs) / m
    my = math.fsum(ys) / m
    var_x = math.fsum((x - mx) ** 2 for x in xs)
    if var_x <= 1e-12:
        return 1.0
    cov_xy = math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys))
    beta = cov_xy / var_x
    if not math.isfinite(beta):
        return 1.0
    return _clamp(beta, beta_min, beta_max)


def _causal_btc_eth_bench_betas(
    panel: MemeEventPanel,
    cache: _CausalSeriesCache,
    t: int,
    cfg: MemeEventConfig,
) -> Tuple[float, float]:
    """Compute exact coherent (beta_BTC, beta_ETH) against 0.5*(r_BTC + r_ETH) so their mean == 1.0."""
    has_btc = "BTC" in panel.closes
    has_eth = "ETH" in panel.closes
    if not (has_btc and has_eth):
        return (1.0, 1.0)
    lag = int(panel.arrival_lag_days)
    lo = max(1, t - cfg.beta_window_days + 1)
    r_b_list: List[float] = []
    r_e_list: List[float] = []
    r_m_list: List[float] = []
    for s in range(lo, t + 1):
        rm = cache.mkt_ret[s]
        if rm is None:
            continue
        rb = _causal_simple_ret(panel.closes["BTC"], s - lag)
        re_ = _causal_simple_ret(panel.closes["ETH"], s - lag)
        if rb is None or re_ is None:
            continue
        r_b_list.append(rb)
        r_e_list.append(re_)
        r_m_list.append(rm)
    m = len(r_m_list)
    if m < cfg.beta_min_periods:
        return (1.0, 1.0)
    mm = math.fsum(r_m_list) / m
    var_m = math.fsum((x - mm) ** 2 for x in r_m_list)
    if var_m <= 1e-12:
        return (1.0, 1.0)
    mb = math.fsum(r_b_list) / m
    me = math.fsum(r_e_list) / m
    cov_b = math.fsum((x - mb) * (y - mm) for x, y in zip(r_b_list, r_m_list))
    cov_e = math.fsum((x - me) * (y - mm) for x, y in zip(r_e_list, r_m_list))
    # Exact algebraic identity: 0.5*(cov_b/var_m) + 0.5*(cov_e/var_m) == 1.0
    return (cov_b / var_m, cov_e / var_m)


def _generate_sleeve1_meme_basket_weights(
    panel: MemeEventPanel,
    cache: _CausalSeriesCache,
    cfg: MemeEventConfig,
) -> List[Dict[str, float]]:
    """Sleeve 1: Causal carry + volatility-targeted trend + blowoff-top overextension fade."""
    n = len(panel.dates)
    lag = int(panel.arrival_lag_days)
    meme_coins = sorted(cache.meme_set)
    out: List[Dict[str, float]] = [{} for _ in range(n)]
    if not meme_coins:
        return out

    prev_w: Dict[str, float] = {}
    for t in range(n):
        eff_t = t - lag
        if eff_t < 0:
            continue

        # 1. Causal eligibility gate: valid close at eff_t, >=30 closed bars, lagged 7d median vol >= $5M
        elig: List[str] = []
        for c in meme_coins:
            if not _is_valid_pos(panel.closes[c][eff_t]):
                continue
            if cache.closed_bars_prior[c][t] < cfg.min_meme_closed_bars:
                continue
            adv_val = cache.adv_lagged[c][t]
            if adv_val is None or adv_val < cfg.min_meme_adv_usd:
                continue
            dv = cache.dvol_20[c][t]
            if dv is None or dv <= _EPS:
                continue
            elig.append(c)

        if not elig:
            prev_w = {}
            continue

        # 2. Sub-signal A: Causal 7-day funding carry (short crowded positive funding, long negative)
        raw_carry: Dict[str, float] = {}
        w_f = max(1, int(cfg.meme_carry_window))
        min_f = max(1, min(5, w_f))
        for c in elig:
            f_seq = panel.funding_daily[c]
            lo_f = max(0, eff_t - w_f + 1)
            f_vals = [float(f_seq[s]) for s in range(lo_f, eff_t + 1) if _is_valid_finite(f_seq[s])]
            if len(f_vals) >= min_f:
                raw_carry[c] = -math.fsum(f_vals)

        carry_sig: Dict[str, float] = {}
        if len(raw_carry) >= 4:
            mu_c, sd_c = _sample_mean_std(list(raw_carry.values()))
            if sd_c > 1e-9:
                for c, v in raw_carry.items():
                    carry_sig[c] = _clamp((v - mu_c) / sd_c, -2.0, 2.0)
            else:
                for c in raw_carry:
                    carry_sig[c] = 0.0
        else:
            for c, v in raw_carry.items():
                carry_sig[c] = _clamp(v / 0.0025, -1.5, 1.5)

        # 3. Sub-signal B (vol-targeted trend) & Sub-signal C (blowoff-top overextension fade)
        raw_u: Dict[str, float] = {}
        for c in elig:
            px = panel.closes[c]
            qv = panel.qvol_usd[c]
            dv = max(float(cache.dvol_20[c][t] or 0.03), 0.02)
            p_now = float(px[eff_t])

            # Multi-horizon vol-scaled trend
            trend_terms: List[float] = []
            for h_win in (cfg.meme_trend_fast, cfg.meme_trend_slow):
                if eff_t >= h_win and _is_valid_pos(px[eff_t - h_win]):
                    lr_h = math.log(p_now / float(px[eff_t - h_win]))
                    trend_terms.append(lr_h / (dv * math.sqrt(float(h_win))))
            trend_s = math.tanh(0.55 * (math.fsum(trend_terms) / len(trend_terms))) if trend_terms else 0.0

            # Blowoff-top overextension fade (3-day parabolic move + elevated volume velocity + crowded funding)
            fade_s = 0.0
            bw = max(2, int(cfg.meme_blowoff_window))
            if eff_t >= bw and _is_valid_pos(px[eff_t - bw]):
                z_short = math.log(p_now / float(px[eff_t - bw])) / (dv * math.sqrt(float(bw)))
                adv_val = float(cache.adv_lagged[c][t] or cfg.min_meme_adv_usd)
                cur_qvol = float(qv[eff_t]) if _is_valid_pos(qv[eff_t]) else adv_val
                vol_vel = cur_qvol / max(adv_val, 1.0)
                f_now = float(panel.funding_daily[c][eff_t]) if _is_valid_finite(panel.funding_daily[c][eff_t]) else 0.0

                if z_short >= cfg.meme_blowoff_z and vol_vel >= cfg.meme_blowoff_vol_mult:
                    crowd_boost = 1.35 if f_now > 0.0001 else 1.0
                    fade_s = -_clamp((z_short - (cfg.meme_blowoff_z - 0.35)) * crowd_boost, 0.0, 2.2)
                elif z_short <= -(cfg.meme_blowoff_z + 0.5) and vol_vel >= cfg.meme_blowoff_vol_mult and f_now < -0.0002:
                    # Conservative panic-washout rebound (smaller than blowoff short to limit falling-knife risk)
                    fade_s = _clamp(0.45 * (abs(z_short) - cfg.meme_blowoff_z), 0.0, 0.9)

            c_s = carry_sig.get(c, 0.0)
            # When parabolic blowoff fade fires strongly, suppress chasing long trend
            eff_trend = trend_s * (0.20 if fade_s < -0.5 and trend_s > 0.0 else 1.0)
            combined_sig = (
                cfg.meme_carry_weight * c_s
                + cfg.meme_trend_weight * eff_trend
                + cfg.meme_fade_weight * fade_s
            )
            if abs(combined_sig) > 0.08:
                raw_u[c] = combined_sig / dv

        if not raw_u:
            prev_w = {}
            continue

        # Normalize to target gross, then clip strictly per meme coin (<= 5%) and gross (<= 1.25x)
        gross_raw = math.fsum(abs(v) for v in raw_u.values())
        if gross_raw <= _EPS:
            prev_w = {}
            continue

        scale = cfg.meme_sleeve_target_gross / gross_raw
        target_w: Dict[str, float] = {}
        for c, u in raw_u.items():
            w_c = _clamp(u * scale, -cfg.max_meme_coin_weight, cfg.max_meme_coin_weight)
            # Turnover-reducing deadband for unchanged eligible coins
            old_c = prev_w.get(c, 0.0)
            if abs(w_c - old_c) < cfg.meme_rebalance_deadband and abs(old_c) <= cfg.max_meme_coin_weight:
                w_c = old_c
            if abs(w_c) > 1e-6:
                target_w[c] = w_c

        # Enforce hard meme gross cap
        g_now = math.fsum(abs(v) for v in target_w.values())
        if g_now > cfg.max_meme_gross:
            g_scale = (cfg.max_meme_gross / g_now) * _CAP_GUARD
            target_w = {c: v * g_scale for c, v in target_w.items()}

        out[t] = target_w
        prev_w = target_w

    return out


def _generate_sleeve2_cliff_unlock_weights(
    panel: MemeEventPanel,
    cache: _CausalSeriesCache,
    cfg: MemeEventConfig,
) -> Tuple[List[Dict[str, float]], List[float], int]:
    """Sleeve 2: Causal T-10d..T+3d cliff unlock short overlay, 1:1 beta-hedged vs BTC/ETH (beta=0)."""
    n = len(panel.dates)
    lag = int(panel.arrival_lag_days)
    out: List[Dict[str, float]] = [{} for _ in range(n)]
    bar_betas: List[float] = [0.0] * n
    active_events_triggered = 0

    coin_set = set(panel.coins)
    has_btc = "BTC" in coin_set
    has_eth = "ETH" in coin_set
    if not (has_btc or has_eth) or not panel.unlock_events:
        return out, bar_betas, 0

    # Pre-parse and validate schedule entries without peeking across dates
    parsed_events: List[Tuple[str, int, int, int, int, float, bool, bool]] = []
    for ev in panel.unlock_events:
        c = canonical_symbol(ev.coin)
        if c not in coin_set or c in HEDGE_COINS:
            continue
        if not _is_valid_pos(ev.unlock_pct_circulating):
            continue
        if float(ev.unlock_pct_circulating) < cfg.min_unlock_pct_circulating:
            continue
        u_ord = _parse_iso_date_ordinal(ev.unlock_date, "unlock_date")
        a_ord = _parse_iso_date_ordinal(ev.announced_date, "announced_date")
        unl_ts_ms = ev.resolved_unlock_ts_ms()
        ann_ts_ms = ev.resolved_announced_ts_ms()
        # Reject impossible pre-announced schedules where announced > unlock (fail-closed).
        # Ex-post realized events (`is_realized_ex_post=True`) may be observed at or after unlock.
        if (not bool(ev.is_realized_ex_post)) and (a_ord > u_ord or ann_ts_ms > unl_ts_ms):
            continue
        parsed_events.append(
            (
                c,
                u_ord,
                a_ord,
                unl_ts_ms,
                ann_ts_ms,
                float(ev.unlock_pct_circulating),
                bool(ev.is_insider),
                bool(ev.is_realized_ex_post),
            )
        )

    if not parsed_events:
        return out, bar_betas, 0

    events_seen_keys: set[Tuple[str, int]] = set()
    for t in range(n):
        eff_t = t - lag
        if eff_t < 0:
            continue
        t_ord = cache.ordinals[eff_t]
        decision_ts_ms = _iso_date_close_ms(panel.dates[eff_t], "decision_date")

        btc_ok = has_btc and _is_valid_pos(panel.closes["BTC"][eff_t])
        eth_ok = has_eth and _is_valid_pos(panel.closes["ETH"][eff_t])
        if not (btc_ok or eth_ok):
            continue

        alt_w: Dict[str, float] = {}
        alt_beta: Dict[str, float] = {}

        for c, u_ord, a_ord, unl_ts_ms, ann_ts_ms, pct_circ, is_ins, is_realized in parsed_events:
            # STRICT CAUSAL POINT-IN-TIME VISIBILITY GATE: ignore unannounced / post-decision unlocks!
            if ann_ts_ms > decision_ts_ms or a_ord > t_ord:
                continue
            delta_d = t_ord - u_ord
            if not (-cfg.unlock_entry_days_before <= delta_d <= cfg.unlock_exit_days_after):
                continue
            # Pre-unlock shorts (delta_d < 0) may ONLY trigger for genuine pre-announced schedules
            # where announced_ts_ms < unlock_ts_ms AND announced_ts_ms <= decision_ts_ms (never ex-post jumps!).
            if delta_d < 0 and (is_realized or not (ann_ts_ms < unl_ts_ms and ann_ts_ms <= decision_ts_ms)):
                continue
            if not _is_valid_pos(panel.closes[c][eff_t]):
                continue
            adv_val = cache.adv_lagged[c][t]
            if adv_val is None or adv_val < cfg.min_unlock_adv_usd:
                continue

            conv = _clamp(pct_circ / max(cfg.ref_unlock_pct_circulating, 0.5), 0.35, 1.0)
            if is_ins:
                conv = min(1.0, conv * 1.15)
            # Smooth exit taper on T+3d
            phase_mult = 0.60 if delta_d == cfg.unlock_exit_days_after else 1.0
            coin_cap = cfg.max_meme_coin_weight if c in cache.meme_set else cfg.max_alt_coin_weight
            raw_short = -min(coin_cap, cfg.unlock_coin_weight * conv * phase_mult)
            alt_w[c] = _clamp(alt_w.get(c, 0.0) + raw_short, -coin_cap, 0.0)
            events_seen_keys.add((c, u_ord))

        if not alt_w:
            continue

        # Compute causal betas against BTC/ETH market benchmark
        bench_series = cache.mkt_ret if (btc_ok and eth_ok) else (cache.btc_ret if btc_ok else cache.mkt_ret)
        total_alt_beta = 0.0
        for c, wc in alt_w.items():
            b_c = _causal_beta_against_series(
                panel.closes[c],
                bench_series,
                t,
                lag,
                cfg.beta_window_days,
                cfg.beta_min_periods,
                cfg.beta_min_clip,
                cfg.beta_max_clip,
            )
            alt_beta[c] = b_c
            total_alt_beta += wc * b_c

        # Exact 1:1 market-beta hedge against equal-weight BTC/ETH (or single available hedge)
        w_bar: Dict[str, float] = dict(alt_w)
        if btc_ok and eth_ok:
            b_btc, b_eth = _causal_btc_eth_bench_betas(panel, cache, t, cfg)
            denom = b_btc + b_eth  # equals 2.0 identically
            h_each = -total_alt_beta / denom if abs(denom) > _EPS else -0.5 * total_alt_beta
            w_bar["BTC"] = h_each
            w_bar["ETH"] = h_each
            hedge_max_abs = abs(h_each)
        elif btc_ok:
            b_btc, b_eth = 1.0, 0.0
            w_bar["BTC"] = -total_alt_beta
            hedge_max_abs = abs(w_bar["BTC"])
        else:
            b_btc, b_eth = 0.0, 1.0
            w_bar["ETH"] = -total_alt_beta
            hedge_max_abs = abs(w_bar["ETH"])

        # Uniform rescaling preserves EXACT market beta == 0 while enforcing hedge & gross caps
        scale = 1.0
        if hedge_max_abs > cfg.hedge_leg_cap:
            scale = min(scale, (cfg.hedge_leg_cap / hedge_max_abs) * _CAP_GUARD)
        gross = math.fsum(abs(v) for v in w_bar.values())
        if gross * scale > cfg.unlock_sleeve_max_gross:
            scale = min(scale, (cfg.unlock_sleeve_max_gross / gross) * _CAP_GUARD)
        if scale < 1.0:
            w_bar = {c: v * scale for c, v in w_bar.items()}

        # Verify exact causal market beta on this bar
        net_b = 0.0
        for c, wc in w_bar.items():
            if c == "BTC":
                net_b += wc * b_btc
            elif c == "ETH":
                net_b += wc * b_eth
            else:
                net_b += wc * alt_beta[c]
        bar_betas[t] = net_b
        out[t] = w_bar

    active_events_triggered = len(events_seen_keys)
    return out, bar_betas, active_events_triggered


def _generate_sleeve3_new_listing_weights(
    panel: MemeEventPanel,
    cache: _CausalSeriesCache,
    cfg: MemeEventConfig,
) -> Tuple[List[Dict[str, float]], Dict[str, Any]]:
    """Sleeve 3: Causal age 1..3d liquidity/velocity filter -> age 7..30d post-hype fade vs BTC."""
    n = len(panel.dates)
    lag = int(panel.arrival_lag_days)
    out: List[Dict[str, float]] = [{} for _ in range(n)]
    has_btc = "BTC" in panel.closes
    if not has_btc:
        return out, {"qualified_listings": 0, "rejected_illiquid_traps": 0}

    # Track causal per-coin listing qualification strictly online as bars arrive
    first_bar_seen: Dict[str, int] = {}
    listing_base_px: Dict[str, float] = {}
    obs_vols: Dict[str, List[float]] = {}
    obs_max_px: Dict[str, float] = {}
    obs_fund_sum: Dict[str, float] = {}
    qualified_flag: Dict[str, bool] = {}
    rejected_trap: set[str] = set()
    qualified_set: set[str] = set()

    first_panel_ord = cache.ordinals[0] if n > 0 else 0

    for t in range(n):
        eff_t = t - lag
        if eff_t < 0:
            continue
        t_ord = cache.ordinals[eff_t]

        # Online causal observation of newly listed coins (excluding BTC/ETH hedges)
        for c in panel.coins:
            if c in HEDGE_COINS:
                continue
            p_now = panel.closes[c][eff_t]
            if not _is_valid_pos(p_now):
                continue
            pf = float(p_now)

            if c not in first_bar_seen:
                # Determine if this is genuinely a new listing vs a pre-existing mature coin
                if c in cache.explicit_list_ord:
                    # Explicit listing date known causally
                    if cache.explicit_list_ord[c] < first_panel_ord - cfg.listing_trade_max_age:
                        # Already past lifecycle window before panel starts -> ignore
                        first_bar_seen[c] = -9999
                        continue
                    first_bar_seen[c] = eff_t
                elif eff_t == 0:
                    # Priced on day 0 with no explicit listing date -> pre-existing mature coin
                    first_bar_seen[c] = -9999
                    continue
                else:
                    # First appeared strictly after panel start -> genuine new listing!
                    first_bar_seen[c] = eff_t
                listing_base_px[c] = pf
                obs_vols[c] = []
                obs_max_px[c] = pf
                obs_fund_sum[c] = 0.0

            list_i = first_bar_seen[c]
            if list_i < 0:
                continue

            age_days = (t_ord - cache.explicit_list_ord[c]) if c in cache.explicit_list_ord else (eff_t - list_i)
            # Phase A: age 1..3d strictly causal liquidity & hype velocity filter
            if cfg.listing_obs_min_age <= age_days <= cfg.listing_obs_max_age:
                qv = panel.qvol_usd[c][eff_t]
                if _is_valid_pos(qv):
                    obs_vols[c].append(float(qv))
                hi_seq = panel.highs[c] if (panel.highs is not None and c in panel.highs) else panel.closes[c]
                hi_v = float(hi_seq[eff_t]) if _is_valid_pos(hi_seq[eff_t]) else pf
                if hi_v > obs_max_px[c]:
                    obs_max_px[c] = hi_v
                f_v = panel.funding_daily[c][eff_t]
                if _is_valid_finite(f_v):
                    obs_fund_sum[c] += float(f_v)

            if age_days == cfg.listing_obs_max_age and c not in qualified_flag:
                med_obs_vol = _median_sorted(obs_vols[c]) if obs_vols[c] else 0.0
                if med_obs_vol >= cfg.min_listing_adv_usd:
                    qualified_flag[c] = True
                    qualified_set.add(c)
                else:
                    qualified_flag[c] = False
                    rejected_trap.add(c)

        # Phase B: age 7..30d post-listing supply-overhang fade vs BTC hedge
        if not _is_valid_pos(panel.closes["BTC"][eff_t]):
            continue

        alt_w: Dict[str, float] = {}
        alt_btc_beta: Dict[str, float] = {}

        for c, is_qual in qualified_flag.items():
            if not is_qual:
                continue
            list_i = first_bar_seen[c]
            if list_i < 0 or not _is_valid_pos(panel.closes[c][eff_t]):
                continue
            age_days = (t_ord - cache.explicit_list_ord[c]) if c in cache.explicit_list_ord else (eff_t - list_i)
            if not (cfg.listing_trade_min_age <= age_days <= cfg.listing_trade_max_age):
                continue

            # Ongoing liquidity guard: avoid post-hype ghost books (< $3M)
            adv_val = cache.adv_lagged[c][t]
            if adv_val is None or adv_val < cfg.min_listing_adv_usd:
                continue

            p_now = float(panel.closes[c][eff_t])
            base_px = max(listing_base_px[c], 1e-12)
            cum_ret = (p_now / base_px) - 1.0
            f_now = float(panel.funding_daily[c][eff_t]) if _is_valid_finite(panel.funding_daily[c][eff_t]) else 0.0

            # Squeeze/exhaustion stop: if already collapsed > 55% AND deeply negative funding, step aside
            if cum_ret <= cfg.listing_exhaustion_stop_drawdown and f_now <= cfg.listing_exhaustion_funding_daily:
                continue

            # Hype velocity conviction from causal age 1..3d spike + launch funding euphoria
            hype_spike = max(0.0, (obs_max_px[c] / base_px) - 1.0)
            vel_conv = _clamp(0.55 + 1.10 * hype_spike + (0.15 if obs_fund_sum[c] > 0.0 else 0.0), 0.50, 1.0)
            # Gentle lifecycle decay after day 24
            age_decay = 1.0 if age_days <= 24 else max(0.35, 1.0 - 0.10 * (age_days - 24))
            coin_cap = cfg.max_meme_coin_weight if c in cache.meme_set else cfg.max_alt_coin_weight
            w_c = -min(coin_cap, cfg.listing_coin_weight * vel_conv * age_decay)
            alt_w[c] = w_c

            # Causal BTC beta (or 1.0 prior during early listing days < 10)
            alt_btc_beta[c] = _causal_beta_against_series(
                panel.closes[c],
                cache.btc_ret,
                t,
                lag,
                cfg.beta_window_days,
                cfg.beta_min_periods,
                cfg.beta_min_clip,
                cfg.beta_max_clip,
            )

        if not alt_w:
            continue

        w_bar = dict(alt_w)
        btc_hedge = -math.fsum(wc * alt_btc_beta[c] for c, wc in alt_w.items())
        w_bar["BTC"] = btc_hedge

        # Uniform rescaling preserves exact BTC beta neutrality under caps
        scale = 1.0
        if abs(btc_hedge) > cfg.hedge_leg_cap:
            scale = min(scale, (cfg.hedge_leg_cap / abs(btc_hedge)) * _CAP_GUARD)
        gross = math.fsum(abs(v) for v in w_bar.values())
        if gross * scale > cfg.listing_sleeve_max_gross:
            scale = min(scale, (cfg.listing_sleeve_max_gross / gross) * _CAP_GUARD)
        if scale < 1.0:
            w_bar = {c: v * scale for c, v in w_bar.items()}

        out[t] = w_bar

    return out, {
        "qualified_listings": len(qualified_set),
        "rejected_illiquid_traps": len(rejected_trap),
        "qualified_symbols": sorted(qualified_set),
        "rejected_trap_symbols": sorted(rejected_trap),
    }


def _combine_sleeve_weights(
    sleeve_weights: Mapping[str, Sequence[Dict[str, float]]],
    meme_set: frozenset[str],
    cfg: MemeEventConfig,
) -> List[Dict[str, float]]:
    """Combine all 3 sleeves with internal netting and strict coin/meme-gross/total-gross caps."""
    scales = {
        "meme_basket_carry_trend_fade": cfg.sleeve_scale_meme_basket,
        "cliff_unlock_hedged_short": cfg.sleeve_scale_cliff_unlock,
        "new_listing_post_hype_cycle": cfg.sleeve_scale_new_listing,
    }
    n = len(next(iter(sleeve_weights.values()))) if sleeve_weights else 0
    combined: List[Dict[str, float]] = [{} for _ in range(n)]

    for t in range(n):
        w_bar: Dict[str, float] = {}
        for s_name, s_seq in sleeve_weights.items():
            sc = scales.get(s_name, 1.0)
            if abs(sc) <= _EPS:
                continue
            for c, wc in s_seq[t].items():
                w_bar[c] = w_bar.get(c, 0.0) + sc * wc

        # 1. Hard single-coin caps (meme & alt <= 5%; BTC/ETH hedge <= hedge_leg_cap)
        clipped: Dict[str, float] = {}
        for c, wc in w_bar.items():
            if abs(wc) <= 1e-9:
                continue
            if c in HEDGE_COINS:
                cap = cfg.hedge_leg_cap
            elif c in meme_set:
                cap = cfg.max_meme_coin_weight
            else:
                cap = cfg.max_alt_coin_weight
            clipped[c] = _clamp(wc, -cap, cap)

        # 2. Hard meme-sleeve gross cap (<= 1.25x)
        meme_gross = math.fsum(abs(v) for c, v in clipped.items() if c in meme_set)
        if meme_gross > cfg.max_meme_gross:
            m_scale = (cfg.max_meme_gross / meme_gross) * _CAP_GUARD
            for c in list(clipped.keys()):
                if c in meme_set:
                    clipped[c] *= m_scale

        # 3. Hard total portfolio gross cap (<= 2.0x)
        tot_gross = math.fsum(abs(v) for v in clipped.values())
        if tot_gross > cfg.max_total_gross:
            t_scale = (cfg.max_total_gross / tot_gross) * _CAP_GUARD
            clipped = {c: v * t_scale for c, v in clipped.items()}

        combined[t] = {c: v for c, v in sorted(clipped.items()) if abs(v) > 1e-9}

    return combined


# ---------------------------------------------------------------------------
# 4. Exact Decimal Execution Engine & Quantitative Forensics
# ---------------------------------------------------------------------------
def _execute_weight_trajectory_decimal(
    panel: MemeEventPanel,
    cache: _CausalSeriesCache,
    weights: Sequence[Dict[str, float]],
    cfg: MemeEventConfig,
    *,
    cost_mult: float = 1.0,
    signal_lag: int = 0,
) -> Dict[str, Any]:
    """Simulate a causal daily weight trajectory with exact Decimal (`ROUND_HALF_UP`) NAV accounting."""
    _ensure_non_negative(cost_mult, "cost_mult")
    if isinstance(signal_lag, bool) or not isinstance(signal_lag, int) or signal_lag < 0:
        raise ValueError(f"signal_lag must be a non-negative int, got {signal_lag!r}")

    n = len(panel.dates)
    taker_bp = cfg.resolved_taker_fee_bp(panel.venue)
    nav0 = _q_cent(_to_decimal(cfg.starting_capital_usd, "starting_capital_usd"))
    nav = nav0

    tot_price_pnl = _ZERO_DEC
    tot_funding_pnl = _ZERO_DEC
    tot_fee_cost = _ZERO_DEC
    tot_slip_cost = _ZERO_DEC
    tot_delist_haircut = _ZERO_DEC
    tot_adl_haircut = _ZERO_DEC

    daily_net_returns: List[float] = []
    daily_gross_returns: List[float] = []
    nav_curve_usd: List[float] = []
    nav_curve_usd_str: List[str] = []
    held_history: List[Dict[str, float]] = []

    held: Dict[str, float] = {}
    total_trades = 0
    total_turnover = 0.0
    delist_events_hit = 0
    adl_events_hit = 0
    missing_funding_bars = 0
    slip_turn_num = 0.0
    slip_turn_den = 0.0
    adv_turn_num = 0.0
    min_slip_obs: Optional[float] = None
    max_slip_obs: Optional[float] = None
    max_meme_coin_w = 0.0
    max_meme_gross = 0.0
    max_total_gross = 0.0
    insolvent = False

    for t in range(n):
        nav_prev = nav
        day_price_pnl = _ZERO_DEC
        day_funding_pnl = _ZERO_DEC
        day_fee = _ZERO_DEC
        day_slip = _ZERO_DEC
        day_delist = _ZERO_DEC
        day_adl = _ZERO_DEC

        effective_prev: Dict[str, float] = dict(held)
        held_history.append(dict(held))

        # 1. Realize price return, funding, delisting haircut, and ADL haircut on positions held into bar t
        if not insolvent and nav_prev > _ZERO_DEC and held:
            for c, h_w in held.items():
                if abs(h_w) <= 1e-12:
                    continue
                px_seq = panel.closes[c]
                p_cur = px_seq[t]
                p_prev = px_seq[t - 1] if t >= 1 else None

                if not _is_valid_pos(p_cur):
                    # Abrupt mid-position delisting -> explicit -15% exit haircut, forced flat!
                    haircut_usd = _q_cent(_to_decimal(abs(h_w)) * _to_decimal(cfg.delist_haircut_frac) * nav_prev)
                    day_delist += haircut_usd
                    delist_events_hit += 1
                    effective_prev[c] = 0.0
                    continue

                if _is_valid_pos(p_prev):
                    raw_r = (float(p_cur) / float(p_prev)) - 1.0
                    raw_r = max(-1.0, raw_r)
                    leg_ret = h_w * raw_r
                    day_price_pnl += _q_cent(_to_decimal(leg_ret) * nav_prev)

                    # Conservative ADL clipping guard on extreme winning cascade legs
                    if cfg.adl_haircut_frac > 0.0 and abs(raw_r) >= cfg.adl_shock_threshold and leg_ret > 0.0:
                        excess = abs(h_w) * (abs(raw_r) - cfg.adl_shock_threshold)
                        day_adl += _q_cent(_to_decimal(excess) * _to_decimal(cfg.adl_haircut_frac) * nav_prev)
                        adl_events_hit += 1

                # Funding settlement: positive funding = longs pay shorts (-w * f).
                # Missing funding prints stay explicitly unknown (None -> counted in missing_funding_bars).
                f_cur = panel.funding_daily[c][t]
                if _is_valid_finite(f_cur):
                    day_funding_pnl += _q_cent(-_to_decimal(h_w) * _to_decimal(float(f_cur)) * nav_prev)
                else:
                    missing_funding_bars += 1

        # 2. Target weights executed at bar t close (delayed by signal_lag if requested)
        src_idx = t - signal_lag
        raw_target = weights[src_idx] if (not insolvent and src_idx >= 0) else {}
        next_held: Dict[str, float] = {}
        for c, tw in raw_target.items():
            if abs(tw) <= 1e-9:
                continue
            if not _is_valid_pos(panel.closes[c][t]):
                # Cannot hold/open an unpriced/delisted coin
                continue
            next_held[c] = float(tw)

        # Track realized cap compliance on executed weights
        bar_meme_gross = 0.0
        bar_tot_gross = 0.0
        for c, nw in next_held.items():
            aw = abs(nw)
            bar_tot_gross += aw
            if c in cache.meme_set:
                bar_meme_gross += aw
                if aw > max_meme_coin_w:
                    max_meme_coin_w = aw
        if bar_meme_gross > max_meme_gross:
            max_meme_gross = bar_meme_gross
        if bar_tot_gross > max_total_gross:
            max_total_gross = bar_tot_gross

        # 3. Compute exact turnover & inverse-liquidity slippage + taker fee at bar t close
        if not insolvent and nav_prev > _ZERO_DEC:
            traded_coins = sorted(set(effective_prev.keys()) | set(next_held.keys()))
            for c in traded_coins:
                dw = abs(next_held.get(c, 0.0) - effective_prev.get(c, 0.0))
                if dw <= 1e-9:
                    continue
                total_trades += 1
                total_turnover += dw
                adv_val = cache.adv_lagged[c][t]
                s_bp = inverse_liquidity_slippage_bp(
                    adv_val,
                    slip_ref_bp=cfg.slip_ref_bp,
                    slip_ref_usd=cfg.slip_ref_usd,
                    slip_min_bp=cfg.slip_min_bp,
                    slip_max_bp=cfg.slip_max_bp,
                )
                slip_turn_num += dw * s_bp
                slip_turn_den += dw
                if _is_valid_pos(adv_val):
                    adv_turn_num += dw * min(float(adv_val), 250_000_000.0)
                if min_slip_obs is None or s_bp < min_slip_obs:
                    min_slip_obs = s_bp
                if max_slip_obs is None or s_bp > max_slip_obs:
                    max_slip_obs = s_bp

                fee_frac = (taker_bp * cost_mult) / BP_DIVISOR
                slip_frac = (s_bp * cost_mult) / BP_DIVISOR
                day_fee += _q_cent(_to_decimal(dw) * _to_decimal(fee_frac) * nav_prev)
                day_slip += _q_cent(_to_decimal(dw) * _to_decimal(slip_frac) * nav_prev)

        # 4. Exact Decimal NAV update & insolvency guard
        day_gross_pnl = day_price_pnl + day_funding_pnl
        day_net_pnl = day_gross_pnl - day_fee - day_slip - day_delist - day_adl
        if nav_prev + day_net_pnl <= _ZERO_DEC:
            # Clamp loss to remaining equity while preserving exact accounting identity
            shortfall = -(nav_prev + day_net_pnl)
            day_price_pnl += shortfall
            day_gross_pnl = day_price_pnl + day_funding_pnl
            day_net_pnl = -nav_prev
            nav = _ZERO_DEC
            insolvent = True
            next_held = {}
        else:
            nav = nav_prev + day_net_pnl

        tot_price_pnl += day_price_pnl
        tot_funding_pnl += day_funding_pnl
        tot_fee_cost += day_fee
        tot_slip_cost += day_slip
        tot_delist_haircut += day_delist
        tot_adl_haircut += day_adl

        net_r = float(day_net_pnl / nav_prev) if nav_prev > _ZERO_DEC else 0.0
        gross_r = float(day_gross_pnl / nav_prev) if nav_prev > _ZERO_DEC else 0.0
        daily_net_returns.append(0.0 if net_r == 0.0 else net_r)
        daily_gross_returns.append(0.0 if gross_r == 0.0 else gross_r)
        nav_curve_usd.append(float(nav))
        nav_curve_usd_str.append(f"{nav:.2f}")
        held = next_held

    # Exact conservation identity residual (must be Decimal("0.00"))
    net_pnl_total = nav - nav0
    reconstructed_pnl = (
        tot_price_pnl
        + tot_funding_pnl
        - tot_fee_cost
        - tot_slip_cost
        - tot_delist_haircut
        - tot_adl_haircut
    )
    conservation_residual = net_pnl_total - reconstructed_pnl

    tw_slip_bp = (slip_turn_num / slip_turn_den) if slip_turn_den > _EPS else 0.0
    tw_adv_usd = (adv_turn_num / slip_turn_den) if slip_turn_den > _EPS else 25_000_000.0
    annual_turnover = (total_turnover / max(n, 1)) * DAYS_PER_YEAR

    return {
        "starting_capital_usd": float(nav0),
        "starting_capital_usd_str": f"{nav0:.2f}",
        "final_nav_usd": float(nav),
        "final_nav_usd_str": f"{nav:.2f}",
        "net_pnl_usd": float(net_pnl_total),
        "net_pnl_usd_str": f"{net_pnl_total:.2f}",
        "price_pnl_usd": float(tot_price_pnl),
        "price_pnl_usd_str": f"{tot_price_pnl:.2f}",
        "funding_pnl_usd": float(tot_funding_pnl),
        "funding_pnl_usd_str": f"{tot_funding_pnl:.2f}",
        "fee_cost_usd": float(tot_fee_cost),
        "fee_cost_usd_str": f"{tot_fee_cost:.2f}",
        "slippage_cost_usd": float(tot_slip_cost),
        "slippage_cost_usd_str": f"{tot_slip_cost:.2f}",
        "delist_haircut_usd": float(tot_delist_haircut),
        "delist_haircut_usd_str": f"{tot_delist_haircut:.2f}",
        "adl_haircut_usd": float(tot_adl_haircut),
        "adl_haircut_usd_str": f"{tot_adl_haircut:.2f}",
        "conservation_residual_usd": float(conservation_residual),
        "conservation_residual_usd_str": f"{conservation_residual:.2f}",
        "daily_net_returns": daily_net_returns,
        "daily_gross_returns": daily_gross_returns,
        "nav_curve_usd": nav_curve_usd,
        "nav_curve_usd_str": nav_curve_usd_str,
        "held_weights": held_history,
        "total_trades": int(total_trades),
        "total_turnover": _clean_float(total_turnover, 6),
        "annual_turnover": _clean_float(annual_turnover, 4),
        "missing_funding_bars": int(missing_funding_bars),
        "funding_complete": bool(missing_funding_bars == 0),
        "slippage_diagnostics": {
            "venue": panel.venue,
            "taker_fee_bp": _clean_float(taker_bp, 2),
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "cost_mult": _clean_float(cost_mult, 2),
            "slip_ref_bp": _clean_float(cfg.slip_ref_bp, 2),
            "slip_ref_usd": _clean_float(cfg.slip_ref_usd, 2),
            "slip_min_bp": _clean_float(cfg.slip_min_bp, 2),
            "slip_max_bp": _clean_float(cfg.slip_max_bp, 2),
            "turnover_weighted_slippage_bp": _clean_float(tw_slip_bp, 4),
            "turnover_weighted_adv_usd": _clean_float(tw_adv_usd, 2),
            "min_realized_slip_bp": _clean_float(min_slip_obs if min_slip_obs is not None else 0.0, 4),
            "max_realized_slip_bp": _clean_float(max_slip_obs if max_slip_obs is not None else 0.0, 4),
            "mean_oneway_total_cost_bp": _clean_float((taker_bp + tw_slip_bp) * cost_mult, 4),
            "delist_haircut_frac": _clean_float(cfg.delist_haircut_frac, 4),
            "delist_events_hit": int(delist_events_hit),
            "delist_haircut_usd": float(tot_delist_haircut),
            "adl_shock_threshold": _clean_float(cfg.adl_shock_threshold, 4),
            "adl_haircut_frac": _clean_float(cfg.adl_haircut_frac, 4),
            "adl_events_hit": int(adl_events_hit),
            "adl_haircut_usd": float(tot_adl_haircut),
            "missing_funding_bars": int(missing_funding_bars),
            "funding_complete": bool(missing_funding_bars == 0),
            "max_observed_meme_coin_weight": _clean_float(max_meme_coin_w, 6),
            "max_observed_meme_gross": _clean_float(max_meme_gross, 6),
            "max_observed_total_gross": _clean_float(max_total_gross, 6),
        },
    }


# ---------------------------------------------------------------------------
# 5. Institutional Return Metrics, DSR, Meucci ENB, CSCV PBO, Almgren-Chriss
# ---------------------------------------------------------------------------
def _historical_var_cvar(sorted_losses: Sequence[float], alpha: float) -> Tuple[float, float]:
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


def _fisher_moments(returns: Sequence[float], mean_r: float, std_r: float) -> Tuple[float, float]:
    n = len(returns)
    if std_r <= _EPS:
        return 0.0, 0.0
    zs = [(r - mean_r) / std_r for r in returns]
    skew = 0.0
    if n >= 3:
        skew = (n / ((n - 1.0) * (n - 2.0))) * math.fsum(z * z * z for z in zs)
    kurt = 0.0
    if n >= 4:
        m4 = math.fsum((z * z) * (z * z) for z in zs)
        t1 = (n * (n + 1.0)) / ((n - 1.0) * (n - 2.0) * (n - 3.0)) * m4
        t2 = (3.0 * (n - 1.0) * (n - 1.0)) / ((n - 2.0) * (n - 3.0))
        kurt = t1 - t2
    return skew, kurt


def compute_psr_dsr(
    returns: Sequence[float],
    *,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, float]:
    """Bailey & Lopez de Prado (2012, 2014) PSR and DSR at firm trial count N=320, sd=0.91."""
    clean = [_ensure_finite(x, "return") for x in returns]
    n = len(clean)
    if n_trials <= 1 or firm_sr_sd <= 0.0:
        sr0_period = 0.0
    else:
        p1 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / n_trials))
        p2 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / (n_trials * math.e)))
        z1 = _STD_NORM.inv_cdf(p1)
        z2 = _STD_NORM.inv_cdf(p2)
        sr0_period = math.sqrt((firm_sr_sd * firm_sr_sd) / periods_per_year) * (
            (1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2
        )
    sr0_ann = sr0_period * math.sqrt(periods_per_year)
    if n < 10:
        return {
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
            "n_trials": int(n_trials),
            "firm_sr_sd": _clean_float(firm_sr_sd, 4),
        }
    mu, sd = _sample_mean_std(clean)
    if sd <= _EPS:
        return {
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
            "n_trials": int(n_trials),
            "firm_sr_sd": _clean_float(firm_sr_sd, 4),
        }
    sr_p = mu / sd
    skew, ex_kurt = _fisher_moments(clean, mu, sd)
    p_kurt = ex_kurt + 3.0
    denom_sq = max(1.0 - skew * sr_p + ((p_kurt - 1.0) / 4.0) * (sr_p * sr_p), 1e-12)
    scale = math.sqrt(n - 1.0) / math.sqrt(denom_sq)
    psr = _STD_NORM.cdf(sr_p * scale)
    dsr = _STD_NORM.cdf((sr_p - sr0_period) * scale)
    return {
        "psr": _clean_float(psr, 6),
        "dsr": _clean_float(dsr, 6),
        "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
        "n_trials": int(n_trials),
        "firm_sr_sd": _clean_float(firm_sr_sd, 4),
    }


def compute_return_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: float = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Compute institutional return, drawdown, VaR/CVaR, and PSR/DSR metrics."""
    clean = [_ensure_finite(x, "return") for x in returns]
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
            "omega": 1.0,
            "profit_factor": 0.0,
            "win_rate": 0.0,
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

    mu, sd = _sample_mean_std(clean)
    ann_ret = mu * periods_per_year
    ann_vol = sd * math.sqrt(periods_per_year)
    sr = (mu / sd) * math.sqrt(periods_per_year) if sd > _EPS else 0.0

    down_sq = math.fsum(r * r for r in clean if r < 0.0)
    down_dev = math.sqrt(down_sq / n)
    if down_dev > _EPS:
        sortino = (mu / down_dev) * math.sqrt(periods_per_year)
    elif mu > _EPS:
        sortino = MAX_FINITE_RATIO
    else:
        sortino = 0.0

    eq = 1.0
    pk = 1.0
    max_dd = 0.0
    cur_dur = 0
    max_dur = 0
    dd_sq_sum = 0.0
    for r in clean:
        eq = max(0.0, eq * (1.0 + r))
        if eq > pk:
            pk = eq
        dd = _clamp((pk - eq) / pk if pk > _EPS else 1.0, 0.0, 1.0)
        if dd > max_dd:
            max_dd = dd
        if eq < pk - _EPS:
            cur_dur += 1
            if cur_dur > max_dur:
                max_dur = cur_dur
        else:
            cur_dur = 0
        dd_sq_sum += (dd * 100.0) ** 2

    cum_ret = eq - 1.0
    years = n / float(periods_per_year)
    if eq <= 0.0:
        cagr = -1.0
    else:
        cagr = math.exp(math.log(eq) / max(years, 1e-6)) - 1.0
        if not math.isfinite(cagr):
            cagr = -1.0 if eq < 1.0 else MAX_FINITE_RATIO
    ulcer = math.sqrt(dd_sq_sum / n)
    calmar = _clamp(cagr / max_dd, -MAX_FINITE_RATIO, MAX_FINITE_RATIO) if max_dd > 1e-9 else (MAX_FINITE_RATIO if cagr > _EPS else 0.0)

    gains = math.fsum(r for r in clean if r > 0.0)
    losses = math.fsum(-r for r in clean if r < 0.0)
    if losses > _EPS:
        omega = min(MAX_FINITE_RATIO, gains / losses)
        pf = min(MAX_FINITE_RATIO, gains / losses)
    elif gains > _EPS:
        omega = MAX_FINITE_RATIO
        pf = MAX_FINITE_RATIO
    else:
        omega = 1.0
        pf = 0.0

    active = [r for r in clean if abs(r) > 1e-12]
    win_rate = (sum(1 for r in active if r > 0.0) / len(active)) if active else 0.0

    sorted_losses = sorted(-r for r in clean)
    var95, cvar95 = _historical_var_cvar(sorted_losses, 0.95)
    var99, cvar99 = _historical_var_cvar(sorted_losses, 0.99)
    var99 = max(var99, var95)
    cvar99 = max(cvar99, cvar95, var99)

    skew, ex_kurt = _fisher_moments(clean, mu, sd)
    dsr_info = compute_psr_dsr(clean, n_trials=n_trials, firm_sr_sd=firm_sr_sd, periods_per_year=periods_per_year)

    return {
        "n_bars": int(n),
        "cumulative_return": _clean_float(cum_ret, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "annualized_volatility": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sr, 4),
        "sortino": _clean_float(sortino, 4),
        "calmar": _clean_float(calmar, 4),
        "omega": _clean_float(omega, 4),
        "profit_factor": _clean_float(pf, 4),
        "win_rate": _clean_float(win_rate, 4),
        "max_drawdown": _clean_float(max_dd, 6),
        "max_drawdown_duration_bars": int(max_dur),
        "ulcer_index": _clean_float(ulcer, 4),
        "var_95": _clean_float(var95, 6),
        "cvar_95": _clean_float(cvar95, 6),
        "var_99": _clean_float(var99, 6),
        "cvar_99": _clean_float(cvar99, 6),
        "skewness": _clean_float(skew, 4),
        "excess_kurtosis": _clean_float(ex_kurt, 4),
        "psr": dsr_info["psr"],
        "dsr": dsr_info["dsr"],
        "expected_max_sharpe_ann": dsr_info["expected_max_sharpe_ann"],
    }


def _jacobi_eigen_symmetric(matrix: Sequence[Sequence[float]], max_sweeps: int = 80) -> List[float]:
    """Deterministic cyclic Jacobi eigendecomposition returning eigenvalues of a real symmetric matrix."""
    k = len(matrix)
    a = [[float(matrix[i][j]) for j in range(k)] for i in range(k)]
    for i in range(k):
        for j in range(i + 1, k):
            avg = 0.5 * (a[i][j] + a[j][i])
            a[i][j] = avg
            a[j][i] = avg
    if k <= 1:
        return [a[0][0]] if k == 1 else []

    for _ in range(max_sweeps):
        max_off = 0.0
        for p in range(k - 1):
            for q in range(p + 1, k):
                v = abs(a[p][q])
                if v > max_off:
                    max_off = v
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


def compute_meucci_enb(sleeve_returns: Mapping[str, Sequence[float]]) -> Dict[str, Any]:
    """Compute Meucci Effective Number of Bets (ENB) and pairwise sleeve correlations."""
    names = sorted(sleeve_returns.keys())
    k = len(names)
    if k == 0:
        return {"effective_num_bets": 1.0, "max_offdiag_corr": 0.0, "pairwise_correlations": {}}
    seqs = [[_ensure_finite(x, f"{nm}[t]") for x in sleeve_returns[nm]] for nm in names]
    t_len = len(seqs[0])
    if t_len < 2 or k == 1:
        return {"effective_num_bets": 1.0, "max_offdiag_corr": 0.0, "pairwise_correlations": {}}

    means = [math.fsum(s) / t_len for s in seqs]
    cov = [[0.0] * k for _ in range(k)]
    stds = [0.0] * k
    for i in range(k):
        for j in range(i, k):
            c_ij = math.fsum((seqs[i][t] - means[i]) * (seqs[j][t] - means[j]) for t in range(t_len)) / (t_len - 1)
            cov[i][j] = c_ij
            cov[j][i] = c_ij
        stds[i] = math.sqrt(max(cov[i][i], 0.0))

    # Build correlation matrix (for scale-invariant risk-budgeted orthogonality) and covariance ENB
    corr = [[1.0 if i == j else 0.0 for j in range(k)] for i in range(k)]
    pair_corrs: Dict[str, float] = {}
    max_off = 0.0
    for i in range(k):
        for j in range(i + 1, k):
            denom = stds[i] * stds[j]
            rho = _clamp(cov[i][j] / denom, -1.0, 1.0) if denom > _EPS else 0.0
            corr[i][j] = rho
            corr[j][i] = rho
            pair_corrs[f"{names[i]}__{names[j]}"] = _clean_float(rho, 4)
            if abs(rho) > max_off:
                max_off = abs(rho)

    # Meucci ENB on equal-risk-weighted covariance (active sleeves with std > 0)
    active_idx = [i for i in range(k) if stds[i] > _EPS]
    if len(active_idx) <= 1:
        enb = 1.0
    else:
        m = len(active_idx)
        sub_corr = [[corr[active_idx[i]][active_idx[j]] for j in range(m)] for i in range(m)]
        eigs = [max(lam, 0.0) for lam in _jacobi_eigen_symmetric(sub_corr)]
        tot = math.fsum(eigs)
        if tot <= _EPS:
            enb = 1.0
        else:
            ent = -math.fsum((lam / tot) * math.log(lam / tot) for lam in eigs if lam / tot > _EPS)
            enb = _clamp(math.exp(ent), 1.0, float(m))

    return {
        "effective_num_bets": _clean_float(enb, 4),
        "active_sleeves": len(active_idx),
        "max_offdiag_corr": _clean_float(max_off, 4),
        "pairwise_correlations": pair_corrs,
    }


def compute_cscv_pbo(
    config_returns: Sequence[Sequence[float]],
    *,
    n_splits: int = 8,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, Any]:
    """Combinatorially Symmetric Cross-Validation Probability of Backtest Overfitting (PBO)."""
    if len(config_returns) < 2:
        return {"pbo": 0.0, "n_configs": len(config_returns), "n_splits": n_splits, "n_combinations": 0}
    if n_splits < 4 or n_splits % 2 != 0:
        raise ValueError(f"n_splits must be an even integer >= 4, got {n_splits}")
    t_len = len(config_returns[0])
    block = t_len // n_splits
    if block < 5:
        return {"pbo": 0.5, "n_configs": len(config_returns), "n_splits": n_splits, "n_combinations": 0}

    # Precompute per-block (sum, sum_sq, count) per config for O(1) split Sharpe evaluation
    n_cfg = len(config_returns)
    blk_stats: List[List[Tuple[float, float, int]]] = []
    for seq in config_returns:
        row: List[Tuple[float, float, int]] = []
        for b in range(n_splits):
            s0 = b * block
            s1 = (b + 1) * block if b < n_splits - 1 else t_len
            sl = seq[s0:s1]
            row.append((math.fsum(sl), math.fsum(x * x for x in sl), len(sl)))
        blk_stats.append(row)

    def _sr_from_blocks(c_idx: int, blocks: Iterable[int]) -> float:
        s1 = 0.0
        s2 = 0.0
        cnt = 0
        row = blk_stats[c_idx]
        for b in blocks:
            b1, b2, bc = row[b]
            s1 += b1
            s2 += b2
            cnt += bc
        if cnt < 2:
            return 0.0
        mu = s1 / cnt
        var = max((s2 - cnt * mu * mu) / (cnt - 1), 0.0)
        sd = math.sqrt(var)
        return (mu / sd) * math.sqrt(periods_per_year) if sd > _EPS else 0.0

    all_blocks = set(range(n_splits))
    half = n_splits // 2
    overfit_count = 0
    logits: List[float] = []
    total_combos = 0

    for is_blocks in itertools.combinations(range(n_splits), half):
        oos_blocks = tuple(sorted(all_blocks - set(is_blocks)))
        is_srs = [_sr_from_blocks(c, is_blocks) for c in range(n_cfg)]
        oos_srs = [_sr_from_blocks(c, oos_blocks) for c in range(n_cfg)]
        best_is_c = max(range(n_cfg), key=lambda c: is_srs[c])
        best_oos = oos_srs[best_is_c]
        # Relative OOS rank omega_bar in (0, 1)
        below = sum(1 for x in oos_srs if x < best_oos)
        ties = sum(1 for x in oos_srs if x == best_oos)
        rank = (below + 0.5 * ties) / float(n_cfg)
        rank_c = _clamp(rank, 1e-4, 1.0 - 1e-4)
        logit = math.log(rank_c / (1.0 - rank_c))
        logits.append(logit)
        if logit <= 0.0:
            overfit_count += 1
        total_combos += 1

    pbo = overfit_count / float(total_combos) if total_combos > 0 else 0.5
    return {
        "pbo": _clean_float(pbo, 4),
        "median_logit": _clean_float(_median_sorted(logits), 4) if logits else 0.0,
        "n_configs": int(n_cfg),
        "n_splits": int(n_splits),
        "n_combinations": int(total_combos),
    }


def run_meme_purged_walk_forward_oos(
    grid_returns: Sequence[Tuple[str, Sequence[float]]],
    *,
    n_folds: int = 5,
    min_train_frac: float = 0.30,
    purge_bars: int = 5,
    embargo_bars: int = 5,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, Any]:
    """Expanding-window Purged Walk-Forward OOS with enforced purge & embargo isolation.

    Invariants enforced on every fold ``k``:
      1. ``purge_bars`` immediately prior to ``test_start`` never enter training.
      2. ``embargo_bars`` immediately following every prior fold's ``test_end`` push the
         next fold's scoring start cleanly to ``>= prev_test_end + embargo_bars`` AND are
         strictly excluded from BOTH training and scoring of every subsequent fold.
    """
    if not grid_returns:
        raise ValueError("grid_returns must be non-empty")
    if isinstance(n_folds, bool) or not isinstance(n_folds, int) or n_folds < 1:
        raise ValueError(f"n_folds must be an int >= 1, got {n_folds!r}")
    if isinstance(purge_bars, bool) or not isinstance(purge_bars, int) or purge_bars < 0:
        raise ValueError(f"purge_bars must be a non-negative int, got {purge_bars!r}")
    if isinstance(embargo_bars, bool) or not isinstance(embargo_bars, int) or embargo_bars < 0:
        raise ValueError(f"embargo_bars must be a non-negative int, got {embargo_bars!r}")

    t_len = len(grid_returns[0][1])
    first_test = max(30, int(t_len * min_train_frac))
    rem = t_len - first_test
    total_embargo = (n_folds - 1) * embargo_bars
    usable_test = rem - total_embargo
    if usable_test < n_folds * 5 or (first_test - purge_bars) < 10:
        raise ValueError("Not enough bars for purged walk-forward OOS with requested purge/embargo")

    folds_out: List[Dict[str, Any]] = []
    combined_oos: List[float] = []
    embargoed_indices: set[int] = set()
    excluded_embargo_ranges: List[List[int]] = []

    for f_idx in range(n_folds):
        off_start = (f_idx * usable_test) // n_folds
        off_end = ((f_idx + 1) * usable_test) // n_folds
        test_start = first_test + off_start + f_idx * embargo_bars
        test_end = first_test + off_end + f_idx * embargo_bars
        raw_train_end = test_start - purge_bars
        train_indices = [i for i in range(0, raw_train_end) if i not in embargoed_indices]
        if len(train_indices) < 10:
            raise ValueError(f"Fold {f_idx + 1} has insufficient non-embargoed training bars ({len(train_indices)})")

        train_start_eff = int(train_indices[0])
        train_end_eff = int(train_indices[-1] + 1)
        embargo_end = min(t_len, test_end + embargo_bars)

        best_idx = 0
        best_sr = -1e9
        best_label = grid_returns[0][0]
        for c_idx, (label, seq) in enumerate(grid_returns):
            train_slice = [seq[i] for i in train_indices]
            st = compute_return_metrics(train_slice, periods_per_year=periods_per_year)
            if st["sharpe"] > best_sr:
                best_sr = st["sharpe"]
                best_idx = c_idx
                best_label = label

        oos_slice = list(grid_returns[best_idx][1][test_start:test_end])
        combined_oos.extend(oos_slice)
        oos_st = compute_return_metrics(oos_slice, periods_per_year=periods_per_year)
        folds_out.append(
            {
                "fold": int(f_idx + 1),
                "train_range": [train_start_eff, train_end_eff],
                "train_bar_count": int(len(train_indices)),
                "excluded_embargo_ranges": [list(r) for r in excluded_embargo_ranges],
                "purge_bars": int(purge_bars),
                "embargo_bars": int(embargo_bars),
                "embargo_range": [int(test_end), int(embargo_end)],
                "embargo_until": int(embargo_end),
                "test_range": [int(test_start), int(test_end)],
                "selected_config": best_label,
                "is_sharpe": _clean_float(best_sr, 4),
                "oos_sharpe": oos_st["sharpe"],
                "oos_return": oos_st["cumulative_return"],
                "oos_max_drawdown": oos_st["max_drawdown"],
            }
        )
        if embargo_end > test_end:
            embargoed_indices.update(range(test_end, embargo_end))
            excluded_embargo_ranges.append([int(test_end), int(embargo_end)])

    agg = compute_return_metrics(combined_oos, periods_per_year=periods_per_year)
    return {
        "n_folds": len(folds_out),
        "purge_bars": int(purge_bars),
        "embargo_bars": int(embargo_bars),
        "positive_oos_folds": sum(1 for f in folds_out if f["oos_sharpe"] > 0.0),
        "aggregate_oos_sharpe": agg["sharpe"],
        "aggregate_oos_return": agg["cumulative_return"],
        "aggregate_oos_max_drawdown": agg["max_drawdown"],
        "aggregate_oos_dsr": agg["dsr"],
        "folds": folds_out,
    }


def compute_meme_aum_capacity_decay(
    gross_returns: Sequence[float],
    *,
    annual_turnover: float,
    base_fee_bp: float,
    base_slippage_bp: float,
    effective_adv_usd: float,
    asset_daily_vol: float = 0.075,
    periods_per_year: float = DAYS_PER_YEAR,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    target_sharpe: float = 1.0,
) -> Dict[str, Any]:
    """Almgren-Chriss square-root temporary (Y=0.50) + permanent (Y=0.20) AUM capacity decay."""
    mu_g, sd_g = _sample_mean_std([_ensure_finite(x, "gross_ret") for x in gross_returns])
    gross_ann = mu_g * periods_per_year
    ann_vol = sd_g * math.sqrt(periods_per_year)
    daily_turn = max(annual_turnover, 0.0) / max(periods_per_year, 1.0)
    adv = _ensure_positive(effective_adv_usd, "effective_adv_usd")
    y_total = DEFAULT_IMPACT_Y_TEMP + DEFAULT_IMPACT_Y_PERM

    fixed_drag_ann = annual_turnover * ((base_fee_bp + base_slippage_bp) / BP_DIVISOR)
    mu_zero_impact = gross_ann - fixed_drag_ann
    sr_zero_impact = (mu_zero_impact / ann_vol) if ann_vol > _EPS else 0.0

    tiers: List[Dict[str, Any]] = []
    for aum in sorted(float(x) for x in aum_tiers_usd):
        q_daily = aum * daily_turn
        pov = q_daily / adv
        sqrt_pov = math.sqrt(max(pov, 0.0))
        temp_bp = BP_DIVISOR * DEFAULT_IMPACT_Y_TEMP * asset_daily_vol * sqrt_pov
        perm_bp = BP_DIVISOR * DEFAULT_IMPACT_Y_PERM * asset_daily_vol * sqrt_pov
        total_oneway_bp = base_fee_bp + base_slippage_bp + temp_bp + perm_bp
        ann_drag = annual_turnover * (total_oneway_bp / BP_DIVISOR)
        ann_net = gross_ann - ann_drag
        net_sr = (ann_net / ann_vol) if ann_vol > _EPS else 0.0
        tiers.append(
            {
                "aum_usd": _clean_float(aum, 2),
                "daily_notional_usd": _clean_float(q_daily, 2),
                "participation_rate": _clean_float(pov, 8),
                "temp_impact_bp": _clean_float(temp_bp, 4),
                "perm_impact_bp": _clean_float(perm_bp, 4),
                "total_oneway_cost_bp": _clean_float(total_oneway_bp, 4),
                "annual_cost_drag": _clean_float(ann_drag, 6),
                "annual_net_return": _clean_float(ann_net, 6),
                "net_sharpe": _clean_float(net_sr, 4),
                "above_target_sharpe": bool(net_sr >= target_sharpe),
            }
        )

    def _solve_aum(sr_floor: float) -> float:
        if ann_vol <= _EPS or sr_zero_impact <= sr_floor:
            return 0.0
        impact_coeff = annual_turnover * y_total * asset_daily_vol
        if impact_coeff <= _EPS or daily_turn <= _EPS:
            return MAX_CAPACITY_AUM_USD
        ratio = ((sr_zero_impact - sr_floor) * ann_vol) / impact_coeff
        star = (adv / daily_turn) * (ratio * ratio)
        return min(MAX_CAPACITY_AUM_USD, max(0.0, star)) if math.isfinite(star) else MAX_CAPACITY_AUM_USD

    return {
        "effective_adv_usd": _clean_float(adv, 2),
        "asset_daily_vol": _clean_float(asset_daily_vol, 4),
        "annual_turnover": _clean_float(annual_turnover, 4),
        "zero_impact_sharpe": _clean_float(sr_zero_impact, 4),
        "breakeven_aum_usd": _clean_float(_solve_aum(target_sharpe), 2),
        "zero_alpha_aum_usd": _clean_float(_solve_aum(0.0), 2),
        "target_sharpe": _clean_float(target_sharpe, 2),
        "tiers": tiers,
    }


# ---------------------------------------------------------------------------
# 6. Primary Simulation Entry Point
# ---------------------------------------------------------------------------
def _compute_prefix_sha256_16(
    weights: Sequence[Dict[str, float]],
    daily_net_returns: Sequence[float],
    nav_curve_usd_str: Sequence[str],
    upto_inclusive: Optional[int] = None,
) -> str:
    end = len(daily_net_returns) if upto_inclusive is None else min(len(daily_net_returns), upto_inclusive + 1)
    canonical_w = [
        {c: _clean_float(v, 10) for c, v in sorted(weights[i].items())}
        for i in range(end)
    ]
    canonical_r = [_clean_float(daily_net_returns[i], 10) for i in range(end)]
    canonical_nav = list(nav_curve_usd_str[:end])
    blob = dumps_strict_json({"w": canonical_w, "r": canonical_r, "nav": canonical_nav}).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def _portfolio_btc_beta(
    daily_returns: Sequence[float],
    btc_returns: Sequence[Optional[float]],
) -> float:
    xs: List[float] = []
    ys: List[float] = []
    for r_p, r_b in zip(daily_returns, btc_returns):
        if r_b is None:
            continue
        xs.append(r_b)
        ys.append(r_p)
    if len(xs) < 10:
        return 0.0
    mx = math.fsum(xs) / len(xs)
    my = math.fsum(ys) / len(ys)
    vx = math.fsum((x - mx) ** 2 for x in xs)
    if vx <= 1e-12:
        return 0.0
    return math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys)) / vx


def simulate_meme_event_engine(
    panel: MemeEventPanel,
    config: Optional[MemeEventConfig] = None,
    *,
    cost_mult: float = 1.0,
    signal_lag: int = 0,
    live: bool = False,
    _precomputed: Optional[Tuple[_CausalSeriesCache, Dict[str, List[Dict[str, float]]], List[float], int, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run the full 3-sleeve causal Meme Velocity, Listing Lifecycle & Cliff Unlock Engine."""
    assert_paper_shadow_only(live=live)
    cfg = config or MemeEventConfig(venue=panel.venue)

    if _precomputed is None:
        cache = _build_causal_cache(panel, cfg)
        w_s1 = _generate_sleeve1_meme_basket_weights(panel, cache, cfg)
        w_s2, s2_betas, s2_events_count = _generate_sleeve2_cliff_unlock_weights(panel, cache, cfg)
        w_s3, s3_diag = _generate_sleeve3_new_listing_weights(panel, cache, cfg)
        sleeve_w = {
            "meme_basket_carry_trend_fade": w_s1,
            "cliff_unlock_hedged_short": w_s2,
            "new_listing_post_hype_cycle": w_s3,
        }
    else:
        cache, sleeve_w, s2_betas, s2_events_count, s3_diag = _precomputed

    combined_w = _combine_sleeve_weights(sleeve_w, cache.meme_set, cfg)
    exec_res = _execute_weight_trajectory_decimal(
        panel,
        cache,
        combined_w,
        cfg,
        cost_mult=cost_mult,
        signal_lag=signal_lag,
    )

    net_metrics = compute_return_metrics(exec_res["daily_net_returns"])
    gross_metrics = compute_return_metrics(exec_res["daily_gross_returns"])

    # Standalone per-sleeve attribution & Meucci ENB orthogonality
    sleeve_attribution: Dict[str, Any] = {}
    sleeve_ret_map: Dict[str, List[float]] = {}
    for s_name in SLEEVE_NAMES:
        s_exec = _execute_weight_trajectory_decimal(
            panel,
            cache,
            sleeve_w[s_name],
            cfg,
            cost_mult=cost_mult,
            signal_lag=signal_lag,
        )
        s_ret = s_exec["daily_net_returns"]
        sleeve_ret_map[s_name] = s_ret
        s_met = compute_return_metrics(s_ret)
        active_days = sum(1 for w in sleeve_w[s_name] if w)
        avg_gross = (
            math.fsum(math.fsum(abs(v) for v in w.values()) for w in sleeve_w[s_name]) / max(len(panel.dates), 1)
        )
        attr_row: Dict[str, Any] = {
            "sharpe": s_met["sharpe"],
            "cumulative_return": s_met["cumulative_return"],
            "max_drawdown": s_met["max_drawdown"],
            "net_pnl_usd": s_exec["net_pnl_usd"],
            "net_pnl_usd_str": s_exec["net_pnl_usd_str"],
            "active_days": int(active_days),
            "avg_gross": _clean_float(avg_gross, 4),
            "total_trades": s_exec["total_trades"],
            "delist_events_hit": s_exec["slippage_diagnostics"]["delist_events_hit"],
            "btc_realized_beta": _clean_float(_portfolio_btc_beta(s_ret, cache.btc_ret), 4),
        }
        if s_name == "cliff_unlock_hedged_short":
            attr_row["max_abs_causal_market_beta"] = _clean_float(
                max((abs(b) for b in s2_betas), default=0.0), 10
            )
            attr_row["unlock_events_traded"] = int(s2_events_count)
        elif s_name == "new_listing_post_hype_cycle":
            attr_row["listing_diagnostics"] = s3_diag
        sleeve_attribution[s_name] = attr_row

    orth = compute_meucci_enb(sleeve_ret_map)
    orth["portfolio_btc_beta"] = _clean_float(_portfolio_btc_beta(exec_res["daily_net_returns"], cache.btc_ret), 4)

    prefix_hash = _compute_prefix_sha256_16(
        combined_w,
        exec_res["daily_net_returns"],
        exec_res["nav_curve_usd_str"],
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "venue": panel.venue,
        "provenance": panel.provenance,
        "sector_source": panel.sector_source,
        "n_bars": len(panel.dates),
        "n_coins": len(panel.coins),
        "n_meme_coins": len(cache.meme_set),
        "meme_coins": sorted(cache.meme_set),
        "daily_dates": list(panel.dates),
        "daily_net_returns": [_clean_float(x, 10) for x in exec_res["daily_net_returns"]],
        "daily_gross_returns": [_clean_float(x, 10) for x in exec_res["daily_gross_returns"]],
        "nav_curve_usd": exec_res["nav_curve_usd"],
        "nav_curve_usd_str": exec_res["nav_curve_usd_str"],
        "starting_capital_usd": exec_res["starting_capital_usd"],
        "starting_capital_usd_str": exec_res["starting_capital_usd_str"],
        "final_nav_usd": exec_res["final_nav_usd"],
        "final_nav_usd_str": exec_res["final_nav_usd_str"],
        "net_pnl_usd": exec_res["net_pnl_usd"],
        "net_pnl_usd_str": exec_res["net_pnl_usd_str"],
        "accounting": {
            "rounding": "ROUND_HALF_UP",
            "starting_capital_usd_str": exec_res["starting_capital_usd_str"],
            "final_nav_usd_str": exec_res["final_nav_usd_str"],
            "net_pnl_usd_str": exec_res["net_pnl_usd_str"],
            "price_pnl_usd_str": exec_res["price_pnl_usd_str"],
            "funding_pnl_usd_str": exec_res["funding_pnl_usd_str"],
            "fee_cost_usd_str": exec_res["fee_cost_usd_str"],
            "slippage_cost_usd_str": exec_res["slippage_cost_usd_str"],
            "delist_haircut_usd_str": exec_res["delist_haircut_usd_str"],
            "adl_haircut_usd_str": exec_res["adl_haircut_usd_str"],
            "conservation_residual_usd": exec_res["conservation_residual_usd"],
            "conservation_residual_usd_str": exec_res["conservation_residual_usd_str"],
        },
        "net_metrics": net_metrics,
        "gross_metrics": gross_metrics,
        "total_trades": exec_res["total_trades"],
        "total_turnover": exec_res["total_turnover"],
        "annual_turnover": exec_res["annual_turnover"],
        "missing_funding_bars": exec_res["missing_funding_bars"],
        "funding_complete": exec_res["funding_complete"],
        "slippage_diagnostics": exec_res["slippage_diagnostics"],
        "sleeve_attribution": sleeve_attribution,
        "orthogonality": orth,
        "weights": combined_w,
        "sleeve_weights": sleeve_w,
        "prefix_sha256_16": prefix_hash,
    }


# ---------------------------------------------------------------------------
# 7. Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control
# ---------------------------------------------------------------------------
def _randomize_weight_spells(
    weights: Sequence[Dict[str, float]],
    coins: Sequence[str],
    rng: random.Random,
) -> List[Dict[str, float]]:
    """Preserve exact active coins, spell durations, and magnitudes while randomizing each spell's sign."""
    n = len(weights)
    out: List[Dict[str, float]] = [{} for _ in range(n)]
    for c in coins:
        i = 0
        while i < n:
            w_i = weights[i].get(c, 0.0)
            if abs(w_i) <= 1e-12:
                i += 1
                continue
            orig_sign = 1.0 if w_i > 0.0 else -1.0
            k = i
            while k + 1 < n:
                w_nxt = weights[k + 1].get(c, 0.0)
                if abs(w_nxt) <= 1e-12 or (1.0 if w_nxt > 0.0 else -1.0) != orig_sign:
                    break
                k += 1
            flip = rng.choice((-1.0, 1.0))
            for s in range(i, k + 1):
                out[s][c] = flip * abs(weights[s][c])
            i = k + 1
    return out


def verify_meme_lookahead_invariance(
    panel: MemeEventPanel,
    config: Optional[MemeEventConfig] = None,
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261123,
    n_null_trials: int = 12,
    live: bool = False,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix_sha256_16 invariance under future mutation/permutation + sign-randomized null."""
    assert_paper_shadow_only(live=live)
    cfg = config or MemeEventConfig(venue=panel.venue)
    n = len(panel.dates)
    cut = (n // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (35 <= cut < n - 10):
        raise ValueError(f"cutoff_idx must lie in [35, {n - 11}], got {cut}")

    base_sim = simulate_meme_event_engine(panel, cfg, live=False)
    base_prefix_hash = _compute_prefix_sha256_16(
        base_sim["weights"],
        base_sim["daily_net_returns"],
        base_sim["nav_curve_usd_str"],
        upto_inclusive=cut,
    )

    # Arbitrarily mutate AND row-permute all bars strictly > cut across every coin
    rng = random.Random(seed)
    tail_indices = list(range(cut + 1, n))
    rng.shuffle(tail_indices)

    mut_closes: Dict[str, Tuple[Optional[float], ...]] = {}
    mut_highs: Dict[str, Tuple[Optional[float], ...]] = {}
    mut_lows: Dict[str, Tuple[Optional[float], ...]] = {}
    mut_qvol: Dict[str, Tuple[Optional[float], ...]] = {}
    mut_fund: Dict[str, Tuple[Optional[float], ...]] = {}

    for c in panel.coins:
        cl_pre = list(panel.closes[c][: cut + 1])
        qv_pre = list(panel.qvol_usd[c][: cut + 1])
        fn_pre = list(panel.funding_daily[c][: cut + 1])
        hi_src = panel.highs[c] if (panel.highs is not None and c in panel.highs) else panel.closes[c]
        lo_src = panel.lows[c] if (panel.lows is not None and c in panel.lows) else panel.closes[c]
        hi_pre = list(hi_src[: cut + 1])
        lo_pre = list(lo_src[: cut + 1])

        for pos_idx, src_idx in enumerate(tail_indices):
            p_src = panel.closes[c][src_idx]
            # Deliberately inject a mid-tail delisting on one meme coin and extreme shocks elsewhere
            if c not in HEDGE_COINS and pos_idx > 10 and rng.random() < 0.04:
                cl_pre.append(None)
                hi_pre.append(None)
                lo_pre.append(None)
                qv_pre.append(None)
                fn_pre.append(None)
                continue
            scale_p = rng.uniform(0.35, 2.75)
            p_new = (float(p_src) * scale_p) if _is_valid_pos(p_src) else rng.uniform(0.05, 50.0)
            cl_pre.append(p_new)
            hi_pre.append(p_new * rng.uniform(1.01, 1.25))
            lo_pre.append(p_new * rng.uniform(0.75, 0.99))
            q_src = panel.qvol_usd[c][src_idx]
            qv_pre.append((float(q_src) * rng.uniform(0.2, 4.0)) if _is_valid_pos(q_src) else rng.uniform(1e6, 2e8))
            fn_pre.append(rng.uniform(-0.008, 0.012))

        mut_closes[c] = tuple(cl_pre)
        mut_highs[c] = tuple(hi_pre)
        mut_lows[c] = tuple(lo_pre)
        mut_qvol[c] = tuple(qv_pre)
        mut_fund[c] = tuple(fn_pre)

    # Also inject a brand-new post-cutoff unlock event (announced strictly AFTER cutoff)
    post_announce = panel.dates[min(n - 2, cut + 2)]
    post_unlock = panel.dates[min(n - 1, cut + 8)]
    non_hedge = [c for c in panel.coins if c not in HEDGE_COINS]
    extra_ev = (
        UnlockScheduleEvent(
            coin=non_hedge[0],
            unlock_date=post_unlock,
            announced_date=post_announce,
            unlock_pct_circulating=8.5,
            is_insider=True,
            source="future_mutation_probe",
        ),
    ) if non_hedge else ()

    mut_panel = MemeEventPanel(
        dates=panel.dates,
        coins=panel.coins,
        closes=mut_closes,
        qvol_usd=mut_qvol,
        funding_daily=mut_fund,
        unlock_events=panel.unlock_events + extra_ev,
        meme_coins=panel.meme_coins,
        highs=mut_highs,
        lows=mut_lows,
        listing_dates=panel.listing_dates,
        venue=panel.venue,
        provenance=panel.provenance,
        arrival_lag_days=panel.arrival_lag_days,
        sector_source=panel.sector_source,
    )

    mut_sim = simulate_meme_event_engine(mut_panel, cfg, live=False)
    mut_prefix_hash = _compute_prefix_sha256_16(
        mut_sim["weights"],
        mut_sim["daily_net_returns"],
        mut_sim["nav_curve_usd_str"],
        upto_inclusive=cut,
    )

    weight_mismatches = sum(1 for i in range(cut + 1) if base_sim["weights"][i] != mut_sim["weights"][i])
    return_mismatches = sum(
        1
        for i in range(cut + 1)
        if base_sim["daily_net_returns"][i] != mut_sim["daily_net_returns"][i]
        or base_sim["nav_curve_usd_str"][i] != mut_sim["nav_curve_usd_str"][i]
    )
    sleeve_mismatches = 0
    for s_name in SLEEVE_NAMES:
        for i in range(cut + 1):
            if base_sim["sleeve_weights"][s_name][i] != mut_sim["sleeve_weights"][s_name][i]:
                sleeve_mismatches += 1

    # Spell-sign-randomized null control (same coins, spells, turnover, and liquidity slippage; random directions)
    cache = _build_causal_cache(panel, cfg)
    null_rng = random.Random(seed + 7919)
    null_sharpes: List[float] = []
    for _ in range(max(1, int(n_null_trials))):
        rand_w = _randomize_weight_spells(base_sim["weights"], panel.coins, null_rng)
        null_exec = _execute_weight_trajectory_decimal(panel, cache, rand_w, cfg, cost_mult=1.0, signal_lag=0)
        null_sharpes.append(compute_return_metrics(null_exec["daily_net_returns"])["sharpe"])

    null_mu, null_sd = _sample_mean_std(null_sharpes)
    null_max = max(null_sharpes) if null_sharpes else 0.0
    base_sr = float(base_sim["net_metrics"]["sharpe"])
    prefix_identical = (
        base_prefix_hash == mut_prefix_hash
        and weight_mismatches == 0
        and return_mismatches == 0
        and sleeve_mismatches == 0
    )

    return {
        "passed": bool(prefix_identical),
        "prefix_identical": bool(prefix_identical),
        "cutoff_idx": int(cut),
        "cutoff_date": panel.dates[cut],
        "checked_prefix_bars": int(cut + 1),
        "base_prefix_sha256_16": base_prefix_hash,
        "mutated_prefix_sha256_16": mut_prefix_hash,
        "weight_mismatches": int(weight_mismatches),
        "return_mismatches": int(return_mismatches),
        "sleeve_mismatches": int(sleeve_mismatches),
        "null_control": {
            "n_trials": len(null_sharpes),
            "base_sharpe": _clean_float(base_sr, 4),
            "null_mean_sharpe": _clean_float(null_mu, 4),
            "null_std_sharpe": _clean_float(null_sd, 4),
            "null_max_sharpe": _clean_float(null_max, 4),
            "strategy_beats_null_mean": bool(base_sr > null_mu),
            "strategy_beats_null_2sigma": bool(base_sr > null_mu + 2.0 * null_sd),
        },
    }


# ---------------------------------------------------------------------------
# 8. Cost Stress & All 7 Historical Crypto Crisis Stress Replay
# ---------------------------------------------------------------------------
def run_meme_cost_stress(
    panel: MemeEventPanel,
    config: Optional[MemeEventConfig] = None,
    *,
    multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
    live: bool = False,
) -> Dict[str, Any]:
    """Stress execution costs across 1.0x/1.5x/2.0x/3.0x on identical causal weights + exact breakeven."""
    assert_paper_shadow_only(live=live)
    cfg = config or MemeEventConfig(venue=panel.venue)
    cache = _build_causal_cache(panel, cfg)
    w_s1 = _generate_sleeve1_meme_basket_weights(panel, cache, cfg)
    w_s2, s2_b, s2_n = _generate_sleeve2_cliff_unlock_weights(panel, cache, cfg)
    w_s3, s3_d = _generate_sleeve3_new_listing_weights(panel, cache, cfg)
    pre = (
        cache,
        {
            "meme_basket_carry_trend_fade": w_s1,
            "cliff_unlock_hedged_short": w_s2,
            "new_listing_post_hype_cycle": w_s3,
        },
        s2_b,
        s2_n,
        s3_d,
    )
    combined_w = _combine_sleeve_weights(pre[1], cache.meme_set, cfg)

    rows: List[Dict[str, Any]] = []
    base_exec: Optional[Dict[str, Any]] = None
    for m in sorted(float(x) for x in multipliers):
        ex = _execute_weight_trajectory_decimal(panel, cache, combined_w, cfg, cost_mult=m, signal_lag=0)
        if abs(m - 1.0) < 1e-12:
            base_exec = ex
        nm = compute_return_metrics(ex["daily_net_returns"])
        total_exec_cost = ex["fee_cost_usd"] + ex["slippage_cost_usd"]
        rows.append(
            {
                "cost_mult": _clean_float(m, 2),
                "net_return": nm["cumulative_return"],
                "cagr": nm["cagr"],
                "net_sharpe": nm["sharpe"],
                "max_drawdown": nm["max_drawdown"],
                "fee_cost_usd": ex["fee_cost_usd"],
                "slippage_cost_usd": ex["slippage_cost_usd"],
                "total_exec_cost_usd": _clean_float(total_exec_cost, 2),
                "final_nav_usd": ex["final_nav_usd"],
                "positive_net_return": bool(nm["cumulative_return"] > 0.0),
            }
        )

    if base_exec is None:
        base_exec = _execute_weight_trajectory_decimal(panel, cache, combined_w, cfg, cost_mult=1.0, signal_lag=0)

    # Exact breakeven cost multiplier via monotone bisection on exact Decimal net PnL
    zero_cost_exec = _execute_weight_trajectory_decimal(panel, cache, combined_w, cfg, cost_mult=0.0, signal_lag=0)
    if zero_cost_exec["net_pnl_usd"] <= 0.0:
        breakeven_mult = 0.0
    else:
        lo_m, hi_m = 0.0, 1.0
        while hi_m < MAX_FINITE_RATIO:
            probe = _execute_weight_trajectory_decimal(panel, cache, combined_w, cfg, cost_mult=hi_m, signal_lag=0)
            if probe["net_pnl_usd"] <= 0.0:
                break
            lo_m = hi_m
            hi_m = min(MAX_FINITE_RATIO, hi_m * 2.0)
        else:
            probe = _execute_weight_trajectory_decimal(panel, cache, combined_w, cfg, cost_mult=MAX_FINITE_RATIO, signal_lag=0)
            if probe["net_pnl_usd"] > 0.0:
                lo_m = MAX_FINITE_RATIO
                hi_m = MAX_FINITE_RATIO
        if hi_m > lo_m:
            for _ in range(28):
                mid = 0.5 * (lo_m + hi_m)
                probe = _execute_weight_trajectory_decimal(panel, cache, combined_w, cfg, cost_mult=mid, signal_lag=0)
                if probe["net_pnl_usd"] > 0.0:
                    lo_m = mid
                else:
                    hi_m = mid
        breakeven_mult = 0.5 * (lo_m + hi_m)

    monotonic = all(
        rows[i]["net_return"] >= rows[i + 1]["net_return"] - 1e-9
        and rows[i]["total_exec_cost_usd"] <= rows[i + 1]["total_exec_cost_usd"] + 0.05
        for i in range(len(rows) - 1)
    )

    return {
        "multipliers": [r["cost_mult"] for r in rows],
        "monotonic": bool(monotonic),
        "cost_breakeven_mult": _clean_float(breakeven_mult, 4),
        "rows": rows,
    }


CRISIS_SCENARIO_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "id": "2020-03",
        "name": "black_thursday_2020",
        "label": "2020-03 Black Thursday Global Liquidity Crash",
        "btc_shock": -0.45,
        "meme_beta_shock": 1.60,
        "vol_dryup_mult": 0.25,
        "funding_shift": -0.0028,
        "delist_coin": "TURBO",
    },
    {
        "id": "2021-05",
        "name": "may_2021_liquidation_crash",
        "label": "2021-05 Retail Meme Liquidation Cascade",
        "btc_shock": -0.38,
        "meme_beta_shock": 1.75,
        "vol_dryup_mult": 0.30,
        "funding_shift": -0.0032,
        "delist_coin": "MEW",
    },
    {
        "id": "2022-05",
        "name": "luna_ust_contagion_2022",
        "label": "2022-05 LUNA/UST Depeg & Alt Contagion",
        "btc_shock": -0.34,
        "meme_beta_shock": 1.65,
        "vol_dryup_mult": 0.22,
        "funding_shift": -0.0025,
        "delist_coin": "PNUT",
    },
    {
        "id": "2022-11",
        "name": "ftx_venue_insolvency_2022",
        "label": "2022-11 FTX Insolvency & SOL-Meme Cascade",
        "btc_shock": -0.26,
        "meme_beta_shock": 1.85,
        "vol_dryup_mult": 0.18,
        "funding_shift": -0.0030,
        "delist_coin": "POPCAT",
    },
    {
        "id": "2023-03",
        "name": "usdc_depeg_2023",
        "label": "2023-03 SVB / USDC Depeg & Liquidity Freeze",
        "btc_shock": -0.18,
        "meme_beta_shock": 1.45,
        "vol_dryup_mult": 0.28,
        "funding_shift": -0.0015,
        "delist_coin": "BRETT",
    },
    {
        "id": "2024-08",
        "name": "yen_carry_shock_2024",
        "label": "2024-08 Yen Carry Unwind & Meme Flash Crash",
        "btc_shock": -0.25,
        "meme_beta_shock": 1.70,
        "vol_dryup_mult": 0.26,
        "funding_shift": -0.0020,
        "delist_coin": "SPX",
    },
    {
        "id": "2025-10",
        "name": "hl_adl_cascade_2025",
        "label": "2025-10 Hyperliquid Perp ADL & Meme Cascade",
        "btc_shock": -0.32,
        "meme_beta_shock": 1.90,
        "vol_dryup_mult": 0.15,
        "funding_shift": -0.0038,
        "delist_coin": "FARTCOIN",
    },
)


def run_seven_crisis_meme_stress(
    config: Optional[MemeEventConfig] = None,
    *,
    seed: int = 20261123,
    live: bool = False,
) -> Dict[str, Any]:
    """Run synthetic parametric 7-crisis stress overlays (NOT verified historical tape replay)."""
    assert_paper_shadow_only(live=live)
    cfg = config or MemeEventConfig()
    scenarios_out: List[Dict[str, Any]] = []
    survived_count = 0
    insolvency_count = 0
    worst_dd = 0.0

    for idx, sc in enumerate(CRISIS_SCENARIO_SPECS):
        # 60 warmup/active bars + 7 acute crisis shock bars + 23 aftermath bars = 90 bars
        n_bars = 90
        shock_start = 60
        shock_len = 7
        base_panel = build_meme_event_fixture_panel(n_bars=n_bars, seed=seed + 1100 + idx * 41)
        rng = random.Random(seed + 9000 + idx * 29)

        per_day_btc_log = math.log(1.0 + sc["btc_shock"]) / shock_len
        btc_mult = [1.0] * n_bars
        for t in range(shock_start, n_bars):
            if t < shock_start + shock_len:
                btc_mult[t] = btc_mult[t - 1] * math.exp(per_day_btc_log + rng.gauss(0.0, 0.015))
            else:
                btc_mult[t] = btc_mult[t - 1] * math.exp(rng.gauss(0.004, 0.02))

        st_closes: Dict[str, Tuple[Optional[float], ...]] = {}
        st_highs: Dict[str, Tuple[Optional[float], ...]] = {}
        st_lows: Dict[str, Tuple[Optional[float], ...]] = {}
        st_qvol: Dict[str, Tuple[Optional[float], ...]] = {}
        st_fund: Dict[str, Tuple[Optional[float], ...]] = {}
        delist_target = sc["delist_coin"]
        meme_set = set(base_panel.meme_coins)

        for c in base_panel.coins:
            cl = list(base_panel.closes[c])
            hi = list((base_panel.highs[c] if base_panel.highs and c in base_panel.highs else base_panel.closes[c]))
            lo = list((base_panel.lows[c] if base_panel.lows and c in base_panel.lows else base_panel.closes[c]))
            qv = list(base_panel.qvol_usd[c])
            fn = list(base_panel.funding_daily[c])

            for t in range(shock_start, n_bars):
                in_shock = t < shock_start + shock_len
                if c == delist_target and t >= shock_start + 3:
                    cl[t] = None
                    hi[t] = None
                    lo[t] = None
                    qv[t] = None
                    fn[t] = None
                    continue
                if _is_valid_pos(cl[t]):
                    exp_mult = 1.0 if c in HEDGE_COINS else (sc["meme_beta_shock"] if c in meme_set else 1.25)
                    m_fac = max(0.05, btc_mult[t] ** exp_mult)
                    cl[t] = float(cl[t]) * m_fac
                    hi[t] = (float(hi[t]) if _is_valid_pos(hi[t]) else float(cl[t])) * m_fac
                    lo[t] = (float(lo[t]) if _is_valid_pos(lo[t]) else float(cl[t])) * m_fac
                if _is_valid_pos(qv[t]):
                    qv[t] = float(qv[t]) * (sc["vol_dryup_mult"] if in_shock else 0.55)
                if _is_valid_finite(fn[t]):
                    fn[t] = float(fn[t]) + (sc["funding_shift"] if in_shock else 0.25 * sc["funding_shift"])

            st_closes[c] = tuple(cl)
            st_highs[c] = tuple(hi)
            st_lows[c] = tuple(lo)
            st_qvol[c] = tuple(qv)
            st_fund[c] = tuple(fn)

        stressed = MemeEventPanel(
            dates=base_panel.dates,
            coins=base_panel.coins,
            closes=st_closes,
            qvol_usd=st_qvol,
            funding_daily=st_fund,
            unlock_events=base_panel.unlock_events,
            meme_coins=base_panel.meme_coins,
            highs=st_highs,
            lows=st_lows,
            listing_dates=base_panel.listing_dates,
            venue=base_panel.venue,
            provenance=f"CRISIS_REPLAY_{sc['id']}",
            arrival_lag_days=base_panel.arrival_lag_days,
            sector_source=base_panel.sector_source,
        )

        sim = simulate_meme_event_engine(stressed, cfg, live=False)
        crisis_rets = sim["daily_net_returns"][shock_start:]
        eq = 1.0
        pk = 1.0
        c_dd = 0.0
        for r in crisis_rets:
            eq = max(0.0, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            dd = _clamp((pk - eq) / pk if pk > _EPS else 1.0, 0.0, 1.0)
            if dd > c_dd:
                c_dd = dd

        c_ret = eq - 1.0
        insolvent = bool(c_dd >= 0.50)
        survived = bool(c_dd < 0.25)
        if insolvent:
            insolvency_count += 1
        if survived:
            survived_count += 1
        if c_dd > worst_dd:
            worst_dd = c_dd

        scenarios_out.append(
            {
                "crisis_id": sc["id"],
                "scenario": sc["name"],
                "label": sc["label"],
                "is_synthetic_stress": True,
                "historical_replay_verified": False,
                "crisis_return": _clean_float(c_ret, 6),
                "crisis_max_drawdown": _clean_float(c_dd, 6),
                "delist_events_hit": sim["slippage_diagnostics"]["delist_events_hit"],
                "adl_events_hit": sim["slippage_diagnostics"]["adl_events_hit"],
                "max_realized_slip_bp": sim["slippage_diagnostics"]["max_realized_slip_bp"],
                "insolvent": insolvent,
                "survived": survived,
            }
        )

    return {
        "is_synthetic_stress": True,
        "historical_replay_verified": False,
        "stress_methodology": "SYNTHETIC_PARAMETRIC_SHOCK_OVERLAY",
        "total_scenarios": len(scenarios_out),
        "survived_count": int(survived_count),
        "insolvency_count": int(insolvency_count),
        "all_survived": bool(survived_count == len(scenarios_out) and insolvency_count == 0),
        "worst_crisis_drawdown": _clean_float(worst_dd, 6),
        "scenarios": scenarios_out,
    }


# ---------------------------------------------------------------------------
# 9. Deterministic Offline Fixture Generator & Isolated On-Disk Panel Loader
# ---------------------------------------------------------------------------
def build_meme_event_fixture_panel(
    *,
    n_bars: int = 365,
    start_date: str = "2025-06-01",
    seed: int = 20261123,
    venue: str = "hyperliquid",
) -> MemeEventPanel:
    """Build a rich deterministic offline fixture exercising all 3 sleeves, slippage curve & delist guard."""
    if n_bars < 60:
        raise ValueError(f"n_bars must be >= 60, got {n_bars}")
    rng = random.Random(seed)
    d0 = date.fromisoformat(start_date)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n_bars))

    # Universe: BTC/ETH hedges + 14 liquid canonical memes + 3 unlock alts + 3 new listings + 1 trap + 1 delisting
    meme_core: Tuple[Tuple[str, float, float], ...] = (
        ("DOGE", 0.22, 260_000_000.0),
        ("SHIB", 0.000021, 130_000_000.0),
        ("PEPE", 0.000014, 210_000_000.0),
        ("WIF", 1.85, 95_000_000.0),
        ("BONK", 0.000028, 80_000_000.0),
        ("FARTCOIN", 0.95, 65_000_000.0),
        ("PENGU", 0.032, 48_000_000.0),
        ("PUMP", 0.0065, 42_000_000.0),
        ("FLOKI", 0.00018, 35_000_000.0),
        ("POPCAT", 0.72, 28_000_000.0),
        ("TRUMP", 16.5, 90_000_000.0),
        ("BRETT", 0.11, 16_000_000.0),
        ("SPX", 0.88, 12_000_000.0),
        ("PNUT", 0.45, 9_500_000.0),
        ("MEW", 0.0068, 7_500_000.0),
        ("TURBO", 0.0072, 6_200_000.0),
    )
    unlock_alts: Tuple[Tuple[str, float, float], ...] = (
        ("ARB", 0.95, 110_000_000.0),
        ("OP", 1.75, 75_000_000.0),
        ("SUI", 2.40, 180_000_000.0),
    )
    new_listings: Tuple[Tuple[str, float, float, int], ...] = (
        ("NEWMEME1", 1.20, 24_000_000.0, max(20, n_bars // 6)),
        ("NEWMEME2", 0.48, 15_000_000.0, max(35, n_bars // 2 - 20)),
        ("NEWMEME3", 2.15, 18_000_000.0, max(50, (3 * n_bars) // 4 - 25)),
        ("TRAPCOIN", 0.15, 850_000.0, max(25, n_bars // 3)),  # Illiquid <$3M trap -> must be rejected!
    )
    delist_coin = ("DELISTMEME", 0.35, 14_000_000.0)
    delist_day = min(n_bars - 8, max(52, (2 * n_bars) // 3))

    # 1. Generate BTC & ETH benchmark paths
    btc_r = [0.0] * n_bars
    eth_r = [0.0] * n_bars
    btc_px = [92_000.0] * n_bars
    eth_px = [3_200.0] * n_bars
    for t in range(1, n_bars):
        rb = rng.gauss(0.0004, 0.022)
        re_ = 1.15 * rb + rng.gauss(0.0001, 0.012)
        btc_r[t] = rb
        eth_r[t] = re_
        btc_px[t] = max(1000.0, btc_px[t - 1] * (1.0 + rb))
        eth_px[t] = max(100.0, eth_px[t - 1] * (1.0 + re_))

    closes: Dict[str, Tuple[Optional[float], ...]] = {
        "BTC": tuple(btc_px),
        "ETH": tuple(eth_px),
    }
    highs: Dict[str, Tuple[Optional[float], ...]] = {
        "BTC": tuple(p * 1.015 for p in btc_px),
        "ETH": tuple(p * 1.020 for p in eth_px),
    }
    lows: Dict[str, Tuple[Optional[float], ...]] = {
        "BTC": tuple(p * 0.985 for p in btc_px),
        "ETH": tuple(p * 0.980 for p in eth_px),
    }
    qvol_usd: Dict[str, Tuple[Optional[float], ...]] = {
        "BTC": tuple(3_800_000_000.0 * rng.uniform(0.75, 1.35) for _ in range(n_bars)),
        "ETH": tuple(2_100_000_000.0 * rng.uniform(0.75, 1.35) for _ in range(n_bars)),
    }
    funding_daily: Dict[str, Tuple[Optional[float], ...]] = {
        "BTC": tuple(0.0003 + rng.gauss(0.0, 0.00015) for _ in range(n_bars)),
        "ETH": tuple(0.0003 + rng.gauss(0.0, 0.00018) for _ in range(n_bars)),
    }

    # 2. Construct pre-announced cliff unlock schedule (strictly known ahead of time)
    unlock_events: List[UnlockScheduleEvent] = []
    unlock_schedule_map: Dict[str, List[Tuple[int, float]]] = {}
    unlock_candidates = ("ARB", "OP", "SUI", "TRUMP", "PENGU", "PUMP")
    step_gap = max(24, (n_bars - 40) // 9)
    ev_day = 28
    u_idx = 0
    while ev_day < n_bars - 8:
        sym = unlock_candidates[u_idx % len(unlock_candidates)]
        pct = 2.4 + (u_idx % 4) * 1.1  # 2.4%..5.7% cliff unlocks
        ann_day = max(0, ev_day - 25)
        unlock_events.append(
            UnlockScheduleEvent(
                coin=sym,
                unlock_date=dates[ev_day],
                announced_date=dates[ann_day],
                unlock_pct_circulating=pct,
                is_insider=(u_idx % 3 != 2),
                source="fixture_cliff_schedule",
            )
        )
        unlock_schedule_map.setdefault(sym, []).append((ev_day, pct))
        ev_day += step_gap
        u_idx += 1

    # Add a small sub-1% noise unlock (must be ignored by >= 1.0% threshold)
    unlock_events.append(
        UnlockScheduleEvent(
            coin="ARB",
            unlock_date=dates[min(n_bars - 10, 45)],
            announced_date=dates[10],
            unlock_pct_circulating=0.45,
            is_insider=False,
            source="fixture_sub_threshold_noise",
        )
    )

    # 3. Generate liquid meme coins with realistic carry crowding, momentum regimes, and blowoff tops
    for idx, (sym, p0, base_vol) in enumerate(meme_core):
        px_l: List[Optional[float]] = [p0]
        hi_l: List[Optional[float]] = [p0 * 1.03]
        lo_l: List[Optional[float]] = [p0 * 0.97]
        qv_l: List[Optional[float]] = [base_vol]
        fn_l: List[Optional[float]] = [0.0003]

        beta_m = 1.25 + 0.08 * (idx % 5)
        regime_phase = (idx * 17) % 45
        blowoff_cooldown = 0
        post_blowoff_retrace = 0
        f_state = 0.0003

        for t in range(1, n_bars):
            mkt_r = 0.5 * (btc_r[t] + eth_r[t])
            # Slow funding/crowding cycle + persistent regime drift
            cyc = math.sin(2.0 * math.pi * (t + regime_phase) / 48.0)
            f_state = 0.72 * f_state + 0.28 * (0.00035 + 0.0014 * cyc + rng.gauss(0.0, 0.00055))

            # Mild structural carry crowding reversion + trend persistence + realistic meme noise
            trend_drift = 0.0012 * math.sin(2.0 * math.pi * (t + idx * 11) / 90.0)
            carry_alpha = -0.46 * (f_state - 0.0003)

            # Unlock overhang pressure if this meme has an active cliff unlock
            unlock_drag = 0.0
            for u_day, u_pct in unlock_schedule_map.get(sym, ()):
                dd = t - u_day
                if -10 <= dd <= 2:
                    unlock_drag -= 0.0095 * min(1.5, u_pct / 3.0)

            # Occasional retail parabolic blowoff top followed by exhaustion fade
            blow_ret = 0.0
            vol_mult = rng.uniform(0.68, 1.42)
            if post_blowoff_retrace > 0:
                blow_ret = -0.042 + rng.gauss(0.0, 0.018)
                vol_mult = rng.uniform(1.15, 1.85)
                post_blowoff_retrace -= 1
            elif blowoff_cooldown <= 0 and (t + idx * 13) % 59 in (0, 1, 2):
                blow_ret = 0.078 + rng.gauss(0.0, 0.015)
                vol_mult = rng.uniform(2.0, 3.1)
                f_state += 0.00115
                if (t + idx * 13) % 59 == 2:
                    post_blowoff_retrace = 3
                    blowoff_cooldown = 30
            else:
                blowoff_cooldown = max(0, blowoff_cooldown - 1)

            idiosync = rng.gauss(0.0, 0.048)
            r_tot = _clamp(beta_m * mkt_r + trend_drift + carry_alpha + unlock_drag + blow_ret + idiosync, -0.55, 0.85)
            p_new = max(1e-9, float(px_l[-1]) * (1.0 + r_tot))
            px_l.append(p_new)
            hi_l.append(p_new * (1.0 + abs(r_tot) * 0.45 + 0.02))
            lo_l.append(p_new * max(0.5, 1.0 - abs(r_tot) * 0.35 - 0.02))
            qv_l.append(base_vol * vol_mult)
            fn_l.append(f_state)

        closes[sym] = tuple(px_l)
        highs[sym] = tuple(hi_l)
        lows[sym] = tuple(lo_l)
        qvol_usd[sym] = tuple(qv_l)
        funding_daily[sym] = tuple(fn_l)

    # 4. Generate non-meme unlock alts (ARB, OP, SUI)
    for idx, (sym, p0, base_vol) in enumerate(unlock_alts):
        px_l = [p0]
        hi_l = [p0 * 1.025]
        lo_l = [p0 * 0.975]
        qv_l = [base_vol]
        fn_l = [0.00025]
        beta_m = 1.18 + 0.07 * idx
        for t in range(1, n_bars):
            mkt_r = 0.5 * (btc_r[t] + eth_r[t])
            unlock_drag = 0.0
            for u_day, u_pct in unlock_schedule_map.get(sym, ()):
                dd = t - u_day
                if -10 <= dd <= 2:
                    unlock_drag -= 0.0095 * min(1.5, u_pct / 3.0)
            r_tot = _clamp(beta_m * mkt_r + unlock_drag + rng.gauss(0.0, 0.032), -0.45, 0.65)
            p_new = max(1e-9, float(px_l[-1]) * (1.0 + r_tot))
            px_l.append(p_new)
            hi_l.append(p_new * 1.03)
            lo_l.append(p_new * 0.97)
            qv_l.append(base_vol * rng.uniform(0.75, 1.35))
            fn_l.append(0.00025 + rng.gauss(0.0, 0.00025))
        closes[sym] = tuple(px_l)
        highs[sym] = tuple(hi_l)
        lows[sym] = tuple(lo_l)
        qvol_usd[sym] = tuple(qv_l)
        funding_daily[sym] = tuple(fn_l)

    # 5. Generate new listings (days 1..3 launch velocity hype -> days 7..30 supply-overhang fade vs BTC)
    listing_dates: Dict[str, str] = {}
    for idx, (sym, p0, base_vol, start_idx) in enumerate(new_listings):
        if start_idx >= n_bars - 10:
            continue
        listing_dates[sym] = dates[start_idx]
        px_l = [None] * n_bars
        hi_l = [None] * n_bars
        lo_l = [None] * n_bars
        qv_l = [None] * n_bars
        fn_l = [None] * n_bars

        px_l[start_idx] = p0
        hi_l[start_idx] = p0 * 1.12
        lo_l[start_idx] = p0 * 0.92
        qv_l[start_idx] = base_vol * 1.6
        fn_l[start_idx] = 0.0018

        for t in range(start_idx + 1, n_bars):
            age = t - start_idx
            rb = btc_r[t]
            if 1 <= age <= 3:
                # Initial launch hype velocity
                drift = 0.075
                f_val = 0.0016 + rng.gauss(0.0, 0.0003)
                v_mul = rng.uniform(1.3, 2.1)
            elif 7 <= age <= 30:
                # Post-listing supply-overhang mean-reversion vs BTC
                drift = -0.0115
                f_val = 0.0005 + rng.gauss(0.0, 0.00035)
                v_mul = rng.uniform(0.85, 1.30)
            else:
                drift = 0.0
                f_val = 0.0002 + rng.gauss(0.0, 0.0003)
                v_mul = rng.uniform(0.75, 1.25)

            r_tot = _clamp(1.25 * rb + drift + rng.gauss(0.0, 0.042), -0.45, 0.70)
            p_prev = float(px_l[t - 1])
            p_new = max(1e-9, p_prev * (1.0 + r_tot))
            px_l[t] = p_new
            hi_l[t] = p_new * (1.08 if age <= 3 else 1.03)
            lo_l[t] = p_new * 0.96
            qv_l[t] = base_vol * v_mul
            fn_l[t] = f_val

        closes[sym] = tuple(px_l)
        highs[sym] = tuple(hi_l)
        lows[sym] = tuple(lo_l)
        qvol_usd[sym] = tuple(qv_l)
        funding_daily[sym] = tuple(fn_l)

    # 6. Generate abruptly delisted meme coin (exercises -15% mid-position delisting haircut!)
    d_sym, d_p0, d_vol = delist_coin
    d_px: List[Optional[float]] = [d_p0]
    d_hi: List[Optional[float]] = [d_p0 * 1.03]
    d_lo: List[Optional[float]] = [d_p0 * 0.97]
    d_qv: List[Optional[float]] = [d_vol]
    d_fn: List[Optional[float]] = [0.0018]
    for t in range(1, n_bars):
        if t >= delist_day:
            d_px.append(None)
            d_hi.append(None)
            d_lo.append(None)
            d_qv.append(None)
            d_fn.append(None)
        else:
            r_tot = _clamp(1.3 * btc_r[t] + rng.gauss(0.001, 0.045), -0.45, 0.65)
            p_new = max(1e-9, float(d_px[-1]) * (1.0 + r_tot))
            d_px.append(p_new)
            d_hi.append(p_new * 1.04)
            d_lo.append(p_new * 0.96)
            d_qv.append(d_vol * rng.uniform(0.85, 1.35))
            d_fn.append(0.0019 + rng.gauss(0.0, 0.0003))
    closes[d_sym] = tuple(d_px)
    highs[d_sym] = tuple(d_hi)
    lows[d_sym] = tuple(d_lo)
    qvol_usd[d_sym] = tuple(d_qv)
    funding_daily[d_sym] = tuple(d_fn)

    all_coins = tuple(sorted(closes.keys()))
    meme_list = tuple(sorted([m[0] for m in meme_core] + [d_sym, "NEWMEME1", "NEWMEME2", "NEWMEME3"]))
    return MemeEventPanel(
        dates=dates,
        coins=all_coins,
        closes=closes,
        qvol_usd=qvol_usd,
        funding_daily=funding_daily,
        unlock_events=tuple(unlock_events),
        meme_coins=meme_list,
        highs=highs,
        lows=lows,
        listing_dates=listing_dates,
        venue=venue,
        provenance="OFFLINE_CERTIFICATION_PREVIEW",
        arrival_lag_days=0,
        sector_source="fixture_canonical_meme_universe",
    )


def load_meme_event_panel_from_disk(
    root: Union[str, Path] = ".",
    *,
    venue: str = "hyperliquid",
    as_of_utc: Optional[str] = None,
    unlock_announce_lead_days: int = 30,
    min_unlock_pct_circulating: float = 1.0,
) -> MemeEventPanel:
    """Isolated on-disk panel loader (lazy-imports pandas strictly inside this function).

    Reads available local research caches under `root` without ever touching networks or secrets:
      - `data/events/sectors.json` (dynamic meme sector membership merged with CANONICAL_MEME_COINS)
      - `data/universe_ohlcv/*.parquet` (Binance USD-M daily open/high/low/close/qvol; deterministically
        prefix-normalized to 1-token units via `1000*` / `1000000*` contract rules)
      - `data/hl/d1/*.parquet` and `data/hl/live/d1/*.parquet` (Hyperliquid daily candles; deterministically
        prefix-normalized via `k*` -> 1000x contract rules)
      - Venue-native funding ONLY (never mixing Binance funding into Hyperliquid P&L):
          * `venue == "hyperliquid"`: `data/hl/stats/funding_rate.parquet` (`sum_funding / 365.0`),
            `data/hl/carry/*_funding.parquet`, `data/hl/funding_recent/*.parquet`,
            and `data/hl/live/funding/*.parquet` (1h rates summed per UTC day).
          * `venue == "binance"`: `data/funding_raw/*.parquet` (settlement rates summed per UTC day).
      - `data/unlocks/*.parquet` & `data/unlocks/insiders/*.parquet`: requires an explicit
        point-in-time vintage/publication timestamp column (`observed_ts_ms`, `published_ts_ms`,
        `announced_ts_ms`, `snapshot_ts_ms`, `vintage_ts`, `recorded_ts`, `published_at`, or
        `announced_date`). Vintage-free schedules (e.g., `apex/data/unlocks.py` parquets with
        only `"unlocked"`) are skipped fail-closed and NEVER stamped with fabricated observation
        timestamps (`unlock_announce_lead_days` is ignored to prevent backdated lookahead).
    """
    if venue not in VENUE_TAKER_BP:
        raise ValueError(f"Unsupported venue {venue!r}; expected one of {sorted(VENUE_TAKER_BP)}")
    _ = unlock_announce_lead_days  # Retained in signature for compatibility; NEVER backdate realized jumps.

    import pandas as pd  # Lazy import strictly isolated to on-disk I/O boundary

    base = Path(root)
    cutoff_ts: Optional[pd.Timestamp] = None
    cutoff_ms: Optional[int] = None
    if as_of_utc is not None:
        raw_ts = pd.Timestamp(as_of_utc)
        if raw_ts.tzinfo is not None:
            raw_ts = raw_ts.tz_convert("UTC").tz_localize(None)
        cutoff_ms = int(round(raw_ts.tz_localize("UTC").timestamp() * 1000.0))
        # Open-labelled daily bar d closes at d + 1 day <= as_of_utc
        cutoff_ts = (raw_ts - pd.Timedelta(days=1)).floor("D")

    # 1. Sector map -> dynamic meme universe
    meme_syms = set(CANONICAL_MEME_COINS)
    sector_source = "canonical_hand_list"
    sectors_path = base / "data" / "events" / "sectors.json"
    if sectors_path.is_file():
        try:
            raw_sec = json.loads(sectors_path.read_text(encoding="utf-8"))
            if isinstance(raw_sec, dict):
                added = 0
                for cat_k, sym_list in raw_sec.items():
                    if "meme" in str(cat_k).lower() and isinstance(sym_list, list):
                        for item in sym_list:
                            cs = canonical_symbol(str(item))
                            if cs:
                                meme_syms.add(cs)
                                added += 1
                sector_source = f"sectors.json ({added} tags) + canonical_hand_list"
        except (OSError, ValueError):
            sector_source = "canonical_hand_list (unreadable sectors.json)"

    def _norm_idx(df: "pd.DataFrame") -> "pd.DataFrame":
        out = df.copy()
        idx = pd.to_datetime(out.index, errors="coerce")
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_convert("UTC").tz_localize(None)
        out.index = idx.floor("D")
        out = out[out.index.notna()]
        out = out[~out.index.duplicated(keep="last")].sort_index()
        if cutoff_ts is not None:
            out = out[out.index <= cutoff_ts]
        return out

    close_map: Dict[str, "pd.Series"] = {}
    high_map: Dict[str, "pd.Series"] = {}
    low_map: Dict[str, "pd.Series"] = {}
    qvol_map: Dict[str, "pd.Series"] = {}
    fund_map: Dict[str, "pd.Series"] = {}

    def _merge_ohlcv(
        sym: str,
        c_s: "pd.Series",
        h_s: "pd.Series",
        l_s: "pd.Series",
        q_s: "pd.Series",
        prefer_new: bool,
    ) -> None:
        """Strictly causal per-date merge on deterministically prefix-normalized 1-token prices.

        NEVER computes a full-series future overlap median to retroactively rescale past bars.
        Rejects incompatible unmapped scale discontinuities (`> 5x` or `< 0.2x`) point-in-time.
        """
        if sym not in close_map:
            close_map[sym], high_map[sym], low_map[sym], qvol_map[sym] = c_s, h_s, l_s, q_s
            return

        old_c = close_map[sym]
        old_h = high_map[sym]
        old_l = low_map[sym]
        old_q = qvol_map[sym]

        all_dates = old_c.index.union(c_s.index).sort_values()
        out_idx: List[Any] = []
        out_c: List[float] = []
        out_h: List[float] = []
        out_l: List[float] = []
        out_q: List[float] = []
        last_merged_c: Optional[float] = None

        for d in all_dates:
            v_old = old_c.get(d, float("nan"))
            v_new = c_s.get(d, float("nan"))
            has_old = _is_valid_pos(v_old)
            has_new = _is_valid_pos(v_new)

            if has_old and has_new:
                ratio_d = float(v_new) / float(v_old)
                if ratio_d > 5.0 or ratio_d < 0.2:
                    # Incompatible unmapped scale discontinuity -> reject incoming row, preserve existing
                    use_new = False
                else:
                    use_new = bool(prefer_new)
            elif has_old:
                use_new = False
            elif has_new:
                if last_merged_c is not None:
                    ratio_d = float(v_new) / last_merged_c
                    if ratio_d > 5.0 or ratio_d < 0.2:
                        # Unmapped scale jump > 5x relative to causal history -> fail-closed reject row
                        continue
                use_new = True
            else:
                continue

            if use_new:
                c_val = float(v_new)
                h_raw = h_s.get(d, c_val)
                l_raw = l_s.get(d, c_val)
                q_raw = q_s.get(d, float("nan"))
            else:
                c_val = float(v_old)
                h_raw = old_h.get(d, c_val)
                l_raw = old_l.get(d, c_val)
                q_raw = old_q.get(d, float("nan"))

            h_val = float(h_raw) if _is_valid_pos(h_raw) else c_val
            l_val = float(l_raw) if _is_valid_pos(l_raw) else c_val
            q_val = float(q_raw) if _is_valid_finite(q_raw) else float("nan")
            out_idx.append(d)
            out_c.append(c_val)
            out_h.append(h_val)
            out_l.append(l_val)
            out_q.append(q_val)
            last_merged_c = c_val

        if out_idx:
            di = pd.DatetimeIndex(out_idx)
            close_map[sym] = pd.Series(out_c, index=di, dtype=float)
            high_map[sym] = pd.Series(out_h, index=di, dtype=float)
            low_map[sym] = pd.Series(out_l, index=di, dtype=float)
            qvol_map[sym] = pd.Series(out_q, index=di, dtype=float)

    # 2. Load data/universe_ohlcv/*.parquet (Binance daily OHLCV, deterministic prefix normalization)
    ohlcv_dir = base / "data" / "universe_ohlcv"
    if ohlcv_dir.is_dir():
        for p in sorted(ohlcv_dir.glob("*.parquet")):
            sym, unit_mult, _ = _parse_symbol_and_multiplier(p.stem)
            if not sym:
                continue
            try:
                df = _norm_idx(pd.read_parquet(p))
            except Exception:
                continue
            if df.empty or "close" not in df.columns:
                continue
            raw_c = pd.to_numeric(df["close"], errors="coerce")
            raw_h = pd.to_numeric(df["high"], errors="coerce") if "high" in df.columns else raw_c
            raw_l = pd.to_numeric(df["low"], errors="coerce") if "low" in df.columns else raw_c
            if "qvol" in df.columns:
                q_s = pd.to_numeric(df["qvol"], errors="coerce")
            elif "volume" in df.columns:
                # USD notional uses raw contract volume * raw contract price before unit normalization
                q_s = pd.to_numeric(df["volume"], errors="coerce") * raw_c
            else:
                q_s = pd.Series(dtype=float, index=df.index)
            c_s = raw_c / unit_mult if unit_mult != 1.0 else raw_c
            h_s = raw_h / unit_mult if unit_mult != 1.0 else raw_h
            l_s = raw_l / unit_mult if unit_mult != 1.0 else raw_l
            _merge_ohlcv(sym, c_s, h_s, l_s, q_s, prefer_new=(venue == "binance"))

    # 3. Load data/hl/d1/*.parquet and data/hl/live/d1/*.parquet (Hyperliquid daily candles)
    for rel_sub, pref in ((Path("data") / "hl" / "d1", venue == "hyperliquid"), (Path("data") / "hl" / "live" / "d1", True)):
        hl_dir = base / rel_sub
        if not hl_dir.is_dir():
            continue
        for p in sorted(hl_dir.glob("*.parquet")):
            if "@" in p.stem or "/" in p.stem:
                continue
            sym, unit_mult, _ = _parse_symbol_and_multiplier(p.stem)
            if not sym:
                continue
            try:
                df = _norm_idx(pd.read_parquet(p))
            except Exception:
                continue
            if df.empty:
                continue
            c_col = "c" if "c" in df.columns else ("close" if "close" in df.columns else None)
            if c_col is None:
                continue
            raw_c = pd.to_numeric(df[c_col], errors="coerce")
            raw_h = pd.to_numeric(df["h"], errors="coerce") if "h" in df.columns else (pd.to_numeric(df["high"], errors="coerce") if "high" in df.columns else raw_c)
            raw_l = pd.to_numeric(df["l"], errors="coerce") if "l" in df.columns else (pd.to_numeric(df["low"], errors="coerce") if "low" in df.columns else raw_c)
            v_col = "v" if "v" in df.columns else ("volume" if "volume" in df.columns else None)
            if "qvol" in df.columns:
                q_s = pd.to_numeric(df["qvol"], errors="coerce")
            elif v_col is not None:
                q_s = pd.to_numeric(df[v_col], errors="coerce") * raw_c
            else:
                q_s = pd.Series(dtype=float, index=df.index)
            c_s = raw_c / unit_mult if unit_mult != 1.0 else raw_c
            h_s = raw_h / unit_mult if unit_mult != 1.0 else raw_h
            l_s = raw_l / unit_mult if unit_mult != 1.0 else raw_l
            _merge_ohlcv(sym, c_s, h_s, l_s, q_s, prefer_new=pref)

    # 4. Load VENUE-NATIVE funding strictly (NEVER mix Binance funding_raw into Hyperliquid!)
    def _daily_funding_from_settlement_df(df: "pd.DataFrame") -> Optional["pd.Series"]:
        if df.empty or "rate" not in df.columns:
            return None
        if "t" in df.columns:
            ts = pd.to_datetime(df["t"], errors="coerce")
            if getattr(ts.dt, "tz", None) is not None:
                ts = ts.dt.tz_convert("UTC").dt.tz_localize(None)
            s = pd.Series(pd.to_numeric(df["rate"], errors="coerce").to_numpy(), index=ts)
        elif "time" in df.columns:
            ts = pd.to_datetime(df["time"], errors="coerce")
            if getattr(ts.dt, "tz", None) is not None:
                ts = ts.dt.tz_convert("UTC").dt.tz_localize(None)
            s = pd.Series(pd.to_numeric(df["rate"], errors="coerce").to_numpy(), index=ts)
        else:
            idx = pd.to_datetime(df.index, errors="coerce")
            if getattr(idx, "tz", None) is not None:
                idx = idx.tz_convert("UTC").tz_localize(None)
            s = pd.Series(pd.to_numeric(df["rate"], errors="coerce").to_numpy(), index=idx)
        s = s[s.index.notna()].dropna()
        if s.empty:
            return None
        daily_f = s.groupby(s.index.floor("D")).sum(min_count=1).dropna().sort_index()
        if cutoff_ts is not None:
            daily_f = daily_f[daily_f.index <= cutoff_ts]
        return daily_f if not daily_f.empty else None

    if venue == "binance":
        f_raw_dir = base / "data" / "funding_raw"
        if f_raw_dir.is_dir():
            for p in sorted(f_raw_dir.glob("*.parquet")):
                sym = canonical_symbol(p.stem)
                if not sym:
                    continue
                try:
                    df = pd.read_parquet(p)
                except Exception:
                    continue
                daily_f = _daily_funding_from_settlement_df(df)
                if daily_f is not None:
                    fund_map[sym] = daily_f if sym not in fund_map else daily_f.combine_first(fund_map[sym])
    elif venue == "hyperliquid":
        # 4a. Base Hyperliquid daily stats (`data/hl/stats/funding_rate.parquet`: annualized sum_funding / 365.0)
        stats_fr = base / "data" / "hl" / "stats" / "funding_rate.parquet"
        if stats_fr.is_file():
            try:
                df_sf = pd.read_parquet(stats_fr)
            except Exception:
                df_sf = pd.DataFrame()
            if not df_sf.empty and {"time", "coin", "sum_funding"}.issubset(set(df_sf.columns)):
                ts_sf = pd.to_datetime(df_sf["time"], errors="coerce")
                if getattr(ts_sf.dt, "tz", None) is not None:
                    ts_sf = ts_sf.dt.tz_convert("UTC").dt.tz_localize(None)
                df_sf = df_sf.copy()
                df_sf["_d"] = ts_sf.dt.floor("D")
                df_sf["_daily_rate"] = pd.to_numeric(df_sf["sum_funding"], errors="coerce") / DAYS_PER_YEAR
                df_sf = df_sf[df_sf["_d"].notna() & df_sf["_daily_rate"].notna()]
                if cutoff_ts is not None:
                    df_sf = df_sf[df_sf["_d"] <= cutoff_ts]
                for raw_coin, grp in df_sf.groupby("coin"):
                    sym = canonical_symbol(str(raw_coin))
                    if not sym:
                        continue
                    s_day = grp.set_index("_d")["_daily_rate"]
                    s_day = s_day[~s_day.index.duplicated(keep="last")].sort_index()
                    if not s_day.empty:
                        fund_map[sym] = s_day if sym not in fund_map else s_day.combine_first(fund_map[sym])

        # 4b. Higher-precedence HL 1h native funding (`carry/*_funding.parquet`, `funding_recent/*.parquet`, `live/funding/*.parquet`)
        for src_dir, suffix in (
            (base / "data" / "hl" / "carry", "_funding"),
            (base / "data" / "hl" / "funding_recent", ""),
            (base / "data" / "hl" / "live" / "funding", ""),
        ):
            if not src_dir.is_dir():
                continue
            for p in sorted(src_dir.glob("*.parquet")):
                raw_stem = p.stem
                if suffix:
                    if not raw_stem.endswith(suffix):
                        continue
                    raw_stem = raw_stem[: -len(suffix)]
                sym = canonical_symbol(raw_stem)
                if not sym:
                    continue
                try:
                    df = pd.read_parquet(p)
                except Exception:
                    continue
                daily_f = _daily_funding_from_settlement_df(df)
                if daily_f is not None:
                    fund_map[sym] = daily_f if sym not in fund_map else daily_f.combine_first(fund_map[sym])

    # 5. Load data/unlocks/*.parquet & data/unlocks/insiders/*.parquet strictly WITH explicit
    #    point-in-time vintage/publication timestamps. Vintage-free schedules (e.g.,
    #    apex/data/unlocks.py parquets containing only "unlocked") MUST be skipped fail-closed —
    #    NEVER fabricate announced_ts_ms = unlock_close_ts_ms!
    _VINTAGE_TS_COLS: Tuple[str, ...] = (
        "observed_ts_ms",
        "published_ts_ms",
        "announced_ts_ms",
        "snapshot_ts_ms",
        "vintage_ts",
        "recorded_ts",
        "published_at",
        "announced_date",
    )

    def _parse_vintage_ts_ms(val: Any, col_norm: str) -> Optional[int]:
        if val is None or isinstance(val, bool):
            return None
        if hasattr(val, "item") and not isinstance(val, (str, bytes)):
            try:
                val = val.item()
            except Exception:
                pass
        if isinstance(val, bool):
            return None
        try:
            if pd.isna(val):
                return None
        except (TypeError, ValueError):
            pass
        if isinstance(val, date) and not isinstance(val, datetime):
            return _iso_date_close_ms(val.isoformat(), col_norm)
        if isinstance(val, (int, float)):
            num = float(val)
            if not math.isfinite(num) or num <= 0.0:
                return None
            if col_norm.endswith("_ts_ms") or num >= 1e11:
                return int(round(num))
            if num >= 1e8:
                return int(round(num * 1000.0))
            return None
        if isinstance(val, str):
            s_val = val.strip()
            if not s_val:
                return None
            if col_norm.endswith("_ts_ms") or col_norm.endswith("_ts"):
                try:
                    num = float(s_val)
                    if not math.isfinite(num) or num <= 0.0:
                        return None
                    if col_norm.endswith("_ts_ms") or num >= 1e11:
                        return int(round(num))
                    if num >= 1e8:
                        return int(round(num * 1000.0))
                    return None
                except ValueError:
                    pass
            if len(s_val) == 10 and s_val[4] == "-" and s_val[7] == "-":
                try:
                    return _iso_date_close_ms(s_val, col_norm)
                except ValueError:
                    return None
        try:
            ts_v = pd.Timestamp(val)
        except (TypeError, ValueError):
            return None
        if pd.isna(ts_v):
            return None
        if ts_v.tzinfo is not None:
            ts_v = ts_v.tz_convert("UTC")
        else:
            ts_v = ts_v.tz_localize("UTC")
        ms = int(round(ts_v.timestamp() * 1000.0))
        return ms if ms > 0 else None

    unlock_events: List[UnlockScheduleEvent] = []
    skipped_unverified_vintage_unlocks = 0
    unlocks_dir = base / "data" / "unlocks"
    insiders_dir = unlocks_dir / "insiders"
    insider_syms = {canonical_symbol(p.stem) for p in insiders_dir.glob("*.parquet")} if insiders_dir.is_dir() else set()
    if unlocks_dir.is_dir():
        for p in sorted(unlocks_dir.glob("*.parquet")):
            sym = canonical_symbol(p.stem)
            if not sym:
                continue
            try:
                df = pd.read_parquet(p)
            except Exception:
                continue
            if df.empty or "unlocked" not in df.columns:
                continue

            col_lookup = {str(col).strip().lower(): col for col in df.columns}
            vintage_col: Optional[Any] = None
            vintage_col_norm: str = ""
            for cand in _VINTAGE_TS_COLS:
                if cand in col_lookup:
                    vintage_col = col_lookup[cand]
                    vintage_col_norm = cand
                    break
            if vintage_col is None:
                # Fail-closed: vintage-free unlock schedule cannot establish point-in-time
                # observation history; skip cleanly without fabricating announced_ts_ms.
                skipped_unverified_vintage_unlocks += 1
                continue

            idx = pd.to_datetime(df.index, errors="coerce")
            if getattr(idx, "tz", None) is not None:
                idx = idx.tz_convert("UTC").tz_localize(None)
            u_num = pd.to_numeric(df["unlocked"], errors="coerce").to_numpy()
            v_raw = df[vintage_col].tolist()

            by_date: Dict["pd.Timestamp", Tuple[int, float]] = {}
            for ts_i, u_i, raw_v in zip(idx, u_num, v_raw):
                if pd.isna(ts_i):
                    continue
                if isinstance(u_i, bool) or pd.isna(u_i):
                    continue
                u_f = float(u_i)
                if not math.isfinite(u_f) or u_f < 0.0:
                    continue
                v_ts_ms = _parse_vintage_ts_ms(raw_v, vintage_col_norm)
                if v_ts_ms is None:
                    continue
                # Enforce point-in-time cutoff strictly against the row's vintage timestamp
                if cutoff_ms is not None and v_ts_ms > cutoff_ms:
                    continue
                d_floor = pd.Timestamp(ts_i).floor("D")
                prev_rec = by_date.get(d_floor)
                if prev_rec is None or v_ts_ms >= prev_rec[0]:
                    by_date[d_floor] = (v_ts_ms, u_f)

            if len(by_date) < 2:
                continue
            ordered = sorted(by_date.items(), key=lambda kv: kv[0])
            for k in range(1, len(ordered)):
                prev_u = ordered[k - 1][1][1]
                ts_d, (v_ts_ms, cur_u) = ordered[k]
                if prev_u <= 0.0:
                    continue
                frac = (cur_u - prev_u) / prev_u
                if not math.isfinite(frac):
                    continue
                pct_val = frac * 100.0
                if pct_val >= min_unlock_pct_circulating:
                    u_iso = pd.Timestamp(ts_d).date().isoformat()
                    u_close_ms = _iso_date_close_ms(u_iso, "unlock_date")
                    ann_ts_ms = int(v_ts_ms)
                    ann_date_iso = datetime.fromtimestamp(
                        (ann_ts_ms - 1) / 1000.0, tz=timezone.utc
                    ).date().isoformat()
                    unlock_events.append(
                        UnlockScheduleEvent(
                            coin=sym,
                            unlock_date=u_iso,
                            announced_date=ann_date_iso,
                            unlock_pct_circulating=round(pct_val, 4),
                            is_insider=(sym in insider_syms),
                            source="data/unlocks",
                            announced_ts_ms=ann_ts_ms,
                            unlock_ts_ms=u_close_ms,
                            is_realized_ex_post=(ann_ts_ms >= u_close_ms),
                        )
                    )

    if not close_map:
        return MemeEventPanel(
            dates=(),
            coins=(),
            closes={},
            qvol_usd={},
            funding_daily={},
            unlock_events=tuple(unlock_events),
            meme_coins=(),
            venue=venue,
            provenance="ON_DISK_EMPTY",
            sector_source=sector_source,
            skipped_unverified_vintage_unlocks=skipped_unverified_vintage_unlocks,
        )

    all_idx = sorted({d for s in close_map.values() for d in s.index})
    date_strs = tuple(pd.Timestamp(d).date().isoformat() for d in all_idx)
    dt_index = pd.DatetimeIndex(all_idx)
    coins_sorted = tuple(sorted(close_map.keys()))

    def _to_opt_tuple(s: Optional["pd.Series"]) -> Tuple[Optional[float], ...]:
        if s is None:
            return tuple(None for _ in range(len(dt_index)))
        al = s.reindex(dt_index)
        return tuple(float(v) if (pd.notna(v) and math.isfinite(float(v))) else None for v in al.to_numpy())

    closes_out = {c: _to_opt_tuple(close_map.get(c)) for c in coins_sorted}
    highs_out = {c: _to_opt_tuple(high_map.get(c)) for c in coins_sorted}
    lows_out = {c: _to_opt_tuple(low_map.get(c)) for c in coins_sorted}
    qvol_out = {c: _to_opt_tuple(qvol_map.get(c)) for c in coins_sorted}
    fund_out = {c: _to_opt_tuple(fund_map.get(c)) for c in coins_sorted}

    matched_memes = tuple(sorted(c for c in coins_sorted if c in meme_syms and c not in HEDGE_COINS))
    return MemeEventPanel(
        dates=date_strs,
        coins=coins_sorted,
        closes=closes_out,
        qvol_usd=qvol_out,
        funding_daily=fund_out,
        unlock_events=tuple(unlock_events),
        meme_coins=matched_memes,
        highs=highs_out,
        lows=lows_out,
        venue=venue,
        provenance="ON_DISK_RESEARCH_PANEL",
        arrival_lag_days=0,
        sector_source=sector_source,
        skipped_unverified_vintage_unlocks=skipped_unverified_vintage_unlocks,
    )


# ---------------------------------------------------------------------------
# 10. Full Institutional Summary Builder
# ---------------------------------------------------------------------------
def build_meme_event_summary(
    panel: Optional[MemeEventPanel] = None,
    config: Optional[MemeEventConfig] = None,
    *,
    seed: int = 20261123,
    n_bars: int = 365,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete institutional benchmark summary & cryptographic SHA-256 seal."""
    assert_paper_shadow_only(live=live)
    p = panel if panel is not None else build_meme_event_fixture_panel(n_bars=n_bars, seed=seed)
    cfg = config or MemeEventConfig(venue=p.venue)

    # 1. Baseline causal simulation & 1-day-late stress
    base_sim = simulate_meme_event_engine(p, cfg, cost_mult=1.0, signal_lag=0, live=False)
    lag1_sim = simulate_meme_event_engine(p, cfg, cost_mult=1.0, signal_lag=1, live=False)

    # 2. Execution cost stress (1.0x / 1.5x / 2.0x / 3.0x + exact breakeven)
    cost_stress = run_meme_cost_stress(p, cfg, multipliers=DEFAULT_COST_MULTIPLIERS, live=False)

    # 3. Almgren-Chriss AUM capacity decay ($100k -> $250M) using turnover-weighted effective meme ADV
    eff_adv = max(
        5_000_000.0,
        float(base_sim["slippage_diagnostics"].get("turnover_weighted_adv_usd", 25_000_000.0)),
    )
    capacity_decay = compute_meme_aum_capacity_decay(
        base_sim["daily_gross_returns"],
        annual_turnover=base_sim["annual_turnover"],
        base_fee_bp=cfg.resolved_taker_fee_bp(p.venue),
        base_slippage_bp=base_sim["slippage_diagnostics"]["turnover_weighted_slippage_bp"],
        effective_adv_usd=eff_adv,
        asset_daily_vol=0.075,
        aum_tiers_usd=DEFAULT_AUM_TIERS_USD,
    )

    # 4. Pre-specified 8-config parameter grid spanning deadband/turnover & carry/trend balance
    #    for CSCV PBO & Purged Walk-Forward OOS (purge=5, embargo=5)
    grid_specs: Tuple[Tuple[str, float, float, float, float, float], ...] = (
        ("balanced_db05_bz185", 0.40, 0.30, 0.30, 0.005, 1.85),
        ("balanced_db08_bz185", 0.40, 0.30, 0.30, 0.008, 1.85),
        ("carry_tilt_db05_bz185", 0.55, 0.20, 0.25, 0.005, 1.85),
        ("fade_tilt_db05_bz165", 0.35, 0.20, 0.45, 0.005, 1.65),
        ("trend_tilt_db01_bz240", 0.15, 0.65, 0.20, 0.001, 2.40),
        ("trend_heavy_db00_bz280", 0.10, 0.80, 0.10, 0.000, 2.80),
        ("slow_rebal_db20_bz220", 0.30, 0.45, 0.25, 0.020, 2.20),
        ("churn_db00_bz130", 0.20, 0.50, 0.30, 0.000, 1.30),
    )
    grid_returns: List[Tuple[str, List[float]]] = []
    for label, cw, tw, fw, db, bz in grid_specs:
        g_cfg = MemeEventConfig(
            starting_capital_usd=cfg.starting_capital_usd,
            venue=p.venue,
            meme_carry_weight=cw,
            meme_trend_weight=tw,
            meme_fade_weight=fw,
            meme_rebalance_deadband=db,
            meme_blowoff_z=bz,
        )
        g_sim = simulate_meme_event_engine(p, g_cfg, cost_mult=1.0, signal_lag=0, live=False)
        grid_returns.append((label, g_sim["daily_net_returns"]))

    cscv_pbo = compute_cscv_pbo([r for _, r in grid_returns], n_splits=8)
    purged_wf = run_meme_purged_walk_forward_oos(
        grid_returns,
        n_folds=5,
        min_train_frac=0.30,
        purge_bars=5,
        embargo_bars=5,
    )

    # 5. All 7 Historical Crypto Crisis Stress Replay
    seven_crises = run_seven_crisis_meme_stress(cfg, seed=seed, live=False)

    # 6. Mandatory Lookahead Shuffling Proof + Sign-Randomized Null Control
    lookahead_audit = verify_meme_lookahead_invariance(p, cfg, seed=seed, n_null_trials=12, live=False)

    payload_no_hash: Dict[str, Any] = {
        "engine": "meme_listing_unlock_alpha",
        "wave": "WAVE_17_ENGINE_2",
        "schema_version": SCHEMA_VERSION,
        "display_name": "Meme Velocity, New-Listing Lifecycle Decay & Cliff Token-Unlock Event Alpha",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "venue": p.venue,
        "provenance": p.provenance,
        "sector_source": p.sector_source,
        "n_bars": base_sim["n_bars"],
        "n_coins": base_sim["n_coins"],
        "n_meme_coins": base_sim["n_meme_coins"],
        "sleeves": list(SLEEVE_NAMES),
        "accounting": base_sim["accounting"],
        "baseline": {
            "net_metrics": base_sim["net_metrics"],
            "gross_metrics": base_sim["gross_metrics"],
            "total_trades": base_sim["total_trades"],
            "total_turnover": base_sim["total_turnover"],
            "annual_turnover": base_sim["annual_turnover"],
            "day_late_sharpe": lag1_sim["net_metrics"]["sharpe"],
            "day_late_return": lag1_sim["net_metrics"]["cumulative_return"],
            "prefix_sha256_16": base_sim["prefix_sha256_16"],
        },
        "slippage_diagnostics": base_sim["slippage_diagnostics"],
        "sleeve_attribution": base_sim["sleeve_attribution"],
        "orthogonality": base_sim["orthogonality"],
        "cost_stress": cost_stress,
        "capacity_decay": capacity_decay,
        "purged_walk_forward_oos": purged_wf,
        "cscv_pbo": cscv_pbo,
        "dsr_discipline": {
            "n_trials": FIRM_REGISTRY_TRIALS,
            "firm_sr_sd": FIRM_SR_SD,
            "net_sharpe": base_sim["net_metrics"]["sharpe"],
            "psr": base_sim["net_metrics"]["psr"],
            "dsr": base_sim["net_metrics"]["dsr"],
            "expected_max_sharpe_ann": base_sim["net_metrics"]["expected_max_sharpe_ann"],
        },
        "seven_crisis_stress": seven_crises,
        "lookahead_audit": lookahead_audit,
    }

    seal = hashlib.sha256(
        dumps_strict_json({"domain": SCHEMA_VERSION, "payload": payload_no_hash}).encode("utf-8")
    ).hexdigest()
    out = _sanitize_json(payload_no_hash)
    out["summary_sha256"] = seal
    return out


__all__ = [
    "WAVE33_INFRA_UPGRADED",
    "apply_wave33_infra_overlay",
    "EXECUTION_MODE",
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "live_order_capable",
    "FEE_SCHEDULE_VERIFIED",
    "fee_schedule_verified",
    "CANDIDATE_STATUS",
    "ADVISORY_ONLY",
    "SCHEMA_VERSION",
    "FIRM_REGISTRY_TRIALS",
    "FIRM_SR_SD",
    "HL_PERP_TAKER_BP",
    "BINANCE_PERP_TAKER_BP",
    "VENUE_TAKER_BP",
    "SLIP_REF_BP",
    "SLIP_REF_USD",
    "SLIP_MIN_BP",
    "SLIP_MAX_BP",
    "DELIST_HAIRCUT_FRAC",
    "ADL_SHOCK_THRESHOLD",
    "ADL_HAIRCUT_FRAC",
    "HARD_MAX_MEME_COIN_CAP",
    "HARD_MAX_MEME_GROSS_CAP",
    "HARD_MAX_TOTAL_GROSS_CAP",
    "DEFAULT_AUM_TIERS_USD",
    "DEFAULT_COST_MULTIPLIERS",
    "CANONICAL_MEME_COINS",
    "SLEEVE_NAMES",
    "CRISIS_SCENARIO_SPECS",
    "UnlockScheduleEvent",
    "MemeEventPanel",
    "MemeEventConfig",
    "assert_paper_shadow_only",
    "dumps_strict_json",
    "canonical_symbol",
    "contract_unit_multiplier",
    "inverse_liquidity_slippage_bp",
    "compute_psr_dsr",
    "compute_return_metrics",
    "compute_meucci_enb",
    "compute_cscv_pbo",
    "run_meme_purged_walk_forward_oos",
    "compute_meme_aum_capacity_decay",
    "simulate_meme_event_engine",
    "verify_meme_lookahead_invariance",
    "run_meme_cost_stress",
    "run_seven_crisis_meme_stress",
    "build_meme_event_fixture_panel",
    "load_meme_event_panel_from_disk",
    "build_meme_event_summary",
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
    """Gate M8 listing longs and M10 unlock shorts on a public event snapshot.

    M8 uses time since announcement and runs through the listing open.
    M10 uses the lead into the unlock and requires positive G2 team-to-
    exchange inflow. Bubblemap concentration is a fraction.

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

    def integer(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not int:
            raise ValueError(key)
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def flag(key):
        value = snapshot[key]
        if type(value) is not bool:
            raise ValueError(key)
        return value

    try:
        mechanism = snapshot["mechanism"]
        if type(mechanism) is not str or mechanism not in ("M8", "M10"):
            raise ValueError("mechanism")
        shield_pass = flag("shield_pass")
        share = number("bubblemap_share", 0, 1)
        announced = integer("announced_ms", 0)
        effective = integer("effective_ms", 0)
        window = integer("timing_window_ms", 1)
        if not shield_pass:
            return {"allowed": False, "reason": "MEME_SHIELD"}
        if share > Decimal("0.30"):
            return {"allowed": False, "reason": "BUBBLEMAP_CONCENTRATION"}
        offset = effective - now_ms
        if announced > observed or effective < announced:
            return {"allowed": False, "reason": f"{mechanism}_TIMING"}
        if mechanism == "M8":
            if now_ms - announced > window or offset < 0:
                return {"allowed": False, "reason": "M8_TIMING"}
            return {"allowed": True, "reason": "PASS", "signal_side": 1, "event_offset_ms": offset}
        inflow = number("team_exchange_inflow", 0)
        if not 0 < offset <= window:
            return {"allowed": False, "reason": "M10_TIMING"}
        if inflow == 0:
            return {"allowed": False, "reason": "G2_INFLOW_REQUIRED"}
        return {"allowed": True, "reason": "PASS", "signal_side": -1, "event_offset_ms": offset}
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
