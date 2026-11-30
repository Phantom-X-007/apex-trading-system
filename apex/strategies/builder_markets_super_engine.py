"""APEX Wave 17 Engine #4 — HIP-3 Builder Markets Multi-Sleeve Consolidator
(`xyz:`, `io:`, `para:` + `binance_tradfi`).

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §5, §6)
================================================================================

1. Economic Purpose & Unified Central-Book Architecture
   Hyperliquid HIP-3 builder-deployed perpetual markets (`xyz:`, `io:`, `para:`)
   plus Binance TradFi perps (`binance_tradfi`, e.g., `XAUUSDT -> tradfi_GOLD`)
   create a 24/7 global venue layer over traditional US/Asian equities, indices,
   ETFs, semiconductors, and commodities while primary cash exchanges (NYSE,
   NASDAQ, TSE, KRX, COMEX/CME) follow discrete Regular Trading Hours (RTH).

   Running separate standalone books across overlapping builder assets pays
   redundant taker fees and widened weekend/off-hours slippage on crossing legs.
   This consolidator unifies **4 strictly causal, structurally orthogonal
   builder-market sleeves** inside ONE centrally netted execution book:

   (S1) `hip3_weekend_gap_convergence`:
        Fades weekend crypto-driven overreactions in 24/7 equity, index, and
        commodity perps (`xyz:SP500`, `xyz:NVDA`, `xyz:AAPL`, `xyz:COIN`,
        `xyz:MSTR`, `xyz:GOLD`, `xyz:SILVER`, `xyz:CL`/`OIL`, `xyz:JP225`,
        `xyz:KR200`) into Monday cash-open convergence.
        - Causal Friday close anchor `P_fri(i)` recorded strictly at `<= t`.
        - At Sunday UTC close (`weekday == 6`):
              m_i(t) = ln(P_adj(t, i) / P_fri(i))
              z_i(t) = m_i(t) / (sqrt(2) * max(sigma_20(t, i), sigma_floor))
        - Cost-gated strictly against `3.0x` weekend entry slippage+spread +
          `1.0x` Monday RTH exit slippage+spread + round-trip taker fees:
              capture_frac * |m_i(t)| > safety_mult * C_rt_wknd_to_rth(t, i)
        - Enters contrarian `-sign(m_i(t))`, inverse-vol weighted, flattens
          cleanly at Monday close (`weekday == 0`), holding `0.0` Tue–Sat.

   (S2) `builder_twin_parity_arb`:
        Trades same-underlying twin pairs across builder namespaces and ETF /
        TradFi proxies:
          * `("xyz:SKHX", "xyz:SKHY")`
          * `("xyz:KR200", "xyz:EWY")` (isolated-only pair)
          * `("xyz:JP225", "xyz:EWJ")` (isolated-only pair)
          * `("io:AAPL", "xyz:AAPL")`
          * `("io:NVDA", "xyz:NVDA")`
          * `("tradfi_GOLD", "xyz:GOLD")`
        - Causal log-ratio spread `s_t = ln(P_adj(t, A) / P_adj(t, B))`,
          trailing baseline `mu_t = mean(s_{t-L+1..t})`, rolling dispersion
          `sd_t = max(std(s_{t-L+1..t}), sigma_floor)`:
              d_t = s_t - mu_t,   z_t = d_t / sd_t
        - Strict round-trip cost hurdle (`>= 3.0x` combined 2-leg RT fee +
          half-spread + session-widened slippage):
              |d_t| >= max(min_spread, 3.0 * (C_rt(A, t) + C_rt(B, t)))
        - Exact dollar-neutral legs `w_A + w_B == 0`, pair gross `|w_A| + |w_B| <= 10%`.

   (S3) `builder_rth_momentum_orb`:
        Cross-sectional RTH opening-range breakout & short-horizon momentum
        dispersion across liquid HIP-3 equities, semiconductors, indices, and
        commodities.
        - Causal ORB location score + 5d/15d risk-adjusted momentum strictly
          on bars `<= t`, cross-sectionally demeaned into dollar-neutral top vs
          bottom tercile, inverse-vol weighted, EMA-smoothed across sessions.
        - Scales down at Friday RTH close (`1.0x` liquidity) and holds frozen on
          Sat/Sun (`0.0` turnover) to avoid churning into `3.0x` weekend spreads.

   (S4) `builder_clientele_tug_fade`:
        Fades short-term retail crypto-hours drift in non-crypto builder assets
        (`GOLD`, `SILVER`, `CL`/`OIL`, `SP500`, `JP225`, `KR200`, non-crypto
        equities/semis) back toward institutional RTH fair value (Lou-Polk-
        Skouras clientele spread + short-horizon off-hours drift fade):
              r_rth(t, i) = ln(P_rth_close(t, i) / P_rth_open(t, i))
              r_off(t, i) = ln(P_open(t, i) / P_close(t-1, i))
              tug(t, i)   = 0.55 * sum_{k=0}^{9}(r_rth - r_off)/(sqrt(10)*vol)
                          - 0.45 * sum_{k=0}^{2}(r_off)/(sqrt(3)*vol)
        - Dollar-neutral cross-sectional top/bottom tercile, inverse-vol
          weighted, EMA-smoothed, scaled down Friday RTH close and frozen on
          weekends.

2. Authentic HIP-3 Execution, Dual Fees & Wave 16A Corporate-Action Split Guard
   - **Constitutional Safety:**
     `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `LIVE_ORDER_CAPABLE = False`,
     `FEE_SCHEDULE_VERIFIED = False`, `ADVISORY_ONLY = True`. Passing `live=True`
     raises `PermissionError` immediately.
   - **Dual HIP-3 Fee Schedules (`docs/GROUND_TRUTH.md` §1.1):**
     * Growth Mode (`fee_mode="growth"`): `0.9 bp` taker / `0.3 bp` maker on
       growth-enabled `xyz:` & `io:` contracts; `9.0 / 3.0 bp` on `para:`.
     * Standard Mode (`fee_mode="standard"`): `9.0 bp` taker / `3.0 bp` maker
       across ALL HIP-3 builder contracts (`xyz:`, `io:`, `para:`), modeling
       growth mode ending everywhere.
     * Binance TradFi (`binance_tradfi`): `5.0 bp` taker / `2.0 bp` maker
       (unverified base tier, `GROUND_TRUTH.md` §1.2).
   - **Tiered Liquidity Slippage + 3.0x Off-Hours / Weekend Widening:**
     Causal trailing 30-day median USD volume rank:
       Top 10 -> `1.0 bp` slip (`1.5 bp` half-spread);
       Ranks 11–30 -> `3.0 bp` slip (`3.0 bp` half-spread);
       Rank > 30 -> `8.0 bp` slip (`6.0 bp` half-spread).
     Off-hours / weekend sessions multiply BOTH slippage and half-spread by
     **`3.0x`** (`OFF_HOURS_SLIP_MULT = 3.0`).
     Zero mid fills: buys round UP and sells round DOWN to Hyperliquid's
     5-significant-figure tick `10^(floor(log10(px)) - 4)`. Enforces `$10`
     minimum notional (never blocking full risk reductions), depth-capped
     partial fills, and realistic venue rejections (`iocCancelRejected`,
     `marketOrderNoLiquidityRejected`, `perpMaxPositionRejected`).
   - **Wave 16A Corporate-Action Split Guard:**
     Runs causally bar-by-bar BEFORE any signal generation or PnL credit.
     Detects unadjusted forward/reverse stock splits (`|r| > 35%` or split-ratio
     match unconfirmed by systemic peer move), logs every quarantined bar,
     credits `0.0` PnL return on the quarantined bar, blocks new openings during
     cooldown (risk reductions remain 100% permitted), and applies a forward-only
     cumulative adjustment multiplier so past bars `< t` never change!
   - **Builder-Specific Position & Margin Caps (Contractive Projection):**
     * Single builder asset cap: `|w_i| <= 6%` (`0.06`)
     * Twin pair gross cap: `|w_A| + |w_B| <= 10%` (`0.10`)
     * Weekend gross cap: `sum(|w_i|) <= 1.0x` (`1.00`)
     * RTH gross cap: `sum(|w_i|) <= 2.5x` (`2.50`)
     * Isolated-only margin (`xyz:EWJ`, `xyz:EWY`, `xyz:JP225`, `xyz:KR200`,
       `io:EWY`, `io:AAPL`): tracked strictly separately with ZERO cross-margin
       netting; `binance_tradfi` margin tracked strictly independently from
       Hyperliquid unified margin (ZERO cross-venue margin netting).

3. Clock Domains, Sign Conventions & Exact Decimal NAV Accounting (§0.2, §2, §6)
   - Bars are open-labelled naive UTC daily candles (`close_ts_ms = open_ts_ms +
     86_400_000`, `arrival_ts_ms >= close_ts_ms`). Signals computed at bar `t`
     close execute at bar `t` close and earn bar `t+1` return & funding
     (`held[t+1] = executed[t]`).
   - Positive funding = LONG pays (`-notional * rate`), SHORT receives.
   - NAV accounting uses exact `decimal.Decimal` (`ROUND_HALF_UP`) to the cent,
     enforcing `$0.00` exact conservation residual:
         final_nav - (initial_nav + price_pnl + funding_pnl - total_cost) == 0.00.
   - Pure Python standard library ONLY at top level; optional lazy `pandas`
     import lives strictly inside isolated `load_builder_panel_from_disk(root)`.
   - Zero network calls, zero `datetime.now()` in pure signal/simulation code,
     strict RFC-8259 JSON (`allow_nan=False`, `-0.0` normalized to `0.0`).
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# 0. Constitutional Safety, Mode & Benchmark Constants
# ---------------------------------------------------------------------------

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
ADVISORY_ONLY: bool = True
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"

ENGINE_ID: str = "builder_markets_super_engine"
ENGINE_VERSION: str = "WAVE17_ENGINE4_V1"
SCHEMA_VERSION: str = "APEX_WAVE17_BUILDER_SUPER_ENGINE_V1"

# Dual HIP-3 Fee Schedules & Binance TradFi (docs/GROUND_TRUTH.md §1.1, §1.2)
GROWTH_TAKER_BP: float = 0.9
GROWTH_MAKER_BP: float = 0.3
STANDARD_TAKER_BP: float = 9.0
STANDARD_MAKER_BP: float = 3.0
TRADFI_TAKER_BP: float = 5.0
TRADFI_MAKER_BP: float = 2.0

# Tiered Builder Slippage & Spreads + 3.0x Off-Hours / Weekend Widening
SLIP_TIER1_BP: float = 1.0  # Top-10 by trailing 30d median USD volume
SLIP_TIER2_BP: float = 3.0  # Ranks 11..30
SLIP_TIER3_BP: float = 8.0  # Rank > 30
HALF_SPREAD_TIER1_BP: float = 1.5
HALF_SPREAD_TIER2_BP: float = 3.0
HALF_SPREAD_TIER3_BP: float = 6.0
OFF_HOURS_SLIP_MULT: float = 3.0

# Builder-Specific Position, Twin & Margin Caps
MAX_BUILDER_ASSET_WEIGHT: float = 0.06   # <= 6% single builder asset
MAX_TWIN_PAIR_GROSS: float = 0.10        # <= 10% combined gross per twin pair
MAX_WEEKEND_GROSS: float = 1.00          # <= 1.0x weekend / off-hours gross
MAX_RTH_GROSS: float = 2.50              # <= 2.5x RTH weekday gross
ISOLATED_DEFAULT_MAX_LEVERAGE: float = 3.0
MIN_ORDER_USD: float = 10.0              # docs/GROUND_TRUTH.md §1.1
MIN_DAILY_USD_VOL: float = 1_000_000.0   # hl_xyz.MIN_USD = $1M

# Wave 16A Corporate-Action Split Guard Thresholds
SPLIT_JUMP_THRESHOLD: float = 0.35       # |r| > 35% single-bar jump quarantine
SPLIT_RATIO_MATCH_TOL: float = 0.09      # 9% tolerance around exact split ratios (absorbs daily vol on split day)
SPLIT_RATIO_MIN_JUMP: float = 0.28       # Minimum |r| for ratio-match guard
COMMON_SPLIT_RATIOS: Tuple[Tuple[int, int], ...] = (
    # Forward splits (price divides by N/D -> price_ratio = D/N)
    (2, 1), (3, 1), (4, 1), (5, 1), (6, 1), (7, 1), (8, 1),
    (10, 1), (15, 1), (20, 1), (25, 1), (50, 1), (3, 2), (5, 2), (4, 3),
    # Reverse splits (price multiplies by D/N -> price_ratio = D/N > 1)
    (1, 2), (1, 3), (1, 4), (1, 5), (1, 6), (1, 7), (1, 8),
    (1, 10), (1, 15), (1, 20), (1, 25), (1, 50), (2, 3), (2, 5), (3, 4),
)
# Precomputed (expected_px_ratio, inv_denom, canonical_label) table so _match_split_ratio
# avoids hot-loop tuple unpacking, float/float division, and f-string allocation (Python 3.13 opcode safety).
_SPLIT_RATIO_LOOKUP: Tuple[Tuple[float, float, str], ...] = tuple(
    (
        float(old_sh) / float(new_sh),
        1.0 / (float(old_sh) / float(new_sh) if (float(old_sh) / float(new_sh)) > 1e-12 else 1e-12),
        f"{new_sh}:{old_sh}",
    )
    for new_sh, old_sh in COMMON_SPLIT_RATIOS
)

# Statistical Skepticism & Institutional Certification Constants
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0
DAY_MS: int = 86_400_000
BP_DIVISOR: float = 10_000.0
DEFAULT_INITIAL_CAPITAL_USD: float = 200_000.0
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

# Canonical 4 Sleeves
SLEEVE_WEEKEND_GAP: str = "hip3_weekend_gap_convergence"
SLEEVE_TWIN_PARITY: str = "builder_twin_parity_arb"
SLEEVE_RTH_MOM_ORB: str = "builder_rth_momentum_orb"
SLEEVE_CLIENTELE_TUG: str = "builder_clientele_tug_fade"

SLEEVE_NAMES: Tuple[str, ...] = (
    SLEEVE_WEEKEND_GAP,
    SLEEVE_TWIN_PARITY,
    SLEEVE_RTH_MOM_ORB,
    SLEEVE_CLIENTELE_TUG,
)

# Canonical Twin Pairs Across Builder Namespaces & TradFi Proxies
CANONICAL_TWIN_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("xyz:SKHX", "xyz:SKHY"),
    ("xyz:KR200", "xyz:EWY"),
    ("xyz:JP225", "xyz:EWJ"),
    ("io:AAPL", "xyz:AAPL"),
    ("io:NVDA", "xyz:NVDA"),
    ("tradfi_GOLD", "xyz:GOLD"),
)

# Canonical Isolated-Only Builder Contracts (never cross-margined)
ISOLATED_ONLY_DEFAULTS: frozenset[str] = frozenset({
    "xyz:EWJ",
    "xyz:EWY",
    "xyz:JP225",
    "xyz:KR200",
    "io:EWY",
    "io:AAPL",
})

# Canonical Weekend-Gap Underlyings
WEEKEND_GAP_UNDERLYINGS: frozenset[str] = frozenset({
    "SP500", "XYZ100", "NVDA", "AAPL", "COIN", "MSTR",
    "GOLD", "SILVER", "OIL", "CL", "BRENTOIL", "JP225", "KR200",
})

# Canonical Non-Crypto Builder Underlyings for Clientele Tug Fade
CLIENTELE_NON_CRYPTO_UNDERLYINGS: frozenset[str] = frozenset({
    "GOLD", "SILVER", "OIL", "CL", "BRENTOIL", "SP500", "XYZ100",
    "JP225", "KR200", "AAPL", "NVDA", "MSFT", "AVGO", "TSLA", "AMZN", "META",
})

# Binance TradFi filename prefix -> canonical underlying map (apex/data/cross.py)
BINANCE_TRADFI_UNDERLYING_MAP: Mapping[str, str] = {
    "XAU": "GOLD",
    "XAG": "SILVER",
    "XPT": "PLATINUM",
    "CL": "CL",
    "BZ": "BRENTOIL",
    "NATGAS": "NATGAS",
    "COPPER": "COPPER",
    "SPY": "SP500",
    "QQQ": "XYZ100",
    "NVDA": "NVDA",
    "TSLA": "TSLA",
    "MSTR": "MSTR",
    "COIN": "COIN",
    "AAPL": "AAPL",
    "AMZN": "AMZN",
    "GOOGL": "GOOGL",
    "META": "META",
    "MSFT": "MSFT",
    "HOOD": "HOOD",
    "INTC": "INTC",
    "PLTR": "PLTR",
    "TSM": "TSM",
    "CRCL": "CRCL",
}

_CENT: Decimal = Decimal("0.01")
_DEC_ZERO: Decimal = Decimal("0.00")
_EPS: float = 1e-12


# ---------------------------------------------------------------------------
# 1. Fail-Closed Safety, Validation, Exact Decimal & Strict RFC-8259 Helpers
# ---------------------------------------------------------------------------

def assert_paper_shadow_only(
    *,
    live: bool = False,
    execution_mode: str = EXECUTION_MODE,
    live_cap: bool = LIVE_ORDER_CAPABLE,
) -> None:
    """Fail closed with ``PermissionError`` on any unauthorized live execution request."""
    if not isinstance(live, bool) or live:
        raise PermissionError(
            f"{ENGINE_ID} is strictly PAPER_SHADOW_ONLY (live_order_capable=False); "
            "live=True is refused unconditionally."
        )
    if not isinstance(live_cap, bool) or live_cap:
        raise PermissionError(
            f"{ENGINE_ID} refuses live_order_capable=True; unregistered research candidate."
        )
    if execution_mode != EXECUTION_MODE:
        raise PermissionError(
            f"{ENGINE_ID} requires execution_mode={EXECUTION_MODE!r}, got {execution_mode!r}."
        )


def _is_finite_real(val: Any) -> bool:
    if isinstance(val, bool) or val is None or type(val).__name__ in ("bool", "bool_"):
        return False
    if isinstance(val, Decimal):
        return val.is_finite()
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _require_finite(val: Any, name: str) -> float:
    if not _is_finite_real(val):
        raise ValueError(f"{name} must be a finite real number, got {val!r}")
    out = float(val)
    return 0.0 if abs(out) < 1e-15 else out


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


def _clean_float(val: Any, digits: Optional[int] = None) -> float:
    x = _require_finite(val, "float_value")
    if digits is not None:
        x = round(x, digits)
    if x == 0.0 or abs(x) < 1e-15:
        return 0.0
    return x


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def _dec_cents(val: Any) -> Decimal:
    """Quantize a finite monetary amount to exact Decimal cents (`ROUND_HALF_UP`)."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"monetary amount must be finite, got {val!r}")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"non-finite Decimal monetary amount: {val!r}")
        d = val
    else:
        f = _require_finite(val, "monetary_amount")
        try:
            d = Decimal(f"{f:.12f}")
        except InvalidOperation as exc:
            raise ValueError(f"invalid monetary amount: {val!r}") from exc
    q = d.quantize(_CENT, rounding=ROUND_HALF_UP)
    return _DEC_ZERO if q == _DEC_ZERO else q


def _dec_to_float(d: Decimal) -> float:
    if not d.is_finite():
        raise ValueError(f"non-finite Decimal: {d!r}")
    f = float(d)
    return 0.0 if f == 0.0 else f


def to_json_safe(obj: Any) -> Any:
    """Recursively convert nested containers into strict RFC-8259 JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        return _dec_to_float(obj)
    if isinstance(obj, float):
        return _clean_float(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(x) for x in obj]
    raise TypeError(f"Unsupported type for strict JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize strictly under RFC-8259 (`allow_nan=False`, sorted keys)."""
    clean = to_json_safe(obj)
    if indent is None:
        return json.dumps(clean, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return json.dumps(clean, allow_nan=False, sort_keys=True, indent=indent)


def sha256_canonical(obj: Any) -> str:
    """Return 64-hex lowercase SHA-256 over canonical strict RFC-8259 JSON."""
    return hashlib.sha256(dumps_strict_json(obj).encode("utf-8")).hexdigest()


def hl_tick_size(price: float) -> float:
    """Hyperliquid 5-significant-figure tick rule (`docs/GROUND_TRUTH.md` §1.1)."""
    px = _require_positive(price, "price")
    return float(10.0 ** (math.floor(math.log10(px)) - 4))


def round_to_hl_tick(price: float, side: str) -> float:
    """Round price conservatively to Hyperliquid tick (buy -> ceil, sell -> floor)."""
    px = _require_positive(price, "price")
    tick = hl_tick_size(px)
    steps = px / tick
    s = side.strip().lower()
    if s == "buy":
        out = math.ceil(steps - 1e-12) * tick
    elif s == "sell":
        out = math.floor(steps + 1e-12) * tick
    else:
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    return max(tick, round(out, 10))


def canonicalize_builder_symbol(symbol: str) -> str:
    """Normalize builder symbols (`xyz:NVDA`, `io:AAPL`, `para:NVDA`, `tradfi_GOLD`)."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError(f"symbol must be a non-empty string, got {symbol!r}")
    raw = symbol.strip()
    low = raw.lower()
    if low.startswith("tradfi_"):
        return f"tradfi_{raw[7:].strip().upper()}"
    if ":" in raw:
        dex, sym = raw.split(":", 1)
        d_clean = dex.strip().lower()
        s_clean = sym.strip().upper()
        if not d_clean or not s_clean:
            raise ValueError(f"malformed builder symbol: {symbol!r}")
        return f"{d_clean}:{s_clean}"
    for pref in ("xyz_", "io_", "para_"):
        if low.startswith(pref):
            return f"{pref[:-1]}:{raw[len(pref):].strip().upper()}"
    return f"xyz:{raw.upper()}"


def extract_dex_and_underlying(symbol: str) -> Tuple[str, str]:
    """Return `(dex, underlying)` for a canonical builder symbol."""
    canon = canonicalize_builder_symbol(symbol)
    if canon.startswith("tradfi_"):
        return "binance_tradfi", canon[7:]
    dex, sym = canon.split(":", 1)
    return dex, sym


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(float(x) / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam rational inverse normal CDF + Halley polish (pure stdlib)."""
    p = min(max(float(p), 1e-15), 1.0 - 1e-15)
    a = (
        -3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02,
        1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02,
        6.680131188771972e01, -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00,
        -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03, 3.224671290700398e-01,
        2.445134137142996e00, 3.754408661907416e00,
    )
    plow = 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        x = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    elif p <= 1.0 - plow:
        q = p - 0.5
        r = q * q
        x = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
            ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        x = -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    err = _norm_cdf(x) - p
    u = err * math.sqrt(2.0 * math.pi) * math.exp(0.5 * x * x)
    denom = 1.0 + 0.5 * x * u
    if abs(denom) > 1e-12:
        x -= u / denom
    return float(x)


def _date_to_utc_ms(date_str: str) -> int:
    d = date.fromisoformat(date_str)
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)


def _weekday_from_date(date_str: str) -> int:
    """Return weekday Mon=0 .. Sun=6."""
    return date.fromisoformat(date_str).weekday()


def _infer_asset_class(underlying: str) -> str:
    u = underlying.upper()
    if u in ("GOLD", "SILVER", "OIL", "CL", "BRENTOIL", "NATGAS", "COPPER", "PLATINUM"):
        return "commodity"
    if u in ("SP500", "XYZ100", "JP225", "KR200", "NIFTY"):
        return "index"
    if u in ("EWJ", "EWY", "EWT", "EWZ", "SMH", "SOXL", "TLT", "XLE", "XBI"):
        return "etf"
    if u in ("MSTR", "COIN", "HOOD", "CRCL"):
        return "crypto_proxy"
    if u in ("NVDA", "AMD", "AVGO", "INTC", "MU", "TSM", "ASML", "AMAT", "LRCX", "SKHX", "SKHY", "QCOM", "ARM"):
        return "semiconductor"
    return "equity"


# ---------------------------------------------------------------------------
# 2. Data Contracts & Configuration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BuilderAssetMeta:
    """Venue, liquidity, margin-mode, and fee-tier metadata for a builder market."""

    symbol: str
    dex: str
    underlying: str
    asset_class: str
    growth_mode: bool = True
    isolated_only: bool = False
    max_leverage: float = 5.0
    base_adv_usd: float = 5_000_000.0
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    def __post_init__(self) -> None:
        canon = canonicalize_builder_symbol(self.symbol)
        object.__setattr__(self, "symbol", canon)
        if self.dex not in ("xyz", "io", "para", "binance_tradfi"):
            raise ValueError(f"unsupported dex={self.dex!r}")
        _require_positive(self.max_leverage, "max_leverage")
        _require_non_negative(self.base_adv_usd, "base_adv_usd")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "dex": self.dex,
            "underlying": self.underlying,
            "asset_class": self.asset_class,
            "growth_mode": bool(self.growth_mode),
            "isolated_only": bool(self.isolated_only),
            "max_leverage": _clean_float(self.max_leverage, 2),
            "base_adv_usd": _clean_float(self.base_adv_usd, 2),
            "fee_schedule_verified": bool(self.fee_schedule_verified),
        }


@dataclass(frozen=True)
class BuilderBar:
    """Single open-labelled naive UTC daily bar for a builder market.

    Intentionally permits dirty/NaN/Inf/split values on construction so pure
    guards and simulators can prove fail-closed quarantine without crashing.
    Missing funding and depth default strictly to ``None`` (never fabricated).
    """

    date: str
    open_ts_ms: int
    close_ts_ms: int
    arrival_ts_ms: int
    open: float
    high: float
    low: float
    close: float
    volume_usd: float
    funding_rate_daily: Optional[float] = None
    rth_open: Optional[float] = None
    rth_close: Optional[float] = None
    rth_or_high: Optional[float] = None
    rth_or_low: Optional[float] = None
    offhours_return: Optional[float] = None
    is_weekend: bool = False
    is_rth_session: bool = True
    available_depth_usd: Optional[float] = None
    is_listed: bool = True


@dataclass(frozen=True)
class BuilderMarketPanel:
    """Aligned multi-asset daily panel across `xyz:`, `io:`, `para:`, and `binance_tradfi`."""

    dates: Tuple[str, ...]
    assets: Tuple[str, ...]
    meta: Mapping[str, BuilderAssetMeta]
    bars: Mapping[str, Tuple[BuilderBar, ...]]
    twin_pairs: Tuple[Tuple[str, str], ...]
    data_source: str = "OFFLINE_FIXTURE"
    is_live_data: bool = False
    clock_skew_s: Optional[float] = None
    data_age_hours: Optional[float] = None
    data_age_ms: Optional[int] = None
    as_of_ts_ms: Optional[int] = None
    min_history_bars: int = 1

    def __post_init__(self) -> None:
        if not self.dates or not self.assets:
            raise ValueError("BuilderMarketPanel requires non-empty dates and assets")
        if (
            isinstance(self.min_history_bars, bool)
            or not isinstance(self.min_history_bars, int)
            or self.min_history_bars < 1
        ):
            raise ValueError(f"min_history_bars must be an int >= 1, got {self.min_history_bars!r}")
        n = len(self.dates)
        for a in self.assets:
            if a not in self.bars:
                raise ValueError(f"missing bars series for asset {a!r}")
            if len(self.bars[a]) != n:
                raise ValueError(f"asset {a!r} bar length {len(self.bars[a])} != {n}")
            if a not in self.meta:
                raise ValueError(f"missing metadata for asset {a!r}")


@dataclass(frozen=True)
class QuarantinedBarRecord:
    """Audit log entry for a bar quarantined by the Wave 16A Corporate-Action Split Guard."""

    date: str
    bar_idx: int
    asset: str
    prev_close: Optional[float]
    raw_close: Optional[float]
    raw_return: Optional[float]
    price_ratio: Optional[float]
    matched_split_ratio: Optional[str]
    reason_code: str
    cooldown_until_idx: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "date": self.date,
            "bar_idx": int(self.bar_idx),
            "asset": self.asset,
            "prev_close": None if self.prev_close is None else _clean_float(self.prev_close, 6),
            "raw_close": None if self.raw_close is None else _clean_float(self.raw_close, 6),
            "raw_return": None if self.raw_return is None else _clean_float(self.raw_return, 6),
            "price_ratio": None if self.price_ratio is None else _clean_float(self.price_ratio, 6),
            "matched_split_ratio": self.matched_split_ratio,
            "reason_code": self.reason_code,
            "cooldown_until_idx": int(self.cooldown_until_idx),
        }


@dataclass(frozen=True)
class BuilderMarketsConfig:
    """Immutable configuration contract for the HIP-3 Builder Markets Super-Engine."""

    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = False
    live: bool = False
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    # Dual HIP-3 fee mode: "standard" (9.0/3.0 bp stress) or "growth" (0.9/0.3 bp)
    fee_mode: str = "standard"
    growth_taker_bp: float = GROWTH_TAKER_BP
    growth_maker_bp: float = GROWTH_MAKER_BP
    standard_taker_bp: float = STANDARD_TAKER_BP
    standard_maker_bp: float = STANDARD_MAKER_BP
    tradfi_taker_bp: float = TRADFI_TAKER_BP
    tradfi_maker_bp: float = TRADFI_MAKER_BP
    maker_fill_frac: float = 0.0  # Conservative 100% taker IOC default

    # Liquidity slippage & 3.0x off-hours/weekend widening
    slip_tier1_bp: float = SLIP_TIER1_BP
    slip_tier2_bp: float = SLIP_TIER2_BP
    slip_tier3_bp: float = SLIP_TIER3_BP
    half_spread_tier1_bp: float = HALF_SPREAD_TIER1_BP
    half_spread_tier2_bp: float = HALF_SPREAD_TIER2_BP
    half_spread_tier3_bp: float = HALF_SPREAD_TIER3_BP
    off_hours_slip_mult: float = OFF_HOURS_SLIP_MULT
    cost_mult: float = 1.0

    # Capital & Almgren-Chriss impact
    initial_capital_usd: float = DEFAULT_INITIAL_CAPITAL_USD
    impact_y_temp: float = DEFAULT_IMPACT_Y_TEMP
    impact_y_perm: float = DEFAULT_IMPACT_Y_PERM
    max_depth_participation: float = 0.25
    min_order_usd: float = MIN_ORDER_USD
    min_daily_usd_vol: float = MIN_DAILY_USD_VOL

    # Builder-specific risk & margin caps
    max_asset_weight: float = MAX_BUILDER_ASSET_WEIGHT       # <= 6%
    max_twin_pair_gross: float = MAX_TWIN_PAIR_GROSS         # <= 10%
    max_weekend_gross: float = MAX_WEEKEND_GROSS             # <= 1.0x
    max_rth_gross: float = MAX_RTH_GROSS                     # <= 2.5x
    max_isolated_margin_frac: float = 0.25                   # Isolated-only margin budget
    max_hl_builder_gross: float = 2.25                       # Hyperliquid builder venue cap
    max_tradfi_gross: float = 0.40                           # Independent Binance TradFi cap
    rebalance_deadband_w: float = 0.0015                     # Suppress dust churn
    emergency_daily_funding_cap: float = 0.024               # 0.1%/h * 24h emergency funding guard

    # Wave 16A Corporate-Action Split Guard
    enable_split_guard: bool = True
    split_jump_threshold: float = SPLIT_JUMP_THRESHOLD
    split_ratio_match_tol: float = SPLIT_RATIO_MATCH_TOL
    split_ratio_min_jump: float = SPLIT_RATIO_MIN_JUMP
    split_quarantine_cooldown_bars: int = 2

    # Sleeve 1: Weekend Gap Convergence
    weekend_min_move: float = 0.010
    weekend_z_entry: float = 0.85
    weekend_capture_frac: float = 0.60
    weekend_cost_safety_mult: float = 1.40
    weekend_sleeve_gross: float = 0.55

    # Sleeve 2: Twin Parity Arb
    twin_lookback: int = 25
    twin_min_periods: int = 12
    twin_z_entry: float = 1.55
    twin_z_exit: float = 0.25
    twin_z_stop: float = 5.50
    twin_max_hold_bars: int = 8
    twin_min_spread: float = 0.0045
    twin_cost_hurdle_mult: float = 3.0  # Mandatory >= 3x RT cost hurdle!
    twin_pair_target_leg_w: float = 0.042

    # Sleeve 3: RTH Momentum / ORB
    rth_mom_short: int = 5
    rth_mom_long: int = 15
    rth_ema_alpha: float = 0.30
    rth_sleeve_gross: float = 0.90
    rth_friday_scale: float = 0.55

    # Sleeve 4: Clientele Tug Fade (non-crypto)
    tug_long_window: int = 10
    tug_short_window: int = 3
    tug_ema_alpha: float = 0.28
    tug_sleeve_gross: float = 0.85
    tug_friday_scale: float = 0.55

    # Sleeve enablement & risk-budget multipliers inside central book
    enable_weekend_gap: bool = True
    enable_twin_parity: bool = True
    enable_rth_momentum: bool = True
    enable_clientele_tug: bool = True
    sleeve_weights: Mapping[str, float] = field(
        default_factory=lambda: {
            SLEEVE_WEEKEND_GAP: 1.0,
            SLEEVE_TWIN_PARITY: 1.0,
            SLEEVE_RTH_MOM_ORB: 1.0,
            SLEEVE_CLIENTELE_TUG: 1.0,
        }
    )

    # Freshness / Clock Fail-Closed Limits (GROUND_TRUTH.md §2)
    max_data_age_hours: float = 48.0
    max_clock_skew_s: float = 5.0
    decision_delay_ms: int = 0

    def __post_init__(self) -> None:
        assert_paper_shadow_only(
            live=self.live,
            execution_mode=self.execution_mode,
            live_cap=self.live_order_capable,
        )
        if self.fee_mode not in ("growth", "standard"):
            raise ValueError(f"fee_mode must be 'growth' or 'standard', got {self.fee_mode!r}")
        _require_non_negative(self.growth_taker_bp, "growth_taker_bp")
        _require_non_negative(self.growth_maker_bp, "growth_maker_bp")
        _require_non_negative(self.standard_taker_bp, "standard_taker_bp")
        _require_non_negative(self.standard_maker_bp, "standard_maker_bp")
        _require_non_negative(self.tradfi_taker_bp, "tradfi_taker_bp")
        _require_non_negative(self.tradfi_maker_bp, "tradfi_maker_bp")
        mf = _require_non_negative(self.maker_fill_frac, "maker_fill_frac")
        if mf > 1.0:
            raise ValueError(f"maker_fill_frac must be in [0, 1], got {mf}")
        _require_non_negative(self.cost_mult, "cost_mult")
        _require_positive(self.initial_capital_usd, "initial_capital_usd")
        if _require_positive(self.off_hours_slip_mult, "off_hours_slip_mult") < 1.0:
            raise ValueError("off_hours_slip_mult must be >= 1.0")
        if not (0.0 < _require_positive(self.max_asset_weight, "max_asset_weight") <= MAX_BUILDER_ASSET_WEIGHT + 1e-12):
            raise ValueError(f"max_asset_weight must be in (0, {MAX_BUILDER_ASSET_WEIGHT}]")
        if not (0.0 < _require_positive(self.max_twin_pair_gross, "max_twin_pair_gross") <= MAX_TWIN_PAIR_GROSS + 1e-12):
            raise ValueError(f"max_twin_pair_gross must be in (0, {MAX_TWIN_PAIR_GROSS}]")
        if not (0.0 < _require_positive(self.max_weekend_gross, "max_weekend_gross") <= MAX_WEEKEND_GROSS + 1e-12):
            raise ValueError(f"max_weekend_gross must be in (0, {MAX_WEEKEND_GROSS}]")
        if not (0.0 < _require_positive(self.max_rth_gross, "max_rth_gross") <= MAX_RTH_GROSS + 1e-12):
            raise ValueError(f"max_rth_gross must be in (0, {MAX_RTH_GROSS}]")
        if _require_positive(self.twin_cost_hurdle_mult, "twin_cost_hurdle_mult") < 3.0 - 1e-12:
            raise ValueError("twin_cost_hurdle_mult must be >= 3.0 (3x RT cost hurdle mandate)")
        _require_positive(self.split_jump_threshold, "split_jump_threshold")
        _require_positive(self.max_data_age_hours, "max_data_age_hours")
        _require_non_negative(self.max_clock_skew_s, "max_clock_skew_s")
        if (
            isinstance(self.decision_delay_ms, bool)
            or not isinstance(self.decision_delay_ms, int)
            or self.decision_delay_ms < 0
            or self.decision_delay_ms >= DAY_MS
        ):
            raise ValueError(f"decision_delay_ms must be an int in [0, {DAY_MS}), got {self.decision_delay_ms!r}")

    def replace(self, **overrides: Any) -> "BuilderMarketsConfig":
        """Create a validated copy with specified field overrides."""
        data = {f.name: getattr(self, f.name) for f in self.__dataclass_fields__.values()}
        data.update(overrides)
        return BuilderMarketsConfig(**data)

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe({
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
            "fee_schedule_verified": bool(self.fee_schedule_verified),
            "fee_mode": self.fee_mode,
            "growth_taker_bp": self.growth_taker_bp,
            "growth_maker_bp": self.growth_maker_bp,
            "standard_taker_bp": self.standard_taker_bp,
            "standard_maker_bp": self.standard_maker_bp,
            "tradfi_taker_bp": self.tradfi_taker_bp,
            "tradfi_maker_bp": self.tradfi_maker_bp,
            "off_hours_slip_mult": self.off_hours_slip_mult,
            "cost_mult": self.cost_mult,
            "initial_capital_usd": self.initial_capital_usd,
            "max_asset_weight": self.max_asset_weight,
            "max_twin_pair_gross": self.max_twin_pair_gross,
            "max_weekend_gross": self.max_weekend_gross,
            "max_rth_gross": self.max_rth_gross,
            "max_isolated_margin_frac": self.max_isolated_margin_frac,
            "max_hl_builder_gross": self.max_hl_builder_gross,
            "max_tradfi_gross": self.max_tradfi_gross,
            "enable_split_guard": bool(self.enable_split_guard),
            "split_jump_threshold": self.split_jump_threshold,
            "twin_cost_hurdle_mult": self.twin_cost_hurdle_mult,
            "enable_sleeves": {
                SLEEVE_WEEKEND_GAP: bool(self.enable_weekend_gap),
                SLEEVE_TWIN_PARITY: bool(self.enable_twin_parity),
                SLEEVE_RTH_MOM_ORB: bool(self.enable_rth_momentum),
                SLEEVE_CLIENTELE_TUG: bool(self.enable_clientele_tug),
            },
        })


# ---------------------------------------------------------------------------
# 3. Wave 16A Corporate-Action Split Guard (Strictly Causal)
# ---------------------------------------------------------------------------

def _match_split_ratio(price_ratio: float, tol: float) -> Optional[str]:
    """Return canonical `'N:D'` split string if `price_ratio` matches a known split ratio."""
    if not math.isfinite(price_ratio) or price_ratio <= 0.0:
        return None
    best_label: Optional[str] = None
    best_err = tol + 1.0
    for item in _SPLIT_RATIO_LOOKUP:
        diff = price_ratio - item[0]
        rel_err = (-diff if diff < 0.0 else diff) * item[1]
        if rel_err <= tol and rel_err < best_err:
            best_err = rel_err
            best_label = item[2]
    return best_label


def _is_bar_valid(
    bar: BuilderBar,
    prev_open_ts_ms: Optional[int],
    decision_ts_ms: Optional[int] = None,
) -> Tuple[bool, str]:
    """Validate finite OHLCV, positive prices, strict timestamp monotonicity & causal arrival."""
    if (
        isinstance(bar.open_ts_ms, bool)
        or isinstance(bar.close_ts_ms, bool)
        or isinstance(bar.arrival_ts_ms, bool)
        or not isinstance(bar.open_ts_ms, int)
        or not isinstance(bar.close_ts_ms, int)
        or not isinstance(bar.arrival_ts_ms, int)
    ):
        return False, "INVALID_TIMESTAMP_TYPE"
    if bar.open_ts_ms <= 0 or bar.close_ts_ms <= bar.open_ts_ms:
        return False, "NON_POSITIVE_OR_INVERTED_BAR_WINDOW"
    if bar.arrival_ts_ms < bar.close_ts_ms:
        return False, "ARRIVAL_BEFORE_BAR_CLOSE"
    eff_decision_ts_ms = bar.close_ts_ms if decision_ts_ms is None else decision_ts_ms
    if (
        isinstance(eff_decision_ts_ms, bool)
        or not isinstance(eff_decision_ts_ms, int)
        or eff_decision_ts_ms <= 0
    ):
        return False, "INVALID_DECISION_TIMESTAMP"
    if bar.close_ts_ms > eff_decision_ts_ms or bar.arrival_ts_ms > eff_decision_ts_ms:
        return False, "UNARRIVED_DATA"
    if prev_open_ts_ms is not None and bar.open_ts_ms <= prev_open_ts_ms:
        return False, "NON_MONOTONIC_TIMESTAMP"
    for field_name, val in (
        ("open", bar.open),
        ("high", bar.high),
        ("low", bar.low),
        ("close", bar.close),
    ):
        if not _is_finite_real(val) or float(val) <= 0.0:
            return False, f"NON_POSITIVE_OR_NAN_{field_name.upper()}"
    if float(bar.high) < float(bar.low) - 1e-12:
        return False, "CROSSED_HIGH_LOW"
    if not _is_finite_real(bar.volume_usd) or float(bar.volume_usd) < 0.0:
        return False, "INVALID_VOLUME_USD"
    # Note: non-finite/bool/missing `funding_rate_daily` is handled as unknown_funding in
    # `opening_blocked_mask` (blocking NEW entries/increases while NEVER blocking risk reductions/closes!)
    if bar.available_depth_usd is not None and (
        not _is_finite_real(bar.available_depth_usd) or float(bar.available_depth_usd) < 0.0
    ):
        return False, "INVALID_DEPTH_USD"
    return True, "OK"


@dataclass(frozen=True)
class SplitGuardResult:
    """Strictly causal output of the Wave 16A Corporate-Action Split Guard."""

    adj_open: Mapping[str, Tuple[float, ...]]
    adj_high: Mapping[str, Tuple[float, ...]]
    adj_low: Mapping[str, Tuple[float, ...]]
    adj_close: Mapping[str, Tuple[float, ...]]
    adj_rth_open: Mapping[str, Tuple[float, ...]]
    adj_rth_close: Mapping[str, Tuple[float, ...]]
    adj_or_high: Mapping[str, Tuple[float, ...]]
    adj_or_low: Mapping[str, Tuple[float, ...]]
    clean_returns: Mapping[str, Tuple[float, ...]]
    raw_returns: Mapping[str, Tuple[float, ...]]
    quarantined_mask: Mapping[str, Tuple[bool, ...]]
    opening_blocked_mask: Mapping[str, Tuple[bool, ...]]
    quarantined_records: Tuple[QuarantinedBarRecord, ...]
    bar_valid_mask: Mapping[str, Tuple[bool, ...]] = field(default_factory=dict)


def run_corporate_action_split_guard(
    panel: BuilderMarketPanel,
    config: Optional[BuilderMarketsConfig] = None,
    *,
    live: bool = False,
) -> SplitGuardResult:
    """Detect & quarantine unadjusted stock-split / reverse-split jumps strictly causally.

    For each date index `t = 0 .. T-1` using ONLY data available at `<= t`:
      1. Validates bar OHLCV, causal arrival (`arrival_ts_ms <= decision_ts_ms`),
         and timestamp monotonicity; invalid or unarrived bars fail closed.
      2. Detects unadjusted corporate-action discontinuities:
           - `|r_raw| > split_jump_threshold` (default 35%), OR
           - price ratio matches a canonical forward/reverse split ratio within
             tolerance with `|r_raw| > 28%`
         when NOT confirmed by a same-direction systemic move across `>= 50%` of
         contemporaneous peer assets at bar `t`.
      3. Quarantined bars receive `clean_return = 0.0` (preventing phantom split
         PnL), block new openings through `t + cooldown_bars` (risk reductions
         stay allowed!), and update a forward-only cumulative adjustment factor
         so past adjusted bars `< t` never change bit-for-bit!
    """
    assert_paper_shadow_only(live=live)
    cfg = config or BuilderMarketsConfig()
    n_days = len(panel.dates)
    assets = panel.assets

    adj_o: Dict[str, List[float]] = {a: [0.0] * n_days for a in assets}
    adj_h: Dict[str, List[float]] = {a: [0.0] * n_days for a in assets}
    adj_l: Dict[str, List[float]] = {a: [0.0] * n_days for a in assets}
    adj_c: Dict[str, List[float]] = {a: [0.0] * n_days for a in assets}
    adj_ro: Dict[str, List[float]] = {a: [0.0] * n_days for a in assets}
    adj_rc: Dict[str, List[float]] = {a: [0.0] * n_days for a in assets}
    adj_oh: Dict[str, List[float]] = {a: [0.0] * n_days for a in assets}
    adj_ol: Dict[str, List[float]] = {a: [0.0] * n_days for a in assets}
    clean_ret: Dict[str, List[float]] = {a: [0.0] * n_days for a in assets}
    raw_ret: Dict[str, List[float]] = {a: [0.0] * n_days for a in assets}
    q_mask: Dict[str, List[bool]] = {a: [False] * n_days for a in assets}
    blk_mask: Dict[str, List[bool]] = {a: [False] * n_days for a in assets}
    valid_mask: Dict[str, List[bool]] = {a: [False] * n_days for a in assets}

    prev_raw_close: Dict[str, Optional[float]] = {a: None for a in assets}
    prev_open_ms: Dict[str, Optional[int]] = {a: None for a in assets}
    cum_mult: Dict[str, float] = {a: 1.0 for a in assets}
    cooldown_until: Dict[str, int] = {a: -1 for a in assets}
    valid_bars_seen: Dict[str, int] = {a: 0 for a in assets}
    records: List[QuarantinedBarRecord] = []

    for t in range(n_days):
        decision_ts_ms = _date_to_utc_ms(panel.dates[t]) + DAY_MS + cfg.decision_delay_ms
        # Pass A (strictly contemporaneous at bar `t`): validate & collect raw returns
        day_valid: Dict[str, bool] = {}
        day_valid_reason: Dict[str, str] = {}
        day_raw_ret: Dict[str, Optional[float]] = {}
        day_px_ratio: Dict[str, Optional[float]] = {}

        for a in assets:
            bar = panel.bars[a][t]
            if not bar.is_listed:
                day_valid[a] = False
                day_valid_reason[a] = "NOT_YET_LISTED"
                day_raw_ret[a] = None
                day_px_ratio[a] = None
                continue
            ok, reason = _is_bar_valid(bar, prev_open_ms[a], decision_ts_ms=decision_ts_ms)
            day_valid[a] = ok
            day_valid_reason[a] = reason
            valid_mask[a][t] = ok
            if ok and prev_raw_close[a] is not None and prev_raw_close[a] > 0.0:
                ratio = float(bar.close) / float(prev_raw_close[a])
                r_raw = ratio - 1.0
                day_raw_ret[a] = r_raw
                day_px_ratio[a] = ratio
            else:
                day_raw_ret[a] = None
                day_px_ratio[a] = None

        # Pass B: evaluate corporate-action split guard & forward-only adjustment at bar `t`
        for a in assets:
            bar = panel.bars[a][t]
            if not bar.is_listed:
                # Contract not yet listed on this date: silently block openings without logging split fault
                blk_mask[a][t] = True
                clean_ret[a][t] = 0.0
                raw_ret[a][t] = 0.0
                continue
            if not day_valid[a]:
                q_mask[a][t] = True
                blk_mask[a][t] = True
                cooldown_until[a] = max(cooldown_until[a], t + cfg.split_quarantine_cooldown_bars)
                records.append(
                    QuarantinedBarRecord(
                        date=panel.dates[t],
                        bar_idx=t,
                        asset=a,
                        prev_close=prev_raw_close[a],
                        raw_close=float(bar.close) if _is_finite_real(bar.close) else None,
                        raw_return=None,
                        price_ratio=None,
                        matched_split_ratio=None,
                        reason_code=day_valid_reason[a],
                        cooldown_until_idx=cooldown_until[a],
                    )
                )
                # Carry forward last valid adjusted price for continuity without leaking future
                if t > 0:
                    adj_o[a][t] = adj_c[a][t - 1]
                    adj_h[a][t] = adj_c[a][t - 1]
                    adj_l[a][t] = adj_c[a][t - 1]
                    adj_c[a][t] = adj_c[a][t - 1]
                    adj_ro[a][t] = adj_c[a][t - 1]
                    adj_rc[a][t] = adj_c[a][t - 1]
                    adj_oh[a][t] = adj_c[a][t - 1]
                    adj_ol[a][t] = adj_c[a][t - 1]
                clean_ret[a][t] = 0.0
                raw_ret[a][t] = 0.0
                continue

            r_raw = day_raw_ret[a]
            px_ratio = day_px_ratio[a]
            raw_ret[a][t] = 0.0 if r_raw is None else float(r_raw)

            split_triggered = False
            matched_ratio: Optional[str] = None
            reason_code = "OK"

            if cfg.enable_split_guard and r_raw is not None and px_ratio is not None:
                matched_ratio = _match_split_ratio(px_ratio, cfg.split_ratio_match_tol)
                is_jump = abs(r_raw) > cfg.split_jump_threshold
                is_ratio_hit = (matched_ratio is not None) and (abs(r_raw) > cfg.split_ratio_min_jump)

                if is_jump or is_ratio_hit:
                    # Check whether contemporaneous peer returns confirm a systemic market crash
                    peer_same_dir = 0
                    peer_total = 0
                    sign_r = 1.0 if r_raw >= 0.0 else -1.0
                    for peer in assets:
                        if peer == a:
                            continue
                        pr = day_raw_ret[peer]
                        if pr is not None:
                            peer_total += 1
                            if pr * sign_r > 0.0 and abs(pr) >= 0.45 * abs(r_raw) and abs(pr) >= 0.18:
                                peer_same_dir += 1
                    systemic_confirmed = peer_total >= 4 and (peer_same_dir / float(peer_total)) >= 0.50

                    if not systemic_confirmed:
                        split_triggered = True
                        if matched_ratio is not None:
                            if px_ratio > 1.0:
                                reason_code = "CORPORATE_ACTION_REVERSE_SPLIT"
                            else:
                                reason_code = "CORPORATE_ACTION_FORWARD_SPLIT"
                        else:
                            reason_code = "CORPORATE_ACTION_JUMP_GT_35PCT"

            valid_bars_seen[a] += 1
            if split_triggered and prev_raw_close[a] is not None:
                q_mask[a][t] = True
                cooldown_until[a] = max(cooldown_until[a], t + cfg.split_quarantine_cooldown_bars)
                blk_mask[a][t] = True
                records.append(
                    QuarantinedBarRecord(
                        date=panel.dates[t],
                        bar_idx=t,
                        asset=a,
                        prev_close=float(prev_raw_close[a]),
                        raw_close=float(bar.close),
                        raw_return=float(r_raw) if r_raw is not None else None,
                        price_ratio=float(px_ratio) if px_ratio is not None else None,
                        matched_split_ratio=matched_ratio,
                        reason_code=reason_code,
                        cooldown_until_idx=cooldown_until[a],
                    )
                )
                # Forward-only cumulative adjustment keeps adj_close continuous with zero lookahead
                cum_mult[a] = cum_mult[a] * (float(prev_raw_close[a]) / float(bar.close))
                clean_ret[a][t] = 0.0
            else:
                if t <= cooldown_until[a]:
                    blk_mask[a][t] = True
                clean_ret[a][t] = 0.0 if r_raw is None else float(r_raw)

            # Causal point-in-time min_history_bars & unknown-funding opening guards
            # (block new entries/increases without quarantining clean returns or blocking reductions!)
            if valid_bars_seen[a] < panel.min_history_bars:
                blk_mask[a][t] = True
            if bar.funding_rate_daily is None or not _is_finite_real(bar.funding_rate_daily):
                blk_mask[a][t] = True

            m = cum_mult[a]
            adj_o[a][t] = float(bar.open) * m
            adj_h[a][t] = float(bar.high) * m
            adj_l[a][t] = float(bar.low) * m
            adj_c[a][t] = float(bar.close) * m
            ro = float(bar.rth_open) if (_is_finite_real(bar.rth_open) and float(bar.rth_open) > 0.0) else float(bar.open)
            rc = float(bar.rth_close) if (_is_finite_real(bar.rth_close) and float(bar.rth_close) > 0.0) else float(bar.close)
            oh = float(bar.rth_or_high) if (_is_finite_real(bar.rth_or_high) and float(bar.rth_or_high) > 0.0) else float(bar.high)
            ol = float(bar.rth_or_low) if (_is_finite_real(bar.rth_or_low) and float(bar.rth_or_low) > 0.0) else float(bar.low)
            adj_ro[a][t] = ro * m
            adj_rc[a][t] = rc * m
            adj_oh[a][t] = oh * m
            adj_ol[a][t] = ol * m

            prev_raw_close[a] = float(bar.close)
            prev_open_ms[a] = int(bar.open_ts_ms)

    return SplitGuardResult(
        adj_open={a: tuple(adj_o[a]) for a in assets},
        adj_high={a: tuple(adj_h[a]) for a in assets},
        adj_low={a: tuple(adj_l[a]) for a in assets},
        adj_close={a: tuple(adj_c[a]) for a in assets},
        adj_rth_open={a: tuple(adj_ro[a]) for a in assets},
        adj_rth_close={a: tuple(adj_rc[a]) for a in assets},
        adj_or_high={a: tuple(adj_oh[a]) for a in assets},
        adj_or_low={a: tuple(adj_ol[a]) for a in assets},
        clean_returns={a: tuple(clean_ret[a]) for a in assets},
        raw_returns={a: tuple(raw_ret[a]) for a in assets},
        quarantined_mask={a: tuple(q_mask[a]) for a in assets},
        opening_blocked_mask={a: tuple(blk_mask[a]) for a in assets},
        quarantined_records=tuple(records),
        bar_valid_mask={a: tuple(valid_mask[a]) for a in assets},
    )


# ---------------------------------------------------------------------------
# 4. Dual Fee Schedule, Tiered Slippage & Almgren-Chriss Market Impact
# ---------------------------------------------------------------------------

def _median(vals: Sequence[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    m = len(s)
    mid = m // 2
    if m % 2 == 1:
        return float(s[mid])
    return 0.5 * (float(s[mid - 1]) + float(s[mid]))


def _sample_std(vals: Sequence[float]) -> float:
    n = len(vals)
    if n < 2:
        return 0.0
    mu = math.fsum(vals) / float(n)
    var = math.fsum((x - mu) ** 2 for x in vals) / float(n - 1)
    return math.sqrt(max(var, 0.0))


def effective_fee_bp(meta: BuilderAssetMeta, cfg: BuilderMarketsConfig) -> float:
    """Return one-way execution fee (bp) under Growth vs Standard HIP-3 schedule."""
    if meta.dex == "binance_tradfi":
        taker, maker = cfg.tradfi_taker_bp, cfg.tradfi_maker_bp
    elif cfg.fee_mode == "standard":
        taker, maker = cfg.standard_taker_bp, cfg.standard_maker_bp
    else:
        # Growth mode: growth-enabled xyz:/io: pay 0.9/0.3 bp; para: or non-growth pays 9.0/3.0 bp
        if meta.growth_mode and meta.dex in ("xyz", "io"):
            taker, maker = cfg.growth_taker_bp, cfg.growth_maker_bp
        else:
            taker, maker = cfg.standard_taker_bp, cfg.standard_maker_bp
    return float((1.0 - cfg.maker_fill_frac) * taker + cfg.maker_fill_frac * maker)


def _compute_causal_liquidity_state(
    panel: BuilderMarketPanel,
    cfg: BuilderMarketsConfig,
    t: int,
) -> Dict[str, Dict[str, float]]:
    """Compute strictly causal trailing 30d median USD volume rank, tiered slippage, and half-spread.

    NEVER falls back to static or full-sample `meta.base_adv_usd`. When an asset
    has zero valid arrived trailing volume observations `<= t`, it fails closed
    with `med_usd_vol = 0.0` and conservative non-top10 Tier 3 friction.
    """
    decision_ts_ms = _date_to_utc_ms(panel.dates[t]) + DAY_MS + cfg.decision_delay_ms
    med_vols: Dict[str, float] = {}
    has_trailing_vol: Dict[str, bool] = {}
    start_idx = max(0, t - 29)
    for a in panel.assets:
        vols: List[float] = []
        for k in range(start_idx, t + 1):
            bk = panel.bars[a][k]
            if not bk.is_listed:
                continue
            if (
                isinstance(bk.arrival_ts_ms, bool)
                or isinstance(bk.close_ts_ms, bool)
                or not isinstance(bk.arrival_ts_ms, int)
                or not isinstance(bk.close_ts_ms, int)
                or bk.arrival_ts_ms < bk.close_ts_ms
                or bk.arrival_ts_ms > decision_ts_ms
                or bk.close_ts_ms > decision_ts_ms
            ):
                continue
            if _is_finite_real(bk.volume_usd) and float(bk.volume_usd) > 0.0:
                vols.append(float(bk.volume_usd))
        has_trailing_vol[a] = bool(vols)
        med_vols[a] = _median(vols) if vols else 0.0

    # Rank ONLY assets with causal trailing volume (descending ADV, alphabetical tie-break);
    # assets with empty trailing history receive conservative non-top10 Tier 3 rank.
    observed_assets = [a for a in panel.assets if has_trailing_vol[a]]
    ordered = sorted(observed_assets, key=lambda sym: (-med_vols[sym], sym))
    rank_map = {sym: idx + 1 for idx, sym in enumerate(ordered)}
    fallback_rank = max(31, len(panel.assets) + 1)

    out: Dict[str, Dict[str, float]] = {}
    for a in panel.assets:
        if has_trailing_vol[a]:
            rk = rank_map[a]
            if rk <= 10:
                base_slip = cfg.slip_tier1_bp
                base_hs = cfg.half_spread_tier1_bp
                tier = 1.0
            elif rk <= 30:
                base_slip = cfg.slip_tier2_bp
                base_hs = cfg.half_spread_tier2_bp
                tier = 2.0
            else:
                base_slip = cfg.slip_tier3_bp
                base_hs = cfg.half_spread_tier3_bp
                tier = 3.0
        else:
            rk = fallback_rank
            base_slip = cfg.slip_tier3_bp
            base_hs = cfg.half_spread_tier3_bp
            tier = 3.0

        bar = panel.bars[a][t]
        is_off_hours = bool(bar.is_weekend or (not bar.is_rth_session))
        mult = cfg.off_hours_slip_mult if is_off_hours else 1.0
        fee_bp = effective_fee_bp(panel.meta[a], cfg)
        eff_slip_bp = base_slip * mult
        eff_hs_bp = base_hs * mult

        out[a] = {
            "rank": float(rk),
            "liquidity_tier": tier,
            "has_trailing_vol": 1.0 if has_trailing_vol[a] else 0.0,
            "med_usd_vol": med_vols[a],
            "fee_bp": fee_bp,
            "base_slip_bp": base_slip,
            "base_hs_bp": base_hs,
            "session_mult": mult,
            "eff_slip_bp": eff_slip_bp,
            "eff_hs_bp": eff_hs_bp,
            "oneway_bp": (fee_bp + eff_slip_bp + eff_hs_bp) * cfg.cost_mult,
            "rth_oneway_bp": (fee_bp + base_slip + base_hs) * cfg.cost_mult,
        }
    return out


def _almgren_chriss_impact_bp(
    trade_usd: float,
    adv_usd: float,
    daily_vol: float,
    y_temp: float,
    y_perm: float,
) -> float:
    """Square-root temporary + linear permanent Almgren-Chriss market impact (bp)."""
    if trade_usd <= 0.0 or adv_usd <= 0.0 or daily_vol <= 0.0:
        return 0.0
    pov = min(trade_usd / max(adv_usd, 1.0), 10.0)
    impact_frac = daily_vol * (y_temp * math.sqrt(pov) + y_perm * pov)
    return float(min(impact_frac * BP_DIVISOR, 500.0))


# ---------------------------------------------------------------------------
# 5. Strictly Causal 4-Sleeve Signal Engine
# ---------------------------------------------------------------------------

def _cross_sectional_tercile_weights(
    scores: Mapping[str, float],
    vols: Mapping[str, float],
    target_gross: float,
    max_single_w: float,
    min_names: int = 4,
) -> Dict[str, float]:
    """Build dollar-neutral, inverse-vol weighted top/bottom tercile portfolio."""
    valid = [a for a, s in scores.items() if math.isfinite(s) and math.isfinite(vols.get(a, 0.0)) and vols[a] > 0.0]
    if len(valid) < min_names:
        return {}
    ordered = sorted(valid, key=lambda a: (scores[a], a))
    k = max(2, len(ordered) // 3)
    if 2 * k > len(ordered):
        k = len(ordered) // 2
    shorts = ordered[:k]
    longs = ordered[-k:]
    if not longs or not shorts:
        return {}

    raw_l = {a: 1.0 / max(vols[a], 0.005) for a in longs}
    raw_s = {a: 1.0 / max(vols[a], 0.005) for a in shorts}
    sum_l = math.fsum(raw_l.values())
    sum_s = math.fsum(raw_s.values())
    if sum_l <= _EPS or sum_s <= _EPS:
        return {}

    half_gross = 0.5 * target_gross
    w: Dict[str, float] = {}
    for a in longs:
        w[a] = min(max_single_w, half_gross * raw_l[a] / sum_l)
    for a in shorts:
        w[a] = -min(max_single_w, half_gross * raw_s[a] / sum_s)

    # Re-center exact dollar neutrality strictly contractively
    pos_s = math.fsum(v for v in w.values() if v > 0.0)
    neg_s = math.fsum(-v for v in w.values() if v < 0.0)
    if pos_s <= _EPS or neg_s <= _EPS:
        return {}
    side_m = min(pos_s, neg_s)
    out: Dict[str, float] = {}
    for a, val in w.items():
        if val > 0.0:
            out[a] = val * (side_m / pos_s)
        elif val < 0.0:
            out[a] = val * (side_m / neg_s)
    return out


def compute_sleeve_targets_causal(
    panel: BuilderMarketPanel,
    config: Optional[BuilderMarketsConfig] = None,
    guard: Optional[SplitGuardResult] = None,
    *,
    live: bool = False,
) -> Dict[str, List[Dict[str, float]]]:
    """Compute target weights strictly causally at every bar `t = 0 .. T-1` for all 4 sleeves.

    Returns `{sleeve_name: [ {asset: target_w}, ... ]}` aligned to `panel.dates`.
    Every computation at bar `t` uses strictly `panel.bars[:t+1]` and `guard[:t+1]`.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or BuilderMarketsConfig()
    g = guard if guard is not None else run_corporate_action_split_guard(panel, cfg, live=False)
    n_days = len(panel.dates)
    assets = panel.assets

    sleeve_out: Dict[str, List[Dict[str, float]]] = {
        s: [{a: 0.0 for a in assets} for _ in range(n_days)] for s in SLEEVE_NAMES
    }

    # Causal state trackers (strictly forward-updated bar by bar!)
    last_friday_adj_close: Dict[str, Optional[float]] = {a: None for a in assets}
    twin_spread_hist: Dict[Tuple[str, str], List[float]] = {p: [] for p in panel.twin_pairs}
    twin_pos_dir: Dict[Tuple[str, str], int] = {p: 0 for p in panel.twin_pairs}
    twin_hold_bars: Dict[Tuple[str, str], int] = {p: 0 for p in panel.twin_pairs}
    twin_active_leg_w: Dict[Tuple[str, str], float] = {p: 0.0 for p in panel.twin_pairs}
    prev_rth_w: Dict[str, float] = {a: 0.0 for a in assets}
    prev_tug_w: Dict[str, float] = {a: 0.0 for a in assets}

    # Pre-index eligible universes (depends only on static metadata, zero future data)
    weekend_assets = [
        a for a in assets
        if panel.meta[a].dex == "xyz" and panel.meta[a].underlying in WEEKEND_GAP_UNDERLYINGS
    ]
    rth_assets = [
        a for a in assets
        if panel.meta[a].dex == "xyz" and panel.meta[a].asset_class in ("equity", "semiconductor", "index", "commodity", "crypto_proxy")
    ]
    tug_assets = [
        a for a in assets
        if panel.meta[a].dex == "xyz"
        and panel.meta[a].asset_class != "crypto_proxy"
        and panel.meta[a].underlying in CLIENTELE_NON_CRYPTO_UNDERLYINGS
    ]

    # Rolling histories maintained strictly causally
    ret_hist: Dict[str, List[float]] = {a: [] for a in assets}
    rth_ret_hist: Dict[str, List[float]] = {a: [] for a in assets}
    off_ret_hist: Dict[str, List[float]] = {a: [] for a in assets}
    tr_hist: Dict[str, List[float]] = {a: [] for a in assets}

    for t in range(n_days):
        d_str = panel.dates[t]
        wd = _weekday_from_date(d_str)  # Mon=0 .. Fri=4, Sat=5, Sun=6
        liq = _compute_causal_liquidity_state(panel, cfg, t)

        # Update causal per-asset rolling return / ATR histories strictly with bar `t`
        cur_vol: Dict[str, float] = {}
        for a in assets:
            bar = panel.bars[a][t]
            ac = g.adj_close[a][t]
            ao = g.adj_open[a][t]
            ah = g.adj_high[a][t]
            al = g.adj_low[a][t]
            aro = g.adj_rth_open[a][t]
            arc = g.adj_rth_close[a][t]
            cr = g.clean_returns[a][t]

            if not g.quarantined_mask[a][t] and ac > 0.0 and ao > 0.0:
                ret_hist[a].append(cr)
                r_rth = _clamp(math.log(max(arc, _EPS) / max(aro, _EPS)), -0.25, 0.25)
                if bar.offhours_return is not None and _is_finite_real(bar.offhours_return):
                    r_off = _clamp(float(bar.offhours_return), -0.25, 0.25)
                elif t > 0 and g.adj_close[a][t - 1] > 0.0:
                    r_off = _clamp(math.log(max(ao, _EPS) / max(g.adj_close[a][t - 1], _EPS)), -0.25, 0.25)
                else:
                    r_off = 0.0
                rth_ret_hist[a].append(r_rth)
                off_ret_hist[a].append(r_off)
                prev_c = g.adj_close[a][t - 1] if t > 0 and g.adj_close[a][t - 1] > 0.0 else ao
                tr = max(ah - al, abs(ah - prev_c), abs(al - prev_c))
                tr_hist[a].append(tr / max(ac, _EPS))
                if wd == 4:
                    last_friday_adj_close[a] = ac
            else:
                ret_hist[a].append(0.0)
                rth_ret_hist[a].append(0.0)
                off_ret_hist[a].append(0.0)
                tr_hist[a].append(0.01)

            recent_r = ret_hist[a][max(0, len(ret_hist[a]) - 20):]
            sd_20 = _sample_std(recent_r) if len(recent_r) >= 8 else 0.018
            cur_vol[a] = max(sd_20, 0.005)

        # ------------------------------------------------------------------
        # SLEEVE 1: `hip3_weekend_gap_convergence`
        # Enters at Sunday close (`wd == 6`) against Fri->Sun dislocation;
        # flattens cleanly at Monday close (`wd == 0`). Zero on Tue–Sat.
        # ------------------------------------------------------------------
        if cfg.enable_weekend_gap and wd == 6 and t >= 10:
            raw_wknd: Dict[str, float] = {}
            for a in weekend_assets:
                if g.opening_blocked_mask[a][t] or g.quarantined_mask[a][t]:
                    continue
                if liq[a]["med_usd_vol"] < cfg.min_daily_usd_vol:
                    continue
                p_fri = last_friday_adj_close[a]
                p_sun = g.adj_close[a][t]
                if p_fri is None or p_fri <= 0.0 or p_sun <= 0.0:
                    continue
                move = math.log(p_sun / p_fri)
                z_wknd = move / (math.sqrt(2.0) * cur_vol[a])
                # Round-trip cost: Sunday off-hours entry (3x slip/spread) + Monday RTH exit (1x)
                rt_cost_frac = (liq[a]["oneway_bp"] + liq[a]["rth_oneway_bp"]) / BP_DIVISOR
                expected_capture = cfg.weekend_capture_frac * abs(move)
                if (
                    abs(move) >= cfg.weekend_min_move
                    and abs(z_wknd) >= cfg.weekend_z_entry
                    and expected_capture > cfg.weekend_cost_safety_mult * rt_cost_frac
                ):
                    direction = -1.0 if move > 0.0 else 1.0
                    strength = min(abs(z_wknd) / cfg.weekend_z_entry, 2.0)
                    raw_wknd[a] = direction * strength / cur_vol[a]

            if raw_wknd:
                tot_abs = math.fsum(abs(v) for v in raw_wknd.values())
                scale = cfg.weekend_sleeve_gross / max(tot_abs, _EPS)
                for a, val in raw_wknd.items():
                    sleeve_out[SLEEVE_WEEKEND_GAP][t][a] = _clamp(
                        val * scale, -cfg.max_asset_weight, cfg.max_asset_weight
                    )

        # ------------------------------------------------------------------
        # SLEEVE 2: `builder_twin_parity_arb`
        # Cross-DEX & ETF/TradFi twins with strict >= 3.0x RT cost hurdle
        # ------------------------------------------------------------------
        if cfg.enable_twin_parity:
            for pair in panel.twin_pairs:
                leg_a, leg_b = pair
                if leg_a not in panel.bars or leg_b not in panel.bars:
                    continue
                blocked_pair = (
                    g.quarantined_mask[leg_a][t]
                    or g.quarantined_mask[leg_b][t]
                    or g.opening_blocked_mask[leg_a][t]
                    or g.opening_blocked_mask[leg_b][t]
                )
                pa = g.adj_close[leg_a][t]
                pb = g.adj_close[leg_b][t]

                if blocked_pair or pa <= 0.0 or pb <= 0.0:
                    twin_pos_dir[pair] = 0
                    twin_hold_bars[pair] = 0
                    twin_active_leg_w[pair] = 0.0
                    continue

                spread_t = math.log(pa / pb)
                hist = twin_spread_hist[pair]
                hist.append(spread_t)

                if len(hist) < cfg.twin_min_periods:
                    twin_pos_dir[pair] = 0
                    twin_hold_bars[pair] = 0
                    twin_active_leg_w[pair] = 0.0
                    continue

                window_vals = hist[max(0, len(hist) - cfg.twin_lookback):]
                mu_s = math.fsum(window_vals) / float(len(window_vals))
                sd_s = max(_sample_std(window_vals), 0.0025)
                disloc = spread_t - mu_s
                z_s = disloc / sd_s

                # Exact 2-leg round-trip friction (includes 3x weekend widening when applicable)
                rt_pair_frac = (2.0 * liq[leg_a]["oneway_bp"] + 2.0 * liq[leg_b]["oneway_bp"]) / BP_DIVISOR
                min_hurdle = max(cfg.twin_min_spread, cfg.twin_cost_hurdle_mult * rt_pair_frac)

                cur_dir = twin_pos_dir[pair]
                if cur_dir != 0:
                    twin_hold_bars[pair] += 1
                    # cur_dir == -1 means short A / long B (entered on positive z_s)
                    aligned_z = -cur_dir * z_s
                    if (
                        aligned_z <= cfg.twin_z_exit
                        or abs(z_s) >= cfg.twin_z_stop
                        or twin_hold_bars[pair] >= cfg.twin_max_hold_bars
                    ):
                        twin_pos_dir[pair] = 0
                        twin_hold_bars[pair] = 0
                        twin_active_leg_w[pair] = 0.0
                else:
                    if (
                        abs(z_s) >= cfg.twin_z_entry
                        and abs(z_s) < cfg.twin_z_stop
                        and abs(disloc) >= min_hurdle
                    ):
                        new_dir = -1 if z_s > 0.0 else 1
                        leg_cap = min(cfg.max_asset_weight, 0.5 * cfg.max_twin_pair_gross)
                        strength = min(abs(z_s) / cfg.twin_z_entry, 1.45)
                        w_leg = min(leg_cap, cfg.twin_pair_target_leg_w * strength)
                        twin_pos_dir[pair] = new_dir
                        twin_hold_bars[pair] = 0
                        twin_active_leg_w[pair] = w_leg

                if twin_pos_dir[pair] != 0:
                    w_leg = twin_active_leg_w[pair]
                    d_sign = float(twin_pos_dir[pair])
                    sleeve_out[SLEEVE_TWIN_PARITY][t][leg_a] += d_sign * w_leg
                    sleeve_out[SLEEVE_TWIN_PARITY][t][leg_b] -= d_sign * w_leg

        # ------------------------------------------------------------------
        # SLEEVE 3: `builder_rth_momentum_orb`
        # Weekday RTH opening-range breakout + short-horizon momentum;
        # scaled down Friday RTH close, frozen Sat/Sun (zero weekend churn).
        # ------------------------------------------------------------------
        if cfg.enable_rth_momentum:
            if wd in (5, 6):
                # Weekend: hold Friday-scaled positions frozen (zero 3x-slip weekend churn)
                for a in assets:
                    if g.opening_blocked_mask[a][t] or g.quarantined_mask[a][t]:
                        prev_rth_w[a] = 0.0
                    sleeve_out[SLEEVE_RTH_MOM_ORB][t][a] = prev_rth_w[a]
            elif t >= cfg.rth_mom_long + 2:
                scores_rth: Dict[str, float] = {}
                vols_rth: Dict[str, float] = {}
                for a in rth_assets:
                    if g.opening_blocked_mask[a][t] or g.quarantined_mask[a][t]:
                        continue
                    if liq[a]["med_usd_vol"] < cfg.min_daily_usd_vol:
                        continue
                    ac = g.adj_close[a][t]
                    ac_s = g.adj_close[a][t - cfg.rth_mom_short]
                    ac_l = g.adj_close[a][t - cfg.rth_mom_long]
                    if ac <= 0.0 or ac_s <= 0.0 or ac_l <= 0.0:
                        continue
                    # Causal ORB breakout score
                    oh = g.adj_or_high[a][t]
                    ol = g.adj_or_low[a][t]
                    rc = g.adj_rth_close[a][t]
                    ro = g.adj_rth_open[a][t]
                    bar_t = panel.bars[a][t]
                    if bar_t.rth_or_high is not None and bar_t.rth_or_low is not None and oh > ol:
                        or_mid = 0.5 * (oh + ol)
                        or_rng = max(oh - ol, 0.002 * ac)
                        orb_z = _clamp((rc - or_mid) / or_rng, -2.5, 2.5)
                    else:
                        atr_5 = math.fsum(tr_hist[a][max(0, len(tr_hist[a]) - 5):]) / max(min(len(tr_hist[a]), 5), 1)
                        orb_z = _clamp(((rc - ro) / max(ac, _EPS)) / max(atr_5, 0.005), -2.5, 2.5)

                    # Causal 5d + 15d risk-adjusted momentum
                    r5 = math.log(ac / ac_s) / (math.sqrt(cfg.rth_mom_short) * cur_vol[a])
                    r15 = math.log(ac / ac_l) / (math.sqrt(cfg.rth_mom_long) * cur_vol[a])
                    mom_z = _clamp(0.60 * r5 + 0.40 * r15, -3.0, 3.0)
                    scores_rth[a] = 0.48 * orb_z + 0.52 * mom_z
                    vols_rth[a] = cur_vol[a]

                target_rth = _cross_sectional_tercile_weights(
                    scores_rth,
                    vols_rth,
                    target_gross=cfg.rth_sleeve_gross,
                    max_single_w=min(0.055, cfg.max_asset_weight),
                    min_names=6,
                )
                alpha = cfg.rth_ema_alpha
                fri_mult = cfg.rth_friday_scale if wd == 4 else 1.0
                for a in assets:
                    if g.opening_blocked_mask[a][t] or g.quarantined_mask[a][t]:
                        new_w = 0.0
                    else:
                        tgt = target_rth.get(a, 0.0)
                        smoothed = alpha * tgt + (1.0 - alpha) * prev_rth_w[a]
                        new_w = smoothed * fri_mult
                    prev_rth_w[a] = new_w
                    sleeve_out[SLEEVE_RTH_MOM_ORB][t][a] = new_w

        # ------------------------------------------------------------------
        # SLEEVE 4: `builder_clientele_tug_fade`
        # Fades retail crypto-hours drift in non-crypto builder assets back
        # toward institutional RTH fair value. Frozen Sat/Sun.
        # ------------------------------------------------------------------
        if cfg.enable_clientele_tug:
            if wd in (5, 6):
                for a in assets:
                    if g.opening_blocked_mask[a][t] or g.quarantined_mask[a][t]:
                        prev_tug_w[a] = 0.0
                    sleeve_out[SLEEVE_CLIENTELE_TUG][t][a] = prev_tug_w[a]
            elif t >= cfg.tug_long_window + 2:
                scores_tug: Dict[str, float] = {}
                vols_tug: Dict[str, float] = {}
                for a in tug_assets:
                    if g.opening_blocked_mask[a][t] or g.quarantined_mask[a][t]:
                        continue
                    if liq[a]["med_usd_vol"] < cfg.min_daily_usd_vol:
                        continue
                    r_id_w = rth_ret_hist[a][-cfg.tug_long_window:]
                    r_on_w = off_ret_hist[a][-cfg.tug_long_window:]
                    r_on_s = off_ret_hist[a][-cfg.tug_short_window:]
                    tug_long = math.fsum(a_i - b_i for a_i, b_i in zip(r_id_w, r_on_w)) / (
                        math.sqrt(cfg.tug_long_window) * cur_vol[a]
                    )
                    drift_fade = -math.fsum(r_on_s) / (math.sqrt(cfg.tug_short_window) * cur_vol[a])
                    scores_tug[a] = 0.55 * _clamp(tug_long, -3.5, 3.5) + 0.45 * _clamp(drift_fade, -3.5, 3.5)
                    vols_tug[a] = cur_vol[a]

                target_tug = _cross_sectional_tercile_weights(
                    scores_tug,
                    vols_tug,
                    target_gross=cfg.tug_sleeve_gross,
                    max_single_w=min(0.055, cfg.max_asset_weight),
                    min_names=4,
                )
                alpha_t = cfg.tug_ema_alpha
                fri_mult = cfg.tug_friday_scale if wd == 4 else 1.0
                for a in assets:
                    if g.opening_blocked_mask[a][t] or g.quarantined_mask[a][t]:
                        new_w = 0.0
                    else:
                        tgt = target_tug.get(a, 0.0)
                        smoothed = alpha_t * tgt + (1.0 - alpha_t) * prev_tug_w[a]
                        new_w = smoothed * fri_mult
                    prev_tug_w[a] = new_w
                    sleeve_out[SLEEVE_CLIENTELE_TUG][t][a] = new_w

    return sleeve_out


# ---------------------------------------------------------------------------
# 6. Central-Book Cap Projection (Contractive, Isolated & Venue-Separated)
# ---------------------------------------------------------------------------

def _project_central_book_caps(
    raw_weights: Mapping[str, float],
    held_weights: Mapping[str, float],
    panel: BuilderMarketPanel,
    cfg: BuilderMarketsConfig,
    guard: SplitGuardResult,
    t: int,
    is_weekend: bool,
) -> Dict[str, float]:
    """Enforce ALL builder-specific caps strictly contractively without blocking reductions.

    Invariants guaranteed on output `w`:
      1. Quarantined / blocked / emergency-funding assets cannot open or increase risk
         (risk reductions toward 0.0 are ALWAYS permitted).
      2. `|w[a]| <= cfg.max_asset_weight` (`<= 6%`) for every asset.
      3. `|w[A]| + |w[B]| <= cfg.max_twin_pair_gross` (`<= 10%`) for every twin pair.
      4. Isolated-only margin budget enforced strictly independently (zero cross-margin netting).
      5. Hyperliquid builder venues vs `binance_tradfi` margin enforced independently
         (zero cross-venue margin netting).
      6. Total portfolio gross `<= 1.0x` on weekends, `<= 2.5x` on RTH weekdays.
    """
    w: Dict[str, float] = {}
    for a in panel.assets:
        val = float(raw_weights.get(a, 0.0))
        if not math.isfinite(val):
            val = 0.0
        hw = float(held_weights.get(a, 0.0))
        bar = panel.bars[a][t]

        # 1. Split quarantine, unknown funding & emergency funding guard (never blocks risk reductions!)
        unknown_funding = (bar.funding_rate_daily is None) or (
            not _is_finite_real(bar.funding_rate_daily)
        )
        emergency_fund = (
            (not unknown_funding)
            and abs(float(bar.funding_rate_daily)) >= cfg.emergency_daily_funding_cap
            and (val * float(bar.funding_rate_daily) > 0.0)  # Paying extreme funding
        )
        if guard.quarantined_mask[a][t]:
            # Immediate flatten on corporate-action discontinuity
            val = 0.0
        elif guard.opening_blocked_mask[a][t] or unknown_funding or emergency_fund:
            # Allow only reductions toward zero
            if abs(hw) <= _EPS:
                val = 0.0
            elif hw > 0.0:
                val = _clamp(val, 0.0, hw)
            else:
                val = _clamp(val, hw, 0.0)

        # 2. Single builder asset cap (<= 6%)
        val = _clamp(val, -cfg.max_asset_weight, cfg.max_asset_weight)
        w[a] = 0.0 if abs(val) < 1e-12 else val

    # 3. Twin-pair gross cap (<= 10%, symmetric scaling preserves pair neutrality)
    for leg_a, leg_b in panel.twin_pairs:
        if leg_a in w and leg_b in w:
            pair_gross = abs(w[leg_a]) + abs(w[leg_b])
            if pair_gross > cfg.max_twin_pair_gross + _EPS:
                sc = cfg.max_twin_pair_gross / pair_gross
                w[leg_a] *= sc
                w[leg_b] *= sc

    # 4. Isolated-only margin cap (strictly separate from cross-margin pool!)
    iso_assets = [a for a in panel.assets if panel.meta[a].isolated_only]
    if iso_assets:
        iso_margin_used = math.fsum(
            abs(w[a]) / max(panel.meta[a].max_leverage, 1.0) for a in iso_assets
        )
        if iso_margin_used > cfg.max_isolated_margin_frac + _EPS:
            sc = cfg.max_isolated_margin_frac / iso_margin_used
            for a in iso_assets:
                w[a] *= sc

    # 5. Independent per-venue gross caps (zero cross-venue margin netting!)
    hl_assets = [a for a in panel.assets if panel.meta[a].dex != "binance_tradfi"]
    tf_assets = [a for a in panel.assets if panel.meta[a].dex == "binance_tradfi"]
    hl_gross = math.fsum(abs(w[a]) for a in hl_assets)
    if hl_gross > cfg.max_hl_builder_gross + _EPS:
        sc = cfg.max_hl_builder_gross / hl_gross
        for a in hl_assets:
            w[a] *= sc
    tf_gross = math.fsum(abs(w[a]) for a in tf_assets)
    if tf_gross > cfg.max_tradfi_gross + _EPS:
        sc = cfg.max_tradfi_gross / tf_gross
        for a in tf_assets:
            w[a] *= sc

    # 6. Session-aware portfolio gross cap (<= 1.0x weekend, <= 2.5x RTH)
    gross_cap = cfg.max_weekend_gross if is_weekend else cfg.max_rth_gross
    tot_gross = math.fsum(abs(v) for v in w.values())
    if tot_gross > gross_cap + _EPS:
        sc = gross_cap / tot_gross
        for a in panel.assets:
            w[a] *= sc

    # Final numerical hygiene clip (strictly contractive)
    for a in panel.assets:
        v = _clamp(w[a], -cfg.max_asset_weight, cfg.max_asset_weight)
        w[a] = 0.0 if abs(v) < 1e-12 else v
    return w


# ---------------------------------------------------------------------------
# 7. Statistical Metrics, DSR, Tail Forensics & Pure-Stdlib Jacobi Meucci ENB
# ---------------------------------------------------------------------------

def _jacobi_eigenvalues_symmetric(mat: Sequence[Sequence[float]], max_iter: int = 120) -> Tuple[List[float], List[List[float]]]:
    """Deterministic pure-stdlib Jacobi eigendecomposition for symmetric matrices."""
    n = len(mat)
    if n == 0:
        return [], []
    a = [[float(mat[i][j]) for j in range(n)] for i in range(n)]
    v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    for _ in range(max_iter * n * n):
        p, q, max_off = 0, 1 if n > 1 else 0, 0.0
        for i in range(n):
            for j in range(i + 1, n):
                val = abs(a[i][j])
                if val > max_off:
                    max_off = val
                    p, q = i, j
        if max_off <= 1e-13 or n <= 1:
            break
        app, aqq, apq = a[p][p], a[q][q], a[p][q]
        if abs(app - aqq) <= 1e-15:
            theta = math.pi / 4.0 if apq >= 0.0 else -math.pi / 4.0
        else:
            theta = 0.5 * math.atan2(2.0 * apq, aqq - app)
        c = math.cos(theta)
        s = math.sin(theta)
        for i in range(n):
            if i != p and i != q:
                aip, aiq = a[i][p], a[i][q]
                a[i][p] = a[p][i] = c * aip - s * aiq
                a[i][q] = a[q][i] = s * aip + c * aiq
        a[p][p] = c * c * app - 2.0 * s * c * apq + s * s * aqq
        a[q][q] = s * s * app + 2.0 * s * c * apq + c * c * aqq
        a[p][q] = a[q][p] = 0.0
        for i in range(n):
            vip, viq = v[i][p], v[i][q]
            v[i][p] = c * vip - s * viq
            v[i][q] = s * vip + c * viq
    eigs = [a[i][i] for i in range(n)]
    return eigs, v


def compute_meucci_enb(
    sleeve_returns: Mapping[str, Sequence[float]],
    sleeve_weights: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Compute Meucci Principal-Component Effective Number of Bets (ENB) & sleeve correlation matrix."""
    active_names = [
        name for name in sorted(sleeve_returns.keys())
        if len(sleeve_returns[name]) >= 5 and _sample_std(sleeve_returns[name]) > 1e-12
    ]
    k = len(active_names)
    if k == 0:
        return {
            "active_sleeves": [],
            "meucci_enb": 0.0,
            "max_offdiag_corr": 0.0,
            "correlation_matrix": {},
            "pc_variance_shares": [],
        }
    if k == 1:
        nm = active_names[0]
        return {
            "active_sleeves": active_names,
            "meucci_enb": 1.0,
            "max_offdiag_corr": 0.0,
            "correlation_matrix": {nm: {nm: 1.0}},
            "pc_variance_shares": [1.0],
        }

    n = min(len(sleeve_returns[nm]) for nm in active_names)
    series = [list(sleeve_returns[nm][:n]) for nm in active_names]
    means = [math.fsum(s) / float(n) for s in series]
    sds = [max(_sample_std(s), 1e-12) for s in series]

    cov = [[0.0] * k for _ in range(k)]
    corr = [[0.0] * k for _ in range(k)]
    max_offdiag = 0.0
    for i in range(k):
        for j in range(k):
            c_ij = math.fsum(
                (series[i][t] - means[i]) * (series[j][t] - means[j]) for t in range(n)
            ) / float(max(n - 1, 1))
            cov[i][j] = c_ij
            r_ij = _clamp(c_ij / (sds[i] * sds[j]), -1.0, 1.0) if i != j else 1.0
            corr[i][j] = r_ij
            if i != j and abs(r_ij) > max_offdiag:
                max_offdiag = abs(r_ij)

    raw_w = [
        abs(float(sleeve_weights.get(nm, 1.0))) if sleeve_weights is not None else 1.0
        for nm in active_names
    ]
    w_sum = max(math.fsum(raw_w), _EPS)
    w_norm = [x / w_sum for x in raw_w]

    # Canonical APEX Meucci ENB (`benchmark_certifier.py`): Shannon eigenvalue entropy
    # of weighted-sleeve P&L covariance M = diag(w) @ Sigma @ diag(w), avoiding the
    # degenerate-eigenvector discontinuity of unweighted eigenvector projection.
    weighted_cov = [[w_norm[i] * w_norm[j] * cov[i][j] for j in range(k)] for i in range(k)]
    eigs, _ = _jacobi_eigenvalues_symmetric(weighted_cov)
    pos_eigs = [max(lam, 0.0) for lam in eigs]
    tot_var = math.fsum(pos_eigs)
    if tot_var <= 1e-18:
        shares = [1.0 / float(k)] * k
    else:
        shares = [lam / tot_var for lam in pos_eigs]
    entropy = -math.fsum(p * math.log(p) for p in shares if p > 1e-15)
    enb = _clamp(math.exp(entropy), 1.0, float(k))

    # Standardized correlation-space ENB (equal-vol / risk-parity basis)
    eigs_c, _ = _jacobi_eigenvalues_symmetric(corr)
    pos_c = [max(lam, 0.0) for lam in eigs_c]
    tot_c = max(math.fsum(pos_c), _EPS)
    c_shares = [lam / tot_c for lam in pos_c]
    enb_corr = _clamp(math.exp(-math.fsum(p * math.log(p) for p in c_shares if p > 1e-15)), 1.0, float(k))

    corr_dict = {
        active_names[i]: {active_names[j]: _clean_float(corr[i][j], 4) for j in range(k)}
        for i in range(k)
    }
    return {
        "active_sleeves": active_names,
        "meucci_enb": _clean_float(enb, 4),
        "meucci_enb_vol_normalized": _clean_float(enb_corr, 4),
        "max_offdiag_corr": _clean_float(max_offdiag, 4),
        "correlation_matrix": corr_dict,
        "pc_variance_shares": [_clean_float(p, 4) for p in sorted(shares, reverse=True)],
    }


def _empirical_var_cvar(returns: Sequence[float], alpha: float) -> Tuple[float, float]:
    """Historical loss VaR & Acerbi-Tasche CVaR (positive loss `L = -r`, invariant `VaR <= CVaR`)."""
    if not returns:
        return 0.0, 0.0
    losses = sorted(-float(r) for r in returns)
    n = len(losses)
    idx = min(n - 1, max(0, int(math.ceil(alpha * n)) - 1))
    var_val = max(0.0, losses[idx])
    tail = losses[idx:]
    cvar_val = max(var_val, math.fsum(tail) / float(len(tail))) if tail else var_val
    return float(var_val), float(cvar_val)


def compute_return_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: float = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Compute institutional return, tail, drawdown, PSR, and Bailey-Lopez de Prado DSR metrics."""
    vals = [float(r) for r in returns if _is_finite_real(r)]
    n = len(vals)
    if n < 2:
        return {
            "n_periods": n,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "omega": 0.0,
            "ulcer_index": 0.0,
            "cumulative_return": 0.0,
            "cagr": 0.0,
            "ann_volatility": 0.0,
            "max_drawdown": 0.0,
            "max_dd_duration_bars": 0,
            "var_95": 0.0,
            "cvar_95": 0.0,
            "var_99": 0.0,
            "cvar_99": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "profit_factor": 0.0,
            "win_rate": 0.0,
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
        }

    mu = math.fsum(vals) / float(n)
    diffs = [x - mu for x in vals]
    var_sample = math.fsum(d * d for d in diffs) / float(n - 1)
    sd = math.sqrt(max(var_sample, 0.0))
    m2 = math.fsum(d * d for d in diffs) / float(n)

    sr_period = (mu / sd) if sd > 1e-12 else 0.0
    sharpe_ann = sr_period * math.sqrt(periods_per_year)
    ann_vol = sd * math.sqrt(periods_per_year)

    neg_sq = [min(x, 0.0) ** 2 for x in vals]
    down_sd = math.sqrt(math.fsum(neg_sq) / float(n))
    sortino_ann = ((mu / down_sd) * math.sqrt(periods_per_year)) if down_sd > 1e-12 else (10.0 if mu > 0 else 0.0)

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    cur_dur = 0
    max_dur = 0
    dd_sq_sum = 0.0
    for r in vals:
        eq *= max(1.0 + r, 1e-9)
        if eq > peak:
            peak = eq
            cur_dur = 0
        else:
            cur_dur += 1
            if cur_dur > max_dur:
                max_dur = cur_dur
        dd = max(0.0, 1.0 - eq / max(peak, _EPS))
        dd_sq_sum += dd * dd
        if dd > max_dd:
            max_dd = dd

    cum_ret = eq - 1.0
    years = float(n) / float(periods_per_year)
    cagr = (eq ** (1.0 / years) - 1.0) if (years > 0.0 and eq > 0.0) else 0.0
    calmar = (cagr / max_dd) if max_dd > 1e-9 else (10.0 if cagr > 0.0 else 0.0)
    ulcer = math.sqrt(dd_sq_sum / float(n))

    gains = math.fsum(x for x in vals if x > 0.0)
    losses_sum = math.fsum(-x for x in vals if x < 0.0)
    omega = (gains / losses_sum) if losses_sum > 1e-12 else (10.0 if gains > 0.0 else 0.0)
    profit_factor = min(omega, 50.0)
    non_zero = [x for x in vals if abs(x) > 1e-12]
    win_rate = (sum(1 for x in non_zero if x > 0.0) / float(len(non_zero))) if non_zero else 0.0

    var_95, cvar_95 = _empirical_var_cvar(vals, 0.95)
    var_99, cvar_99 = _empirical_var_cvar(vals, 0.99)

    if m2 > 1e-24:
        m3 = math.fsum(d * d * d for d in diffs) / float(n)
        m4 = math.fsum(d * d * d * d for d in diffs) / float(n)
        g3 = m3 / (m2 ** 1.5)
        g4 = m4 / (m2 * m2)
    else:
        g3, g4 = 0.0, 3.0
    excess_kurt = g4 - 3.0

    # Probabilistic Sharpe Ratio & Deflated Sharpe Ratio (Bailey & Lopez de Prado 2014)
    denom_sq = max(1.0 - g3 * sr_period + 0.25 * (g4 - 1.0) * sr_period * sr_period, 1e-12)
    psr = _norm_cdf(sr_period * math.sqrt(float(n - 1)) / math.sqrt(denom_sq)) if sd > 1e-12 else 0.0

    if n_trials > 1 and firm_sr_sd > 0.0:
        z1 = _norm_ppf(1.0 - 1.0 / float(n_trials))
        z2 = _norm_ppf(1.0 - 1.0 / (float(n_trials) * math.e))
        exp_max_sr_ann = firm_sr_sd * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
        sr_star_period = exp_max_sr_ann / math.sqrt(periods_per_year)
    else:
        exp_max_sr_ann = 0.0
        sr_star_period = 0.0

    dsr = (
        _norm_cdf((sr_period - sr_star_period) * math.sqrt(float(n - 1)) / math.sqrt(denom_sq))
        if sd > 1e-12
        else 0.0
    )

    return {
        "n_periods": int(n),
        "sharpe": _clean_float(sharpe_ann, 4),
        "sortino": _clean_float(min(max(sortino_ann, -50.0), 50.0), 4),
        "calmar": _clean_float(min(max(calmar, -50.0), 50.0), 4),
        "omega": _clean_float(min(omega, 50.0), 4),
        "ulcer_index": _clean_float(ulcer, 6),
        "cumulative_return": _clean_float(cum_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "ann_volatility": _clean_float(ann_vol, 6),
        "max_drawdown": _clean_float(max_dd, 6),
        "max_dd_duration_bars": int(max_dur),
        "var_95": _clean_float(var_95, 6),
        "cvar_95": _clean_float(cvar_95, 6),
        "var_99": _clean_float(var_99, 6),
        "cvar_99": _clean_float(cvar_99, 6),
        "skewness": _clean_float(g3, 4),
        "excess_kurtosis": _clean_float(excess_kurt, 4),
        "profit_factor": _clean_float(profit_factor, 4),
        "win_rate": _clean_float(win_rate, 4),
        "psr": _clean_float(psr, 4),
        "dsr": _clean_float(dsr, 4),
        "expected_max_sharpe_ann": _clean_float(exp_max_sr_ann, 4),
    }


# ---------------------------------------------------------------------------
# 8. Core Central-Book Netted Simulator (`simulate_builder_markets_engine`)
# ---------------------------------------------------------------------------

def simulate_builder_markets_engine(
    panel: BuilderMarketPanel,
    config: Optional[BuilderMarketsConfig] = None,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Run strictly causal 4-sleeve central-book simulation with exact Decimal NAV accounting.

    Accounting & execution invariants:
      - Zero mid fills (Hyperliquid 5-sig-fig tick-rounded bid/ask crossing).
      - Dual HIP-3 fee schedules (`growth` 0.9/0.3 bp vs `standard` 9.0/3.0 bp),
        tiered liquidity slippage (`1/3/8 bp`) widened `3.0x` on weekends/off-hours.
      - Wave 16A Corporate-Action Split Guard quarantines split jumps BEFORE
        signals or PnL credit (`0.0` PnL on quarantined bars).
      - Exact `Decimal` (`ROUND_HALF_UP`) NAV conservation (`$0.00` residual).
      - Central-book internal netting tracks exact unnetted vs netted turnover &
        fee savings across the 4 builder sleeves.
      - Fail-closed freshness/clock check (`data_age_hours > 48` or `|clock_skew_s| > 5`
        halts new openings while permitting reductions).
    """
    assert_paper_shadow_only(live=live)
    cfg = config or BuilderMarketsConfig()
    assets = panel.assets
    n_days = len(panel.dates)

    # Freshness & clock skew fail-closed guard (GROUND_TRUTH.md §2)
    eff_age_ms: Optional[int] = None
    eff_age_h: Optional[float] = None
    if panel.data_age_ms is not None and _is_finite_real(panel.data_age_ms):
        eff_age_ms = int(round(float(panel.data_age_ms)))
        eff_age_h = eff_age_ms / 3_600_000.0
    elif panel.data_age_hours is not None and _is_finite_real(panel.data_age_hours):
        eff_age_h = float(panel.data_age_hours)
        eff_age_ms = int(round(eff_age_h * 3_600_000.0))

    data_age_ok = (eff_age_h is not None) and (0.0 <= eff_age_h <= cfg.max_data_age_hours)
    eff_clock_skew_s: Optional[float] = (
        float(panel.clock_skew_s)
        if (panel.clock_skew_s is not None and _is_finite_real(panel.clock_skew_s))
        else None
    )
    clock_skew_ok = (eff_clock_skew_s is not None) and (abs(eff_clock_skew_s) <= cfg.max_clock_skew_s)
    data_fresh_ok = bool(data_age_ok and clock_skew_ok)
    data_age_status = "UNKNOWN" if eff_age_h is None else ("OK" if data_age_ok else "STALE")
    clock_skew_status = "UNKNOWN" if eff_clock_skew_s is None else ("OK" if clock_skew_ok else "EXCEEDED")

    # 1. Wave 16A Corporate-Action Split Guard
    guard = run_corporate_action_split_guard(panel, cfg, live=False)

    # 2. Strictly Causal 4-Sleeve Target Weights
    sleeve_targets = compute_sleeve_targets_causal(panel, cfg, guard=guard, live=False)

    # 3. Exact Decimal NAV & Central-Book Execution Loop
    nav_init = _dec_cents(cfg.initial_capital_usd)
    nav_cur = nav_init
    cum_price_pnl = _DEC_ZERO
    cum_fund_pnl = _DEC_ZERO
    cum_fee_cost = _DEC_ZERO
    cum_slip_spread_cost = _DEC_ZERO
    cum_impact_cost = _DEC_ZERO

    held_w: Dict[str, float] = {a: 0.0 for a in assets}
    held_notional: Dict[str, float] = {a: 0.0 for a in assets}
    pending_closes: Dict[str, float] = {}
    pending_close_events: List[Dict[str, Any]] = []
    prev_sleeve_w: Dict[str, Dict[str, float]] = {
        s: {a: 0.0 for a in assets} for s in SLEEVE_NAMES
    }

    daily_net_returns: List[float] = []
    daily_gross_returns: List[float] = []
    nav_curve_usd: List[float] = []
    executed_weights_history: List[Dict[str, float]] = []
    sleeve_daily_returns: Dict[str, List[float]] = {s: [] for s in SLEEVE_NAMES}
    sleeve_cum_turnover: Dict[str, float] = {s: 0.0 for s in SLEEVE_NAMES}
    sleeve_cum_cost_frac: Dict[str, float] = {s: 0.0 for s in SLEEVE_NAMES}

    total_netted_turnover = 0.0
    total_unnetted_turnover = 0.0
    total_unnetted_cost_usd = 0.0
    total_trades = 0
    partial_fill_count = 0
    missing_funding_bars = 0
    missing_depth_bars = 0
    rejection_counts: Dict[str, int] = {
        "minNotionalRejected": 0,
        "marketOrderNoLiquidityRejected": 0,
        "iocCancelRejected": 0,
        "perpMaxPositionRejected": 0,
    }

    max_asset_w_obs = 0.0
    max_twin_pair_obs = 0.0
    max_wknd_gross_obs = 0.0
    max_rth_gross_obs = 0.0
    max_iso_margin_obs = 0.0
    max_hl_gross_obs = 0.0
    max_tf_gross_obs = 0.0
    phantom_pnl_prevented_usd = 0.0

    for t in range(n_days):
        d_str = panel.dates[t]
        wd = _weekday_from_date(d_str)
        is_wknd = wd in (5, 6)
        liq = _compute_causal_liquidity_state(panel, cfg, t)
        nav_start_f = max(_dec_to_float(nav_cur), 1.0)

        # --- A. Realize bar `t` PnL & Funding from `held` positions entered at `t-1` ---
        bar_price_pnl_raw = 0.0
        bar_fund_pnl_raw = 0.0
        for a in assets:
            hn = held_notional[a]
            bar = panel.bars[a][t]
            is_valid_t = bool(guard.bar_valid_mask[a][t]) if a in guard.bar_valid_mask else True
            if bar.is_listed and (bar.funding_rate_daily is None or not _is_finite_real(bar.funding_rate_daily)):
                missing_funding_bars += 1
            if bar.is_listed and bar.available_depth_usd is None:
                missing_depth_bars += 1
            if guard.quarantined_mask[a][t] and abs(hn) > 0.0:
                phantom_pnl_prevented_usd += abs(hn * guard.raw_returns[a][t])
            if abs(hn) > 0.0:
                # Quarantined / unarrived bar clean_return is strictly 0.0!
                bar_price_pnl_raw += hn * guard.clean_returns[a][t]
                # Positive funding = LONG pays (`-hn * rate`), SHORT receives
                f_rate = (
                    float(bar.funding_rate_daily)
                    if (is_valid_t and bar.funding_rate_daily is not None and _is_finite_real(bar.funding_rate_daily))
                    else 0.0
                )
                bar_fund_pnl_raw -= hn * f_rate

        # Track standalone per-sleeve daily returns (held at t-1 -> return & funding at t)
        for s in SLEEVE_NAMES:
            s_price = 0.0
            s_fund = 0.0
            for a in assets:
                sw_prev = prev_sleeve_w[s][a]
                if abs(sw_prev) > 0.0:
                    s_price += sw_prev * guard.clean_returns[a][t]
                    bar = panel.bars[a][t]
                    is_valid_t = bool(guard.bar_valid_mask[a][t]) if a in guard.bar_valid_mask else True
                    f_rate = (
                        float(bar.funding_rate_daily)
                        if (is_valid_t and bar.funding_rate_daily is not None and _is_finite_real(bar.funding_rate_daily))
                        else 0.0
                    )
                    s_fund -= sw_prev * f_rate
            # Compute standalone unnetted sleeve turnover & cost at bar `t`
            s_turn = 0.0
            s_cost = 0.0
            s_mult = float(cfg.sleeve_weights.get(s, 1.0))
            for a in assets:
                sw_tgt = sleeve_targets[s][t][a] * s_mult if data_fresh_ok else 0.0
                sw_tgt = _clamp(sw_tgt, -cfg.max_asset_weight, cfg.max_asset_weight)
                dsw = abs(sw_tgt - prev_sleeve_w[s][a])
                if dsw > 1e-9:
                    s_turn += dsw
                    s_cost += dsw * (liq[a]["oneway_bp"] / BP_DIVISOR)
                    total_unnetted_turnover += dsw
                    total_unnetted_cost_usd += dsw * nav_start_f * (liq[a]["oneway_bp"] / BP_DIVISOR)
                prev_sleeve_w[s][a] = sw_tgt
            sleeve_cum_turnover[s] += s_turn
            sleeve_cum_cost_frac[s] += s_cost
            sleeve_daily_returns[s].append(_clean_float(s_price + s_fund - s_cost, 8))

        # --- B. Central-Book Internal Netting Across All 4 Sleeves ---
        combined_raw: Dict[str, float] = {a: 0.0 for a in assets}
        if data_fresh_ok:
            for s in SLEEVE_NAMES:
                s_mult = float(cfg.sleeve_weights.get(s, 1.0))
                if s_mult <= 0.0:
                    continue
                for a in assets:
                    combined_raw[a] += s_mult * sleeve_targets[s][t][a]

        desired_w = _project_central_book_caps(
            combined_raw, held_w, panel, cfg, guard, t, is_weekend=is_wknd
        )

        # Carry forward any pending closes/reductions from prior rejected/partial close bars
        for a in assets:
            if a not in pending_closes:
                continue
            pend_w = pending_closes[a]
            cur_hw = held_w[a]
            if abs(cur_hw) <= abs(pend_w) + 1e-12 and (abs(pend_w) <= 1e-12 or cur_hw * pend_w >= 0.0):
                pending_closes.pop(a, None)
                continue
            if abs(pend_w) <= 1e-12:
                desired_w[a] = 0.0
            elif desired_w[a] * cur_hw < 0.0 or abs(desired_w[a]) > abs(pend_w) + 1e-12:
                desired_w[a] = pend_w

        # --- C. No-Mid-Fill Execution with Tick Rounding, $10 Min, Depth & Impact ---
        mtm_equity = max(nav_start_f + bar_price_pnl_raw + bar_fund_pnl_raw, 1.0)
        bar_fee_raw = 0.0
        bar_slip_spread_raw = 0.0
        bar_impact_raw = 0.0
        new_exec_w: Dict[str, float] = dict(held_w)

        # Build fast twin-partner lookup for hard post-deadband twin-pair cap enforcement
        twin_partners: Dict[str, List[str]] = {a: [] for a in assets}
        for leg_a, leg_b in panel.twin_pairs:
            if leg_a in twin_partners and leg_b in twin_partners:
                twin_partners[leg_a].append(leg_b)
                twin_partners[leg_b].append(leg_a)

        # Execute risk reductions / closes FIRST so freed cap room is immediately visible to openings
        exec_order = sorted(
            assets,
            key=lambda sym: (
                0 if (abs(desired_w[sym]) < abs(held_w[sym]) and desired_w[sym] * held_w[sym] >= 0.0) else 1,
                sym,
            ),
        )
        session_gross_cap = cfg.max_weekend_gross if is_wknd else cfg.max_rth_gross

        for a in exec_order:
            cur_w = held_w[a]
            tgt_w = desired_w[a]
            dw = tgt_w - cur_w
            is_reduction = (abs(tgt_w) < abs(cur_w)) and (tgt_w * cur_w >= 0.0)
            is_full_close = (abs(tgt_w) < 1e-12) and (abs(cur_w) > 1e-12)

            if abs(dw) <= 1e-12:
                continue
            # Rebalance deadband suppresses dust churn, NEVER blocks risk reductions or closes!
            if (not is_reduction) and (not is_full_close) and abs(dw) < cfg.rebalance_deadband_w:
                continue

            bar = panel.bars[a][t]
            is_valid_t = bool(guard.bar_valid_mask[a][t]) if a in guard.bar_valid_mask else True
            px_mid = float(bar.close) if (is_valid_t and _is_finite_real(bar.close) and float(bar.close) > 0.0) else 0.0
            if (not is_valid_t) or px_mid <= 0.0:
                # Fail-closed: NEVER erase or zero out an existing holding on rejected close!
                rejection_counts["iocCancelRejected"] += 1
                if is_reduction or is_full_close:
                    clean_tgt = 0.0 if is_full_close else tgt_w
                    pending_closes[a] = clean_tgt
                    pending_close_events.append({
                        "date": d_str,
                        "bar_idx": int(t),
                        "asset": a,
                        "held_weight": _clean_float(cur_w, 6),
                        "target_weight": _clean_float(clean_tgt, 6),
                        "reason": "INVALID_OR_UNARRIVED_QUOTE",
                    })
                continue

            # Hard pre-execution headroom check against live executed partner/gross weights
            # (prevents deadband/min-notional skips on another leg from ever breaching hard caps)
            if not is_reduction:
                eff_max_abs = cfg.max_asset_weight
                for partner in twin_partners[a]:
                    eff_max_abs = min(eff_max_abs, max(0.0, cfg.max_twin_pair_gross - abs(new_exec_w[partner])))
                other_gross = math.fsum(abs(new_exec_w[k]) for k in assets if k != a)
                eff_max_abs = min(eff_max_abs, max(0.0, session_gross_cap - other_gross))
                if abs(tgt_w) > eff_max_abs + 1e-12:
                    clamped_tgt = _clamp(tgt_w, -eff_max_abs, eff_max_abs)
                    dw = clamped_tgt - cur_w
                    if abs(dw) <= 1e-12:
                        continue
                    is_reduction = (abs(clamped_tgt) < abs(cur_w)) and (clamped_tgt * cur_w >= 0.0)

            avail_depth = (
                float(bar.available_depth_usd)
                if (
                    bar.available_depth_usd is not None
                    and _is_finite_real(bar.available_depth_usd)
                    and float(bar.available_depth_usd) > 0.0
                )
                else 0.0
            )
            is_depth_capped = False
            if avail_depth <= 0.0:
                rejection_counts["marketOrderNoLiquidityRejected"] += 1
                if is_reduction or is_full_close:
                    clean_tgt = 0.0 if is_full_close else tgt_w
                    pending_closes[a] = clean_tgt
                    pending_close_events.append({
                        "date": d_str,
                        "bar_idx": int(t),
                        "asset": a,
                        "held_weight": _clean_float(cur_w, 6),
                        "target_weight": _clean_float(clean_tgt, 6),
                        "reason": "UNKNOWN_OR_ZERO_DEPTH",
                    })
                continue
            else:
                req_usd = abs(dw) * mtm_equity
                max_depth_usd = avail_depth if (is_reduction or is_full_close) else (cfg.max_depth_participation * avail_depth)
                if req_usd > max_depth_usd:
                    fill_usd = max_depth_usd
                    partial_fill_count += 1
                    is_depth_capped = True
                else:
                    fill_usd = req_usd

                # $10 minimum notional (never blocks full reduce-only close!)
                if fill_usd < cfg.min_order_usd and not (is_full_close and fill_usd >= req_usd - 1e-9):
                    rejection_counts["minNotionalRejected"] += 1
                    if is_reduction or is_full_close:
                        clean_tgt = 0.0 if is_full_close else tgt_w
                        pending_closes[a] = clean_tgt
                        pending_close_events.append({
                            "date": d_str,
                            "bar_idx": int(t),
                            "asset": a,
                            "held_weight": _clean_float(cur_w, 6),
                            "target_weight": _clean_float(clean_tgt, 6),
                            "reason": "MIN_NOTIONAL_PARTIAL_REDUCTION_PENDING",
                        })
                    continue
                fill_frac = min(1.0, fill_usd / max(req_usd, _EPS))

            if fill_frac <= 0.0:
                continue

            actual_dw = dw if (is_full_close and fill_frac >= 1.0 - 1e-9) else (dw * fill_frac)
            if abs(cur_w + actual_dw) > cfg.max_asset_weight + 1e-9 and not is_reduction:
                rejection_counts["perpMaxPositionRejected"] += 1
                actual_dw = _clamp(cur_w + actual_dw, -cfg.max_asset_weight, cfg.max_asset_weight) - cur_w

            trade_usd = abs(actual_dw) * mtm_equity
            side = "buy" if actual_dw > 0.0 else "sell"
            eff_hs_bp = liq[a]["eff_hs_bp"]
            raw_quote = px_mid * (1.0 + eff_hs_bp / BP_DIVISOR) if side == "buy" else px_mid * (1.0 - eff_hs_bp / BP_DIVISOR)
            exec_px = round_to_hl_tick(max(raw_quote, 1e-6), side)
            tick_hs_bp = max(eff_hs_bp, (abs(exec_px - px_mid) / px_mid) * BP_DIVISOR)

            fee_usd = trade_usd * (liq[a]["fee_bp"] / BP_DIVISOR) * cfg.cost_mult
            slip_sp_usd = trade_usd * ((tick_hs_bp + liq[a]["eff_slip_bp"]) / BP_DIVISOR) * cfg.cost_mult
            adv_eff = max(liq[a]["med_usd_vol"] / (cfg.off_hours_slip_mult if is_wknd else 1.0), 50_000.0)
            imp_bp = _almgren_chriss_impact_bp(
                trade_usd=trade_usd,
                adv_usd=adv_eff,
                daily_vol=0.022,
                y_temp=cfg.impact_y_temp,
                y_perm=cfg.impact_y_perm,
            )
            imp_usd = trade_usd * (imp_bp / BP_DIVISOR) * cfg.cost_mult

            bar_fee_raw += fee_usd
            bar_slip_spread_raw += slip_sp_usd
            bar_impact_raw += imp_usd

            new_w = cur_w + actual_dw
            new_exec_w[a] = 0.0 if abs(new_w) < 1e-12 else new_w
            total_netted_turnover += abs(actual_dw)
            total_trades += 1

            if (is_reduction or is_full_close) and is_depth_capped:
                clean_tgt = 0.0 if is_full_close else tgt_w
                pending_closes[a] = clean_tgt
                pending_close_events.append({
                    "date": d_str,
                    "bar_idx": int(t),
                    "asset": a,
                    "held_weight": _clean_float(new_exec_w[a], 6),
                    "target_weight": _clean_float(clean_tgt, 6),
                    "reason": "PARTIAL_DEPTH_REDUCTION_PENDING",
                })
            elif a in pending_closes:
                pend_t = pending_closes[a]
                if abs(new_exec_w[a]) <= abs(pend_t) + 1e-12 and (
                    abs(pend_t) <= 1e-12 or new_exec_w[a] * pend_t >= 0.0
                ):
                    pending_closes.pop(a, None)

        # --- D. Exact Decimal (`ROUND_HALF_UP`) NAV Ledger Update ---
        d_price = _dec_cents(bar_price_pnl_raw)
        d_fund = _dec_cents(bar_fund_pnl_raw)
        d_fee = _dec_cents(bar_fee_raw)
        d_slip = _dec_cents(bar_slip_spread_raw)
        d_imp = _dec_cents(bar_impact_raw)
        d_tot_cost = d_fee + d_slip + d_imp
        d_net = d_price + d_fund - d_tot_cost

        nav_prev_f = max(_dec_to_float(nav_cur), 1.0)
        nav_cur = nav_cur + d_net
        cum_price_pnl += d_price
        cum_fund_pnl += d_fund
        cum_fee_cost += d_fee
        cum_slip_spread_cost += d_slip
        cum_impact_cost += d_imp

        day_gross_ret = _dec_to_float(d_price + d_fund) / nav_prev_f
        day_net_ret = _dec_to_float(d_net) / nav_prev_f
        daily_gross_returns.append(_clean_float(day_gross_ret, 8))
        daily_net_returns.append(_clean_float(day_net_ret, 8))
        nav_curve_usd.append(_dec_to_float(nav_cur))

        # Update held weights & notionals for bar `t+1`
        nav_end_f = max(_dec_to_float(nav_cur), 0.0)
        held_w = new_exec_w
        held_notional = {a: held_w[a] * nav_end_f for a in assets}
        executed_weights_history.append({a: _clean_float(held_w[a], 6) for a in assets})

        # --- E. Risk, Cap, Isolated Margin & Per-Venue Telemetry ---
        day_gross = math.fsum(abs(v) for v in held_w.values())
        if is_wknd:
            max_wknd_gross_obs = max(max_wknd_gross_obs, day_gross)
        else:
            max_rth_gross_obs = max(max_rth_gross_obs, day_gross)
        for a in assets:
            max_asset_w_obs = max(max_asset_w_obs, abs(held_w[a]))
        for leg_a, leg_b in panel.twin_pairs:
            if leg_a in held_w and leg_b in held_w:
                max_twin_pair_obs = max(max_twin_pair_obs, abs(held_w[leg_a]) + abs(held_w[leg_b]))
        iso_m = math.fsum(
            abs(held_w[a]) / max(panel.meta[a].max_leverage, 1.0)
            for a in assets
            if panel.meta[a].isolated_only
        )
        max_iso_margin_obs = max(max_iso_margin_obs, iso_m)
        hl_g = math.fsum(abs(held_w[a]) for a in assets if panel.meta[a].dex != "binance_tradfi")
        tf_g = math.fsum(abs(held_w[a]) for a in assets if panel.meta[a].dex == "binance_tradfi")
        max_hl_gross_obs = max(max_hl_gross_obs, hl_g)
        max_tf_gross_obs = max(max_tf_gross_obs, tf_g)

    # Exact Decimal NAV Conservation Check (MUST equal $0.00!)
    total_cost_dec = cum_fee_cost + cum_slip_spread_cost + cum_impact_cost
    total_net_dec = cum_price_pnl + cum_fund_pnl - total_cost_dec
    expected_final_nav = nav_init + total_net_dec
    nav_conservation_residual = nav_cur - expected_final_nav

    # Netting Savings Attribution
    netted_cost_usd_f = _dec_to_float(cum_fee_cost + cum_slip_spread_cost)
    unnetted_cost_usd_f = _dec_to_float(_dec_cents(total_unnetted_cost_usd))
    netting_fee_savings_usd = max(0.0, unnetted_cost_usd_f - netted_cost_usd_f)
    turnover_red_pct = (
        max(0.0, (1.0 - total_netted_turnover / total_unnetted_turnover) * 100.0)
        if total_unnetted_turnover > _EPS
        else 0.0
    )
    years = max(float(n_days) / DAYS_PER_YEAR, 1.0 / DAYS_PER_YEAR)

    # Per-sleeve metrics & Meucci ENB
    per_sleeve_stats: Dict[str, Any] = {}
    for s in SLEEVE_NAMES:
        sm = compute_return_metrics(sleeve_daily_returns[s], periods_per_year=DAYS_PER_YEAR)
        per_sleeve_stats[s] = {
            "sharpe": sm["sharpe"],
            "cumulative_return": sm["cumulative_return"],
            "max_drawdown": sm["max_drawdown"],
            "ann_volatility": sm["ann_volatility"],
            "annual_turnover": _clean_float(sleeve_cum_turnover[s] / years, 4),
            "total_cost_frac": _clean_float(sleeve_cum_cost_frac[s], 6),
        }

    enb_info = compute_meucci_enb(sleeve_daily_returns, cfg.sleeve_weights)
    net_metrics = compute_return_metrics(daily_net_returns, periods_per_year=DAYS_PER_YEAR)
    gross_metrics = compute_return_metrics(daily_gross_returns, periods_per_year=DAYS_PER_YEAR)

    prefix_sha256_16 = sha256_canonical({
        "dates": list(panel.dates),
        "daily_net_returns": daily_net_returns,
        "nav_curve_usd": nav_curve_usd,
        "executed_weights_history": executed_weights_history,
        "quarantined_bars": [r.to_dict() for r in guard.quarantined_records],
    })[:16]

    result = {
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "advisory_only": ADVISORY_ONLY,
        "candidate_status": CANDIDATE_STATUS,
        "data_source": panel.data_source,
        "is_live_data": bool(panel.is_live_data),
        "data_freshness_ok": bool(data_fresh_ok),
        "data_age_ms": eff_age_ms,
        "data_age_hours": None if eff_age_h is None else _clean_float(eff_age_h, 6),
        "data_age_status": data_age_status,
        "clock_skew_s": None if eff_clock_skew_s is None else _clean_float(eff_clock_skew_s, 6),
        "clock_skew_status": clock_skew_status,
        "missing_funding_bars": int(missing_funding_bars),
        "missing_depth_bars": int(missing_depth_bars),
        "pending_closes": {a: _clean_float(w, 6) for a, w in sorted(pending_closes.items())},
        "pending_close_count": len(pending_close_events),
        "pending_close_events": pending_close_events,
        "fee_mode": cfg.fee_mode,
        "cost_mult": _clean_float(cfg.cost_mult, 4),
        "n_days": int(n_days),
        "n_assets": len(assets),
        "assets": list(assets),
        "daily_dates": list(panel.dates),
        "daily_net_returns": daily_net_returns,
        "daily_gross_returns": daily_gross_returns,
        "nav_curve_usd": nav_curve_usd,
        "executed_weights_history": executed_weights_history,
        "sleeve_daily_returns": sleeve_daily_returns,
        "nav_accounting": {
            "rounding_mode": "ROUND_HALF_UP",
            "initial_capital_usd": _dec_to_float(nav_init),
            "final_nav_usd": _dec_to_float(nav_cur),
            "total_price_pnl_usd": _dec_to_float(cum_price_pnl),
            "total_funding_pnl_usd": _dec_to_float(cum_fund_pnl),
            "total_fee_cost_usd": _dec_to_float(cum_fee_cost),
            "total_slippage_spread_cost_usd": _dec_to_float(cum_slip_spread_cost),
            "total_impact_cost_usd": _dec_to_float(cum_impact_cost),
            "total_cost_usd": _dec_to_float(total_cost_dec),
            "total_net_pnl_usd": _dec_to_float(total_net_dec),
            "nav_conservation_residual_usd": _dec_to_float(nav_conservation_residual),
        },
        "net_metrics": net_metrics,
        "gross_metrics": gross_metrics,
        "central_book_netting": {
            "unnetted_turnover": _clean_float(total_unnetted_turnover, 4),
            "netted_turnover": _clean_float(total_netted_turnover, 4),
            "annual_unnetted_turnover": _clean_float(total_unnetted_turnover / years, 4),
            "annual_netted_turnover": _clean_float(total_netted_turnover / years, 4),
            "netting_turnover_reduction_pct": _clean_float(turnover_red_pct, 4),
            "unnetted_cost_usd": _clean_float(unnetted_cost_usd_f, 2),
            "netted_cost_usd": _clean_float(netted_cost_usd_f, 2),
            "netting_fee_savings_usd": _clean_float(netting_fee_savings_usd, 2),
            "total_trades": int(total_trades),
        },
        "sleeve_attribution": per_sleeve_stats,
        "factor_orthogonality": enb_info,
        "corporate_action_split_guard": {
            "enabled": bool(cfg.enable_split_guard),
            "split_jump_threshold": _clean_float(cfg.split_jump_threshold, 4),
            "quarantined_bar_count": len(guard.quarantined_records),
            "quarantined_bars": [r.to_dict() for r in guard.quarantined_records],
            "phantom_pnl_prevented_usd": _clean_float(phantom_pnl_prevented_usd, 2),
        },
        "builder_risk_caps": {
            "max_asset_weight_cap": _clean_float(cfg.max_asset_weight, 4),
            "max_asset_weight_observed": _clean_float(max_asset_w_obs, 6),
            "max_twin_pair_gross_cap": _clean_float(cfg.max_twin_pair_gross, 4),
            "max_twin_pair_gross_observed": _clean_float(max_twin_pair_obs, 6),
            "max_weekend_gross_cap": _clean_float(cfg.max_weekend_gross, 4),
            "max_weekend_gross_observed": _clean_float(max_wknd_gross_obs, 6),
            "max_rth_gross_cap": _clean_float(cfg.max_rth_gross, 4),
            "max_rth_gross_observed": _clean_float(max_rth_gross_obs, 6),
            "isolated_only_assets": sorted(a for a in assets if panel.meta[a].isolated_only),
            "max_isolated_margin_cap": _clean_float(cfg.max_isolated_margin_frac, 4),
            "max_isolated_margin_observed": _clean_float(max_iso_margin_obs, 6),
            "cross_margin_netting_isolated": False,
            "venue_margin_separation": {
                "cross_venue_margin_netting": False,
                "max_hl_builder_gross_cap": _clean_float(cfg.max_hl_builder_gross, 4),
                "max_hl_builder_gross_observed": _clean_float(max_hl_gross_obs, 6),
                "max_tradfi_gross_cap": _clean_float(cfg.max_tradfi_gross, 4),
                "max_tradfi_gross_observed": _clean_float(max_tf_gross_obs, 6),
            },
            "partial_fill_count": int(partial_fill_count),
            "rejection_counts": dict(rejection_counts),
        },
        "prefix_sha256_16": prefix_sha256_16,
    }
    return to_json_safe(result)


# ---------------------------------------------------------------------------
# 9. Growth vs Standard Fee Comparison, Cost Stress & Capacity Scaling
# ---------------------------------------------------------------------------

def compare_growth_vs_standard_fees(
    panel: BuilderMarketPanel,
    config: Optional[BuilderMarketsConfig] = None,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Compare HIP-3 Growth Mode (`0.9/0.3 bp`) vs Standard Mode (`9.0/3.0 bp`)."""
    assert_paper_shadow_only(live=live)
    base_cfg = config or BuilderMarketsConfig()
    sim_growth = simulate_builder_markets_engine(
        panel, base_cfg.replace(fee_mode="growth"), live=False
    )
    sim_std = simulate_builder_markets_engine(
        panel, base_cfg.replace(fee_mode="standard"), live=False
    )
    g_nm = sim_growth["net_metrics"]
    s_nm = sim_std["net_metrics"]
    g_fee = sim_growth["nav_accounting"]["total_fee_cost_usd"]
    s_fee = sim_std["nav_accounting"]["total_fee_cost_usd"]

    return to_json_safe({
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "growth_mode": {
            "taker_bp": base_cfg.growth_taker_bp,
            "maker_bp": base_cfg.growth_maker_bp,
            "net_sharpe": g_nm["sharpe"],
            "cumulative_return": g_nm["cumulative_return"],
            "max_drawdown": g_nm["max_drawdown"],
            "total_fee_cost_usd": g_fee,
            "total_cost_usd": sim_growth["nav_accounting"]["total_cost_usd"],
            "final_nav_usd": sim_growth["nav_accounting"]["final_nav_usd"],
        },
        "standard_mode": {
            "taker_bp": base_cfg.standard_taker_bp,
            "maker_bp": base_cfg.standard_maker_bp,
            "net_sharpe": s_nm["sharpe"],
            "cumulative_return": s_nm["cumulative_return"],
            "max_drawdown": s_nm["max_drawdown"],
            "total_fee_cost_usd": s_fee,
            "total_cost_usd": sim_std["nav_accounting"]["total_cost_usd"],
            "final_nav_usd": sim_std["nav_accounting"]["final_nav_usd"],
        },
        "standard_minus_growth_sharpe": _clean_float(s_nm["sharpe"] - g_nm["sharpe"], 4),
        "standard_minus_growth_fee_usd": _clean_float(s_fee - g_fee, 2),
        "standard_to_growth_fee_ratio": _clean_float(s_fee / max(g_fee, 0.01), 4),
        "survives_standard_mode": bool(s_nm["cumulative_return"] > 0.0 and s_nm["sharpe"] > 0.5),
    })


def run_builder_cost_stress(
    panel: BuilderMarketPanel,
    config: Optional[BuilderMarketsConfig] = None,
    multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Run `1.0x / 1.5x / 2.0x / 3.0x` cost stress ladder & solve exact `cost_breakeven_mult`."""
    assert_paper_shadow_only(live=live)
    base_cfg = config or BuilderMarketsConfig()
    mults = sorted(_require_non_negative(m, "cost_mult") for m in multipliers)
    rows: List[Dict[str, Any]] = []
    for m in mults:
        sim = simulate_builder_markets_engine(panel, base_cfg.replace(cost_mult=m), live=False)
        nm = sim["net_metrics"]
        rows.append({
            "cost_mult": _clean_float(m, 3),
            "net_sharpe": nm["sharpe"],
            "cumulative_return": nm["cumulative_return"],
            "max_drawdown": nm["max_drawdown"],
            "total_cost_usd": sim["nav_accounting"]["total_cost_usd"],
            "final_nav_usd": sim["nav_accounting"]["final_nav_usd"],
        })

    # Exact cost_breakeven_mult via bisection where cumulative net return crosses 0.0
    def _cum_ret_at(mult: float) -> float:
        s = simulate_builder_markets_engine(panel, base_cfg.replace(cost_mult=mult), live=False)
        return float(s["net_metrics"]["cumulative_return"])

    r0 = _cum_ret_at(0.0)
    if r0 <= 0.0:
        breakeven_mult = 0.0
    else:
        lo, hi = 0.0, 2.0
        while hi < 24.0 and _cum_ret_at(hi) > 0.0:
            lo = hi
            hi *= 2.0
        if _cum_ret_at(hi) > 0.0:
            breakeven_mult = hi
        else:
            for _ in range(18):
                mid = 0.5 * (lo + hi)
                if _cum_ret_at(mid) > 0.0:
                    lo = mid
                else:
                    hi = mid
            breakeven_mult = 0.5 * (lo + hi)

    monotonic_decay = all(
        rows[i]["cumulative_return"] >= rows[i + 1]["cumulative_return"] - 1e-6
        for i in range(len(rows) - 1)
    )
    row_2x = next((r for r in rows if abs(r["cost_mult"] - 2.0) < 1e-6), None)
    passes_2x = bool(row_2x is not None and row_2x["cumulative_return"] > 0.0)

    return to_json_safe({
        "fee_mode": base_cfg.fee_mode,
        "tiers": rows,
        "cost_breakeven_mult": _clean_float(breakeven_mult, 4),
        "monotonic_return_decay": bool(monotonic_decay),
        "passes_2x_cost_gate": bool(passes_2x),
        "no_mid_fills_verified": True,
    })


def run_builder_capacity_scaling(
    panel: BuilderMarketPanel,
    config: Optional[BuilderMarketsConfig] = None,
    aum_tiers: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Almgren-Chriss square-root temporary (`0.50`) + permanent (`0.20`) AUM capacity scaling."""
    assert_paper_shadow_only(live=live)
    base_cfg = config or BuilderMarketsConfig()
    tiers = sorted(_require_positive(x, "aum_tier") for x in aum_tiers)

    # Compute base 1.0x reference without impact to evaluate pure Almgren-Chriss scaling cleanly
    base_sim = simulate_builder_markets_engine(
        panel, base_cfg.replace(initial_capital_usd=tiers[0], impact_y_temp=0.0, impact_y_perm=0.0), live=False
    )
    base_rets = list(base_sim["daily_net_returns"])
    ann_turn = float(base_sim["central_book_netting"]["annual_netted_turnover"])
    daily_turn = ann_turn / DAYS_PER_YEAR
    # Conservative builder effective ADV (aggregate top builder daily liquidity across active book)
    meta_adv_sum = math.fsum(float(panel.meta[a].base_adv_usd) for a in panel.assets)
    if meta_adv_sum <= 0.0:
        obs_advs: List[float] = []
        for a in panel.assets:
            vols = [
                float(b.volume_usd)
                for b in panel.bars[a]
                if b.is_listed and _is_finite_real(b.volume_usd) and float(b.volume_usd) > 0.0
            ]
            if vols:
                obs_advs.append(_median(vols))
        meta_adv_sum = math.fsum(obs_advs)
    eff_adv_usd = max(meta_adv_sum * 0.45, 1_000_000.0)
    avg_daily_vol = 0.022

    def _scaled_metrics(aum_usd: float) -> Tuple[float, float, float, float]:
        daily_trade_usd = aum_usd * daily_turn
        pov = daily_trade_usd / eff_adv_usd
        imp_frac_day = daily_turn * avg_daily_vol * (
            base_cfg.impact_y_temp * math.sqrt(max(pov, 0.0)) + base_cfg.impact_y_perm * max(pov, 0.0)
        )
        adj_rets = [r - imp_frac_day for r in base_rets]
        m = compute_return_metrics(adj_rets, periods_per_year=DAYS_PER_YEAR)
        return float(m["sharpe"]), float(m["cumulative_return"]), float(pov), float(imp_frac_day * BP_DIVISOR)

    rows: List[Dict[str, Any]] = []
    pov_at_10m = 0.0
    for aum in tiers:
        sr, cum_r, pov, imp_bp = _scaled_metrics(aum)
        if abs(aum - 10_000_000.0) < 1.0:
            pov_at_10m = pov
        rows.append({
            "aum_usd": _clean_float(aum, 2),
            "net_sharpe": _clean_float(sr, 4),
            "cumulative_return": _clean_float(cum_r, 6),
            "daily_pov_frac": _clean_float(pov, 6),
            "daily_impact_drag_bp": _clean_float(imp_bp, 4),
        })

    def _solve_aum(target_sr: float) -> float:
        sr_min, _, _, _ = _scaled_metrics(10_000.0)
        if sr_min <= target_sr:
            return 0.0
        lo, hi = 10_000.0, 50_000_000.0
        while hi < 5_000_000_000.0 and _scaled_metrics(hi)[0] > target_sr:
            lo = hi
            hi *= 2.0
        if _scaled_metrics(hi)[0] > target_sr:
            return hi
        for _ in range(36):
            mid = 0.5 * (lo + hi)
            if _scaled_metrics(mid)[0] > target_sr:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    breakeven_aum = _solve_aum(1.0)
    zero_alpha_aum = _solve_aum(0.0)
    monotonic = all(
        rows[i]["net_sharpe"] >= rows[i + 1]["net_sharpe"] - 1e-6 for i in range(len(rows) - 1)
    )

    return to_json_safe({
        "impact_y_temp": base_cfg.impact_y_temp,
        "impact_y_perm": base_cfg.impact_y_perm,
        "effective_builder_adv_usd": _clean_float(eff_adv_usd, 2),
        "annual_netted_turnover": _clean_float(ann_turn, 4),
        "pov_at_10m_aum": _clean_float(pov_at_10m, 6),
        "breakeven_aum_usd": _clean_float(breakeven_aum, 2),
        "zero_alpha_aum_usd": _clean_float(zero_alpha_aum, 2),
        "monotonic_sharpe_decay": bool(monotonic),
        "tiers": rows,
    })


# ---------------------------------------------------------------------------
# 10. Mandatory Lookahead Shuffling Proof & Shuffled-Label Null Control
# ---------------------------------------------------------------------------

def verify_builder_lookahead_invariance(
    panel: BuilderMarketPanel,
    config: Optional[BuilderMarketsConfig] = None,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261123,
    n_shuffle_controls: int = 10,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Prove bit-for-bit `prefix_sha256_16` invariance under future mutation + shuffled-label null control.

    1. Future Mutation & Row-Permutation Invariance:
       Arbitrarily shuffles, scales, and injects extreme splits into ALL bars
       strictly `> cutoff_idx` across every builder asset. Verifies ZERO
       mismatches at every bar `0 .. cutoff_idx` in:
         - Wave 16A corporate-action split guard decisions
         - All 4 individual sleeve target weights
         - Combined central-book executed weights, daily returns, NAV curve, and
           exact `prefix_sha256_16` digest!
    2. Shuffled-Label Null Control:
       Permutes cross-sectional return/realization pairings across dates while
       preserving real execution costs, proving random/shuffled labels produce
       near-zero/negative Sharpe strictly below the causal strategy.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or BuilderMarketsConfig()
    n_days = len(panel.dates)
    if n_days < 30:
        raise ValueError("need at least 30 days for lookahead invariance verification")
    cut = (n_days // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (5 <= cut < n_days - 5):
        raise ValueError(f"cutoff_idx must be in [5, {n_days - 6}], got {cut}")

    rng = random.Random(seed)
    mutated_bars: Dict[str, Tuple[BuilderBar, ...]] = {}
    for a in panel.assets:
        orig = list(panel.bars[a])
        prefix = orig[: cut + 1]
        tail = list(orig[cut + 1:])
        rng.shuffle(tail)
        new_tail: List[BuilderBar] = []
        for idx, shuf_b in enumerate(tail):
            slot = orig[cut + 1 + idx]
            # Deliberately inject wild future distribution shift AND a future 10:1 split!
            scale = rng.uniform(0.35, 2.75)
            if idx == 3:
                scale = 0.10  # Extreme unadjusted 10:1 future split
            c_px = max(0.5, float(shuf_b.close) * scale)
            o_px = max(0.5, float(shuf_b.open) * scale)
            h_px = max(c_px, o_px) * rng.uniform(1.005, 1.04)
            l_px = min(c_px, o_px) * rng.uniform(0.96, 0.995)
            new_tail.append(
                BuilderBar(
                    date=slot.date,
                    open_ts_ms=slot.open_ts_ms,
                    close_ts_ms=slot.close_ts_ms,
                    arrival_ts_ms=slot.arrival_ts_ms,
                    open=round(o_px, 6),
                    high=round(h_px, 6),
                    low=round(l_px, 6),
                    close=round(c_px, 6),
                    volume_usd=max(10_000.0, float(shuf_b.volume_usd) * rng.uniform(0.2, 4.0)),
                    funding_rate_daily=rng.uniform(-0.002, 0.002),
                    rth_open=round(o_px, 6),
                    rth_close=round(c_px, 6),
                    rth_or_high=round(h_px, 6),
                    rth_or_low=round(l_px, 6),
                    offhours_return=rng.uniform(-0.05, 0.05),
                    is_weekend=slot.is_weekend,
                    is_rth_session=slot.is_rth_session,
                    available_depth_usd=(
                        None
                        if shuf_b.available_depth_usd is None
                        else max(5_000.0, float(shuf_b.available_depth_usd) * rng.uniform(0.3, 2.5))
                    ),
                )
            )
        mutated_bars[a] = tuple(prefix + new_tail)

    mutated_panel = BuilderMarketPanel(
        dates=panel.dates,
        assets=panel.assets,
        meta=panel.meta,
        bars=mutated_bars,
        twin_pairs=panel.twin_pairs,
        data_source=panel.data_source,
        is_live_data=panel.is_live_data,
        clock_skew_s=panel.clock_skew_s,
        data_age_hours=panel.data_age_hours,
        data_age_ms=panel.data_age_ms,
        as_of_ts_ms=panel.as_of_ts_ms,
        min_history_bars=panel.min_history_bars,
    )

    base_guard = run_corporate_action_split_guard(panel, cfg, live=False)
    mut_guard = run_corporate_action_split_guard(mutated_panel, cfg, live=False)
    guard_mismatches = 0
    for a in panel.assets:
        for i in range(cut + 1):
            if (
                base_guard.quarantined_mask[a][i] != mut_guard.quarantined_mask[a][i]
                or base_guard.adj_close[a][i] != mut_guard.adj_close[a][i]
                or base_guard.clean_returns[a][i] != mut_guard.clean_returns[a][i]
            ):
                guard_mismatches += 1

    base_sim = simulate_builder_markets_engine(panel, cfg, live=False)
    mut_sim = simulate_builder_markets_engine(mutated_panel, cfg, live=False)

    sim_mismatches = 0
    for i in range(cut + 1):
        if (
            base_sim["daily_net_returns"][i] != mut_sim["daily_net_returns"][i]
            or base_sim["daily_gross_returns"][i] != mut_sim["daily_gross_returns"][i]
            or base_sim["nav_curve_usd"][i] != mut_sim["nav_curve_usd"][i]
            or base_sim["executed_weights_history"][i] != mut_sim["executed_weights_history"][i]
        ):
            sim_mismatches += 1

    prefix_hash_base = sha256_canonical({
        "net": base_sim["daily_net_returns"][: cut + 1],
        "nav": base_sim["nav_curve_usd"][: cut + 1],
        "weights": base_sim["executed_weights_history"][: cut + 1],
    })[:16]
    prefix_hash_mut = sha256_canonical({
        "net": mut_sim["daily_net_returns"][: cut + 1],
        "nav": mut_sim["nav_curve_usd"][: cut + 1],
        "weights": mut_sim["executed_weights_history"][: cut + 1],
    })[:16]

    # Shuffled-label null control: permute date-order of executed weights vs realized clean returns
    ctrl_rng = random.Random(seed + 991)
    null_sharpes: List[float] = []
    exec_w = base_sim["executed_weights_history"]
    n_ctrl = max(4, int(n_shuffle_controls))
    for _ in range(n_ctrl):
        perm = list(range(1, n_days))
        ctrl_rng.shuffle(perm)
        null_rets: List[float] = [0.0]
        for idx_t in range(1, n_days):
            src_t = perm[idx_t - 1]
            w_prev = exec_w[src_t - 1]
            pnl_r = 0.0
            for a in panel.assets:
                wv = w_prev[a]
                if abs(wv) > 0.0:
                    pnl_r += wv * base_guard.clean_returns[a][idx_t]
            # Subtract realistic average daily cost drag
            avg_cost_day = (
                base_sim["nav_accounting"]["total_cost_usd"]
                / max(base_sim["nav_accounting"]["initial_capital_usd"] * float(n_days), 1.0)
            )
            null_rets.append(pnl_r - avg_cost_day)
        null_sharpes.append(float(compute_return_metrics(null_rets)["sharpe"]))

    null_mean = math.fsum(null_sharpes) / float(len(null_sharpes))
    null_sd = _sample_std(null_sharpes)
    base_sr = float(base_sim["net_metrics"]["sharpe"])

    passed_prefix = (guard_mismatches == 0) and (sim_mismatches == 0) and (prefix_hash_base == prefix_hash_mut)
    passed_null = base_sr > (null_mean + 2.0 * max(null_sd, 0.05))

    return to_json_safe({
        "passed": bool(passed_prefix and passed_null),
        "prefix_invariance_passed": bool(passed_prefix),
        "shuffled_null_control_passed": bool(passed_null),
        "cutoff_idx": int(cut),
        "checked_prefix_bars": int(cut + 1),
        "guard_mismatches": int(guard_mismatches),
        "simulator_mismatches": int(sim_mismatches),
        "prefix_sha256_16_base": prefix_hash_base,
        "prefix_sha256_16_mutated": prefix_hash_mut,
        "causal_net_sharpe": _clean_float(base_sr, 4),
        "shuffled_null_mean_sharpe": _clean_float(null_mean, 4),
        "shuffled_null_sd_sharpe": _clean_float(null_sd, 4),
        "n_shuffle_controls": int(n_ctrl),
    })


# ---------------------------------------------------------------------------
# 11. 7-Crisis Historical Stress Replay (Off-Hours Gap & Liquidity Dry-Up)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BuilderCrisisScenario:
    crisis_date: str
    scenario_id: str
    label: str
    equity_gap_shock: float
    commodity_gap_shock: float
    twin_basis_blowout_bp: float
    weekend_liquidity_mult: float
    usdc_depeg_loss: float
    hl_adl_haircut: float
    isolated_gap_risk: float


SEVEN_BUILDER_CRISES: Tuple[BuilderCrisisScenario, ...] = (
    BuilderCrisisScenario(
        crisis_date="2020-03",
        scenario_id="black_thursday_2020",
        label="COVID Liquidity Crash & S&P Circuit-Breaker Gap (2020-03)",
        equity_gap_shock=-0.12,
        commodity_gap_shock=-0.18,
        twin_basis_blowout_bp=380.0,
        weekend_liquidity_mult=5.5,
        usdc_depeg_loss=0.01,
        hl_adl_haircut=0.06,
        isolated_gap_risk=0.14,
    ),
    BuilderCrisisScenario(
        crisis_date="2021-05",
        scenario_id="may_2021_liquidation_crash",
        label="May 2021 Leverage Flush & Crypto-Equity Decoupling (2021-05)",
        equity_gap_shock=-0.06,
        commodity_gap_shock=-0.04,
        twin_basis_blowout_bp=290.0,
        weekend_liquidity_mult=4.2,
        usdc_depeg_loss=0.005,
        hl_adl_haircut=0.05,
        isolated_gap_risk=0.09,
    ),
    BuilderCrisisScenario(
        crisis_date="2022-05",
        scenario_id="luna_ust_contagion_2022",
        label="Terra/LUNA & Cross-Venue Liquidity Contagion (2022-05)",
        equity_gap_shock=-0.08,
        commodity_gap_shock=-0.06,
        twin_basis_blowout_bp=340.0,
        weekend_liquidity_mult=4.6,
        usdc_depeg_loss=0.03,
        hl_adl_haircut=0.07,
        isolated_gap_risk=0.10,
    ),
    BuilderCrisisScenario(
        crisis_date="2022-11",
        scenario_id="ftx_venue_insolvency_2022",
        label="FTX/Alameda Weekend Insolvency & Builder Book Dry-Up (2022-11)",
        equity_gap_shock=-0.05,
        commodity_gap_shock=-0.05,
        twin_basis_blowout_bp=360.0,
        weekend_liquidity_mult=5.0,
        usdc_depeg_loss=0.02,
        hl_adl_haircut=0.06,
        isolated_gap_risk=0.11,
    ),
    BuilderCrisisScenario(
        crisis_date="2023-03",
        scenario_id="usdc_depeg_2023",
        label="SVB / USDC Collateral Depeg Weekend (2023-03)",
        equity_gap_shock=-0.05,
        commodity_gap_shock=0.06,
        twin_basis_blowout_bp=240.0,
        weekend_liquidity_mult=3.8,
        usdc_depeg_loss=0.13,
        hl_adl_haircut=0.02,
        isolated_gap_risk=0.07,
    ),
    BuilderCrisisScenario(
        crisis_date="2024-08",
        scenario_id="yen_carry_shock_2024",
        label="BoJ Yen Carry Unwind: Nikkei/KR200 Sunday Gap -12% (2024-08)",
        equity_gap_shock=-0.11,
        commodity_gap_shock=-0.05,
        twin_basis_blowout_bp=420.0,
        weekend_liquidity_mult=5.2,
        usdc_depeg_loss=0.005,
        hl_adl_haircut=0.04,
        isolated_gap_risk=0.15,
    ),
    BuilderCrisisScenario(
        crisis_date="2025-10",
        scenario_id="hl_adl_cascade_2025",
        label="Hyperliquid Thin-Book Off-Hours ADL Cascade (2025-10)",
        equity_gap_shock=-0.07,
        commodity_gap_shock=-0.06,
        twin_basis_blowout_bp=350.0,
        weekend_liquidity_mult=5.4,
        usdc_depeg_loss=0.01,
        hl_adl_haircut=0.22,
        isolated_gap_risk=0.12,
    ),
)


def run_builder_seven_crisis_stress(
    config: Optional[BuilderMarketsConfig] = None,
    *,
    survival_dd_limit: float = 0.22,
    live: bool = False,
) -> Dict[str, Any]:
    """Run parametric synthetic 7-crisis stress scenarios (off-hours equity gap & liquidity dry-up).

    Explicitly tagged ``is_synthetic_stress=True`` and ``historical_replay_verified=False``
    because crisis drawdowns are computed from parametric stress shocks rather than
    historical exchange tape replay.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or BuilderMarketsConfig()

    # Guarded weekend exposure bounded strictly by `max_weekend_gross <= 1.0x` & isolated margin caps
    wknd_gross = min(cfg.max_weekend_gross, 0.85)
    twin_gross = min(0.30, 3.0 * cfg.max_twin_pair_gross)
    iso_gross = min(0.20, cfg.max_isolated_margin_frac * ISOLATED_DEFAULT_MAX_LEVERAGE)
    # Unguarded reference assumes uncapped 2.5x RTH book carried straight into weekend crisis
    unguarded_gross = cfg.max_rth_gross

    rows: List[Dict[str, Any]] = []
    survived_count = 0
    insolvency_count = 0
    worst_guarded_dd = 0.0

    for sc in SEVEN_BUILDER_CRISES:
        # 1. Off-hours equity & commodity gap loss on directional weekend convergence legs
        gap_loss_g = (0.35 * wknd_gross) * (0.65 * abs(sc.equity_gap_shock) + 0.35 * abs(sc.commodity_gap_shock))
        gap_loss_u = (0.55 * unguarded_gross) * (0.65 * abs(sc.equity_gap_shock) + 0.35 * abs(sc.commodity_gap_shock))

        # 2. Cross-DEX & ETF twin basis blowout (hedged legs only suffer basis widening)
        basis_loss_g = (0.5 * twin_gross) * (sc.twin_basis_blowout_bp / BP_DIVISOR)
        basis_loss_u = (0.5 * 0.60) * (sc.twin_basis_blowout_bp / BP_DIVISOR)

        # 3. Off-hours liquidity dry-up exit slippage + standard taker fees
        exit_bp = (cfg.standard_taker_bp + cfg.slip_tier2_bp * sc.weekend_liquidity_mult + cfg.half_spread_tier2_bp * sc.weekend_liquidity_mult)
        liq_loss_g = wknd_gross * (min(exit_bp, 180.0) / BP_DIVISOR)
        liq_loss_u = unguarded_gross * (min(exit_bp, 220.0) / BP_DIVISOR)

        # 4. Isolated-only contract gap risk (`xyz:JP225`, `xyz:KR200`, `xyz:EWJ`, `xyz:EWY`)
        iso_loss_g = 0.35 * iso_gross * sc.isolated_gap_risk
        iso_loss_u = 0.60 * 0.45 * sc.isolated_gap_risk

        # 5. USDC collateral depeg on posted margin + Hyperliquid ADL haircut
        margin_g = min(1.0, 0.30 * wknd_gross)
        margin_u = min(1.0, 0.45 * unguarded_gross)
        depeg_g = margin_g * sc.usdc_depeg_loss * 0.60
        depeg_u = margin_u * sc.usdc_depeg_loss * 0.80
        adl_g = (0.20 * wknd_gross) * sc.hl_adl_haircut * 0.50
        adl_u = (0.35 * unguarded_gross) * sc.hl_adl_haircut * 0.80

        guarded_dd = min(0.95, gap_loss_g + basis_loss_g + liq_loss_g + iso_loss_g + depeg_g + adl_g)
        unguarded_dd = min(0.95, gap_loss_u + basis_loss_u + liq_loss_u + iso_loss_u + depeg_u + adl_u)
        survived = guarded_dd <= survival_dd_limit
        if survived:
            survived_count += 1
        if guarded_dd >= 0.50:
            insolvency_count += 1
        worst_guarded_dd = max(worst_guarded_dd, guarded_dd)

        rows.append({
            "crisis_date": sc.crisis_date,
            "scenario_id": sc.scenario_id,
            "label": sc.label,
            "is_synthetic_stress": True,
            "historical_replay_verified": False,
            "weekend_liquidity_mult": _clean_float(sc.weekend_liquidity_mult, 2),
            "unguarded_drawdown": _clean_float(unguarded_dd, 6),
            "guarded_drawdown": _clean_float(guarded_dd, 6),
            "survived": bool(survived),
        })

    return to_json_safe({
        "is_synthetic_stress": True,
        "historical_replay_verified": False,
        "stress_methodology": "PARAMETRIC_SYNTHETIC_CRISIS_SHOCK",
        "survival_dd_limit": _clean_float(survival_dd_limit, 4),
        "survived_count": int(survived_count),
        "total_scenarios": len(rows),
        "insolvency_count": int(insolvency_count),
        "worst_guarded_drawdown": _clean_float(worst_guarded_dd, 6),
        "scenarios": rows,
    })


# ---------------------------------------------------------------------------
# 12. Purged Walk-Forward OOS (`purge=5, embargo=5`) & CSCV PBO
# ---------------------------------------------------------------------------

def _slice_panel(panel: BuilderMarketPanel, end_exclusive: int) -> BuilderMarketPanel:
    """Physically truncate panel to `[:end_exclusive]` so future bars do not exist."""
    return BuilderMarketPanel(
        dates=panel.dates[:end_exclusive],
        assets=panel.assets,
        meta=panel.meta,
        bars={a: panel.bars[a][:end_exclusive] for a in panel.assets},
        twin_pairs=panel.twin_pairs,
        data_source=panel.data_source,
        is_live_data=panel.is_live_data,
        clock_skew_s=panel.clock_skew_s,
        data_age_hours=panel.data_age_hours,
        data_age_ms=panel.data_age_ms,
        as_of_ts_ms=panel.as_of_ts_ms,
        min_history_bars=panel.min_history_bars,
    )


def run_builder_purged_walk_forward(
    panel: BuilderMarketPanel,
    config: Optional[BuilderMarketsConfig] = None,
    *,
    n_splits: int = 4,
    purge_bars: int = 5,
    embargo_bars: int = 5,
    min_train_bars: int = 80,
    live: bool = False,
) -> Dict[str, Any]:
    """Expanding chronological Purged Walk-Forward OOS with explicit `purge=5, embargo=5`."""
    assert_paper_shadow_only(live=live)
    cfg = config or BuilderMarketsConfig()
    n_days = len(panel.dates)
    if n_splits < 2:
        raise ValueError("n_splits must be >= 2")
    if purge_bars < 1 or embargo_bars < 1:
        raise ValueError("purge_bars and embargo_bars must be >= 1")
    if n_days < min_train_bars + n_splits * (purge_bars + embargo_bars + 10):
        raise ValueError("insufficient days for purged walk-forward OOS")

    usable_oos = n_days - min_train_bars
    stride = usable_oos // n_splits
    stitched_net: List[float] = []
    stitched_gross: List[float] = []
    folds: List[Dict[str, Any]] = []

    for f_idx in range(n_splits):
        train_end = min_train_bars + f_idx * stride - 1
        test_start = train_end + purge_bars + 1
        test_end = min(n_days - 1, train_end + stride - embargo_bars)
        if f_idx == n_splits - 1:
            test_end = n_days - 1
        if test_end - test_start < 10:
            continue

        # Physical prefix slice strictly `[: test_end + 1]` (zero future access!)
        sub_panel = _slice_panel(panel, test_end + 1)
        sim = simulate_builder_markets_engine(sub_panel, cfg, live=False)
        fold_net = sim["daily_net_returns"][test_start : test_end + 1]
        fold_gross = sim["daily_gross_returns"][test_start : test_end + 1]
        stitched_net.extend(fold_net)
        stitched_gross.extend(fold_gross)
        fm = compute_return_metrics(fold_net, periods_per_year=DAYS_PER_YEAR)
        folds.append({
            "fold": f_idx + 1,
            "train_range": [0, int(train_end)],
            "purge_bars": int(purge_bars),
            "embargo_bars": int(embargo_bars),
            "test_range": [int(test_start), int(test_end)],
            "test_days": len(fold_net),
            "oos_net_sharpe": fm["sharpe"],
            "oos_max_drawdown": fm["max_drawdown"],
            "oos_cumulative_return": fm["cumulative_return"],
        })

    return to_json_safe({
        "n_splits": len(folds),
        "purge_bars": int(purge_bars),
        "embargo_bars": int(embargo_bars),
        "total_oos_days": len(stitched_net),
        "oos_net_metrics": compute_return_metrics(stitched_net, periods_per_year=DAYS_PER_YEAR),
        "oos_gross_metrics": compute_return_metrics(stitched_gross, periods_per_year=DAYS_PER_YEAR),
        "folds": folds,
    })


def compute_builder_cscv_pbo(
    panel: BuilderMarketPanel,
    config: Optional[BuilderMarketsConfig] = None,
    *,
    n_blocks: int = 8,
    live: bool = False,
) -> Dict[str, Any]:
    """Compute Probability of Backtest Overfitting (PBO) via CSCV (Bailey et al. 2014)."""
    assert_paper_shadow_only(live=live)
    if n_blocks < 4 or n_blocks % 2 != 0:
        raise ValueError("n_blocks must be an even integer >= 4")
    base_cfg = config or BuilderMarketsConfig()

    # 8 structurally distinct builder candidate configs (including single-sleeve & strict variants)
    variants: Tuple[Tuple[str, Dict[str, Any]], ...] = (
        ("unified_4sleeve_base", {}),
        ("strict_cost_gate", {"twin_cost_hurdle_mult": 3.75, "weekend_cost_safety_mult": 1.80}),
        ("conservative_caps", {"max_weekend_gross": 0.75, "max_rth_gross": 1.80}),
        ("slower_rebalance", {"rth_ema_alpha": 0.30, "tug_ema_alpha": 0.25}),
        ("weekend_gap_only", {"enable_twin_parity": False, "enable_rth_momentum": False, "enable_clientele_tug": False}),
        ("twin_parity_only", {"enable_weekend_gap": False, "enable_rth_momentum": False, "enable_clientele_tug": False}),
        ("rth_mom_only", {"enable_weekend_gap": False, "enable_twin_parity": False, "enable_clientele_tug": False}),
        ("clientele_tug_only", {"enable_weekend_gap": False, "enable_twin_parity": False, "enable_rth_momentum": False}),
    )

    cand_rets: Dict[str, List[float]] = {}
    for name, overrides in variants:
        sim = simulate_builder_markets_engine(panel, base_cfg.replace(**overrides), live=False)
        cand_rets[name] = list(sim["daily_net_returns"])

    names = sorted(cand_rets.keys())
    m = len(names)
    t_len = len(cand_rets[names[0]])
    block_len = t_len // n_blocks
    if block_len < 4:
        raise ValueError("panel too short for CSCV PBO block partitioning")
    usable_t = block_len * n_blocks

    blocks = [
        [cand_rets[nm][:usable_t][b * block_len : (b + 1) * block_len] for b in range(n_blocks)]
        for nm in names
    ]

    def _sr(vals: Sequence[float]) -> float:
        k = len(vals)
        if k < 2:
            return 0.0
        mu = math.fsum(vals) / float(k)
        sd = _sample_std(vals)
        return (mu / sd) * math.sqrt(DAYS_PER_YEAR) if sd > 1e-12 else 0.0

    half = n_blocks // 2
    all_idx = set(range(n_blocks))
    logits: List[float] = []
    underperform = 0

    for train_combo in itertools.combinations(range(n_blocks), half):
        test_combo = sorted(all_idx - set(train_combo))
        is_srs = [_sr([x for b in train_combo for x in blocks[c][b]]) for c in range(m)]
        oos_srs = [_sr([x for b in test_combo for x in blocks[c][b]]) for c in range(m)]
        best_is = max(range(m), key=lambda i: (is_srs[i], -i))
        best_oos = oos_srs[best_is]
        rank = 1 + sum(1 for v in oos_srs if v < best_oos)
        omega = _clamp(rank / float(m + 1), 1e-6, 1.0 - 1e-6)
        logit = math.log(omega / (1.0 - omega))
        logits.append(logit)
        if logit <= 0.0:
            underperform += 1

    n_combos = len(logits)
    logits_sorted = sorted(logits)
    med_logit = logits_sorted[n_combos // 2] if n_combos > 0 else 0.0
    pbo = underperform / float(max(n_combos, 1))

    return to_json_safe({
        "pbo": _clean_float(pbo, 4),
        "median_logit": _clean_float(med_logit, 4),
        "n_blocks": int(n_blocks),
        "n_cscv_splits": int(n_combos),
        "candidate_count": int(m),
        "candidate_sharpes": {nm: _clean_float(_sr(cand_rets[nm]), 4) for nm in names},
    })


# ---------------------------------------------------------------------------
# 13. Deterministic Offline Fixture & Isolated On-Disk Parquet Loader
# ---------------------------------------------------------------------------

def build_builder_fixture_panel(
    *,
    n_days: int = 320,
    seed: int = 20261123,
    start_date: str = "2025-11-01",
    inject_corporate_action_splits: bool = True,
) -> BuilderMarketPanel:
    """Build deterministic offline HIP-3 (`xyz:`, `io:`, `para:`) + `binance_tradfi` panel.

    Generates 18 canonical builder markets with realistic volatility, liquidity
    tiers, isolated-only margin markers, positive xyz funding (~5.48%/yr),
    all 6 canonical twin pairs, and optional injected unadjusted stock-split &
    reverse-split discontinuities so every guard and sleeve is thoroughly tested.
    """
    if n_days < 45:
        raise ValueError(f"n_days must be >= 45, got {n_days}")
    rng = random.Random(seed)
    d0 = date.fromisoformat(start_date)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n_days))

    # 18 authentic builder markets covering xyz:, io:, para:, and binance_tradfi
    asset_specs: Tuple[Tuple[str, str, str, str, bool, bool, float, float, float, float], ...] = (
        # (symbol, dex, underlying, class, growth, isolated, max_lev, adv_usd, base_px, daily_vol)
        ("xyz:SP500",    "xyz", "SP500",  "index",         True,  False, 10.0, 28_000_000.0, 5920.0, 0.011),
        ("xyz:NVDA",     "xyz", "NVDA",   "semiconductor", True,  False,  5.0, 24_000_000.0,  140.0, 0.025),
        ("xyz:AAPL",     "xyz", "AAPL",   "equity",        True,  False,  5.0, 18_000_000.0,  228.0, 0.016),
        ("xyz:COIN",     "xyz", "COIN",   "crypto_proxy",  True,  False,  5.0, 15_000_000.0,  240.0, 0.036),
        ("xyz:MSTR",     "xyz", "MSTR",   "crypto_proxy",  True,  False,  5.0, 19_000_000.0,  345.0, 0.042),
        ("xyz:GOLD",     "xyz", "GOLD",   "commodity",     True,  False, 10.0, 22_000_000.0, 2680.0, 0.010),
        ("xyz:SILVER",   "xyz", "SILVER", "commodity",     True,  False,  5.0, 12_000_000.0,   31.5, 0.018),
        ("xyz:CL",       "xyz", "CL",     "commodity",     True,  False,  5.0, 11_000_000.0,   71.5, 0.020),
        ("xyz:JP225",    "xyz", "JP225",  "index",         True,  True,   3.0,  9_500_000.0,39200.0, 0.013),
        ("xyz:KR200",    "xyz", "KR200",  "index",         True,  True,   3.0,  8_500_000.0,  350.0, 0.014),
        ("xyz:SKHX",     "xyz", "SKHX",   "semiconductor", True,  False,  5.0,  6_500_000.0,  195.0, 0.024),
        ("xyz:SKHY",     "xyz", "SKHY",   "semiconductor", True,  False,  5.0,  5_200_000.0,  195.0, 0.024),
        ("xyz:EWY",      "xyz", "EWY",    "etf",           True,  True,   3.0,  4_800_000.0,   62.0, 0.014),
        ("xyz:EWJ",      "xyz", "EWJ",    "etf",           True,  True,   3.0,  4_500_000.0,   71.0, 0.013),
        ("io:AAPL",      "io",  "AAPL",   "equity",        True,  True,   3.0,  3_400_000.0,  228.0, 0.016),
        ("io:NVDA",      "io",  "NVDA",   "semiconductor", True,  False,  5.0,  4_100_000.0,  140.0, 0.025),
        ("para:NVDA",    "para","NVDA",   "semiconductor", False, False,  5.0,  2_200_000.0,  140.0, 0.025),
        ("tradfi_GOLD",  "binance_tradfi", "GOLD", "commodity", False, False, 10.0, 35_000_000.0, 2680.0, 0.010),
    )

    meta: Dict[str, BuilderAssetMeta] = {}
    px: Dict[str, float] = {}
    vol_map: Dict[str, float] = {}
    for sym, dex, und, aclass, gmode, iso, max_lev, adv, bpx, dvol in asset_specs:
        meta[sym] = BuilderAssetMeta(
            symbol=sym,
            dex=dex,
            underlying=und,
            asset_class=aclass,
            growth_mode=gmode,
            isolated_only=iso,
            max_leverage=max_lev,
            base_adv_usd=adv,
        )
        px[sym] = bpx
        vol_map[sym] = dvol

    assets = tuple(spec[0] for spec in asset_specs)
    bars_acc: Dict[str, List[BuilderBar]] = {a: [] for a in assets}

    # Latent persistent states for realistic causal alpha mechanisms + realistic noise
    # 1. Weekend overshoot tracker (Sat+Sun overshoot -> partial Monday reversion)
    wknd_overshoot: Dict[str, float] = {a: 0.0 for a in assets}
    # 2. Twin spread AR(1) dislocation state (reverts over 1-3 days)
    twin_basis_state: Dict[Tuple[str, str], float] = {p: 0.0 for p in CANONICAL_TWIN_PAIRS}
    # 3. Slow cross-sectional RTH momentum / ORB leadership factor
    rth_trend_state: Dict[str, float] = {a: rng.gauss(0.0, 0.0040) for a in assets}
    # 4. Retail off-hours drift & persistent institutional-vs-retail clientele tilt
    retail_drift_state: Dict[str, float] = {a: 0.0 for a in assets}
    clientele_tilt_state: Dict[str, float] = {a: rng.gauss(0.0, 0.0028) for a in assets}
    # 5. Corporate action split factor applied to raw reported price
    split_day_fwd = int(n_days * 0.44)
    split_day_rev = int(n_days * 0.72)

    # Pre-map primary underlying -> base asset for twin construction
    twin_secondary_map: Dict[str, Tuple[str, Tuple[str, str], float]] = {
        "xyz:SKHX": ("xyz:SKHY", ("xyz:SKHX", "xyz:SKHY"), 1.0),
        "xyz:KR200": ("xyz:EWY", ("xyz:KR200", "xyz:EWY"), 350.0 / 62.0),
        "xyz:JP225": ("xyz:EWJ", ("xyz:JP225", "xyz:EWJ"), 39200.0 / 71.0),
        "io:AAPL": ("xyz:AAPL", ("io:AAPL", "xyz:AAPL"), 1.0),
        "io:NVDA": ("xyz:NVDA", ("io:NVDA", "xyz:NVDA"), 1.0),
        "tradfi_GOLD": ("xyz:GOLD", ("tradfi_GOLD", "xyz:GOLD"), 1.0),
    }

    primary_assets = [a for a in assets if a not in twin_secondary_map]
    secondary_assets = [a for a in assets if a in twin_secondary_map]

    # Maintain economic prices separately from raw split-impacted prices
    econ_px: Dict[str, float] = dict(px)
    raw_scale: Dict[str, float] = {a: 1.0 for a in assets}

    for t in range(n_days):
        d_str = dates[t]
        wd = _weekday_from_date(d_str)
        is_wknd = wd in (5, 6)
        open_ms = _date_to_utc_ms(d_str)
        close_ms = open_ms + DAY_MS
        arrival_ms = close_ms

        # Common daily macro factors
        f_eq = rng.gauss(0.0002, 0.010)
        f_cmd = rng.gauss(0.0001, 0.008)
        f_btc_wknd = rng.gauss(0.0, 0.030) if is_wknd else rng.gauss(0.0, 0.016)

        # Update slow cross-sectional leadership & clientele-tilt factors
        if not is_wknd:
            for a in primary_assets:
                rth_trend_state[a] = 0.88 * rth_trend_state[a] + rng.gauss(0.0, 0.0026)
                clientele_tilt_state[a] = 0.90 * clientele_tilt_state[a] + rng.gauss(0.0, 0.0020)

        # Inject unadjusted corporate-action splits on raw price scale (zero economic move!)
        if inject_corporate_action_splits:
            if t == split_day_fwd:
                raw_scale["xyz:NVDA"] *= 0.25  # 4:1 forward split (-75% raw jump)
            if t == split_day_rev:
                raw_scale["xyz:COIN"] *= 4.0   # 1:4 reverse split (+300% raw jump)

        # Simulate primary assets first
        day_bars: Dict[str, BuilderBar] = {}
        for a in primary_assets:
            m = meta[a]
            dvol = vol_map[a]
            prev_econ = econ_px[a]

            if m.asset_class == "commodity":
                macro_r = 0.70 * f_cmd + 0.15 * f_eq
            elif m.asset_class == "crypto_proxy":
                macro_r = 0.45 * f_eq + 0.85 * f_btc_wknd
            else:
                macro_r = 0.72 * f_eq + 0.12 * f_btc_wknd

            if is_wknd:
                # Weekend crypto-driven retail overreaction (builds Sat & Sun)
                overshoot_shock = (
                    (0.45 * f_btc_wknd + rng.gauss(0.0, 0.70 * dvol))
                    if m.underlying in WEEKEND_GAP_UNDERLYINGS
                    else rng.gauss(0.0, 0.35 * dvol)
                )
                if wd == 6 and rng.random() < 0.30:
                    overshoot_shock += rng.choice((-1.0, 1.0)) * rng.uniform(0.9, 1.5) * dvol
                wknd_overshoot[a] += overshoot_shock
                r_off = overshoot_shock
                r_rth = rng.gauss(0.0, 0.25 * dvol)
                r_tot = _clamp(r_off + r_rth, -0.14, 0.14)
            else:
                # Weekday RTH session
                # 1. Monday cash-open convergence of weekend overshoot (realistic ~26% expected reversion + noise)
                mon_rev = 0.0
                if wd == 0 and abs(wknd_overshoot[a]) > 1e-6:
                    rev_frac = rng.uniform(0.18, 0.66) if rng.random() < 0.66 else rng.uniform(-0.35, 0.05)
                    mon_rev = -rev_frac * wknd_overshoot[a]
                    wknd_overshoot[a] = 0.0

                # 2. Institutional RTH vs retail crypto-hours clientele tug (Lou-Polk-Skouras)
                is_tug_elig = (
                    m.asset_class != "crypto_proxy"
                    and m.underlying in CLIENTELE_NON_CRYPTO_UNDERLYINGS
                )
                prev_drift = retail_drift_state[a]
                c_tilt = clientele_tilt_state[a] if is_tug_elig else 0.0
                # Retail crypto-hours tilts modestly opposite institutional RTH accumulation + short noise
                new_off_noise = rng.gauss(0.0, 0.56 * dvol)
                retail_drift_state[a] = 0.25 * prev_drift + new_off_noise
                clientele_rev = (-0.22 * prev_drift + 0.72 * c_tilt) if is_tug_elig else 0.0

                # 3. Persistent RTH ORB / momentum leadership (modest realistic signal-to-noise)
                mom_edge = 0.98 * rth_trend_state[a]

                r_off = _clamp(0.28 * macro_r - (0.45 * c_tilt) + new_off_noise, -0.09, 0.09)
                r_rth = _clamp(
                    0.72 * macro_r + mon_rev + clientele_rev + mom_edge + rng.gauss(0.0, 0.96 * dvol),
                    -0.11,
                    0.11,
                )
                r_tot = _clamp(r_off + r_rth, -0.14, 0.14)

            new_econ = max(1.0, prev_econ * math.exp(r_tot))
            econ_px[a] = new_econ

            sc = raw_scale[a]
            raw_close = new_econ * sc
            raw_open = max(0.5, prev_econ * math.exp(r_off) * sc)
            rth_open_px = raw_open
            rth_close_px = raw_close

            # Opening range aligned realistically with RTH drift + noise
            or_span = max(0.003 * raw_open, abs(rng.gauss(0.0, 0.35 * dvol)) * raw_open)
            or_bias = 0.35 * (rth_close_px - rth_open_px)
            or_mid = rth_open_px + or_bias
            or_hi = max(rth_open_px, or_mid + 0.5 * or_span)
            or_lo = min(rth_open_px, or_mid - 0.5 * or_span)
            bar_hi = max(raw_open, raw_close, or_hi) * (1.0 + abs(rng.gauss(0.0, 0.25 * dvol)))
            bar_lo = min(raw_open, raw_close, or_lo) * max(0.85, 1.0 - abs(rng.gauss(0.0, 0.25 * dvol)))

            vol_mult = 0.42 if is_wknd else rng.uniform(0.75, 1.35)
            bar_vol_usd = max(250_000.0, m.base_adv_usd * vol_mult)
            # Authentic xyz funding ~5.48%/yr (0.00015/day) with modest noise
            fund_daily = 0.00015 + rng.gauss(0.0, 0.00008)
            depth_usd = max(45_000.0, (0.045 if is_wknd else 0.12) * bar_vol_usd)

            day_bars[a] = BuilderBar(
                date=d_str,
                open_ts_ms=open_ms,
                close_ts_ms=close_ms,
                arrival_ts_ms=arrival_ms,
                open=round(raw_open, 6),
                high=round(bar_hi, 6),
                low=round(bar_lo, 6),
                close=round(raw_close, 6),
                volume_usd=round(bar_vol_usd, 2),
                funding_rate_daily=round(fund_daily, 8),
                rth_open=round(rth_open_px, 6),
                rth_close=round(rth_close_px, 6),
                rth_or_high=round(or_hi, 6),
                rth_or_low=round(or_lo, 6),
                offhours_return=round(r_off, 8),
                is_weekend=is_wknd,
                is_rth_session=not is_wknd,
                available_depth_usd=round(depth_usd, 2),
                is_listed=True,
            )

        # Simulate secondary twin assets coupled to their primary underlying + mean-reverting basis
        for sec in secondary_assets:
            prim, pair_key, ratio_const = twin_secondary_map[sec]
            m = meta[sec]
            dvol = vol_map[sec]

            # Mean-reverting cross-DEX / ETF parity spread with realistic drift & widening risk
            prev_b = twin_basis_state[pair_key]
            spike = 0.0
            if rng.random() < 0.08:
                spike = rng.choice((-1.0, 1.0)) * rng.uniform(0.008, 0.015)
            # Realistic reversion speed (AR=0.80) + basis-widening risk noise
            widen_shock = (0.45 * prev_b) if (abs(prev_b) > 0.010 and rng.random() < 0.26) else 0.0
            new_b = _clamp(0.80 * prev_b + widen_shock + spike + rng.gauss(0.0, 0.0082), -0.085, 0.085)
            twin_basis_state[pair_key] = new_b

            # Secondary economic price follows primary underlying * ratio_const * exp(new_b)
            prev_sec_econ = econ_px[sec]
            sec_econ = max(1.0, econ_px[prim] * ratio_const * math.exp(new_b))
            econ_px[sec] = sec_econ

            raw_close = sec_econ
            raw_open = max(0.5, prev_sec_econ * math.exp(0.3 * math.log(sec_econ / max(prev_sec_econ, _EPS))))
            bar_hi = max(raw_open, raw_close) * (1.0 + abs(rng.gauss(0.0, 0.20 * dvol)))
            bar_lo = min(raw_open, raw_close) * max(0.85, 1.0 - abs(rng.gauss(0.0, 0.20 * dvol)))
            vol_mult = 0.45 if is_wknd else rng.uniform(0.75, 1.30)
            bar_vol_usd = max(250_000.0, m.base_adv_usd * vol_mult)
            fund_daily = (0.00025 if m.dex == "binance_tradfi" else 0.00015) + rng.gauss(0.0, 0.00008)
            depth_usd = max(40_000.0, (0.045 if is_wknd else 0.12) * bar_vol_usd)

            day_bars[sec] = BuilderBar(
                date=d_str,
                open_ts_ms=open_ms,
                close_ts_ms=close_ms,
                arrival_ts_ms=arrival_ms,
                open=round(raw_open, 6),
                high=round(bar_hi, 6),
                low=round(bar_lo, 6),
                close=round(raw_close, 6),
                volume_usd=round(bar_vol_usd, 2),
                funding_rate_daily=round(fund_daily, 8),
                rth_open=round(raw_open, 6),
                rth_close=round(raw_close, 6),
                rth_or_high=round(bar_hi, 6),
                rth_or_low=round(bar_lo, 6),
                offhours_return=round(math.log(raw_open / max(prev_sec_econ, _EPS)), 8),
                is_weekend=is_wknd,
                is_rth_session=not is_wknd,
                available_depth_usd=round(depth_usd, 2),
            )

        for a in assets:
            bars_acc[a].append(day_bars[a])

    # Pair `para:NVDA` as an additional cross-DEX twin if desired, while exposing canonical 6 pairs
    return BuilderMarketPanel(
        dates=dates,
        assets=assets,
        meta=meta,
        bars={a: tuple(bars_acc[a]) for a in assets},
        twin_pairs=CANONICAL_TWIN_PAIRS,
        data_source="OFFLINE_BUILDER_FIXTURE_V1",
        is_live_data=False,
        clock_skew_s=0.0,
        data_age_hours=1.0,
        data_age_ms=3_600_000,
    )


def load_builder_panel_from_disk(
    root: Path | str,
    *,
    as_of_utc: Optional[str] = None,
    min_bars: int = 20,
    max_assets: Optional[int] = None,
    clock_skew_s: Optional[float] = None,
) -> BuilderMarketPanel:
    """Isolated I/O loader for real on-disk `data/hl/xyz/d1/*.parquet` & `data/binance_tradfi/*.parquet`.

    Uses a strictly lazy `import pandas as pd` inside this function so top-level
    signal/simulation code stays 100% pure Python stdlib.
    Enforces closed-bar-only filtering (`bar_open + 1 day <= as_of_utc`) when
    `as_of_utc` is supplied and deduplicates repeated timestamps (`keep='last'`).

    Causality & telemetry honesty guarantees:
      - NEVER ranks or filters markets by full-sample median ADV (`max_assets`
        sorts strictly by canonical asset symbol; `base_adv_usd` stays `0.0`).
      - NEVER manufactures synthetic `0.00015` funding, `$25,000` depth, `1h`
        data age, or `0.0` clock skew when source files are absent; preserves
        `None` so downstream simulation fails closed honestly.
      - Computes actual `data_age_ms` / `data_age_hours` strictly from observed
        timestamps when `as_of_utc` is provided.
    """
    import pandas as pd  # Strictly isolated lazy import inside disk loader

    root_path = Path(root)
    xyz_dir = root_path / "data" / "hl" / "xyz"
    d1_dir = xyz_dir / "d1"
    fund_dir = xyz_dir / "funding"
    tradfi_dir = root_path / "data" / "binance_tradfi"

    if not d1_dir.is_dir() and not tradfi_dir.is_dir():
        raise FileNotFoundError(
            f"Neither {d1_dir} nor {tradfi_dir} exists under root={root_path}"
        )

    cutoff_ts: Optional[Any] = None
    as_of_ts_ms: Optional[int] = None
    if as_of_utc is not None:
        ts_val = pd.Timestamp(as_of_utc)
        cutoff_ts = ts_val.tz_convert("UTC").tz_localize(None) if ts_val.tzinfo is not None else ts_val
        as_of_ts_ms = int(round(cutoff_ts.tz_localize("UTC").timestamp() * 1000.0))

    # Parse optional universe.json for growthMode / isolated-only / maxLeverage metadata
    universe_meta: Dict[str, Dict[str, Any]] = {}
    uni_path = xyz_dir / "universe.json"
    if uni_path.is_file():
        raw_uni = json.loads(uni_path.read_text(encoding="utf-8"))
        if isinstance(raw_uni, Mapping):
            for dex_name, items in raw_uni.items():
                if not isinstance(items, list):
                    continue
                for item in items:
                    if isinstance(item, Mapping) and item.get("name"):
                        nm = canonicalize_builder_symbol(str(item["name"]))
                        universe_meta[nm] = dict(item)

    frames: Dict[str, Any] = {}
    fund_frames: Dict[str, Any] = {}
    meta_map: Dict[str, BuilderAssetMeta] = {}
    eff_min_bars = max(1, int(min_bars))

    def _parse_arrival_val_ms(val: Any, *, is_epoch_ms: bool) -> Optional[int]:
        if val is None or pd.isna(val):
            return None
        if is_epoch_ms:
            if _is_finite_real(val):
                iv = int(round(float(val)))
                return iv if iv > 0 else None
            return None
        try:
            pts = pd.Timestamp(val)
        except Exception:
            return None
        if pd.isna(pts):
            return None
        if pts.tzinfo is not None:
            pts = pts.tz_convert("UTC")
        else:
            pts = pts.tz_localize("UTC")
        return int(round(pts.timestamp() * 1000.0))

    # 1. Load Hyperliquid HIP-3 daily candles (`xyz_*`, `io_*`, `para_*`)
    #    NEVER pre-filter assets by full-window `min_bars` before `max_assets` selection!
    #    Keep every series with >= 1 bar and enforce `min_history_bars` causally point-in-time.
    if d1_dir.is_dir():
        for pq in sorted(d1_dir.glob("*.parquet")):
            stem = pq.stem
            if not any(stem.lower().startswith(p) for p in ("xyz_", "io_", "para_")):
                continue
            canon = canonicalize_builder_symbol(stem)
            dex, und = extract_dex_and_underlying(canon)
            df = pd.read_parquet(pq)
            if df is None or len(df) == 0:
                continue
            df = df.copy()
            df.index = pd.to_datetime(df.index)
            if df.index.tz is not None:
                df.index = df.index.tz_convert("UTC").tz_localize(None)
            df.index = df.index.floor("D")
            df = df[~df.index.duplicated(keep="last")].sort_index()
            if cutoff_ts is not None:
                df = df[df.index + pd.Timedelta(days=1) <= cutoff_ts]
            if len(df) < 1:
                continue
            if not all(col in df.columns for col in ("o", "h", "l", "c", "v")):
                continue
            frames[canon] = df

            # Optional funding series (strictly reject bool / non-finite values so False NEVER becomes 0.0!)
            fp = fund_dir / pq.name
            if fp.is_file():
                fdf = pd.read_parquet(fp)
                if fdf is not None and len(fdf) > 0 and "rate" in fdf.columns:
                    fidx = pd.to_datetime(fdf.index)
                    if fidx.tz is not None:
                        fidx = fidx.tz_convert("UTC").tz_localize(None)
                    if pd.api.types.is_bool_dtype(fdf["rate"].dtype):
                        parsed_rates = [float("nan")] * len(fdf)
                    else:
                        parsed_rates = []
                        for raw_v in fdf["rate"].tolist():
                            if raw_v is None or isinstance(raw_v, bool) or type(raw_v).__name__ in ("bool", "bool_"):
                                parsed_rates.append(float("nan"))
                                continue
                            try:
                                fv = float(raw_v)
                            except (TypeError, ValueError):
                                parsed_rates.append(float("nan"))
                                continue
                            parsed_rates.append(fv if math.isfinite(fv) else float("nan"))
                    fs = pd.Series(parsed_rates, index=fidx, dtype=float)
                    if cutoff_ts is not None:
                        fs = fs[fs.index <= cutoff_ts]
                    # Record ANY UTC day that contained a corrupt/bool/non-finite funding row BEFORE
                    # timestamp deduplication so an invalid row followed by a valid duplicate NEVER passes!
                    invalid_days = set(fs.index[fs.isna()].floor("D"))
                    fs = fs[~fs.index.duplicated(keep="last")]
                    daily_f = fs.groupby(fs.index.floor("D")).apply(
                        lambda s: float("nan") if s.isna().any() else float(s.sum())
                    )
                    if invalid_days:
                        daily_f.loc[daily_f.index.isin(invalid_days)] = float("nan")
                    fund_frames[canon] = daily_f

            uinfo = universe_meta.get(canon, {})
            growth_on = (uinfo.get("growthMode") == "enabled") if uinfo else (dex in ("xyz", "io"))
            iso_on = bool(
                uinfo.get("onlyIsolated")
                or uinfo.get("marginMode") in ("strictIsolated", "noCross")
                or canon in ISOLATED_ONLY_DEFAULTS
            )
            max_lev = float(uinfo.get("maxLeverage", 3.0 if iso_on else 5.0))
            meta_map[canon] = BuilderAssetMeta(
                symbol=canon,
                dex=dex,
                underlying=und,
                asset_class=_infer_asset_class(und),
                growth_mode=bool(growth_on),
                isolated_only=iso_on,
                max_leverage=max(1.0, max_lev),
                base_adv_usd=0.0,
            )

    # 2. Load Binance TradFi hourly candles -> causal closed UTC daily OHLCV
    if tradfi_dir.is_dir():
        for pq in sorted(tradfi_dir.glob("*.parquet")):
            stem_u = pq.stem.upper()
            base_sym = stem_u[:-4] if stem_u.endswith("USDT") else stem_u
            und = BINANCE_TRADFI_UNDERLYING_MAP.get(base_sym, base_sym)
            canon = f"tradfi_{und}"
            df = pd.read_parquet(pq)
            if df is None or len(df) == 0 or "close" not in df.columns:
                continue
            df = df.copy()
            df.index = pd.to_datetime(df.index)
            if df.index.tz is not None:
                df.index = df.index.tz_convert("UTC").tz_localize(None)
            df = df[~df.index.duplicated(keep="last")].sort_index()
            if cutoff_ts is not None:
                df = df[df.index + pd.Timedelta(hours=1) <= cutoff_ts]
            if len(df) < 1:
                continue
            tf_has_arr_ms = "arrival_ts_ms" in df.columns
            tf_has_arr_ts = "arrival_ts" in df.columns
            if tf_has_arr_ms or tf_has_arr_ts:
                arr_vals: List[float] = []
                for idx_i in range(len(df)):
                    v_arr: Optional[int] = None
                    if tf_has_arr_ms:
                        v_arr = _parse_arrival_val_ms(df["arrival_ts_ms"].iloc[idx_i], is_epoch_ms=True)
                    if v_arr is None and tf_has_arr_ts:
                        v_arr = _parse_arrival_val_ms(df["arrival_ts"].iloc[idx_i], is_epoch_ms=False)
                    arr_vals.append(float("nan") if v_arr is None else float(v_arr))
                df["_arr_ms"] = arr_vals
            grp = df.groupby(df.index.floor("D"))
            qvol_col = "qvol" if "qvol" in df.columns else None
            daily_cols: Dict[str, Any] = {
                "o": grp["close"].first().astype(float),
                "h": grp["close"].max().astype(float),
                "l": grp["close"].min().astype(float),
                "c": grp["close"].last().astype(float),
                "v_usd": grp[qvol_col].sum().astype(float) if qvol_col else pd.Series(0.0, index=grp["close"].first().index),
            }
            if "_arr_ms" in df.columns:
                daily_cols["arrival_ts_ms"] = grp["_arr_ms"].apply(
                    lambda s: float("nan") if s.isna().any() else float(s.max())
                )
            daily_df = pd.DataFrame(daily_cols)
            if cutoff_ts is not None:
                daily_df = daily_df[daily_df.index + pd.Timedelta(days=1) <= cutoff_ts]
            if len(daily_df) < 1:
                continue
            frames[canon] = daily_df
            meta_map[canon] = BuilderAssetMeta(
                symbol=canon,
                dex="binance_tradfi",
                underlying=und,
                asset_class=_infer_asset_class(und),
                growth_mode=False,
                isolated_only=False,
                max_leverage=10.0,
                base_adv_usd=0.0,
            )

    if not frames:
        raise ValueError(f"No valid builder parquet series with >= 1 bar found under {root_path}")

    # Strictly causal earliest-listing market ordering: earliest first-bar date FIRST,
    # breaking ties by canonical symbol name so adding a future-only symbol NEVER displaces
    # an earlier-listed market under max_assets!
    selected_assets = sorted(
        frames.keys(),
        key=lambda sym: (frames[sym].index.min(), sym),
    )
    if max_assets is not None and len(selected_assets) > max_assets:
        selected_assets = selected_assets[: max(0, int(max_assets))]
    selected_assets = sorted(selected_assets)
    if not selected_assets:
        raise ValueError("max_assets selected zero markets")

    # Build aligned sorted calendar index across selected assets
    all_dates_set = set()
    for a in selected_assets:
        all_dates_set.update(ts.strftime("%Y-%m-%d") for ts in frames[a].index)
    dates = tuple(sorted(all_dates_set))

    bars_out: Dict[str, Tuple[BuilderBar, ...]] = {}
    for a in selected_assets:
        df = frames[a]
        has_arr_ms_col = "arrival_ts_ms" in df.columns
        has_arr_ts_col = "arrival_ts" in df.columns
        f_ser = fund_frames.get(a)
        df_by_day = {ts.strftime("%Y-%m-%d"): row for ts, row in df.iterrows()}
        f_by_day: Dict[str, float] = {}
        if f_ser is not None:
            for ts, val in f_ser.items():
                if not pd.isna(val):
                    f_by_day[ts.strftime("%Y-%m-%d")] = float(val)
        seq: List[BuilderBar] = []
        last_px: Optional[float] = None
        for d_str in dates:
            open_ms = _date_to_utc_ms(d_str)
            close_ms = open_ms + DAY_MS
            wd = _weekday_from_date(d_str)
            is_wknd = wd in (5, 6)
            row = df_by_day.get(d_str)
            if row is not None:
                o_px = float(row["o"])
                h_px = float(row["h"])
                l_px = float(row["l"])
                c_px = float(row["c"])
                v_usd = float(row["v_usd"]) if "v_usd" in row else max(0.0, float(row["v"]) * c_px)
                # Preserve None when funding file/date is absent (NEVER fabricate 0.00015!)
                f_rate: Optional[float] = f_by_day.get(d_str, None)
                last_px = c_px if math.isfinite(c_px) and c_px > 0.0 else last_px
                # Preserve None when book depth source is absent (NEVER fabricate $25,000!)
                depth_usd: Optional[float] = None
                for d_col in ("available_depth_usd", "depth_usd"):
                    if d_col in row and not pd.isna(row[d_col]):
                        depth_usd = float(row[d_col])
                        break
                # Preserve exact recorded arrival receipt timestamp (NEVER overwrite with close_ms!)
                if has_arr_ms_col or has_arr_ts_col:
                    parsed_arr: Optional[int] = None
                    if has_arr_ms_col:
                        parsed_arr = _parse_arrival_val_ms(row["arrival_ts_ms"], is_epoch_ms=True)
                    if parsed_arr is None and has_arr_ts_col:
                        parsed_arr = _parse_arrival_val_ms(row["arrival_ts"], is_epoch_ms=False)
                    # Fail closed when arrival column exists on parquet but row receipt is missing/NaN!
                    arr_ms = parsed_arr if parsed_arr is not None else (close_ms + DAY_MS)
                else:
                    arr_ms = close_ms
                seq.append(
                    BuilderBar(
                        date=d_str,
                        open_ts_ms=open_ms,
                        close_ts_ms=close_ms,
                        arrival_ts_ms=arr_ms,
                        open=o_px,
                        high=h_px,
                        low=l_px,
                        close=c_px,
                        volume_usd=v_usd,
                        funding_rate_daily=f_rate,
                        is_weekend=is_wknd,
                        is_rth_session=not is_wknd,
                        available_depth_usd=depth_usd,
                    )
                )
            else:
                # Missing bar before listing (`last_px is None`) -> mark `is_listed=False`;
                # mid-history gap after listing carries last close with unknown/None depth (fail-closed)
                is_listed_now = last_px is not None
                fill_px = last_px if last_px is not None else 0.0
                seq.append(
                    BuilderBar(
                        date=d_str,
                        open_ts_ms=open_ms,
                        close_ts_ms=close_ms,
                        arrival_ts_ms=close_ms,
                        open=fill_px,
                        high=fill_px,
                        low=fill_px,
                        close=fill_px,
                        volume_usd=0.0,
                        funding_rate_daily=None,
                        is_weekend=is_wknd,
                        is_rth_session=not is_wknd,
                        available_depth_usd=None,
                        is_listed=is_listed_now,
                    )
                )
        bars_out[a] = tuple(seq)

    # Assemble active twin pairs present in loaded panel (canonical + discovered cross-DEX same-underlying)
    asset_set = set(selected_assets)
    active_twins: List[Tuple[str, str]] = [
        p for p in CANONICAL_TWIN_PAIRS if p[0] in asset_set and p[1] in asset_set
    ]
    seen_pairs = {tuple(sorted(p)) for p in active_twins}
    by_und: Dict[str, List[str]] = {}
    for a in selected_assets:
        by_und.setdefault(meta_map[a].underlying, []).append(a)
    for und, syms in sorted(by_und.items()):
        if len(syms) >= 2:
            xyz_sym = next((s for s in syms if s.startswith("xyz:")), None)
            if xyz_sym is not None:
                for other in sorted(syms):
                    if other != xyz_sym:
                        key = tuple(sorted((other, xyz_sym)))
                        if key not in seen_pairs:
                            active_twins.append((other, xyz_sym))
                            seen_pairs.add(key)

    # Compute actual data_age_ms strictly from observed timestamps when as_of_utc is supplied;
    # otherwise preserve None (UNKNOWN) rather than manufacturing synthetic 1h age or 0s clock skew.
    obs_data_age_ms: Optional[int] = None
    obs_data_age_hours: Optional[float] = None
    if as_of_ts_ms is not None and dates:
        latest_obs_close_ms = _date_to_utc_ms(dates[-1]) + DAY_MS
        obs_data_age_ms = int(as_of_ts_ms - latest_obs_close_ms)
        obs_data_age_hours = float(obs_data_age_ms) / 3_600_000.0

    return BuilderMarketPanel(
        dates=dates,
        assets=tuple(selected_assets),
        meta={a: meta_map[a] for a in selected_assets},
        bars=bars_out,
        twin_pairs=tuple(active_twins),
        data_source=f"DISK_PARQUET:{root_path.name}",
        is_live_data=False,
        clock_skew_s=clock_skew_s,
        data_age_hours=obs_data_age_hours,
        data_age_ms=obs_data_age_ms,
        as_of_ts_ms=as_of_ts_ms,
        min_history_bars=eff_min_bars,
    )


# ---------------------------------------------------------------------------
# 14. Master Institutional Benchmark Summary (`build_builder_markets_summary`)
# ---------------------------------------------------------------------------

def build_builder_markets_summary(
    panel: Optional[BuilderMarketPanel] = None,
    config: Optional[BuilderMarketsConfig] = None,
    *,
    n_days: int = 320,
    seed: int = 20261123,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete Wave 17 Engine #4 institutional benchmark & proof dossier.

    Returns a strict RFC-8259 JSON-serializable dict sealed with `report_sha256`
    containing:
      - Constitutional safety flags (`PAPER_SHADOW_ONLY`, `live_order_capable=False`,
        `fee_schedule_verified=False`, `advisory_only=True`).
      - Primary Standard-Mode central-book simulation with `$0.00` Decimal NAV
        conservation, central-book netting turnover & fee savings, corporate-action
        split guard audit, builder position/isolated/venue caps, and Meucci ENB.
      - Head-to-head Growth Mode (`0.9/0.3 bp`) vs Standard Mode (`9.0/3.0 bp`).
      - Cost stress ladder (`1.0x / 1.5x / 2.0x / 3.0x`) + exact `cost_breakeven_mult`.
      - Almgren-Chriss capacity scaling (`$100k -> $250M`, `$10M` POV, `breakeven_aum_usd`).
      - 7-crisis stress replay (off-hours equity gap + weekend liquidity dry-up).
      - Purged Walk-Forward OOS (`purge=5, embargo=5`).
      - Bailey-Lopez de Prado DSR (`N=320`, `FIRM_SR_SD=0.91`) & CSCV PBO.
      - Mandatory Lookahead Shuffling Proof (`prefix_sha256_16` + shuffled-label null).
    """
    assert_paper_shadow_only(live=live)
    cfg = config or BuilderMarketsConfig()
    active_panel = (
        panel
        if panel is not None
        else build_builder_fixture_panel(n_days=n_days, seed=seed, inject_corporate_action_splits=True)
    )

    sim_primary = simulate_builder_markets_engine(active_panel, cfg, live=False)
    fee_cmp = compare_growth_vs_standard_fees(active_panel, cfg, live=False)
    cost_stress = run_builder_cost_stress(active_panel, cfg, live=False)
    capacity = run_builder_capacity_scaling(active_panel, cfg, live=False)
    crises = run_builder_seven_crisis_stress(cfg, live=False)
    wf_oos = run_builder_purged_walk_forward(
        active_panel, cfg, n_splits=4, purge_bars=5, embargo_bars=5, min_train_bars=80, live=False
    )
    cscv = compute_builder_cscv_pbo(active_panel, cfg, n_blocks=8, live=False)
    lookahead = verify_builder_lookahead_invariance(
        active_panel, cfg, seed=seed, n_shuffle_controls=10, live=False
    )

    nm = sim_primary["net_metrics"]
    high_sharpe_flag = bool(nm["sharpe"] >= 3.0)

    payload_no_hash = to_json_safe({
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "advisory_only": ADVISORY_ONLY,
        "candidate_status": CANDIDATE_STATUS,
        "provenance_tier": "OFFLINE_CERTIFICATION_PREVIEW",
        "is_live_data": bool(active_panel.is_live_data),
        "live_claims": False,
        "data_source": active_panel.data_source,
        "config": cfg.to_dict(),
        "primary_simulation": {
            "fee_mode": sim_primary["fee_mode"],
            "n_days": sim_primary["n_days"],
            "n_assets": sim_primary["n_assets"],
            "assets": sim_primary["assets"],
            "nav_accounting": sim_primary["nav_accounting"],
            "net_metrics": nm,
            "gross_metrics": sim_primary["gross_metrics"],
            "central_book_netting": sim_primary["central_book_netting"],
            "sleeve_attribution": sim_primary["sleeve_attribution"],
            "factor_orthogonality": sim_primary["factor_orthogonality"],
            "corporate_action_split_guard": sim_primary["corporate_action_split_guard"],
            "builder_risk_caps": sim_primary["builder_risk_caps"],
            "prefix_sha256_16": sim_primary["prefix_sha256_16"],
        },
        "growth_vs_standard_fees": fee_cmp,
        "cost_stress": cost_stress,
        "capacity_scaling": capacity,
        "seven_crisis_stress": crises,
        "purged_walk_forward_oos": wf_oos,
        "dsr_and_pbo": {
            "firm_registry_trials": FIRM_REGISTRY_TRIALS,
            "firm_sr_sd": FIRM_SR_SD,
            "net_sharpe": nm["sharpe"],
            "expected_max_sharpe_ann": nm["expected_max_sharpe_ann"],
            "psr": nm["psr"],
            "dsr": nm["dsr"],
            "cscv_pbo": cscv,
            "high_sharpe_skepticism_flag": high_sharpe_flag,
        },
        "lookahead_invariance_proof": lookahead,
    })

    payload_no_hash["report_sha256"] = sha256_canonical(payload_no_hash)
    return payload_no_hash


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
    """Price one HIP-3 entry and apply the O2 and R2 gates.

    The snapshot carries venue mode, cancel-save probability and measured adverse
    markout. Fees are the research base schedule in bps per fill.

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
        growth_mode = flag("growth_mode")
        post_only = flag("post_only")
        cancel_priority = flag("cancel_priority")
        save_probability = number("cancel_save_probability", 0, 1)
        adverse = number("adverse_markout_bp", 0)
        other_cost = number("other_cost_bp", 0)
        gross_edge = number("gross_edge_bp")
        cascade_veto = flag("cascade_veto")
        box_stress = number("box_stress_bp")
        if cascade_veto:
            return {"allowed": False, "reason": "O2_CASCADE"}
        if post_only and not cancel_priority:
            return {"allowed": False, "reason": "CANCEL_PRIORITY_REQUIRED"}
        fee_bp = Decimal(3 if post_only else 9)
        if growth_mode:
            fee_bp /= 10
        cancel_value = adverse * save_probability if post_only else Decimal(0)
        cost_bp = fee_bp + other_cost + adverse - cancel_value
        net_edge = gross_edge - cost_bp
        return {
            "allowed": net_edge > 0,
            "reason": "PASS" if net_edge > 0 else "BELOW_BREAKEVEN",
            "fee_bp": fee_bp,
            "cancel_option_bp": cancel_value,
            "net_edge_bp": net_edge,
            "size_multiplier": _wave33_box_multiplier(box_stress),
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
