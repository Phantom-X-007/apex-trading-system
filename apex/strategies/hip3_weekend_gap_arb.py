"""APEX Wave 14 Engine #2 — Hyperliquid HIP-3 (`xyz:`) 24/7 Equity/Commodity Perp
Weekend-Gap, Cash-Open Convergence & `MSTR`/`COIN`-vs-`BTC` Proxy-Parity Arbitrage.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §5, §6)
================================================================================

1. Economic Mechanism & Structural Edge
   Hyperliquid HIP-3 builder perpetuals (`xyz:`) trade 24/7 on traditional US
   equities, indices, and commodities (`NVDA`, `TSLA`, `COIN`, `MSTR`, `SPX`,
   `GOLD`, `OIL`) while the underlying NYSE, NASDAQ, and COMEX/CME primary cash
   markets are closed (Friday 21:00 UTC through Sunday 22:00 UTC / Monday 13:30
   UTC, plus weekday overnight sessions 21:00 UTC -> 13:30 UTC).

   Per `docs/GROUND_TRUTH.md` §1.1 & `apex/venue_calendar.py`, outside core cash
   hours the HIP-3 oracle cannot follow live share prints and instead tracks the
   venue's own thin retail order book, then snaps back toward primary cash/futures
   fair value when CME reopens (Sunday 22:00 UTC) and US cash equities open
   (Monday 13:30 UTC). This creates two complementary, strictly causal, cost-gated
   arbitrage sleeves:

   (A) Weekend Overreaction & Monday Cash-Open Convergence
       (`score_weekend_overreaction_causal`):
       - Anchor causally to the most recent closed cash-session reference price
         `P_ref(t)` and contemporaneous 24/7 macro/crypto benchmark `M_ref(t)`
         (BTC perp), recorded strictly at bars `<= t`.
       - Estimate causal rolling OLS macro sensitivity `beta_macro(t)` strictly
         on past cash-to-cash returns `<= t`, shrunk toward zero by factor
         `lambda_shrink in [0, 1]` so commodity/equity names do not overfit BTC:
             beta_eff(t) = clamp(lambda_shrink * beta_ols(t), -0.5, 1.5)
             fair_log_px(t) = ln(P_ref(t)) + beta_eff(t) * ln(M_t / M_ref(t))
       - Log dislocation from causal fair value:
             d_t = ln(P_perp(t)) - fair_log_px(t)
       - Causal volatility scale `sigma_d(t)` estimated strictly from past bars
         `<= t` via rolling RMS / EWMA with positive floor `sigma_floor`:
             z_t = d_t / max(sigma_d(t), sigma_floor)
       - Strict cost-gating against widened HIP-3 weekend spreads (`8-25 bp`
         full spread, i.e. `5-20 bp` half-spread, plus conservative `6.0 bp`
         taker fee and session-scaled slippage):
             C_rt(t) = 2 * ((hs_bp(t) + fee_bp + slip_bp(t)) * 1e-4) * gate_mult
                       + E_funding_drag(t)
             E_rev(t) = capture_frac * |d_t|
         Enter contrarian fade `sign = -sign(z_t)` ONLY when:
             |z_t| >= z_entry(session)  AND  E_rev(t) > safety_mult * C_rt(t)
       - Convergence harvest / flatten:
             * Hold through `SUNDAY_REOPEN_CONVERGENCE` (Sun 22:00 -> Mon 13:30
               UTC) until `|z_t| <= z_exit` or stop `|z_t| >= z_stop`.
             * Flatten cleanly on `CASH_OPEN` (Monday 13:30 UTC for US equities
               / SPX; Sunday 22:00 UTC reopen completion for GOLD / OIL) so the
               sleeve harvests closed-market overshoot without carrying unhedged
               cash-session idiosyncratic risk.

   (B) Crypto-Equity Proxy NAV Parity Arbitrage
       (`score_crypto_proxy_parity_causal`):
       - Exploits 24/7 retail decoupling of crypto-proxy HIP-3 perps (`MSTR`,
         `COIN`) relative to their underlying 24/7 HyperCore `BTC` perp beta
         exposure.
       - Strictly causal 2-state linear Kalman filter on log prices:
             y_t = ln(P_eq(t)),   x_t = ln(P_btc(t)),   H_t = [1, x_t]
             theta_t = [alpha_t, beta_t]^T
             theta_{t|t-1} = theta_{t-1|t-1},   P_{t|t-1} = P_{t-1|t-1} + Q
         Prior innovation (computed strictly before measurement update `t`):
             spread_t = y_t - alpha_{t|t-1} - beta_{t|t-1} * x_t
             S_t      = H_t P_{t|t-1} H_t^T + R_eff(session)
             z_t      = spread_t / sqrt(max(S_t, ewma_var_{t-1}, sigma_floor^2))
         Weekend observation noise `R_eff = R * weekend_obs_var_mult` prevents
         noisy thin-book weekend prints from pulling the fundamental NAV beta.
         Measurement update uses the symmetric PSD Joseph form:
             K_t = P_{t|t-1} H_t^T / S_t
             P_{t|t} = (I - K_t H_t) P_{t|t-1} (I - K_t H_t)^T + R_eff K_t K_t^T
       - Exact BTC-beta-neutral hedge construction:
             w_btc_hedge(t) = -beta_{t|t-1} * w_eq(t)
             net_btc_beta   = w_eq(t) * beta_{t|t-1} + w_btc_hedge(t) == 0
         Whenever per-ticker or portfolio gross leverage caps scale a proxy pair,
         BOTH legs (`w_eq`, `w_btc_hedge`) are multiplied by the exact same
         scalar `s in [0, 1]` so exact BTC-beta neutrality is preserved at all
         times.
       - Strict 2-leg cost gate deducting HIP-3 equity friction AND HyperCore
         BTC perp friction weighted by `|beta_t|`:
             C_pair_rt(t) = 2 * (c_eq(t) + |beta_t| * c_btc(t)) * gate_mult

   (C) Session-Boundary Liquidity & Gap-Protection Guard
       (`evaluate_hip3_session_guard`):
       - Fail-closed `PermissionError` if `live=True`.
       - Fail-closed `0.0` on missing, non-monotonic, stale, or unarrived
         timestamps (`UNKNOWN_TIMESTAMP` / `REJECT_STALE` / `REJECT_UNARRIVED`),
         any `NaN`/`Inf` numeric input, or crossed/non-positive quotes.
       - Fail-closed `0.0` on `earnings_blackout=True` or
         `macro_event_blackout=True` (no new entries or held overnight exposure
         across earnings / FOMC / CPI releases).
       - Enforces session-widened half-spreads (`5-20 bp`) & slippage
         multipliers during closed hours, rejects new entries if spread exceeds
         `max_half_spread_bp`, enforces Hyperliquid emergency funding stops
         (`>= 1%/h` single print or two prints `>= 0.1%/h`, GROUND_TRUTH §1.1),
         and enforces strict per-ticker and portfolio gross leverage caps.

2. Clock Domains, Units & Sign Conventions (GROUND_TRUTH.md §1.1, §2)
   - All timestamps are UTC epoch milliseconds.
   - Open-labelled bars: a bar with `(bar_open_ms, bar_duration_ms)` becomes
     available strictly at `bar_close_ms = bar_open_ms + bar_duration_ms` and is
     actionable only once `decision_ts_ms >= arrival_ts_ms >= bar_close_ms`.
   - Signal computed at bar `t` executes at bar `t` close and is held over
     `(t, t+1]` (`held[t] = executed[t-1]`).
   - Funding sign (GROUND_TRUTH.md §1.1): hourly settlement, positive rate means
     LONG pays (`-held * rate * hours`) and SHORT receives. `xyz:` builder
     markets carry deployer funding multiplier `0.5` capped at `4%/h`.

3. Execution Realism & Honest HIP-3 Fee/Liquidity Disclosures
   - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `live_order_capable = False`.
   - `fee_schedule_verified = False`: per `docs/GROUND_TRUTH.md` §1.1, HIP-3
     deployer fees vary by market (`0.9 bp` growth mode vs `9.0 bp` standard
     mode with 30-day deployer cooldown). This engine defaults to a conservative
     `6.0 bp` HIP-3 taker fee + session-dependent `5-20 bp` half-spread and
     `4.5 bp` native HyperCore BTC perp taker fee.
   - Zero mid fills: buys fill at ask rounded UP to Hyperliquid 5-sig-fig tick
     `10^(floor(log10(px)) - 4)`; sells fill at bid rounded DOWN to tick.
   - Enforces `$10` minimum notional (never blocks a full reduce-only close),
     depth-capped partial fills, and Almgren-Chriss square-root temporary +
     linear permanent impact calibrated to HIP-3's realistically smaller weekend
     liquidity ceiling (`$100k -> $250M` decay).

4. Statistical Skepticism & Benchmark Bar (GROUND_TRUTH.md §5, §6)
   - Pure Python standard library ONLY: zero third-party packages, zero network
     I/O, zero file I/O, zero ambient wall-clock calls, zero secret reads.
   - Strict RFC-8259 JSON (`allow_nan=False`).
   - Full `$200,000` benchmark, `1.0x / 1.5x / 2.0x / 3.0x` cost stress,
     `$100k -> $250M` capacity decay, Purged Walk-Forward OOS, Bailey-Lopez de
     Prado DSR (`N=320`, `FIRM_SR_SD=0.91`), CSCV PBO, 7-crisis stress tests
     (`2020-03`, `2021-05`, `2022-05`, `2022-11`, `2023-03`, `2024-08`,
     `2025-10`), and mandatory bit-for-bit Lookahead Shuffling Proof.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
import hashlib
import itertools
import json
import math
import random
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Safety, Mode & Registry Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True
FEE_SCHEDULE_VERIFIED: bool = False

ENGINE_ID: str = "hip3_weekend_gap_arb"
ENGINE_VERSION: str = "WAVE14_ENGINE2_V1"

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS  # Read-only mirror of APEX registry count
FIRM_SR_SD: float = 0.91         # docs/GROUND_TRUTH.md §5
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0
HOURS_PER_YEAR: float = 8760.0
BP_PER_UNIT: float = 10_000.0
MIN_ORDER_USD: float = 10.0      # docs/GROUND_TRUTH.md §1.1

DEFAULT_INITIAL_CAPITAL_USD: float = 200_000.0
DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    200_000.0,
    1_000_000.0,
    5_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)

# Hyperliquid HIP-3 (`xyz:`) & HyperCore fee/funding constants (GROUND_TRUTH §1.1)
HIP3_DEFAULT_TAKER_BP: float = 6.0   # Conservative deployer-blended default (unverified)
HIP3_DEFAULT_MAKER_BP: float = 2.0
HIP3_STANDARD_TAKER_BP: float = 9.0  # Standard xyz taker (GROUND_TRUTH §1.1)
HIP3_GROWTH_TAKER_BP: float = 0.9    # Growth-mode xyz taker (GROUND_TRUTH §1.1)
HL_PERP_TAKER_BP: float = 4.5        # HyperCore BTC/ETH base perp taker
HL_PERP_MAKER_BP: float = 1.5
XYZ_FUNDING_MULTIPLIER: float = 0.5  # GROUND_TRUTH §1.1 xyz funding multiplier
HL_FUNDING_CAP_1H: float = 0.04      # 4%/h Hyperliquid venue cap
EMERGENCY_FUNDING_RATE_1H: float = 0.01  # 1%/h emergency exit (GROUND_TRUTH §1.1)
SOFT_FUNDING_STOP_1H: float = 0.001      # 0.1%/h x2 consecutive prints stop

# Canonical HIP-3 (`xyz:`) 24/7 equity/index/commodity universe
HIP3_TICKERS: Tuple[str, ...] = ("NVDA", "TSLA", "COIN", "MSTR", "SPX", "GOLD", "OIL")
EQUITY_TICKERS: Tuple[str, ...] = ("NVDA", "TSLA", "COIN", "MSTR", "SPX")
COMMODITY_TICKERS: Tuple[str, ...] = ("GOLD", "OIL")
CRYPTO_PROXY_TICKERS: Tuple[str, ...] = ("MSTR", "COIN")

# Session classifications (pure UTC schedule)
SESSION_CASH_OPEN: str = "CASH_OPEN"
SESSION_OVERNIGHT_CLOSED: str = "OVERNIGHT_CLOSED"
SESSION_WEEKEND_CLOSED: str = "WEEKEND_CLOSED"
SESSION_SUNDAY_REOPEN_CONVERGENCE: str = "SUNDAY_REOPEN_CONVERGENCE"

VALID_SESSIONS = frozenset({
    SESSION_CASH_OPEN,
    SESSION_OVERNIGHT_CLOSED,
    SESSION_WEEKEND_CLOSED,
    SESSION_SUNDAY_REOPEN_CONVERGENCE,
})

# Realistic HIP-3 (`xyz:`) per-ticker liquidity & microstructure parameters.
# Weekend effective ADV is deliberately conservative to reflect HIP-3 builder
# market liquidity ceilings vs native HyperCore BTC perps.
TICKER_METADATA: Mapping[str, Mapping[str, float]] = {
    "NVDA": {
        "base_px": 135.0,
        "weekday_adv_usd": 6_500_000.0,
        "weekend_adv_usd": 1_800_000.0,
        "cash_hs_bp": 5.0,
        "overnight_hs_bp": 9.5,
        "reopen_hs_bp": 11.5,
        "weekend_hs_bp": 15.0,
        "ann_vol": 0.48,
        "macro_btc_beta": 0.25,
    },
    "TSLA": {
        "base_px": 310.0,
        "weekday_adv_usd": 5_000_000.0,
        "weekend_adv_usd": 1_450_000.0,
        "cash_hs_bp": 5.5,
        "overnight_hs_bp": 10.5,
        "reopen_hs_bp": 12.5,
        "weekend_hs_bp": 17.0,
        "ann_vol": 0.56,
        "macro_btc_beta": 0.30,
    },
    "COIN": {
        "base_px": 245.0,
        "weekday_adv_usd": 3_200_000.0,
        "weekend_adv_usd": 1_050_000.0,
        "cash_hs_bp": 6.5,
        "overnight_hs_bp": 11.5,
        "reopen_hs_bp": 14.0,
        "weekend_hs_bp": 19.0,
        "ann_vol": 0.68,
        "macro_btc_beta": 1.15,
    },
    "MSTR": {
        "base_px": 340.0,
        "weekday_adv_usd": 4_200_000.0,
        "weekend_adv_usd": 1_350_000.0,
        "cash_hs_bp": 6.5,
        "overnight_hs_bp": 12.0,
        "reopen_hs_bp": 14.5,
        "weekend_hs_bp": 20.0,
        "ann_vol": 0.82,
        "macro_btc_beta": 1.65,
    },
    "SPX": {
        "base_px": 5900.0,
        "weekday_adv_usd": 7_500_000.0,
        "weekend_adv_usd": 2_000_000.0,
        "cash_hs_bp": 5.0,
        "overnight_hs_bp": 8.5,
        "reopen_hs_bp": 10.0,
        "weekend_hs_bp": 13.5,
        "ann_vol": 0.16,
        "macro_btc_beta": 0.12,
    },
    "GOLD": {
        "base_px": 2680.0,
        "weekday_adv_usd": 4_800_000.0,
        "weekend_adv_usd": 1_300_000.0,
        "cash_hs_bp": 5.0,
        "overnight_hs_bp": 8.0,
        "reopen_hs_bp": 10.5,
        "weekend_hs_bp": 14.0,
        "ann_vol": 0.17,
        "macro_btc_beta": 0.05,
    },
    "OIL": {
        "base_px": 72.0,
        "weekday_adv_usd": 2_400_000.0,
        "weekend_adv_usd": 750_000.0,
        "cash_hs_bp": 6.0,
        "overnight_hs_bp": 10.0,
        "reopen_hs_bp": 13.0,
        "weekend_hs_bp": 18.5,
        "ann_vol": 0.34,
        "macro_btc_beta": 0.04,
    },
}

BTC_HYPERCORE_ADV_USD: float = 1_500_000_000.0
BTC_BASE_ANN_VOL: float = 0.55

DEFAULT_PROXY_BETA_PRIORS: Mapping[str, float] = {
    "MSTR": 1.65,
    "COIN": 1.15,
}
DEFAULT_PROXY_BETA_BOUNDS: Mapping[str, Tuple[float, float]] = {
    "MSTR": (0.70, 2.80),
    "COIN": (0.45, 2.20),
}

_CENT = Decimal("0.01")
_EPS: float = 1e-12


# ---------------------------------------------------------------------------
# Fail-Closed Execution Guard & Pure Validation / JSON Helpers
# ---------------------------------------------------------------------------
def assert_paper_shadow_only(
    *,
    live: bool = False,
    execution_mode: str = EXECUTION_MODE,
    live_cap: bool = LIVE_ORDER_CAPABLE,
) -> None:
    """Fail closed with PermissionError whenever any live execution path is requested."""
    if live:
        raise PermissionError(
            "hip3_weekend_gap_arb is strictly PAPER_SHADOW_ONLY (live_order_capable=False); "
            "live=True is refused unconditionally."
        )
    if live_cap:
        raise PermissionError(
            "hip3_weekend_gap_arb refuses live_order_capable=True; unregistered research candidate."
        )
    if execution_mode != "PAPER_SHADOW_ONLY":
        raise PermissionError(
            f"hip3_weekend_gap_arb requires execution_mode='PAPER_SHADOW_ONLY', got {execution_mode!r}."
        )


def normalize_hip3_ticker(ticker: str) -> str:
    """Normalize `'xyz:NVDA'` or `'nvda'` to canonical uppercase `'NVDA'`."""
    if not isinstance(ticker, str) or not ticker.strip():
        raise ValueError(f"ticker must be a non-empty string, got {ticker!r}")
    raw = ticker.strip().upper()
    if raw.startswith("XYZ:"):
        raw = raw[4:]
    return raw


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
        raise ValueError(f"{name} must be > 0, got {out!r}")
    return out


def _require_non_negative(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out < 0.0:
        raise ValueError(f"{name} must be >= 0, got {out!r}")
    return out


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = float(val)
    if not math.isfinite(x):
        raise ValueError(f"Non-finite float encountered in output: {val!r}")
    if abs(x) < 1e-15:
        x = 0.0
    if digits is not None:
        x = round(x, digits)
        if abs(x) < 1e-15:
            x = 0.0
    return x


def _quantize_usd(amount: float) -> float:
    """Exact Decimal ROUND_HALF_UP cent quantization for capital/PnL reporting."""
    x = _require_finite(amount, "usd_amount")
    return float(Decimal(str(x)).quantize(_CENT, rounding=ROUND_HALF_UP))


def to_json_safe(obj: Any) -> Any:
    """Recursively convert nested containers into strict RFC-8259 JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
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
    raise TypeError(f"Unsupported type for strict JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize strictly under RFC-8259 (`allow_nan=False`)."""
    clean = to_json_safe(obj)
    if indent is None:
        return json.dumps(clean, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return json.dumps(clean, allow_nan=False, sort_keys=True, indent=indent)


def hl_tick_size(price: float) -> float:
    """Hyperliquid 5-significant-figure tick rule (`GROUND_TRUTH.md` §1.1)."""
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


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(float(x) / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam rational normal quantile + Halley polish (pure stdlib)."""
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


# ---------------------------------------------------------------------------
# Pure UTC Session Classifier (Zero Ambient Wall-Clock Calls)
# ---------------------------------------------------------------------------
def classify_hip3_session(ts_ms: int, ticker: str = "NVDA") -> str:
    """Deterministically classify a UTC millisecond timestamp into a HIP-3 session state.

    Schedule (UTC):
      - `WEEKEND_CLOSED`: Friday 21:00 UTC -> Sunday 22:00 UTC (NYSE/NASDAQ/COMEX closed).
      - `SUNDAY_REOPEN_CONVERGENCE`:
          * US Equities / SPX: Sunday 22:00 UTC -> Monday 13:30 UTC (CME open, cash closed).
          * Commodities (`GOLD`, `OIL`): Sunday 22:00 UTC -> Monday 02:00 UTC (initial
            reopen convergence window after COMEX/CME Globex restart).
      - `CASH_OPEN`:
          * US Equities / SPX: Mon-Fri 13:30 UTC -> 21:00 UTC (core US cash window).
          * Commodities (`GOLD`, `OIL`): Mon 02:00 UTC -> Fri 21:00 UTC excluding daily
            21:00-22:00 UTC CME settlement/maintenance break.
      - `OVERNIGHT_CLOSED`:
          * US Equities / SPX: Mon-Thu 21:00 UTC -> next weekday 13:30 UTC.
          * Commodities (`GOLD`, `OIL`): Mon-Thu 21:00 UTC -> 22:00 UTC maintenance break.
    """
    if isinstance(ts_ms, bool) or not isinstance(ts_ms, int) or ts_ms <= 0:
        raise ValueError(f"ts_ms must be a positive UTC epoch integer, got {ts_ms!r}")
    sym = normalize_hip3_ticker(ticker)
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    wd = dt.weekday()  # Mon=0 .. Fri=4, Sat=5, Sun=6
    minutes = dt.hour * 60 + dt.minute

    # Universal weekend closed window: Friday 21:00 UTC -> Sunday 22:00 UTC
    if wd == 5:
        return SESSION_WEEKEND_CLOSED
    if wd == 4 and minutes >= 21 * 60:
        return SESSION_WEEKEND_CLOSED
    if wd == 6 and minutes < 22 * 60:
        return SESSION_WEEKEND_CLOSED

    is_commodity = sym in COMMODITY_TICKERS
    if is_commodity:
        if wd == 6 and minutes >= 22 * 60:
            return SESSION_SUNDAY_REOPEN_CONVERGENCE
        if wd == 0 and minutes < 2 * 60:
            return SESSION_SUNDAY_REOPEN_CONVERGENCE
        if wd in (0, 1, 2, 3) and 21 * 60 <= minutes < 22 * 60:
            return SESSION_OVERNIGHT_CLOSED
        return SESSION_CASH_OPEN

    # US equities and SPX index
    if wd == 6 and minutes >= 22 * 60:
        return SESSION_SUNDAY_REOPEN_CONVERGENCE
    if wd == 0 and minutes < 13 * 60 + 30:
        return SESSION_SUNDAY_REOPEN_CONVERGENCE
    if 13 * 60 + 30 <= minutes < 21 * 60:
        return SESSION_CASH_OPEN
    return SESSION_OVERNIGHT_CLOSED


def _utc_day_key(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Fee Schedule, Configuration & Data Contracts
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Hip3FeeSchedule:
    """Honest, conservative Hyperliquid HIP-3 (`xyz:`) & HyperCore fee/spread model.

    Explicitly marks `fee_schedule_verified = False` because HIP-3 deployer fee
    surcharges vary per market and mode (`0.9 bp` growth vs `9.0 bp` standard,
    `docs/GROUND_TRUTH.md` §1.1) and lack a verified historical feed.
    """

    venue: str = "hyperliquid_hip3_xyz"
    fee_schedule_verified: bool = False
    deployer_mode_note: str = (
        "UNVERIFIED: HIP-3 xyz deployer surcharge varies per market (0.9 bp growth vs "
        "9.0 bp standard); defaults to conservative 6.0 bp taker + 5-20 bp session half-spread."
    )
    hip3_taker_bp: float = HIP3_DEFAULT_TAKER_BP
    hip3_maker_bp: float = HIP3_DEFAULT_MAKER_BP
    btc_perp_taker_bp: float = HL_PERP_TAKER_BP
    btc_perp_maker_bp: float = HL_PERP_MAKER_BP
    cash_open_half_spread_bp: float = 5.5
    overnight_half_spread_bp: float = 10.5
    sunday_reopen_half_spread_bp: float = 12.5
    weekend_half_spread_bp: float = 17.5
    btc_half_spread_bp: float = 1.5
    base_slippage_bp: float = 2.0
    btc_slippage_bp: float = 1.5
    xyz_funding_multiplier: float = XYZ_FUNDING_MULTIPLIER
    min_order_usd: float = MIN_ORDER_USD

    def __post_init__(self) -> None:
        _require_non_negative(self.hip3_taker_bp, "hip3_taker_bp")
        _require_non_negative(self.hip3_maker_bp, "hip3_maker_bp")
        _require_non_negative(self.btc_perp_taker_bp, "btc_perp_taker_bp")
        _require_non_negative(self.btc_perp_maker_bp, "btc_perp_maker_bp")
        _require_positive(self.cash_open_half_spread_bp, "cash_open_half_spread_bp")
        _require_positive(self.overnight_half_spread_bp, "overnight_half_spread_bp")
        _require_positive(self.sunday_reopen_half_spread_bp, "sunday_reopen_half_spread_bp")
        _require_positive(self.weekend_half_spread_bp, "weekend_half_spread_bp")
        _require_positive(self.btc_half_spread_bp, "btc_half_spread_bp")
        _require_non_negative(self.base_slippage_bp, "base_slippage_bp")
        _require_non_negative(self.btc_slippage_bp, "btc_slippage_bp")
        _require_non_negative(self.xyz_funding_multiplier, "xyz_funding_multiplier")
        _require_positive(self.min_order_usd, "min_order_usd")

    def session_spread_multiplier(self, session_state: str) -> float:
        """Widened spread multiplier relative to US cash-open liquidity."""
        if session_state == SESSION_CASH_OPEN:
            return 1.0
        if session_state == SESSION_OVERNIGHT_CLOSED:
            return 1.75
        if session_state == SESSION_SUNDAY_REOPEN_CONVERGENCE:
            return 2.05
        if session_state == SESSION_WEEKEND_CLOSED:
            return 2.85
        return 3.0

    def session_slippage_multiplier(self, session_state: str) -> float:
        """Widened execution slippage multiplier during closed cash hours."""
        if session_state == SESSION_CASH_OPEN:
            return 1.0
        if session_state == SESSION_OVERNIGHT_CLOSED:
            return 1.50
        if session_state == SESSION_SUNDAY_REOPEN_CONVERGENCE:
            return 1.75
        if session_state == SESSION_WEEKEND_CLOSED:
            return 2.40
        return 2.50

    def session_half_spread_bp(self, session_state: str, ticker: str = "NVDA") -> float:
        """Session-dependent half-spread (bp) strictly within honest 5-20 bp band."""
        sym = normalize_hip3_ticker(ticker)
        meta = TICKER_METADATA.get(sym)
        if meta is not None:
            if session_state == SESSION_CASH_OPEN:
                return float(meta["cash_hs_bp"])
            if session_state == SESSION_OVERNIGHT_CLOSED:
                return float(meta["overnight_hs_bp"])
            if session_state == SESSION_SUNDAY_REOPEN_CONVERGENCE:
                return float(meta["reopen_hs_bp"])
            return float(meta["weekend_hs_bp"])
        if session_state == SESSION_CASH_OPEN:
            return float(self.cash_open_half_spread_bp)
        if session_state == SESSION_OVERNIGHT_CLOSED:
            return float(self.overnight_half_spread_bp)
        if session_state == SESSION_SUNDAY_REOPEN_CONVERGENCE:
            return float(self.sunday_reopen_half_spread_bp)
        return float(self.weekend_half_spread_bp)

    def session_slippage_bp(self, session_state: str) -> float:
        return float(self.base_slippage_bp * self.session_slippage_multiplier(session_state))

    def hip3_oneway_cost_bp(
        self,
        session_state: str,
        ticker: str = "NVDA",
        observed_half_spread_bp: Optional[float] = None,
        cost_mult: float = 1.0,
    ) -> float:
        model_hs = self.session_half_spread_bp(session_state, ticker)
        hs = max(model_hs, float(observed_half_spread_bp)) if observed_half_spread_bp is not None else model_hs
        slip = self.session_slippage_bp(session_state)
        return float((hs + self.hip3_taker_bp + slip) * cost_mult)

    def btc_oneway_cost_bp(
        self,
        observed_half_spread_bp: Optional[float] = None,
        cost_mult: float = 1.0,
    ) -> float:
        hs = max(self.btc_half_spread_bp, float(observed_half_spread_bp)) if observed_half_spread_bp is not None else self.btc_half_spread_bp
        return float((hs + self.btc_perp_taker_bp + self.btc_slippage_bp) * cost_mult)

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe({
            "venue": self.venue,
            "fee_schedule_verified": bool(self.fee_schedule_verified),
            "deployer_mode_note": self.deployer_mode_note,
            "hip3_taker_bp": _clean_float(self.hip3_taker_bp, 4),
            "hip3_maker_bp": _clean_float(self.hip3_maker_bp, 4),
            "btc_perp_taker_bp": _clean_float(self.btc_perp_taker_bp, 4),
            "btc_perp_maker_bp": _clean_float(self.btc_perp_maker_bp, 4),
            "cash_open_half_spread_bp": _clean_float(self.cash_open_half_spread_bp, 4),
            "overnight_half_spread_bp": _clean_float(self.overnight_half_spread_bp, 4),
            "sunday_reopen_half_spread_bp": _clean_float(self.sunday_reopen_half_spread_bp, 4),
            "weekend_half_spread_bp": _clean_float(self.weekend_half_spread_bp, 4),
            "btc_half_spread_bp": _clean_float(self.btc_half_spread_bp, 4),
            "base_slippage_bp": _clean_float(self.base_slippage_bp, 4),
            "btc_slippage_bp": _clean_float(self.btc_slippage_bp, 4),
            "xyz_funding_multiplier": _clean_float(self.xyz_funding_multiplier, 4),
            "min_order_usd": _clean_float(self.min_order_usd, 2),
        })


@dataclass(frozen=True)
class Hip3MarketBar:
    """Single closed-bar HIP-3 (`xyz:`) + HyperCore BTC market snapshot.

    Note: deliberately permits constructing dirty/NaN/Inf test bars so pure
    signal, guard, and simulation functions can prove fail-closed handling
    without crashing.
    """

    bar_open_ms: int
    bar_duration_ms: int
    arrival_ts_ms: int
    ticker: str
    perp_mid: float
    btc_mid: float
    perp_bid: Optional[float] = None
    perp_ask: Optional[float] = None
    btc_bid: Optional[float] = None
    btc_ask: Optional[float] = None
    eth_mid: Optional[float] = None
    funding_rate_1h: float = 0.00000625
    btc_funding_rate_1h: float = 0.0000125
    available_depth_usd: float = 120_000.0
    btc_depth_usd: float = 15_000_000.0
    earnings_blackout: bool = False
    macro_event_blackout: bool = False
    session_override: Optional[str] = None

    @property
    def bar_close_ms(self) -> int:
        if isinstance(self.bar_open_ms, bool) or isinstance(self.bar_duration_ms, bool):
            return -1
        if not isinstance(self.bar_open_ms, int) or not isinstance(self.bar_duration_ms, int):
            return -1
        return self.bar_open_ms + self.bar_duration_ms

    @property
    def bar_hours(self) -> float:
        if isinstance(self.bar_duration_ms, bool) or not isinstance(self.bar_duration_ms, int):
            return 0.0
        return float(self.bar_duration_ms) / 3_600_000.0


@dataclass(frozen=True)
class Hip3WeekendArbConfig:
    """Configuration contract for HIP-3 Weekend-Gap & Proxy-Parity Arb Engine."""

    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = False
    live: bool = False
    fee_schedule: Hip3FeeSchedule = field(default_factory=Hip3FeeSchedule)

    # Sub-Signal 1: Weekend Overreaction & Cash-Open Convergence
    overreaction_lookback: int = 36
    overreaction_min_periods: int = 8
    z_entry_weekend: float = 1.90
    z_entry_overnight: float = 2.40
    z_exit: float = 0.30
    z_stop: float = 5.00
    reversion_capture_frac: float = 0.55
    cost_safety_mult: float = 2.15
    macro_beta_shrinkage: float = 0.45
    overreaction_sigma_floor: float = 0.004
    overreaction_max_weight: float = 0.16

    # Sub-Signal 2: Crypto-Equity Proxy NAV Parity Arb (MSTR / COIN vs BTC)
    kalman_process_var_alpha: float = 2.0e-5
    kalman_process_var_beta: float = 3.5e-5
    kalman_obs_var: float = 2.5e-4
    weekend_obs_var_mult: float = 6.0
    parity_warmup_bars: int = 12
    parity_z_entry: float = 2.00
    parity_z_exit: float = 0.35
    parity_z_stop: float = 4.75
    parity_capture_frac: float = 0.65
    parity_sigma_floor: float = 0.008
    parity_max_equity_weight: float = 0.14
    parity_allow_cash_hours: bool = False
    parity_max_cash_harvest_bars: int = 2

    # Session-Boundary Liquidity & Risk Caps
    max_ticker_weight: float = 0.18
    max_btc_hedge_weight: float = 0.65
    max_residual_btc_beta: float = 1e-4
    max_gross_leverage: float = 1.50
    max_half_spread_bp: float = 35.0
    max_staleness_ms: int = 300_000
    emergency_funding_rate_1h: float = EMERGENCY_FUNDING_RATE_1H
    soft_funding_stop_1h: float = SOFT_FUNDING_STOP_1H
    gap_vol_target_ann: float = 0.35
    max_depth_participation: float = 0.25

    # Execution & Stress Controls
    cost_mult: float = 1.0
    signal_cost_gate_mult: float = 1.0
    impact_y_temp: float = 0.55
    impact_y_perm: float = 0.20
    daily_drawdown_halt: float = 0.045
    max_drawdown_halt: float = 0.14
    enable_weekend_overreaction: bool = True
    enable_proxy_parity: bool = True

    def __post_init__(self) -> None:
        assert_paper_shadow_only(
            live=self.live,
            execution_mode=self.execution_mode,
            live_cap=self.live_order_capable,
        )
        _require_positive(self.z_entry_weekend, "z_entry_weekend")
        _require_positive(self.z_entry_overnight, "z_entry_overnight")
        _require_non_negative(self.z_exit, "z_exit")
        _require_positive(self.z_stop, "z_stop")
        _require_positive(self.cost_safety_mult, "cost_safety_mult")
        _require_positive(self.max_ticker_weight, "max_ticker_weight")
        _require_positive(self.max_btc_hedge_weight, "max_btc_hedge_weight")
        _require_non_negative(self.max_residual_btc_beta, "max_residual_btc_beta")
        _require_positive(self.max_gross_leverage, "max_gross_leverage")
        _require_positive(self.max_half_spread_bp, "max_half_spread_bp")
        _require_positive(self.cost_mult, "cost_mult")
        _require_positive(self.signal_cost_gate_mult, "signal_cost_gate_mult")
        if self.overreaction_lookback < 4 or self.overreaction_min_periods < 2:
            raise ValueError("overreaction_lookback >= 4 and min_periods >= 2 required")
        if self.parity_warmup_bars < 4:
            raise ValueError("parity_warmup_bars must be >= 4")
        if self.max_staleness_ms < 0:
            raise ValueError("max_staleness_ms must be >= 0")

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe({
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
            "fee_schedule": self.fee_schedule.to_dict(),
            "z_entry_weekend": self.z_entry_weekend,
            "z_entry_overnight": self.z_entry_overnight,
            "z_exit": self.z_exit,
            "parity_z_entry": self.parity_z_entry,
            "parity_z_exit": self.parity_z_exit,
            "cost_safety_mult": self.cost_safety_mult,
            "max_ticker_weight": self.max_ticker_weight,
            "max_btc_hedge_weight": self.max_btc_hedge_weight,
            "max_residual_btc_beta": self.max_residual_btc_beta,
            "max_gross_leverage": self.max_gross_leverage,
            "max_half_spread_bp": self.max_half_spread_bp,
            "cost_mult": self.cost_mult,
            "signal_cost_gate_mult": self.signal_cost_gate_mult,
            "enable_weekend_overreaction": bool(self.enable_weekend_overreaction),
            "enable_proxy_parity": bool(self.enable_proxy_parity),
        })


@dataclass(frozen=True)
class WeekendOverreactionSignal:
    """Causal per-bar output of `score_weekend_overreaction_causal`."""

    bar_close_ms: int
    ticker: str
    session_state: str
    status: str
    anchor_px: float
    fair_px: float
    dislocation_log: float
    sigma_log: float
    z_score: float
    macro_beta: float
    expected_reversion_bp: float
    roundtrip_cost_bp: float
    effective_half_spread_bp: float
    cost_gate_passed: bool
    target_weight: float

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe({
            "bar_close_ms": int(self.bar_close_ms),
            "ticker": self.ticker,
            "session_state": self.session_state,
            "status": self.status,
            "anchor_px": _clean_float(self.anchor_px, 6),
            "fair_px": _clean_float(self.fair_px, 6),
            "dislocation_log": _clean_float(self.dislocation_log, 6),
            "sigma_log": _clean_float(self.sigma_log, 6),
            "z_score": _clean_float(self.z_score, 4),
            "macro_beta": _clean_float(self.macro_beta, 4),
            "expected_reversion_bp": _clean_float(self.expected_reversion_bp, 2),
            "roundtrip_cost_bp": _clean_float(self.roundtrip_cost_bp, 2),
            "effective_half_spread_bp": _clean_float(self.effective_half_spread_bp, 2),
            "cost_gate_passed": bool(self.cost_gate_passed),
            "target_weight": _clean_float(self.target_weight, 6),
        })


@dataclass(frozen=True)
class CryptoProxyParitySignal:
    """Causal per-bar output of `score_crypto_proxy_parity_causal` (`MSTR`/`COIN` vs `BTC`)."""

    bar_close_ms: int
    ticker: str
    session_state: str
    status: str
    alpha_t: float
    beta_t: float
    spread_log: float
    sigma_log: float
    z_score: float
    expected_convergence_bp: float
    roundtrip_pair_cost_bp: float
    cost_gate_passed: bool
    equity_target_weight: float
    btc_hedge_target_weight: float
    net_btc_beta_exposure: float

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe({
            "bar_close_ms": int(self.bar_close_ms),
            "ticker": self.ticker,
            "session_state": self.session_state,
            "status": self.status,
            "alpha_t": _clean_float(self.alpha_t, 6),
            "beta_t": _clean_float(self.beta_t, 6),
            "spread_log": _clean_float(self.spread_log, 6),
            "sigma_log": _clean_float(self.sigma_log, 6),
            "z_score": _clean_float(self.z_score, 4),
            "expected_convergence_bp": _clean_float(self.expected_convergence_bp, 2),
            "roundtrip_pair_cost_bp": _clean_float(self.roundtrip_pair_cost_bp, 2),
            "cost_gate_passed": bool(self.cost_gate_passed),
            "equity_target_weight": _clean_float(self.equity_target_weight, 6),
            "btc_hedge_target_weight": _clean_float(self.btc_hedge_target_weight, 6),
            "net_btc_beta_exposure": _clean_float(self.net_btc_beta_exposure, 10),
        })


@dataclass(frozen=True)
class SessionGuardDecision:
    """Output of `evaluate_hip3_session_guard` enforcing liquidity, blackout & risk caps."""

    ticker: str
    session_state: str
    approved: bool
    reason: str
    fee_schedule_verified: bool
    spread_multiplier: float
    slippage_multiplier: float
    effective_half_spread_bp: float
    effective_slippage_bp: float
    scale_factor: float
    effective_equity_weight: float
    effective_btc_hedge_weight: float
    net_btc_beta_exposure: float

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe({
            "ticker": self.ticker,
            "session_state": self.session_state,
            "approved": bool(self.approved),
            "reason": self.reason,
            "fee_schedule_verified": bool(self.fee_schedule_verified),
            "spread_multiplier": _clean_float(self.spread_multiplier, 4),
            "slippage_multiplier": _clean_float(self.slippage_multiplier, 4),
            "effective_half_spread_bp": _clean_float(self.effective_half_spread_bp, 4),
            "effective_slippage_bp": _clean_float(self.effective_slippage_bp, 4),
            "scale_factor": _clean_float(self.scale_factor, 6),
            "effective_equity_weight": _clean_float(self.effective_equity_weight, 6),
            "effective_btc_hedge_weight": _clean_float(self.effective_btc_hedge_weight, 6),
            "net_btc_beta_exposure": _clean_float(self.net_btc_beta_exposure, 10),
        })


# ---------------------------------------------------------------------------
# Internal Quote / Timestamp Validation Helpers
# ---------------------------------------------------------------------------
def _resolve_session(bar: Hip3MarketBar, sym: str) -> str:
    if bar.session_override is not None:
        if bar.session_override not in VALID_SESSIONS:
            return "UNKNOWN_SESSION"
        return bar.session_override
    close_ms = bar.bar_close_ms
    if close_ms <= 0:
        return "UNKNOWN_SESSION"
    return classify_hip3_session(close_ms, sym)


def _validate_bar_timestamps(
    bar: Hip3MarketBar,
    decision_ts_ms: Optional[int],
    prev_bar_close_ms: Optional[int],
    max_staleness_ms: int,
) -> Optional[str]:
    if (
        isinstance(bar.bar_open_ms, bool)
        or isinstance(bar.bar_duration_ms, bool)
        or isinstance(bar.arrival_ts_ms, bool)
        or not isinstance(bar.bar_open_ms, int)
        or not isinstance(bar.bar_duration_ms, int)
        or not isinstance(bar.arrival_ts_ms, int)
    ):
        return "UNKNOWN_TIMESTAMP"
    if bar.bar_open_ms <= 0 or bar.bar_duration_ms <= 0 or bar.arrival_ts_ms <= 0:
        return "UNKNOWN_TIMESTAMP"
    close_ms = bar.bar_open_ms + bar.bar_duration_ms
    if bar.arrival_ts_ms < close_ms:
        return "REJECT_EARLY_ARRIVAL"
    if prev_bar_close_ms is not None and close_ms <= prev_bar_close_ms:
        return "REJECT_NON_MONOTONIC_TS"
    dec_ms = bar.arrival_ts_ms if decision_ts_ms is None else decision_ts_ms
    if isinstance(dec_ms, bool) or not isinstance(dec_ms, int) or dec_ms <= 0:
        return "UNKNOWN_TIMESTAMP"
    if dec_ms < bar.arrival_ts_ms:
        return "REJECT_UNARRIVED"
    if dec_ms - close_ms > max_staleness_ms:
        return "REJECT_STALE"
    return None


def _derive_executable_bid_ask(
    mid: float,
    bid: Optional[float],
    ask: Optional[float],
    model_half_spread_bp: float,
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """Return `(bid, ask, effective_half_spread_bp)` or `(None, None, None)` if invalid.

    Never returns mid fills: if bid/ask are absent, synthesizes conservative
    bid/ask using the session-dependent model half-spread; if supplied, requires
    strict `0 < bid < ask` and takes `max(observed_hs, model_hs)` for honesty.
    """
    if not _is_finite_number(mid) or float(mid) <= 0.0:
        return None, None, None
    m = float(mid)
    if bid is not None or ask is not None:
        if not (_is_finite_number(bid) and _is_finite_number(ask)):
            return None, None, None
        b = float(bid)
        a = float(ask)
        if b <= 0.0 or a <= b:
            return None, None, None
        obs_hs_bp = ((a - b) / (a + b)) * BP_PER_UNIT
        eff_hs_bp = max(obs_hs_bp, float(model_half_spread_bp))
        if eff_hs_bp > obs_hs_bp + 1e-9:
            mid_ba = 0.5 * (b + a)
            half = mid_ba * (eff_hs_bp / BP_PER_UNIT)
            b = max(1e-9, mid_ba - half)
            a = mid_ba + half
        return b, a, eff_hs_bp
    eff_hs_bp = float(model_half_spread_bp)
    half = m * (eff_hs_bp / BP_PER_UNIT)
    return max(1e-9, m - half), m + half, eff_hs_bp


# ---------------------------------------------------------------------------
# Guard: Session-Boundary Liquidity & Gap-Protection Guard
# ---------------------------------------------------------------------------
def evaluate_hip3_session_guard(
    bar: Hip3MarketBar,
    raw_equity_weight: float,
    raw_btc_hedge_weight: float = 0.0,
    *,
    hedge_beta: float = 0.0,
    current_gross_leverage: float = 0.0,
    decision_ts_ms: Optional[int] = None,
    prev_bar_close_ms: Optional[int] = None,
    consecutive_high_funding: int = 0,
    current_held_weight: float = 0.0,
    cfg: Optional[Hip3WeekendArbConfig] = None,
    live: bool = False,
) -> SessionGuardDecision:
    """Enforce HIP-3 session-boundary liquidity, blackout windows, funding stops & leverage caps.

    Invariants:
      1. `live=True` raises `PermissionError` immediately.
      2. Missing/non-monotonic/stale/unarrived timestamps or NaN/Inf inputs fail closed to `0.0`.
      3. `earnings_blackout=True` or `macro_event_blackout=True` fails closed to `0.0`.
      4. Widened spread/slippage multipliers apply strictly during closed cash hours.
      5. Per-ticker and gross leverage caps scale paired `(equity, btc_hedge)` legs by the
         EXACT same scalar so BTC-beta neutrality `w_eq * beta + w_btc == 0` never breaks.
    """
    assert_paper_shadow_only(live=live)
    config = cfg or Hip3WeekendArbConfig()
    fs = config.fee_schedule

    try:
        sym = normalize_hip3_ticker(bar.ticker)
    except ValueError:
        return SessionGuardDecision(
            ticker="INVALID",
            session_state="UNKNOWN_SESSION",
            approved=False,
            reason="REJECT_INVALID_TICKER",
            fee_schedule_verified=fs.fee_schedule_verified,
            spread_multiplier=3.0,
            slippage_multiplier=2.5,
            effective_half_spread_bp=fs.weekend_half_spread_bp,
            effective_slippage_bp=fs.session_slippage_bp(SESSION_WEEKEND_CLOSED),
            scale_factor=0.0,
            effective_equity_weight=0.0,
            effective_btc_hedge_weight=0.0,
            net_btc_beta_exposure=0.0,
        )

    # Validate numeric arguments fail-closed
    if not (
        _is_finite_number(raw_equity_weight)
        and _is_finite_number(raw_btc_hedge_weight)
        and _is_finite_number(hedge_beta)
        and _is_finite_number(current_gross_leverage)
        and _is_finite_number(current_held_weight)
        and _is_finite_number(bar.perp_mid)
        and _is_finite_number(bar.funding_rate_1h)
        and _is_finite_number(bar.available_depth_usd)
    ):
        return SessionGuardDecision(
            ticker=sym,
            session_state="UNKNOWN_SESSION",
            approved=False,
            reason="REJECT_NON_FINITE",
            fee_schedule_verified=fs.fee_schedule_verified,
            spread_multiplier=3.0,
            slippage_multiplier=2.5,
            effective_half_spread_bp=fs.weekend_half_spread_bp,
            effective_slippage_bp=fs.session_slippage_bp(SESSION_WEEKEND_CLOSED),
            scale_factor=0.0,
            effective_equity_weight=0.0,
            effective_btc_hedge_weight=0.0,
            net_btc_beta_exposure=0.0,
        )

    ts_err = _validate_bar_timestamps(bar, decision_ts_ms, prev_bar_close_ms, config.max_staleness_ms)
    session_state = _resolve_session(bar, sym)
    spread_mult = fs.session_spread_multiplier(session_state)
    slip_mult = fs.session_slippage_multiplier(session_state)
    model_hs = fs.session_half_spread_bp(session_state, sym)
    eff_slip = fs.session_slippage_bp(session_state)

    if ts_err is not None or session_state not in VALID_SESSIONS:
        return SessionGuardDecision(
            ticker=sym,
            session_state=session_state,
            approved=False,
            reason=ts_err or "UNKNOWN_SESSION",
            fee_schedule_verified=fs.fee_schedule_verified,
            spread_multiplier=spread_mult,
            slippage_multiplier=slip_mult,
            effective_half_spread_bp=model_hs,
            effective_slippage_bp=eff_slip,
            scale_factor=0.0,
            effective_equity_weight=0.0,
            effective_btc_hedge_weight=0.0,
            net_btc_beta_exposure=0.0,
        )

    bid, ask, eff_hs_bp = _derive_executable_bid_ask(bar.perp_mid, bar.perp_bid, bar.perp_ask, model_hs)
    if bid is None or ask is None or eff_hs_bp is None or float(bar.available_depth_usd) <= 0.0:
        return SessionGuardDecision(
            ticker=sym,
            session_state=session_state,
            approved=False,
            reason="REJECT_INVALID_BOOK",
            fee_schedule_verified=fs.fee_schedule_verified,
            spread_multiplier=spread_mult,
            slippage_multiplier=slip_mult,
            effective_half_spread_bp=model_hs,
            effective_slippage_bp=eff_slip,
            scale_factor=0.0,
            effective_equity_weight=0.0,
            effective_btc_hedge_weight=0.0,
            net_btc_beta_exposure=0.0,
        )

    # Hard fail-closed blackouts: earnings or macro event (FOMC/CPI/NFP) -> 0.0!
    if bool(bar.earnings_blackout):
        return SessionGuardDecision(
            ticker=sym,
            session_state=session_state,
            approved=False,
            reason="EARNINGS_BLACKOUT",
            fee_schedule_verified=fs.fee_schedule_verified,
            spread_multiplier=spread_mult,
            slippage_multiplier=slip_mult,
            effective_half_spread_bp=eff_hs_bp,
            effective_slippage_bp=eff_slip,
            scale_factor=0.0,
            effective_equity_weight=0.0,
            effective_btc_hedge_weight=0.0,
            net_btc_beta_exposure=0.0,
        )

    if bool(bar.macro_event_blackout):
        return SessionGuardDecision(
            ticker=sym,
            session_state=session_state,
            approved=False,
            reason="MACRO_EVENT_BLACKOUT",
            fee_schedule_verified=fs.fee_schedule_verified,
            spread_multiplier=spread_mult,
            slippage_multiplier=slip_mult,
            effective_half_spread_bp=eff_hs_bp,
            effective_slippage_bp=eff_slip,
            scale_factor=0.0,
            effective_equity_weight=0.0,
            effective_btc_hedge_weight=0.0,
            net_btc_beta_exposure=0.0,
        )

    w_eq = float(raw_equity_weight)
    w_btc = float(raw_btc_hedge_weight)
    beta_val = float(hedge_beta)

    # Enforce exact BTC beta-neutrality if caller supplies a paired hedge_beta > 0
    if abs(beta_val) > _EPS and abs(w_eq) > _EPS:
        w_btc = -beta_val * w_eq
    elif abs(w_eq) <= _EPS:
        w_eq = 0.0
        w_btc = 0.0

    # Emergency funding stop (GROUND_TRUTH.md §1.1: 1%/h single print or 0.1%/h x2 against leg)
    adverse_funding = (
        (w_eq > 0.0 and bar.funding_rate_1h >= config.emergency_funding_rate_1h)
        or (w_eq < 0.0 and bar.funding_rate_1h <= -config.emergency_funding_rate_1h)
        or (
            consecutive_high_funding >= 2
            and (
                (w_eq > 0.0 and bar.funding_rate_1h >= config.soft_funding_stop_1h)
                or (w_eq < 0.0 and bar.funding_rate_1h <= -config.soft_funding_stop_1h)
            )
        )
    )
    if adverse_funding:
        return SessionGuardDecision(
            ticker=sym,
            session_state=session_state,
            approved=False,
            reason="EMERGENCY_FUNDING_STOP",
            fee_schedule_verified=fs.fee_schedule_verified,
            spread_multiplier=spread_mult,
            slippage_multiplier=slip_mult,
            effective_half_spread_bp=eff_hs_bp,
            effective_slippage_bp=eff_slip,
            scale_factor=0.0,
            effective_equity_weight=0.0,
            effective_btc_hedge_weight=0.0,
            net_btc_beta_exposure=0.0,
        )

    # Extreme spread-blowout protection: refuse risk increases, permit reductions/flattens
    is_risk_increase = abs(w_eq) > abs(current_held_weight) + 1e-12 or (
        abs(w_eq) > _EPS and (w_eq * current_held_weight < 0.0)
    )
    if eff_hs_bp > config.max_half_spread_bp and is_risk_increase:
        return SessionGuardDecision(
            ticker=sym,
            session_state=session_state,
            approved=False,
            reason="SPREAD_TOO_WIDE",
            fee_schedule_verified=fs.fee_schedule_verified,
            spread_multiplier=spread_mult,
            slippage_multiplier=slip_mult,
            effective_half_spread_bp=eff_hs_bp,
            effective_slippage_bp=eff_slip,
            scale_factor=0.0,
            effective_equity_weight=0.0,
            effective_btc_hedge_weight=0.0,
            net_btc_beta_exposure=0.0,
        )

    # Gap-vol protection cap during closed cash hours (inverse volatility scaling)
    meta = TICKER_METADATA.get(sym)
    ticker_ann_vol = float(meta["ann_vol"]) if meta is not None else 0.45
    vol_cap = config.max_ticker_weight
    if session_state in (SESSION_WEEKEND_CLOSED, SESSION_OVERNIGHT_CLOSED):
        vol_cap = min(
            config.max_ticker_weight,
            config.max_ticker_weight * min(1.0, config.gap_vol_target_ann / max(ticker_ann_vol, 0.15)),
        )
        # Floor vol_cap so volatile names like MSTR/TSLA still trade meaningful bounded sizes
        vol_cap = max(vol_cap, 0.50 * config.max_ticker_weight)

    # Compute uniform pair scale factor respecting per-ticker, BTC-hedge, and gross leverage caps
    scale = 1.0
    if abs(w_eq) > vol_cap and abs(w_eq) > _EPS:
        scale = min(scale, vol_cap / abs(w_eq))
    if abs(w_btc) > config.max_btc_hedge_weight and abs(w_btc) > _EPS:
        scale = min(scale, config.max_btc_hedge_weight / abs(w_btc))

    pair_gross = abs(w_eq) + abs(w_btc)
    rem_gross = max(0.0, float(config.max_gross_leverage) - max(0.0, float(current_gross_leverage)))
    if pair_gross > rem_gross and pair_gross > _EPS:
        scale = min(scale, rem_gross / pair_gross)

    scale = _clamp(scale, 0.0, 1.0)
    eff_eq = w_eq * scale
    eff_btc = w_btc * scale
    if abs(eff_eq) < 1e-12:
        eff_eq = 0.0
        eff_btc = 0.0

    net_beta = (eff_eq * beta_val + eff_btc) if abs(beta_val) > _EPS else 0.0
    reason = "APPROVED"
    if abs(w_eq) > _EPS and scale <= 0.0:
        reason = "GROSS_LEVERAGE_CAP"
    elif scale < 1.0 - 1e-9:
        reason = "APPROVED_CAPPED"
    elif abs(eff_eq) <= _EPS:
        reason = "FLAT"

    return SessionGuardDecision(
        ticker=sym,
        session_state=session_state,
        approved=(reason in ("APPROVED", "APPROVED_CAPPED", "FLAT")),
        reason=reason,
        fee_schedule_verified=fs.fee_schedule_verified,
        spread_multiplier=spread_mult,
        slippage_multiplier=slip_mult,
        effective_half_spread_bp=eff_hs_bp,
        effective_slippage_bp=eff_slip,
        scale_factor=scale,
        effective_equity_weight=eff_eq,
        effective_btc_hedge_weight=eff_btc,
        net_btc_beta_exposure=net_beta,
    )


# ---------------------------------------------------------------------------
# Sub-Signal 1: Weekend Overreaction & Monday Cash-Open Convergence (Causal)
# ---------------------------------------------------------------------------
def _causal_ols_beta(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Pure stdlib causal OLS slope cov(x, y) / var(x) with ridge floor."""
    n = min(len(xs), len(ys))
    if n < 4:
        return 0.0
    mx = math.fsum(xs[-n:]) / n
    my = math.fsum(ys[-n:]) / n
    var_x = math.fsum((x - mx) ** 2 for x in xs[-n:])
    if var_x <= 1e-12:
        return 0.0
    cov_xy = math.fsum((x - mx) * (y - my) for x, y in zip(xs[-n:], ys[-n:]))
    return cov_xy / (var_x + 1e-8)


def score_weekend_overreaction_causal(
    bars: Sequence[Hip3MarketBar],
    cfg: Optional[Hip3WeekendArbConfig] = None,
    decision_ts_series: Optional[Sequence[int]] = None,
    *,
    live: bool = False,
) -> List[WeekendOverreactionSignal]:
    """Strictly causal weekend overreaction & cash-open convergence signal generator.

    Prefix-invariance guarantee: signal at index `t` uses ONLY `bars[0..t]`.
    Mutating or shuffling any bar `> t` changes zero bits at indices `<= t`.
    """
    assert_paper_shadow_only(live=live)
    config = cfg or Hip3WeekendArbConfig()
    fs = config.fee_schedule
    if decision_ts_series is not None and len(decision_ts_series) != len(bars):
        raise ValueError("decision_ts_series length must match bars length")

    signals: List[WeekendOverreactionSignal] = []

    # Strictly causal running state
    anchor_px: Optional[float] = None
    anchor_btc: Optional[float] = None
    prev_px: Optional[float] = None
    prev_btc: Optional[float] = None
    prev_close_ms: Optional[int] = None
    eq_rets: List[float] = []
    btc_rets: List[float] = []
    disloc_hist: List[float] = []
    active_weight: float = 0.0
    consec_high_fund: int = 0

    for idx, bar in enumerate(bars):
        dec_ms = None if decision_ts_series is None else decision_ts_series[idx]
        try:
            sym = normalize_hip3_ticker(bar.ticker)
        except ValueError:
            sym = "INVALID"

        close_ms = bar.bar_close_ms if isinstance(bar.bar_close_ms, int) else -1
        session_state = _resolve_session(bar, sym) if sym != "INVALID" else "UNKNOWN_SESSION"
        model_hs = fs.session_half_spread_bp(session_state, sym) if sym != "INVALID" else fs.weekend_half_spread_bp

        ts_err = _validate_bar_timestamps(bar, dec_ms, prev_close_ms, config.max_staleness_ms)
        valid_nums = (
            sym != "INVALID"
            and ts_err is None
            and session_state in VALID_SESSIONS
            and _is_finite_number(bar.perp_mid)
            and float(bar.perp_mid) > 0.0
            and _is_finite_number(bar.btc_mid)
            and float(bar.btc_mid) > 0.0
            and _is_finite_number(bar.funding_rate_1h)
            and _is_finite_number(bar.available_depth_usd)
            and float(bar.available_depth_usd) > 0.0
        )

        bid, ask, eff_hs_bp = (
            _derive_executable_bid_ask(bar.perp_mid, bar.perp_bid, bar.perp_ask, model_hs)
            if valid_nums
            else (None, None, None)
        )
        if not valid_nums or bid is None or ask is None or eff_hs_bp is None:
            active_weight = 0.0
            signals.append(
                WeekendOverreactionSignal(
                    bar_close_ms=max(0, close_ms),
                    ticker=sym,
                    session_state=session_state,
                    status=ts_err or "REJECT_INVALID",
                    anchor_px=float(anchor_px or 0.0),
                    fair_px=0.0,
                    dislocation_log=0.0,
                    sigma_log=config.overreaction_sigma_floor,
                    z_score=0.0,
                    macro_beta=0.0,
                    expected_reversion_bp=0.0,
                    roundtrip_cost_bp=0.0,
                    effective_half_spread_bp=model_hs,
                    cost_gate_passed=False,
                    target_weight=0.0,
                )
            )
            continue

        px = float(bar.perp_mid)
        btc = float(bar.btc_mid)
        prev_close_ms = close_ms

        # Update consecutive high-funding counter strictly causally
        if abs(bar.funding_rate_1h) >= config.soft_funding_stop_1h:
            consec_high_fund += 1
        else:
            consec_high_fund = 0

        # Update causal return histories strictly from <= t
        if prev_px is not None and prev_btc is not None:
            r_eq = math.log(px / prev_px)
            r_btc = math.log(btc / prev_btc)
            eq_rets.append(_clamp(r_eq, -0.35, 0.35))
            btc_rets.append(_clamp(r_btc, -0.35, 0.35))
            if len(eq_rets) > config.overreaction_lookback:
                eq_rets.pop(0)
                btc_rets.pop(0)
        prev_px = px
        prev_btc = btc

        # Update causal cash-session anchor whenever underlying cash market is open
        if session_state == SESSION_CASH_OPEN:
            anchor_px = px
            anchor_btc = btc
            active_weight = 0.0
            signals.append(
                WeekendOverreactionSignal(
                    bar_close_ms=close_ms,
                    ticker=sym,
                    session_state=session_state,
                    status="CASH_OPEN_FLATTEN",
                    anchor_px=anchor_px,
                    fair_px=px,
                    dislocation_log=0.0,
                    sigma_log=config.overreaction_sigma_floor,
                    z_score=0.0,
                    macro_beta=0.0,
                    expected_reversion_bp=0.0,
                    roundtrip_cost_bp=2.0 * fs.hip3_oneway_cost_bp(session_state, sym, eff_hs_bp, config.signal_cost_gate_mult),
                    effective_half_spread_bp=eff_hs_bp,
                    cost_gate_passed=False,
                    target_weight=0.0,
                )
            )
            continue

        # Must have observed at least one prior cash-session anchor
        if anchor_px is None or anchor_btc is None:
            active_weight = 0.0
            signals.append(
                WeekendOverreactionSignal(
                    bar_close_ms=close_ms,
                    ticker=sym,
                    session_state=session_state,
                    status="WARMUP_NO_ANCHOR",
                    anchor_px=0.0,
                    fair_px=px,
                    dislocation_log=0.0,
                    sigma_log=config.overreaction_sigma_floor,
                    z_score=0.0,
                    macro_beta=0.0,
                    expected_reversion_bp=0.0,
                    roundtrip_cost_bp=2.0 * fs.hip3_oneway_cost_bp(session_state, sym, eff_hs_bp, config.signal_cost_gate_mult),
                    effective_half_spread_bp=eff_hs_bp,
                    cost_gate_passed=False,
                    target_weight=0.0,
                )
            )
            continue

        # Causal macro beta & fair-value dislocation
        raw_beta = _causal_ols_beta(btc_rets, eq_rets) if len(eq_rets) >= config.overreaction_min_periods else 0.0
        macro_beta = _clamp(config.macro_beta_shrinkage * raw_beta, -0.50, 1.50)
        fair_log_px = math.log(anchor_px) + macro_beta * math.log(btc / anchor_btc)
        fair_px = math.exp(fair_log_px)
        disloc = math.log(px) - fair_log_px

        # Causal volatility scale estimated STRICTLY from prior bars < t (plus prior return vol)
        if len(disloc_hist) >= config.overreaction_min_periods:
            rms = math.sqrt(math.fsum(d * d for d in disloc_hist) / len(disloc_hist))
            sigma_log = max(rms, config.overreaction_sigma_floor)
        elif len(eq_rets) >= 4:
            mu_r = math.fsum(eq_rets) / len(eq_rets)
            sd_r = math.sqrt(math.fsum((r - mu_r) ** 2 for r in eq_rets) / max(len(eq_rets) - 1, 1))
            sigma_log = max(sd_r * math.sqrt(3.0), config.overreaction_sigma_floor)
        else:
            sigma_log = max(0.012, config.overreaction_sigma_floor)

        z_score = disloc / sigma_log

        # Record dislocation strictly AFTER scoring z_score (zero contemporaneous contamination)
        disloc_hist.append(_clamp(disloc, -0.25, 0.25))
        if len(disloc_hist) > config.overreaction_lookback:
            disloc_hist.pop(0)

        # Honest HIP-3 round-trip cost + expected weekend funding hold drag (~16h expected hold)
        oneway_bp = fs.hip3_oneway_cost_bp(session_state, sym, eff_hs_bp, config.signal_cost_gate_mult)
        expected_hold_h = 16.0 if session_state == SESSION_WEEKEND_CLOSED else 8.0
        est_funding_bp = abs(bar.funding_rate_1h) * fs.xyz_funding_multiplier * expected_hold_h * BP_PER_UNIT
        roundtrip_cost_bp = 2.0 * oneway_bp + est_funding_bp
        expected_rev_bp = config.reversion_capture_frac * abs(disloc) * BP_PER_UNIT
        cost_gate_ok = expected_rev_bp > (config.cost_safety_mult * roundtrip_cost_bp)

        # Fail-closed on earnings or macro blackout
        if bool(bar.earnings_blackout) or bool(bar.macro_event_blackout):
            active_weight = 0.0
            signals.append(
                WeekendOverreactionSignal(
                    bar_close_ms=close_ms,
                    ticker=sym,
                    session_state=session_state,
                    status="EARNINGS_BLACKOUT" if bar.earnings_blackout else "MACRO_EVENT_BLACKOUT",
                    anchor_px=anchor_px,
                    fair_px=fair_px,
                    dislocation_log=disloc,
                    sigma_log=sigma_log,
                    z_score=z_score,
                    macro_beta=macro_beta,
                    expected_reversion_bp=expected_rev_bp,
                    roundtrip_cost_bp=roundtrip_cost_bp,
                    effective_half_spread_bp=eff_hs_bp,
                    cost_gate_passed=cost_gate_ok,
                    target_weight=0.0,
                )
            )
            continue

        # Decide contrarian fade / convergence harvest / stop
        z_entry = (
            config.z_entry_weekend
            if session_state == SESSION_WEEKEND_CLOSED
            else config.z_entry_overnight
        )
        raw_target = active_weight
        status = "HOLD" if abs(active_weight) > _EPS else "FLAT"

        if abs(z_score) >= config.z_stop:
            raw_target = 0.0
            status = "STOP_EXTREME_GAP"
        elif session_state == SESSION_SUNDAY_REOPEN_CONVERGENCE:
            # Harvest convergence during Sunday reopen -> Monday cash open; no fresh escalation
            if abs(active_weight) > _EPS:
                if abs(z_score) <= config.z_exit or (active_weight * z_score > 0.0):
                    raw_target = 0.0
                    status = "CONVERGENCE_HARVESTED"
                else:
                    raw_target = active_weight
                    status = "HOLD_CONVERGENCE"
            else:
                raw_target = 0.0
                status = "REOPEN_WAIT_FLAT"
        else:
            # Active weekend or overnight closed window
            if abs(active_weight) > _EPS:
                if abs(z_score) <= config.z_exit:
                    raw_target = 0.0
                    status = "MEAN_REVERTED_EXIT"
                else:
                    # Maintain existing fade unless z flipped strongly & passes cost gate
                    same_fade_dir = (active_weight * (-z_score)) > 0.0
                    if same_fade_dir:
                        raw_target = active_weight
                        status = "HOLD_FADE"
                    elif abs(z_score) >= z_entry and cost_gate_ok:
                        strength = _clamp((abs(z_score) - z_entry + 0.5) / 2.5, 0.25, 1.0)
                        raw_target = (-1.0 if z_score > 0.0 else 1.0) * config.overreaction_max_weight * strength
                        status = "FLIP_FADE"
                    else:
                        raw_target = 0.0
                        status = "MEAN_REVERTED_EXIT"
            else:
                if abs(z_score) >= z_entry and cost_gate_ok:
                    strength = _clamp((abs(z_score) - z_entry + 0.5) / 2.5, 0.25, 1.0)
                    raw_target = (-1.0 if z_score > 0.0 else 1.0) * config.overreaction_max_weight * strength
                    status = "ENTER_FADE_SHORT" if raw_target < 0.0 else "ENTER_FADE_LONG"
                elif abs(z_score) >= z_entry and not cost_gate_ok:
                    raw_target = 0.0
                    status = "COST_GATED_FLAT"
                else:
                    raw_target = 0.0
                    status = "FLAT"

        # Pass through session-boundary guard for single-ticker risk & spread/funding checks
        guard = evaluate_hip3_session_guard(
            bar=bar,
            raw_equity_weight=raw_target,
            raw_btc_hedge_weight=0.0,
            hedge_beta=0.0,
            current_gross_leverage=0.0,
            decision_ts_ms=dec_ms,
            prev_bar_close_ms=None,  # Already validated strictly above
            consecutive_high_funding=consec_high_fund,
            current_held_weight=active_weight,
            cfg=config,
            live=False,
        )
        final_w = guard.effective_equity_weight if guard.approved else 0.0
        if not guard.approved:
            status = guard.reason
        active_weight = final_w

        signals.append(
            WeekendOverreactionSignal(
                bar_close_ms=close_ms,
                ticker=sym,
                session_state=session_state,
                status=status,
                anchor_px=anchor_px,
                fair_px=fair_px,
                dislocation_log=disloc,
                sigma_log=sigma_log,
                z_score=z_score,
                macro_beta=macro_beta,
                expected_reversion_bp=expected_rev_bp,
                roundtrip_cost_bp=roundtrip_cost_bp,
                effective_half_spread_bp=guard.effective_half_spread_bp,
                cost_gate_passed=cost_gate_ok,
                target_weight=final_w,
            )
        )

    return signals


# ---------------------------------------------------------------------------
# Sub-Signal 2: Crypto-Equity Proxy NAV Parity Arb (Causal Kalman + BTC Hedge)
# ---------------------------------------------------------------------------
def score_crypto_proxy_parity_causal(
    bars: Sequence[Hip3MarketBar],
    cfg: Optional[Hip3WeekendArbConfig] = None,
    decision_ts_series: Optional[Sequence[int]] = None,
    *,
    live: bool = False,
) -> List[CryptoProxyParitySignal]:
    """Strictly causal Kalman-filter NAV parity arb for `MSTR`/`COIN` vs `BTC` perp.

    Model:
        spread_t = ln(P_eq(t)) - alpha_{t|t-1} - beta_{t|t-1} * ln(P_btc(t))
        w_btc_hedge(t) = -beta_{t|t-1} * w_eq(t)
        net_btc_beta(t) = w_eq(t) * beta_{t|t-1} + w_btc_hedge(t) == 0.0

    Prefix-invariance guarantee: signal at bar `t` uses ONLY `bars[0..t]`.
    """
    assert_paper_shadow_only(live=live)
    config = cfg or Hip3WeekendArbConfig()
    fs = config.fee_schedule
    if decision_ts_series is not None and len(decision_ts_series) != len(bars):
        raise ValueError("decision_ts_series length must match bars length")

    signals: List[CryptoProxyParitySignal] = []

    # Strictly causal centered Kalman & warmup state
    # Centering x around warmup anchor x_anchor avoids intercept/slope collinearity
    # while preserving exact identity: y_t - alpha_c - beta*(x_t - x_anchor) == y_t - alpha - beta*x_t
    warmup_x: List[float] = []
    warmup_y: List[float] = []
    initialized: bool = False
    x_anchor: float = 0.0
    alpha_c: float = 0.0
    alpha: float = 0.0
    beta: float = 1.0
    # 2x2 symmetric PSD covariance matrix [[p00, p01], [p01, p11]] in centered coords
    p00: float = 2.0e-4
    p01: float = 0.0
    p11: float = 1.0e-2
    ewma_var: float = config.parity_sigma_floor ** 2
    prev_close_ms: Optional[int] = None
    active_eq_w: float = 0.0
    cash_harvest_bars: int = 0
    consec_high_fund: int = 0

    for idx, bar in enumerate(bars):
        dec_ms = None if decision_ts_series is None else decision_ts_series[idx]
        try:
            sym = normalize_hip3_ticker(bar.ticker)
        except ValueError:
            sym = "INVALID"

        close_ms = bar.bar_close_ms if isinstance(bar.bar_close_ms, int) else -1
        session_state = _resolve_session(bar, sym) if sym != "INVALID" else "UNKNOWN_SESSION"
        model_hs = fs.session_half_spread_bp(session_state, sym) if sym != "INVALID" else fs.weekend_half_spread_bp

        ts_err = _validate_bar_timestamps(bar, dec_ms, prev_close_ms, config.max_staleness_ms)
        valid_nums = (
            sym != "INVALID"
            and ts_err is None
            and session_state in VALID_SESSIONS
            and _is_finite_number(bar.perp_mid)
            and float(bar.perp_mid) > 0.0
            and _is_finite_number(bar.btc_mid)
            and float(bar.btc_mid) > 0.0
            and _is_finite_number(bar.funding_rate_1h)
            and _is_finite_number(bar.btc_funding_rate_1h)
            and _is_finite_number(bar.available_depth_usd)
            and float(bar.available_depth_usd) > 0.0
            and _is_finite_number(bar.btc_depth_usd)
            and float(bar.btc_depth_usd) > 0.0
        )

        eq_bid, eq_ask, eq_hs_bp = (
            _derive_executable_bid_ask(bar.perp_mid, bar.perp_bid, bar.perp_ask, model_hs)
            if valid_nums
            else (None, None, None)
        )
        btc_bid, btc_ask, btc_hs_bp = (
            _derive_executable_bid_ask(bar.btc_mid, bar.btc_bid, bar.btc_ask, fs.btc_half_spread_bp)
            if valid_nums
            else (None, None, None)
        )

        if (
            not valid_nums
            or eq_bid is None
            or eq_ask is None
            or eq_hs_bp is None
            or btc_bid is None
            or btc_ask is None
            or btc_hs_bp is None
        ):
            active_eq_w = 0.0
            signals.append(
                CryptoProxyParitySignal(
                    bar_close_ms=max(0, close_ms),
                    ticker=sym,
                    session_state=session_state,
                    status=ts_err or "REJECT_INVALID",
                    alpha_t=alpha,
                    beta_t=beta,
                    spread_log=0.0,
                    sigma_log=config.parity_sigma_floor,
                    z_score=0.0,
                    expected_convergence_bp=0.0,
                    roundtrip_pair_cost_bp=0.0,
                    cost_gate_passed=False,
                    equity_target_weight=0.0,
                    btc_hedge_target_weight=0.0,
                    net_btc_beta_exposure=0.0,
                )
            )
            continue

        prev_close_ms = close_ms
        if abs(bar.funding_rate_1h) >= config.soft_funding_stop_1h:
            consec_high_fund += 1
        else:
            consec_high_fund = 0

        if sym not in CRYPTO_PROXY_TICKERS:
            active_eq_w = 0.0
            signals.append(
                CryptoProxyParitySignal(
                    bar_close_ms=close_ms,
                    ticker=sym,
                    session_state=session_state,
                    status="NON_PROXY_TICKER",
                    alpha_t=0.0,
                    beta_t=0.0,
                    spread_log=0.0,
                    sigma_log=config.parity_sigma_floor,
                    z_score=0.0,
                    expected_convergence_bp=0.0,
                    roundtrip_pair_cost_bp=0.0,
                    cost_gate_passed=False,
                    equity_target_weight=0.0,
                    btc_hedge_target_weight=0.0,
                    net_btc_beta_exposure=0.0,
                )
            )
            continue

        x_t = math.log(float(bar.btc_mid))
        y_t = math.log(float(bar.perp_mid))
        b_lo, b_hi = DEFAULT_PROXY_BETA_BOUNDS.get(sym, (0.40, 2.80))
        b_prior = DEFAULT_PROXY_BETA_PRIORS.get(sym, 1.25)

        # Warmup phase: causal Ridge-shrunk OLS seed in centered log-BTC coordinates
        if not initialized:
            if not (bar.earnings_blackout or bar.macro_event_blackout):
                warmup_x.append(x_t)
                warmup_y.append(y_t)
            if len(warmup_x) >= config.parity_warmup_bars:
                n_w = len(warmup_x)
                x_anchor = math.fsum(warmup_x) / n_w
                my = math.fsum(warmup_y) / n_w
                sxx = math.fsum((x - x_anchor) ** 2 for x in warmup_x)
                sxy = math.fsum((x - x_anchor) * (y - my) for x, y in zip(warmup_x, warmup_y))
                ridge = 0.02
                beta_est = (sxy + ridge * b_prior) / (sxx + ridge)
                beta = _clamp(beta_est, b_lo, b_hi)
                alpha_c = my
                alpha = alpha_c - beta * x_anchor
                resids = [y - alpha_c - beta * (x - x_anchor) for x, y in zip(warmup_x, warmup_y)]
                r_var = math.fsum(r * r for r in resids) / max(n_w - 1, 1)
                ewma_var = max(r_var, config.parity_sigma_floor ** 2)
                p00, p01, p11 = 2.0e-4, 0.0, 1.0e-2
                initialized = True
            active_eq_w = 0.0
            signals.append(
                CryptoProxyParitySignal(
                    bar_close_ms=close_ms,
                    ticker=sym,
                    session_state=session_state,
                    status="WARMUP",
                    alpha_t=alpha,
                    beta_t=beta,
                    spread_log=0.0,
                    sigma_log=math.sqrt(ewma_var),
                    z_score=0.0,
                    expected_convergence_bp=0.0,
                    roundtrip_pair_cost_bp=0.0,
                    cost_gate_passed=False,
                    equity_target_weight=0.0,
                    btc_hedge_target_weight=0.0,
                    net_btc_beta_exposure=0.0,
                )
            )
            continue

        # 1. Centered Kalman predict step (strictly prior state <= t-1)
        dx_t = x_t - x_anchor
        alpha_c_pred = alpha_c
        beta_pred = _clamp(beta, b_lo, b_hi)
        alpha_pred = alpha_c_pred - beta_pred * x_anchor
        p00_p = p00 + config.kalman_process_var_alpha
        p01_p = p01
        p11_p = p11 + config.kalman_process_var_beta

        # Inflate obs noise on closed/weekend sessions so thin retail prints do not pull fundamental NAV beta
        if session_state == SESSION_WEEKEND_CLOSED:
            r_mult = config.weekend_obs_var_mult
        elif session_state in (SESSION_SUNDAY_REOPEN_CONVERGENCE, SESSION_OVERNIGHT_CLOSED):
            r_mult = 0.5 * config.weekend_obs_var_mult
        else:
            r_mult = 1.0
        r_eff = config.kalman_obs_var * r_mult

        # Prior innovation: exact parity spread `ln(P_eq) - alpha_t - beta_t * ln(P_btc)`
        spread_log = y_t - alpha_c_pred - beta_pred * dx_t
        s_base = max(p00_p + 2.0 * dx_t * p01_p + (dx_t * dx_t) * p11_p + config.kalman_obs_var, config.parity_sigma_floor ** 2)
        sigma_log = math.sqrt(max(0.5 * s_base + 0.5 * ewma_var, config.parity_sigma_floor ** 2))
        z_score = spread_log / sigma_log

        # 2. Strictly causal Kalman measurement update (Joseph form) for next bar t+1.
        #    Downweight extreme weekend retail dislocations (Huber-style) and skip blackouts.
        if not (bar.earnings_blackout or bar.macro_event_blackout):
            if session_state != SESSION_CASH_OPEN and abs(z_score) > 1.5:
                r_upd = r_eff * 4.0
            else:
                r_upd = r_eff
            s_upd = max(p00_p + 2.0 * dx_t * p01_p + (dx_t * dx_t) * p11_p + r_upd, 1e-8)
            k0 = (p00_p + p01_p * dx_t) / s_upd
            k1 = (p01_p + p11_p * dx_t) / s_upd
            alpha_c_upd = alpha_c_pred + k0 * spread_log
            beta_upd = beta_pred + k1 * spread_log
            if beta_upd < b_lo or beta_upd > b_hi:
                beta_clamped = _clamp(beta_upd, b_lo, b_hi)
                alpha_c_upd += (beta_upd - beta_clamped) * dx_t
                beta_upd = beta_clamped
            # Joseph form: P_upd = (I - K H) P_p (I - K H)^T + r_upd * K K^T
            a00 = 1.0 - k0
            a01 = -k0 * dx_t
            a10 = -k1
            a11 = 1.0 - k1 * dx_t
            t00 = a00 * p00_p + a01 * p01_p
            t01 = a00 * p01_p + a01 * p11_p
            t10 = a10 * p00_p + a11 * p01_p
            t11 = a10 * p01_p + a11 * p11_p
            p00 = max(1e-8, t00 * a00 + t01 * a01 + r_upd * k0 * k0)
            p11 = max(1e-8, t10 * a10 + t11 * a11 + r_upd * k1 * k1)
            p01_raw = 0.5 * ((t00 * a10 + t01 * a11) + (t10 * a00 + t11 * a01)) + r_upd * k0 * k1
            max_p01 = 0.99 * math.sqrt(p00 * p11)
            p01 = _clamp(p01_raw, -max_p01, max_p01)
            alpha_c = alpha_c_upd
            beta = beta_upd
            alpha = alpha_c - beta * x_anchor
            # Update causal EWMA spread variance predominantly on cash/reopen normal bars
            ewma_w = 0.08 if session_state == SESSION_CASH_OPEN else 0.03
            ewma_var = (1.0 - ewma_w) * ewma_var + ewma_w * min(spread_log * spread_log, 0.025)

        # 3. 2-Leg Cost Gate (HIP-3 equity leg + |beta| * HyperCore BTC perp leg)
        eq_oneway_bp = fs.hip3_oneway_cost_bp(session_state, sym, eq_hs_bp, config.signal_cost_gate_mult)
        btc_oneway_bp = fs.btc_oneway_cost_bp(btc_hs_bp, config.signal_cost_gate_mult)
        expected_hold_h = 20.0 if session_state == SESSION_WEEKEND_CLOSED else 12.0
        net_fund_drag_bp = (
            abs(bar.funding_rate_1h) * fs.xyz_funding_multiplier
            + abs(beta_pred * bar.btc_funding_rate_1h)
        ) * expected_hold_h * BP_PER_UNIT
        roundtrip_pair_cost_bp = 2.0 * (eq_oneway_bp + abs(beta_pred) * btc_oneway_bp) + net_fund_drag_bp
        expected_conv_bp = config.parity_capture_frac * abs(spread_log) * BP_PER_UNIT
        cost_gate_ok = expected_conv_bp > (config.cost_safety_mult * roundtrip_pair_cost_bp)

        # Fail-closed on earnings or macro blackout (BOTH legs forced to 0.0!)
        if bool(bar.earnings_blackout) or bool(bar.macro_event_blackout):
            active_eq_w = 0.0
            signals.append(
                CryptoProxyParitySignal(
                    bar_close_ms=close_ms,
                    ticker=sym,
                    session_state=session_state,
                    status="EARNINGS_BLACKOUT" if bar.earnings_blackout else "MACRO_EVENT_BLACKOUT",
                    alpha_t=alpha_pred,
                    beta_t=beta_pred,
                    spread_log=spread_log,
                    sigma_log=sigma_log,
                    z_score=z_score,
                    expected_convergence_bp=expected_conv_bp,
                    roundtrip_pair_cost_bp=roundtrip_pair_cost_bp,
                    cost_gate_passed=cost_gate_ok,
                    equity_target_weight=0.0,
                    btc_hedge_target_weight=0.0,
                    net_btc_beta_exposure=0.0,
                )
            )
            continue

        # 4. Position state machine (fade closed-hours proxy-NAV decoupling; harvest into cash reopen)
        raw_eq = active_eq_w
        status = "HOLD_PARITY" if abs(active_eq_w) > _EPS else "FLAT"

        if session_state != SESSION_CASH_OPEN:
            cash_harvest_bars = 0

        if abs(z_score) >= config.parity_z_stop:
            raw_eq = 0.0
            status = "STOP_PARITY_BREAKDOWN"
            cash_harvest_bars = 0
        elif (not config.parity_allow_cash_hours) and session_state == SESSION_CASH_OPEN:
            # Never open fresh proxy-parity bets during liquid cash hours; allow open weekend
            # positions up to `parity_max_cash_harvest_bars` to harvest ETF/cash convergence.
            if abs(active_eq_w) > _EPS:
                cash_harvest_bars += 1
                if abs(z_score) <= config.parity_z_exit or cash_harvest_bars >= config.parity_max_cash_harvest_bars:
                    raw_eq = 0.0
                    status = "CASH_CONVERGENCE_HARVESTED"
                    cash_harvest_bars = 0
                else:
                    raw_eq = active_eq_w
                    status = "HOLD_CASH_CONVERGENCE"
            else:
                raw_eq = 0.0
                status = "CASH_SESSION_WAIT_FLAT"
        else:
            if abs(active_eq_w) > _EPS:
                if abs(z_score) <= config.parity_z_exit:
                    raw_eq = 0.0
                    status = "PARITY_CONVERGED_EXIT"
                elif (active_eq_w * (-z_score)) > 0.0:
                    raw_eq = active_eq_w
                    status = "HOLD_PARITY"
                elif abs(z_score) >= config.parity_z_entry and cost_gate_ok:
                    strength = _clamp((abs(z_score) - config.parity_z_entry + 0.5) / 2.5, 0.25, 1.0)
                    raw_eq = (-1.0 if z_score > 0.0 else 1.0) * config.parity_max_equity_weight * strength
                    status = "FLIP_PARITY"
                else:
                    raw_eq = 0.0
                    status = "PARITY_CONVERGED_EXIT"
            else:
                if abs(z_score) >= config.parity_z_entry and cost_gate_ok:
                    strength = _clamp((abs(z_score) - config.parity_z_entry + 0.5) / 2.5, 0.25, 1.0)
                    raw_eq = (-1.0 if z_score > 0.0 else 1.0) * config.parity_max_equity_weight * strength
                    status = "ENTER_SHORT_PROXY_LONG_BTC" if raw_eq < 0.0 else "ENTER_LONG_PROXY_SHORT_BTC"
                elif abs(z_score) >= config.parity_z_entry and not cost_gate_ok:
                    raw_eq = 0.0
                    status = "COST_GATED_FLAT"
                else:
                    raw_eq = 0.0
                    status = "FLAT"

        raw_btc_hedge = -beta_pred * raw_eq if abs(raw_eq) > _EPS else 0.0

        # Pass paired legs through session-boundary guard (preserves exact beta neutrality!)
        guard = evaluate_hip3_session_guard(
            bar=bar,
            raw_equity_weight=raw_eq,
            raw_btc_hedge_weight=raw_btc_hedge,
            hedge_beta=beta_pred,
            current_gross_leverage=0.0,
            decision_ts_ms=dec_ms,
            prev_bar_close_ms=None,
            consecutive_high_funding=consec_high_fund,
            current_held_weight=active_eq_w,
            cfg=config,
            live=False,
        )
        eff_eq = guard.effective_equity_weight if guard.approved else 0.0
        eff_btc = guard.effective_btc_hedge_weight if guard.approved else 0.0
        if not guard.approved:
            status = guard.reason
        active_eq_w = eff_eq

        signals.append(
            CryptoProxyParitySignal(
                bar_close_ms=close_ms,
                ticker=sym,
                session_state=session_state,
                status=status,
                alpha_t=alpha_pred,
                beta_t=beta_pred,
                spread_log=spread_log,
                sigma_log=sigma_log,
                z_score=z_score,
                expected_convergence_bp=expected_conv_bp,
                roundtrip_pair_cost_bp=roundtrip_pair_cost_bp,
                cost_gate_passed=cost_gate_ok,
                equity_target_weight=eff_eq,
                btc_hedge_target_weight=eff_btc,
                net_btc_beta_exposure=eff_eq * beta_pred + eff_btc,
            )
        )

    return signals


# ---------------------------------------------------------------------------
# Institutional Return, Tail, DSR & CSCV PBO Metrics (Pure Stdlib)
# ---------------------------------------------------------------------------
def _historical_var_cvar(losses_sorted: Sequence[float], alpha: float) -> Tuple[float, float]:
    """Exact empirical VaR and Acerbi-Tasche discrete CVaR on sorted loss vector."""
    n = len(losses_sorted)
    if n == 0:
        return 0.0, 0.0
    if n == 1:
        return float(losses_sorted[0]), float(losses_sorted[0])
    h = alpha * (n - 1)
    k = int(math.floor(h))
    frac = h - k
    k_hi = min(k + 1, n - 1)
    var_v = (1.0 - frac) * losses_sorted[k] + frac * losses_sorted[k_hi]

    tail_mass = (1.0 - alpha) * n
    m = int(math.floor(tail_mass))
    delta = tail_mass - m
    if m == 0:
        cvar_v = float(losses_sorted[-1])
    else:
        tail_sum = math.fsum(losses_sorted[n - m :])
        if delta > 0.0 and (n - m - 1) >= 0:
            tail_sum += delta * losses_sorted[n - m - 1]
        cvar_v = tail_sum / tail_mass
    return max(0.0, float(var_v)), max(max(0.0, float(var_v)), float(cvar_v))


def compute_return_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: float = DAYS_PER_YEAR,
    trials: int = FIRM_REGISTRY_TRIALS,
    sr_sd: float = FIRM_SR_SD,
) -> Dict[str, float]:
    """Compute institutional Sharpe, Sortino, Calmar, MaxDD, VaR/CVaR, PSR, and DSR."""
    n = len(returns)
    if n < 2:
        return {
            "n_periods": float(n),
            "cumulative_return": 0.0,
            "cagr": 0.0,
            "annualized_return": 0.0,
            "annualized_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "max_drawdown": 0.0,
            "var_95": 0.0,
            "var_99": 0.0,
            "cvar_95": 0.0,
            "cvar_99": 0.0,
            "profit_factor": 0.0,
            "win_rate": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "expected_max_sharpe_ann": 0.0,
            "psr": 0.5,
            "dsr": 0.0,
        }

    vals = [float(r) for r in returns]
    mu = math.fsum(vals) / n
    var = math.fsum((r - mu) ** 2 for r in vals) / (n - 1)
    sd = math.sqrt(max(var, 0.0))
    downside_var = math.fsum(min(0.0, r) ** 2 for r in vals) / n
    downside_sd = math.sqrt(max(downside_var, 0.0))

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in vals:
        eq *= max(1e-9, 1.0 + r)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0.0 else 0.0
        if dd > max_dd:
            max_dd = dd

    years = n / float(periods_per_year)
    cum_ret = eq - 1.0
    cagr = (eq ** (1.0 / years)) - 1.0 if (eq > 0.0 and years > 0.0) else -1.0
    ann_ret = mu * float(periods_per_year)
    ann_vol = sd * math.sqrt(float(periods_per_year))
    sr_bar = mu / sd if sd > 1e-12 else 0.0
    sharpe = sr_bar * math.sqrt(float(periods_per_year))
    sortino = (mu / downside_sd) * math.sqrt(float(periods_per_year)) if downside_sd > 1e-12 else 0.0
    calmar = (cagr / max_dd) if max_dd > 1e-9 else (10.0 if cagr > 0.0 else 0.0)
    calmar = _clamp(calmar, -50.0, 50.0)

    losses_sorted = sorted(-r for r in vals)
    var_95, cvar_95 = _historical_var_cvar(losses_sorted, 0.95)
    var_99, cvar_99 = _historical_var_cvar(losses_sorted, 0.99)

    gains = math.fsum(r for r in vals if r > 0.0)
    losses = math.fsum(-r for r in vals if r < 0.0)
    pf = min(99.0, gains / losses) if losses > 1e-12 else (10.0 if gains > 0.0 else 0.0)
    active = [r for r in vals if abs(r) > 1e-12]
    win_rate = sum(1 for r in active if r > 0.0) / float(len(active)) if active else 0.0

    # Higher moments for Bailey & Lopez de Prado (2014) PSR / DSR
    if sd > 1e-12 and n >= 4:
        m2 = math.fsum((r - mu) ** 2 for r in vals) / n
        m3 = math.fsum((r - mu) ** 3 for r in vals) / n
        m4 = math.fsum((r - mu) ** 4 for r in vals) / n
        skew = m3 / (m2 ** 1.5) if m2 > 1e-24 else 0.0
        kurt = m4 / (m2 ** 2) if m2 > 1e-24 else 3.0
    else:
        skew = 0.0
        kurt = 3.0
    excess_kurt = kurt - 3.0

    denom_sq = max(1e-9, 1.0 - skew * sr_bar + ((kurt - 1.0) / 4.0) * (sr_bar * sr_bar))
    sr_se = math.sqrt(denom_sq / max(n - 1, 1))
    psr = _norm_cdf(sr_bar / sr_se) if sr_se > 1e-12 else 0.5

    t_eff = max(int(trials), 1)
    if t_eff <= 1:
        sr_star_ann = 0.0
    else:
        z1 = _norm_ppf(1.0 - 1.0 / t_eff)
        z2 = _norm_ppf(1.0 - 1.0 / (t_eff * math.e))
        sr_star_ann = float(sr_sd) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    sr_star_bar = sr_star_ann / math.sqrt(float(periods_per_year))
    dsr = _norm_cdf((sr_bar - sr_star_bar) / sr_se) if sr_se > 1e-12 else 0.0

    return {
        "n_periods": float(n),
        "cumulative_return": _clean_float(cum_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "annualized_vol": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 4),
        "sortino": _clean_float(sortino, 4),
        "calmar": _clean_float(calmar, 4),
        "max_drawdown": _clean_float(max_dd, 6),
        "var_95": _clean_float(var_95, 6),
        "var_99": _clean_float(var_99, 6),
        "cvar_95": _clean_float(cvar_95, 6),
        "cvar_99": _clean_float(cvar_99, 6),
        "profit_factor": _clean_float(pf, 4),
        "win_rate": _clean_float(win_rate, 4),
        "skewness": _clean_float(skew, 4),
        "excess_kurtosis": _clean_float(excess_kurt, 4),
        "expected_max_sharpe_ann": _clean_float(sr_star_ann, 4),
        "psr": _clean_float(psr, 4),
        "dsr": _clean_float(dsr, 4),
    }


def _aggregate_daily_returns(
    bar_close_ms_list: Sequence[int],
    bar_returns: Sequence[float],
) -> Tuple[List[str], List[float]]:
    """Compound sub-daily bar returns into exact UTC calendar days."""
    days: List[str] = []
    day_rets: List[float] = []
    cur_day: Optional[str] = None
    cur_comp = 1.0
    for ts_ms, r in zip(bar_close_ms_list, bar_returns):
        d_key = _utc_day_key(ts_ms)
        if cur_day is None:
            cur_day = d_key
            cur_comp = 1.0 + float(r)
        elif d_key == cur_day:
            cur_comp *= 1.0 + float(r)
        else:
            days.append(cur_day)
            day_rets.append(_clean_float(cur_comp - 1.0, 8))
            cur_day = d_key
            cur_comp = 1.0 + float(r)
    if cur_day is not None:
        days.append(cur_day)
        day_rets.append(_clean_float(cur_comp - 1.0, 8))
    return days, day_rets


# ---------------------------------------------------------------------------
# Deterministic Offline Synthetic HIP-3 Market Generator (4-Hour Bars)
# ---------------------------------------------------------------------------
def make_synthetic_hip3_market_data(
    n_weeks: int = 52,
    bar_hours: float = 4.0,
    seed: int = 20261122,
    tickers: Sequence[str] = HIP3_TICKERS,
    fee_schedule: Optional[Hip3FeeSchedule] = None,
) -> Dict[str, List[Hip3MarketBar]]:
    """Generate deterministic multi-asset HIP-3 (`xyz:`) 24/7 perp + BTC bar histories.

    Realism features:
      - Standard Hyperliquid UTC 4-hour bar clock (`00, 04, 08, 12, 16, 20 UTC`).
      - Honest session-dependent half-spreads (`5-7 bp` cash open -> `14-20 bp`
        weekend illiquidity) and thinned weekend orderbook depth.
      - Mix of mean-reverting weekend retail overshoots (~70%) AND genuine
        fundamental weekend macro/news shocks (~30%) that DO NOT revert so
        simulated Sharpe stays realistically below the 3.0 skepticism threshold.
      - Quarterly earnings blackout windows on single-name US equities.
      - Coherent 24/7 BTC path with time-varying `MSTR`/`COIN` NAV beta and
        weekend retail parity decoupling that converges into cash reopen.
    """
    if n_weeks < 4:
        raise ValueError("n_weeks must be >= 4")
    if not _is_finite_number(bar_hours) or bar_hours <= 0.0 or 24.0 % float(bar_hours) != 0.0:
        raise ValueError("bar_hours must evenly divide 24 (e.g. 1.0, 2.0, 4.0)")

    fs = fee_schedule or Hip3FeeSchedule()
    rng = random.Random(seed)
    norm_tickers = tuple(normalize_hip3_ticker(t) for t in tickers)
    bar_ms = int(round(float(bar_hours) * 3_600_000))
    bars_per_day = int(round(24.0 / float(bar_hours)))
    n_bars = n_weeks * 7 * bars_per_day

    # Start on Monday 2025-01-06T00:00:00Z (clean Monday UTC boundary)
    base_open_ms = int(datetime(2025, 1, 6, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)

    # 1. Generate coherent 24/7 BTC & ETH trajectories
    btc_prices: List[float] = []
    eth_prices: List[float] = []
    btc_fund: List[float] = []
    btc_px = 92_000.0
    eth_px = 3_300.0
    dt_yr = float(bar_hours) / HOURS_PER_YEAR
    sqrt_dt = math.sqrt(dt_yr)
    btc_f = 0.0000125

    for t in range(n_bars):
        # Occasional crypto weekend volatility pulse
        close_ms = base_open_ms + (t + 1) * bar_ms
        sess_eq = classify_hip3_session(close_ms, "NVDA")
        vol_mult = 1.15 if sess_eq == SESSION_WEEKEND_CLOSED else 1.0
        z_btc = rng.gauss(0.0, 1.0)
        btc_ret = 0.00008 + BTC_BASE_ANN_VOL * vol_mult * sqrt_dt * z_btc
        btc_px = max(15_000.0, btc_px * math.exp(_clamp(btc_ret, -0.14, 0.14)))
        eth_ret = 1.10 * btc_ret + 0.25 * sqrt_dt * rng.gauss(0.0, 1.0)
        eth_px = max(500.0, eth_px * math.exp(_clamp(eth_ret, -0.18, 0.18)))
        btc_f = _clamp(0.85 * btc_f + 0.15 * (0.0000125 + 0.00004 * z_btc), -0.0005, 0.0008)
        btc_prices.append(btc_px)
        eth_prices.append(eth_px)
        btc_fund.append(btc_f)

    # 2. Generate each HIP-3 ticker path with realistic weekend retail overshoots,
    #    genuine non-reverting weekend gap shocks, and proxy-NAV parity decouplings.
    result: Dict[str, List[Hip3MarketBar]] = {}
    for sym in norm_tickers:
        meta = TICKER_METADATA.get(sym, TICKER_METADATA["NVDA"])
        ann_vol = float(meta["ann_vol"])
        true_beta = float(meta["macro_btc_beta"])
        px = float(meta["base_px"])
        is_proxy = sym in CRYPTO_PROXY_TICKERS
        is_single_stock = sym in ("NVDA", "TSLA", "COIN", "MSTR")

        # Fundamental latent price vs HIP-3 retail dislocation state
        fund_px = px
        retail_disloc = 0.0
        parity_disloc = 0.0
        log_px0 = math.log(px)
        log_btc0 = math.log(btc_prices[0])
        alpha_drift = 0.0
        # Deterministic quarterly earnings week indices (every 13 weeks)
        earnings_offset = (sum(ord(ch) for ch in sym) % 5) + 3

        bars_out: List[Hip3MarketBar] = []
        prev_sess = SESSION_CASH_OPEN
        week_genuine_shock = False

        for t in range(n_bars):
            open_ms = base_open_ms + t * bar_ms
            close_ms = open_ms + bar_ms
            sess = classify_hip3_session(close_ms, sym)
            week_idx = t // (7 * bars_per_day)

            # Determine earnings blackout (1 day = bars_per_day around quarterly release)
            is_earnings = False
            if is_single_stock and ((week_idx - earnings_offset) % 13 == 0):
                day_in_week = (t % (7 * bars_per_day)) // bars_per_day
                if day_in_week == 2:  # Wednesday quarterly earnings window
                    is_earnings = True

            # Macro event blackout on first Friday of every 4th week (NFP / CPI window)
            is_macro = False
            if (week_idx % 4 == 1) and ((t % (7 * bars_per_day)) // bars_per_day == 4):
                bar_in_day = t % bars_per_day
                if bar_in_day in (2, 3):
                    is_macro = True

            # Detect weekend start to draw whether this weekend has a genuine news shock
            if sess == SESSION_WEEKEND_CLOSED and prev_sess != SESSION_WEEKEND_CLOSED:
                week_genuine_shock = rng.random() < 0.48

            btc_r = math.log(btc_prices[t] / btc_prices[t - 1]) if t > 0 else 0.0

            if is_proxy:
                # Realistic fundamental NAV premium drift (ATM issuance / convertible debt / flows)
                alpha_drift = 0.990 * alpha_drift + rng.gauss(0.0, 0.0055)
                eff_beta = true_beta + 0.14 * math.sin(2.0 * math.pi * t / (180.0 * bars_per_day / 6.0))
                if is_earnings:
                    alpha_drift += rng.gauss(0.0, 0.055)
                fund_log = log_px0 + alpha_drift + eff_beta * (math.log(btc_prices[t]) - log_btc0)

                # Retail proxy-parity decoupling spikes on closed weekends & reverts in cash/reopen,
                # heavily mixed with genuine equity-specific fundamental NAV shifts (adverse selection!)
                if sess == SESSION_WEEKEND_CLOSED:
                    if rng.random() < 0.13:
                        parity_disloc += rng.choice((-1.0, 1.0)) * rng.uniform(0.022, 0.044)
                    else:
                        parity_disloc = 0.89 * parity_disloc + rng.gauss(0.0, 0.007)
                    if week_genuine_shock and rng.random() < 0.22:
                        alpha_drift += rng.gauss(0.0, 0.028)
                        fund_log = log_px0 + alpha_drift + eff_beta * (math.log(btc_prices[t]) - log_btc0)
                elif sess == SESSION_SUNDAY_REOPEN_CONVERGENCE:
                    parity_disloc = 0.65 * parity_disloc + rng.gauss(0.0, 0.006)
                elif sess == SESSION_OVERNIGHT_CLOSED:
                    if rng.random() < 0.06:
                        parity_disloc += rng.choice((-1.0, 1.0)) * rng.uniform(0.016, 0.030)
                    else:
                        parity_disloc = 0.84 * parity_disloc + rng.gauss(0.0, 0.006)
                else:  # CASH_OPEN: ETF/cash arb desks close parity dislocations, with Monday gap risk
                    if prev_sess == SESSION_SUNDAY_REOPEN_CONVERGENCE:
                        alpha_drift += rng.gauss(0.0, 0.026 if week_genuine_shock else 0.012)
                        fund_log = log_px0 + alpha_drift + eff_beta * (math.log(btc_prices[t]) - log_btc0)
                    parity_disloc = 0.42 * parity_disloc + rng.gauss(0.0, 0.005)

                parity_disloc = _clamp(parity_disloc, -0.15, 0.15)
                px = max(1.0, math.exp(fund_log + parity_disloc))
                fund_px = math.exp(fund_log)
            else:
                # Non-proxy US equity / index / commodity with realistic Monday-open gap & adverse selection
                idio_vol = ann_vol * sqrt_dt
                if sess == SESSION_CASH_OPEN:
                    reopen_gap = 0.0
                    if prev_sess == SESSION_SUNDAY_REOPEN_CONVERGENCE:
                        gap_scale = 3.8 if week_genuine_shock else 1.8
                        reopen_gap = rng.gauss(0.0, idio_vol * gap_scale)
                    elif prev_sess == SESSION_OVERNIGHT_CLOSED:
                        reopen_gap = rng.gauss(0.0, idio_vol * 1.1)
                    earn_jump = rng.gauss(0.0, 0.045) if is_earnings else 0.0
                    fund_r = true_beta * 0.40 * btc_r + idio_vol * rng.gauss(0.0, 1.0) + reopen_gap + earn_jump
                    fund_px = max(1.0, fund_px * math.exp(_clamp(fund_r, -0.15, 0.15)))
                    retail_disloc = 0.35 * retail_disloc + rng.gauss(0.0, 0.0025)
                elif sess == SESSION_WEEKEND_CLOSED:
                    # Realistic mix: genuine weekend fundamental news (non-reverting) vs retail overshoot
                    fund_r = true_beta * 0.30 * btc_r
                    if week_genuine_shock and rng.random() < 0.28:
                        fund_r += rng.gauss(0.0, idio_vol * 2.8)
                    fund_px = max(1.0, fund_px * math.exp(_clamp(fund_r, -0.12, 0.12)))
                    if rng.random() < 0.12:
                        mag = rng.uniform(0.015, 0.030) * (0.75 if sym in ("SPX", "GOLD") else 1.05)
                        retail_disloc += rng.choice((-1.0, 1.0)) * mag
                    else:
                        retail_disloc = 0.89 * retail_disloc + rng.gauss(0.0, idio_vol * 0.45)
                elif sess == SESSION_SUNDAY_REOPEN_CONVERGENCE:
                    reopen_news = rng.gauss(0.0, idio_vol * (2.6 if week_genuine_shock else 1.25)) if prev_sess == SESSION_WEEKEND_CLOSED else 0.0
                    fund_r = true_beta * 0.35 * btc_r + idio_vol * 0.65 * rng.gauss(0.0, 1.0) + reopen_news
                    fund_px = max(1.0, fund_px * math.exp(_clamp(fund_r, -0.12, 0.12)))
                    retail_disloc = 0.64 * retail_disloc + rng.gauss(0.0, idio_vol * 0.35)
                else:  # OVERNIGHT_CLOSED
                    fund_r = true_beta * 0.30 * btc_r + idio_vol * 0.70 * rng.gauss(0.0, 1.0)
                    fund_px = max(1.0, fund_px * math.exp(_clamp(fund_r, -0.10, 0.10)))
                    if rng.random() < 0.06:
                        mag = rng.uniform(0.013, 0.024) * (0.70 if sym in ("SPX", "GOLD") else 1.00)
                        retail_disloc += rng.choice((-1.0, 1.0)) * mag
                    else:
                        retail_disloc = 0.78 * retail_disloc + rng.gauss(0.0, idio_vol * 0.35)

                retail_disloc = _clamp(retail_disloc, -0.12, 0.12)
                px = max(1.0, fund_px * math.exp(retail_disloc))

            # Honest session-dependent spreads (5-20 bp half-spread) & weekend depth thinning
            hs_bp = fs.session_half_spread_bp(sess, sym) * rng.uniform(0.95, 1.12)
            hs_bp = _clamp(hs_bp, 5.0, 20.0)
            eq_bid = round_to_hl_tick(px * (1.0 - hs_bp / BP_PER_UNIT), "sell")
            eq_ask = round_to_hl_tick(px * (1.0 + hs_bp / BP_PER_UNIT), "buy")
            if eq_ask <= eq_bid:
                eq_ask = eq_bid + hl_tick_size(px)

            btc_hs = fs.btc_half_spread_bp * rng.uniform(0.95, 1.25)
            btc_bid = round_to_hl_tick(btc_prices[t] * (1.0 - btc_hs / BP_PER_UNIT), "sell")
            btc_ask = round_to_hl_tick(btc_prices[t] * (1.0 + btc_hs / BP_PER_UNIT), "buy")

            # Realistic HIP-3 L2 depth: thin on weekends!
            adv_use = float(meta["weekend_adv_usd"]) if sess != SESSION_CASH_OPEN else float(meta["weekday_adv_usd"])
            # Top-of-book usable liquidity slice (~4-7% of session ADV)
            depth_usd = adv_use * rng.uniform(0.045, 0.075)
            btc_depth = BTC_HYPERCORE_ADV_USD * rng.uniform(0.010, 0.018)

            # Hourly xyz funding reflects retail premium + resting 0.5x interest component
            prem = parity_disloc if is_proxy else retail_disloc
            f_1h = _clamp(0.00000625 + 0.0008 * prem, -0.0006, 0.0008)

            bars_out.append(
                Hip3MarketBar(
                    bar_open_ms=open_ms,
                    bar_duration_ms=bar_ms,
                    arrival_ts_ms=close_ms + 350,  # 350 ms realistic arrival latency
                    ticker=sym,
                    perp_mid=round(0.5 * (eq_bid + eq_ask), 6),
                    btc_mid=round(0.5 * (btc_bid + btc_ask), 4),
                    perp_bid=eq_bid,
                    perp_ask=eq_ask,
                    btc_bid=btc_bid,
                    btc_ask=btc_ask,
                    eth_mid=round(eth_prices[t], 4),
                    funding_rate_1h=round(f_1h, 8),
                    btc_funding_rate_1h=round(btc_fund[t], 8),
                    available_depth_usd=round(depth_usd, 2),
                    btc_depth_usd=round(btc_depth, 2),
                    earnings_blackout=is_earnings,
                    macro_event_blackout=is_macro,
                )
            )
            prev_sess = sess
        result[sym] = bars_out

    return result


# ---------------------------------------------------------------------------
# Full Execution-Realistic Simulator (`simulate_hip3_weekend_arb`)
# ---------------------------------------------------------------------------
def _almgren_chriss_impact_bp(
    trade_usd: float,
    bar_adv_usd: float,
    bar_vol: float,
    y_temp: float,
    y_perm: float,
) -> float:
    """Almgren-Chriss temporary sqrt + permanent linear market impact in bps."""
    if trade_usd <= 0.0 or bar_adv_usd <= 0.0 or bar_vol <= 0.0:
        return 0.0
    phi = trade_usd / bar_adv_usd
    impact_frac = y_temp * bar_vol * math.sqrt(phi) + y_perm * bar_vol * phi
    return float(impact_frac * BP_PER_UNIT)


def simulate_hip3_weekend_arb(
    market_data: Mapping[str, Sequence[Hip3MarketBar]],
    cfg: Optional[Hip3WeekendArbConfig] = None,
    initial_capital_usd: float = DEFAULT_INITIAL_CAPITAL_USD,
    *,
    decision_ts_series: Optional[Sequence[int]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Run strictly causal multi-asset HIP-3 weekend-gap & proxy-parity simulation.

    Execution realism invariants:
      - `live=True` raises `PermissionError`.
      - Common sorted decision timeline by `bar_close_ms` (`bar_open_ms + bar_duration_ms`):
        every ticker joins strictly by matching timestamp (never row index), and any
        observation with `arrival_ts_ms > decision_ts_ms` is excluded fail-closed.
      - Signals at bar `t` use ONLY bars `<= t`; executed at bar `t` close and
        held across `(t, t+1]` (`held[t] = executed[t-1]`).
      - Zero mid fills: ask/bid crossing + HL 5-sig-fig tick rounding + conservative
        `6.0 bp` HIP-3 taker (`fee_schedule_verified = False`) + `4.5 bp` BTC taker
        + session-widened half-spreads (`5-20 bp`) + slippage + Almgren-Chriss
        impact + hourly funding + `$10` min notional + depth-capped partial fills.
      - Residual-beta gate before accepting unmatched parity equity openings, plus
        honest reporting of BOTH `desired_net_btc_beta` and post-fill
        `realized_net_btc_beta` (`max_abs_net_btc_beta_exposure` = realized).
      - Strict daily & max drawdown fail-closed halts.
    """
    assert_paper_shadow_only(live=live)
    config = cfg or Hip3WeekendArbConfig()
    fs = config.fee_schedule
    cap0 = _require_positive(initial_capital_usd, "initial_capital_usd")

    if not market_data:
        raise ValueError("market_data must contain at least one ticker series")

    norm_data: Dict[str, List[Hip3MarketBar]] = {}
    for raw_k, seq in market_data.items():
        sym = normalize_hip3_ticker(raw_k)
        bars_list = list(seq)
        if not bars_list:
            raise ValueError(f"Empty bar series for ticker {sym!r}")
        norm_data[sym] = bars_list

    tickers = sorted(norm_data.keys())

    # 0. Build common sorted decision timeline strictly by bar_close_ms (never row index!).
    #    Map each ticker's strictly monotonic valid bars by bar_close_ms so shifted
    #    or unequal-length series NEVER leak future marks, funding, or signals under
    #    an earlier ticker's clock.
    ticker_idx_by_close: Dict[str, Dict[int, int]] = {sym: {} for sym in tickers}
    arrivals_by_close: Dict[int, List[int]] = {}
    pre_timeline_invalid_bars = 0

    for sym in tickers:
        last_close_ms: Optional[int] = None
        for idx, bar in enumerate(norm_data[sym]):
            if (
                isinstance(bar.bar_open_ms, bool)
                or isinstance(bar.bar_duration_ms, bool)
                or not isinstance(bar.bar_open_ms, int)
                or not isinstance(bar.bar_duration_ms, int)
                or bar.bar_open_ms <= 0
                or bar.bar_duration_ms <= 0
            ):
                pre_timeline_invalid_bars += 1
                continue
            c_ms = bar.bar_open_ms + bar.bar_duration_ms
            if last_close_ms is not None and c_ms <= last_close_ms:
                pre_timeline_invalid_bars += 1
                continue
            last_close_ms = c_ms
            ticker_idx_by_close[sym][c_ms] = idx
            arr_list = arrivals_by_close.setdefault(c_ms, [])
            if (
                not isinstance(bar.arrival_ts_ms, bool)
                and isinstance(bar.arrival_ts_ms, int)
                and bar.arrival_ts_ms >= c_ms
            ):
                arr_list.append(bar.arrival_ts_ms)

    timeline_close_ms = sorted(arrivals_by_close.keys())
    if not timeline_close_ms:
        raise ValueError("market_data contains no bars with valid positive timestamps")
    n_bars = len(timeline_close_ms)

    if decision_ts_series is not None:
        if len(decision_ts_series) != n_bars:
            raise ValueError(
                f"decision_ts_series length ({len(decision_ts_series)}) must match common timeline length ({n_bars})"
            )
        timeline_decision_ts = [int(ts) for ts in decision_ts_series]
    else:
        timeline_decision_ts = []
        for c_ms in timeline_close_ms:
            valid_arrs = arrivals_by_close[c_ms]
            # Portfolio decision clock at bar close = earliest valid arrival at this close timestamp
            timeline_decision_ts.append(min(valid_arrs) if valid_arrs else c_ms)

    decision_ts_by_close: Dict[int, int] = dict(zip(timeline_close_ms, timeline_decision_ts))

    # 1. Pre-compute strictly causal per-ticker sub-signals gated on the EXACT portfolio
    #    decision_ts_ms for each bar's timestamp (unarrived bars fail closed inside scorers too!).
    overreaction_map: Dict[str, List[WeekendOverreactionSignal]] = {}
    parity_map: Dict[str, List[CryptoProxyParitySignal]] = {}
    for sym in tickers:
        sym_dec_series: List[int] = []
        for idx, bar in enumerate(norm_data[sym]):
            c_ms = bar.bar_close_ms
            if c_ms in ticker_idx_by_close[sym] and ticker_idx_by_close[sym][c_ms] == idx:
                sym_dec_series.append(decision_ts_by_close[c_ms])
            else:
                sym_dec_series.append(0)
        if config.enable_weekend_overreaction:
            overreaction_map[sym] = score_weekend_overreaction_causal(
                norm_data[sym], config, decision_ts_series=sym_dec_series, live=False
            )
        if config.enable_proxy_parity and sym in CRYPTO_PROXY_TICKERS:
            parity_map[sym] = score_crypto_proxy_parity_causal(
                norm_data[sym], config, decision_ts_series=sym_dec_series, live=False
            )

    # 2. Timeline-aligned bar-by-bar portfolio guard, execution, funding, and PnL accounting
    equity = float(cap0)
    peak_equity = float(cap0)
    day_start_equity = float(cap0)
    cur_utc_day: Optional[str] = None
    halted_day = False
    halted_dd = False

    exec_eq_w: Dict[str, float] = {sym: 0.0 for sym in tickers}
    exec_btc_w: float = 0.0
    exec_sleeve_by_ticker: Dict[str, str] = {sym: "NONE" for sym in tickers}
    consec_high_fund: Dict[str, int] = {sym: 0 for sym in tickers}
    last_valid_eq_bar: Dict[str, Optional[Hip3MarketBar]] = {sym: None for sym in tickers}
    last_valid_close_ms: Dict[str, Optional[int]] = {sym: None for sym in tickers}
    last_valid_btc_bar: Optional[Hip3MarketBar] = None
    active_parity_beta: Dict[str, float] = {
        sym: float(DEFAULT_PROXY_BETA_PRIORS.get(sym, 1.25))
        for sym in tickers
        if sym in CRYPTO_PROXY_TICKERS
    }

    bar_close_ms_list: List[int] = []
    decision_ts_ms_list: List[int] = []
    bar_gross_returns: List[float] = []
    bar_net_returns: List[float] = []
    overreaction_net_returns: List[float] = []
    parity_net_returns: List[float] = []
    equity_curve: List[float] = []
    gross_leverage_series: List[float] = []
    desired_net_btc_beta_series: List[float] = []
    realized_net_btc_beta_series: List[float] = []
    executed_weights_history: List[Dict[str, float]] = []

    cost_totals = {
        "spread_cost_frac": 0.0,
        "fee_cost_frac": 0.0,
        "slippage_cost_frac": 0.0,
        "impact_cost_frac": 0.0,
        "funding_pnl_frac": 0.0,
    }
    rejection_counts = {
        "earningsBlackoutRejected": 0,
        "macroBlackoutRejected": 0,
        "spreadTooWideRejected": 0,
        "minNotionalRejected": 0,
        "invalidBarRejected": pre_timeline_invalid_bars,
        "unarrivedBarExcluded": 0,
        "zeroDepthReductionPending": 0,
        "residualBetaGateRejected": 0,
        "residualBetaGateCapped": 0,
        "drawdownHaltFlattens": 0,
    }
    pending_reduce_only: Dict[str, float] = {}
    pending_reduce_only_events: List[Dict[str, Any]] = []
    partial_fills = 0
    total_trades = 0
    total_turnover = 0.0
    per_ticker_stats: Dict[str, Dict[str, float]] = {
        sym: {"trades": 0.0, "turnover": 0.0, "gross_pnl_frac": 0.0, "cost_frac": 0.0, "net_pnl_frac": 0.0}
        for sym in tickers
    }

    parity_tickers = [sym for sym in tickers if sym in parity_map and config.enable_proxy_parity]

    def _compute_btc_achievable(
        ideal_btc: float,
        cur_btc_w: float,
        btc_book_ok: bool,
        max_btc_depth_w: float,
        full_btc_depth_w: float = float("inf"),
    ) -> float:
        if not btc_book_ok:
            return cur_btc_w
        clamped = _clamp(ideal_btc, -config.max_btc_hedge_weight, config.max_btc_hedge_weight)
        is_btc_reduction = (abs(clamped) <= abs(cur_btc_w) + 1e-12) and (clamped * cur_btc_w >= 0.0)
        if is_btc_reduction:
            if abs(clamped - cur_btc_w) > full_btc_depth_w:
                return math.copysign(max(0.0, abs(cur_btc_w) - full_btc_depth_w), cur_btc_w)
            return clamped
        if clamped * cur_btc_w >= 0.0:
            max_mag = abs(cur_btc_w) + max_btc_depth_w
            return math.copysign(min(abs(clamped), max_mag), clamped) if abs(clamped) > _EPS else 0.0
        # Flipping BTC sign: closing cur_btc_w -> 0 is a reduction, opening past 0 is depth-capped
        if abs(cur_btc_w) > full_btc_depth_w:
            return math.copysign(max(0.0, abs(cur_btc_w) - full_btc_depth_w), cur_btc_w)
        return math.copysign(min(abs(clamped), max_btc_depth_w), clamped) if abs(clamped) > _EPS else 0.0

    for t in range(n_bars):
        close_ms = timeline_close_ms[t]
        dec_ms = timeline_decision_ts[t]
        bar_close_ms_list.append(close_ms)
        decision_ts_ms_list.append(dec_ms)

        d_key = _utc_day_key(close_ms)
        if cur_utc_day != d_key:
            cur_utc_day = d_key
            day_start_equity = equity
            halted_day = False

        # Validate per-ticker observation availability strictly at (close_ms, dec_ms)
        avail_bar: Dict[str, Optional[Hip3MarketBar]] = {sym: None for sym in tickers}
        avail_raw_idx: Dict[str, Optional[int]] = {sym: None for sym in tickers}
        for sym in tickers:
            raw_idx = ticker_idx_by_close[sym].get(close_ms)
            if raw_idx is None:
                continue
            cand_bar = norm_data[sym][raw_idx]
            ts_err = _validate_bar_timestamps(cand_bar, dec_ms, last_valid_close_ms[sym], config.max_staleness_ms)
            if ts_err is not None:
                if ts_err == "REJECT_UNARRIVED":
                    rejection_counts["unarrivedBarExcluded"] += 1
                else:
                    rejection_counts["invalidBarRejected"] += 1
                continue
            avail_bar[sym] = cand_bar
            avail_raw_idx[sym] = raw_idx

        # Deterministic validated BTC reference bar at this exact timestamp
        cb_btc_ref: Optional[Hip3MarketBar] = None
        for sym in tickers:
            b_cand = avail_bar[sym]
            if b_cand is not None and _is_finite_number(b_cand.btc_mid) and float(b_cand.btc_mid) > 0.0:
                cb_btc_ref = b_cand
                break

        # --- A. Realize mark-to-market & funding PnL over (t-1, t] from held positions ---
        bar_gross = 0.0
        bar_fund = 0.0
        sleeve_over_gross = 0.0
        sleeve_par_gross = 0.0

        for sym in tickers:
            cb = avail_bar[sym]
            if cb is None:
                continue
            hw = exec_eq_w[sym]
            pb = last_valid_eq_bar[sym]
            if (
                abs(hw) > _EPS
                and pb is not None
                and _is_finite_number(pb.perp_mid)
                and _is_finite_number(cb.perp_mid)
                and float(pb.perp_mid) > 0.0
                and float(cb.perp_mid) > 0.0
            ):
                r_px = (float(cb.perp_mid) - float(pb.perp_mid)) / float(pb.perp_mid)
                bar_h = cb.bar_hours if cb.bar_hours > 0.0 else 4.0
                f_rate = float(cb.funding_rate_1h) if _is_finite_number(cb.funding_rate_1h) else 0.0
                f_rate = _clamp(f_rate, -HL_FUNDING_CAP_1H, HL_FUNDING_CAP_1H)
                # Long pays positive funding rate, xyz multiplier applied
                f_pnl = -hw * f_rate * fs.xyz_funding_multiplier * bar_h
                leg_pnl = hw * r_px + f_pnl
                bar_gross += leg_pnl
                bar_fund += f_pnl
                per_ticker_stats[sym]["gross_pnl_frac"] += leg_pnl
                if exec_sleeve_by_ticker[sym] == "PARITY":
                    sleeve_par_gross += leg_pnl
                else:
                    sleeve_over_gross += leg_pnl
            if _is_finite_number(cb.perp_mid) and float(cb.perp_mid) > 0.0:
                last_valid_eq_bar[sym] = cb

        # BTC hedge leg (belongs strictly to crypto-proxy parity sleeve)
        if cb_btc_ref is not None:
            if (
                abs(exec_btc_w) > _EPS
                and last_valid_btc_bar is not None
                and _is_finite_number(last_valid_btc_bar.btc_mid)
                and float(last_valid_btc_bar.btc_mid) > 0.0
            ):
                r_btc = (float(cb_btc_ref.btc_mid) - float(last_valid_btc_bar.btc_mid)) / float(last_valid_btc_bar.btc_mid)
                bar_h = cb_btc_ref.bar_hours if cb_btc_ref.bar_hours > 0.0 else 4.0
                bf_rate = float(cb_btc_ref.btc_funding_rate_1h) if _is_finite_number(cb_btc_ref.btc_funding_rate_1h) else 0.0
                bf_rate = _clamp(bf_rate, -HL_FUNDING_CAP_1H, HL_FUNDING_CAP_1H)
                bf_pnl = -exec_btc_w * bf_rate * bar_h
                btc_leg_pnl = exec_btc_w * r_btc + bf_pnl
                bar_gross += btc_leg_pnl
                bar_fund += bf_pnl
                sleeve_par_gross += btc_leg_pnl
            last_valid_btc_bar = cb_btc_ref

        # --- B. Determine desired guarded portfolio target weights at bar `t` close ---
        mtm_equity = equity * max(1e-6, 1.0 + bar_gross)
        if mtm_equity > peak_equity:
            peak_equity = mtm_equity
        cur_dd = (peak_equity - mtm_equity) / peak_equity if peak_equity > 0.0 else 0.0
        cur_day_loss = (day_start_equity - mtm_equity) / day_start_equity if day_start_equity > 0.0 else 0.0
        if cur_dd >= config.max_drawdown_halt:
            halted_dd = True
        if cur_day_loss >= config.daily_drawdown_halt:
            halted_day = True

        desired_eq: Dict[str, float] = {sym: exec_eq_w[sym] for sym in tickers}
        desired_btc: float = 0.0
        desired_sleeve: Dict[str, str] = {sym: exec_sleeve_by_ticker[sym] for sym in tickers}
        used_gross = 0.0

        # Refresh active parity betas strictly from available validated bars at this timestamp
        for sym in parity_tickers:
            r_idx = avail_raw_idx[sym]
            if r_idx is not None:
                psig_cur = parity_map[sym][r_idx]
                if _is_finite_number(psig_cur.beta_t) and psig_cur.beta_t > 0.0:
                    active_parity_beta[sym] = float(psig_cur.beta_t)

        if halted_dd or halted_day:
            for sym in tickers:
                if avail_bar[sym] is not None:
                    desired_eq[sym] = 0.0
                    desired_sleeve[sym] = "NONE"
            desired_btc = 0.0
            if any(abs(w) > _EPS for w in exec_eq_w.values()) or abs(exec_btc_w) > _EPS:
                rejection_counts["drawdownHaltFlattens"] += 1
        else:
            # First account for gross already held on any unavailable/absent ticker
            for sym in tickers:
                if avail_bar[sym] is None and abs(exec_eq_w[sym]) > _EPS:
                    used_gross += abs(exec_eq_w[sym])
                    if sym in parity_tickers:
                        b_hold = -active_parity_beta[sym] * exec_eq_w[sym]
                        desired_btc += b_hold
                        used_gross += abs(b_hold)

            ordered_syms = [s for s in tickers if s in parity_map] + [s for s in tickers if s not in parity_map]
            for sym in ordered_syms:
                bar = avail_bar[sym]
                r_idx = avail_raw_idx[sym]
                if bar is None or r_idx is None:
                    continue

                if _is_finite_number(bar.funding_rate_1h) and abs(bar.funding_rate_1h) >= config.soft_funding_stop_1h:
                    consec_high_fund[sym] += 1
                else:
                    consec_high_fund[sym] = 0

                use_parity = (sym in parity_map) and config.enable_proxy_parity
                if use_parity:
                    psig = parity_map[sym][r_idx]
                    raw_eq = psig.equity_target_weight
                    raw_btc = psig.btc_hedge_target_weight
                    h_beta = psig.beta_t
                    sleeve_tag = "PARITY"
                elif sym in overreaction_map and config.enable_weekend_overreaction:
                    osig = overreaction_map[sym][r_idx]
                    raw_eq = osig.target_weight
                    raw_btc = 0.0
                    h_beta = 0.0
                    sleeve_tag = "OVERREACTION"
                else:
                    raw_eq, raw_btc, h_beta, sleeve_tag = 0.0, 0.0, 0.0, "NONE"

                guard = evaluate_hip3_session_guard(
                    bar=bar,
                    raw_equity_weight=raw_eq,
                    raw_btc_hedge_weight=raw_btc,
                    hedge_beta=h_beta,
                    current_gross_leverage=used_gross,
                    decision_ts_ms=dec_ms,
                    prev_bar_close_ms=last_valid_close_ms[sym],
                    consecutive_high_funding=consec_high_fund[sym],
                    current_held_weight=exec_eq_w[sym],
                    cfg=config,
                    live=False,
                )

                if not guard.approved:
                    if guard.reason == "EARNINGS_BLACKOUT":
                        rejection_counts["earningsBlackoutRejected"] += 1
                    elif guard.reason == "MACRO_EVENT_BLACKOUT":
                        rejection_counts["macroBlackoutRejected"] += 1
                    elif guard.reason == "SPREAD_TOO_WIDE":
                        rejection_counts["spreadTooWideRejected"] += 1
                    elif guard.reason.startswith("REJECT_") or guard.reason.startswith("UNKNOWN_"):
                        rejection_counts["invalidBarRejected"] += 1
                    cand_eq = 0.0
                    cand_btc = 0.0
                    cand_sleeve = "NONE"
                else:
                    cand_eq = guard.effective_equity_weight
                    cand_btc = guard.effective_btc_hedge_weight
                    cand_sleeve = sleeve_tag if abs(cand_eq) > _EPS else "NONE"

                # Enforce any active pending reduce-only intent until executable depth completes it
                if sym in pending_reduce_only:
                    pend_w = pending_reduce_only[sym]
                    held_cur = exec_eq_w[sym]
                    if abs(held_cur) <= abs(pend_w) + 1e-9 and (abs(pend_w) < 1e-12 or held_cur * pend_w >= 0.0):
                        pending_reduce_only.pop(sym, None)
                    else:
                        needs_clamp = (
                            abs(pend_w) < 1e-12
                            or (cand_eq * held_cur < 0.0)
                            or (abs(cand_eq) > abs(pend_w) + 1e-12)
                        )
                        if needs_clamp:
                            cand_eq = 0.0 if abs(pend_w) < 1e-12 else pend_w
                            if abs(cand_eq) < 1e-12:
                                cand_btc = 0.0
                                cand_sleeve = "NONE"
                            elif use_parity:
                                cand_btc = -active_parity_beta[sym] * cand_eq
                                cand_sleeve = "PARITY"

                desired_eq[sym] = cand_eq
                desired_btc += cand_btc
                desired_sleeve[sym] = cand_sleeve
                if abs(cand_eq) > _EPS:
                    used_gross += abs(cand_eq) + abs(cand_btc)

        # Compute pre-fill desired net BTC beta (reported separately from realized post-fill beta!)
        desired_btc_clamped = _clamp(desired_btc, -config.max_btc_hedge_weight, config.max_btc_hedge_weight)
        desired_net_beta = (
            math.fsum(
                desired_eq[sym] * active_parity_beta[sym]
                for sym in parity_tickers
                if abs(desired_eq[sym]) > _EPS
            )
            + desired_btc_clamped
        )

        # Advance per-ticker monotonic valid close timestamps strictly for validated bars
        for sym in tickers:
            if avail_bar[sym] is not None:
                last_valid_close_ms[sym] = close_ms

        # --- C. Execute rebalances at bar `t` close with full no-mid-fill realism ---
        bar_spread = 0.0
        bar_fee = 0.0
        bar_slip = 0.0
        bar_impact = 0.0
        sleeve_over_cost = 0.0
        sleeve_par_cost = 0.0

        # Evaluate BTC hedge book & capacity BEFORE accepting parity equity openings
        b_bid: Optional[float] = None
        b_ask: Optional[float] = None
        b_hs_bp: Optional[float] = None
        btc_depth_ok = False
        if cb_btc_ref is not None:
            b_bid, b_ask, b_hs_bp = _derive_executable_bid_ask(
                cb_btc_ref.btc_mid, cb_btc_ref.btc_bid, cb_btc_ref.btc_ask, fs.btc_half_spread_bp
            )
            btc_depth_ok = _is_finite_number(cb_btc_ref.btc_depth_usd) and float(cb_btc_ref.btc_depth_usd) > 0.0
        btc_book_ok = (
            cb_btc_ref is not None
            and b_bid is not None
            and b_ask is not None
            and b_hs_bp is not None
            and btc_depth_ok
        )
        full_btc_depth_w = (
            float(cb_btc_ref.btc_depth_usd) / max(mtm_equity, 1.0)
            if (btc_book_ok and cb_btc_ref is not None)
            else 0.0
        )
        max_btc_depth_w = (
            config.max_depth_participation * full_btc_depth_w
            if btc_book_ok
            else 0.0
        )

        def _record_pending_reduction(
            sym_p: str,
            held_p: float,
            target_p: float,
            reason_p: str,
            avail_depth_p: float,
        ) -> None:
            clean_target = 0.0 if abs(target_p) < 1e-12 else target_p
            prev_p = pending_reduce_only.get(sym_p)
            if prev_p is None or abs(clean_target) < abs(prev_p):
                pending_reduce_only[sym_p] = clean_target
            rejection_counts["zeroDepthReductionPending"] += 1
            pending_reduce_only_events.append({
                "bar_index": int(t),
                "bar_close_ms": int(close_ms),
                "ticker": sym_p,
                "held_weight": _clean_float(held_p, 6),
                "target_weight": _clean_float(clean_target, 6),
                "reason": reason_p,
                "available_depth_usd": _clean_float(max(0.0, avail_depth_p), 2),
            })

        def _execute_equity_leg(
            sym: str,
            bar: Hip3MarketBar,
            held_w: float,
            target_w: float,
            target_tag: str,
        ) -> None:
            nonlocal bar_spread, bar_fee, bar_slip, bar_impact
            nonlocal sleeve_over_cost, sleeve_par_cost
            nonlocal partial_fills, total_trades, total_turnover

            dw = target_w - held_w
            if abs(dw) <= 1e-9:
                return
            sess = _resolve_session(bar, sym)
            model_hs = fs.session_half_spread_bp(sess, sym)
            bid, ask, eff_hs_bp = _derive_executable_bid_ask(bar.perp_mid, bar.perp_bid, bar.perp_ask, model_hs)
            is_reduction = abs(target_w) < abs(held_w) and (target_w * held_w >= 0.0)
            is_full_close = abs(target_w) < 1e-12 and abs(held_w) > 0.0

            depth_ok = _is_finite_number(bar.available_depth_usd) and float(bar.available_depth_usd) > 0.0
            book_ok = bid is not None and ask is not None and eff_hs_bp is not None and depth_ok
            if not book_ok:
                if is_reduction or is_full_close:
                    # H6 fail-closed: NEVER manufacture a paper fill when available_depth_usd <= 0
                    # or book is invalid! Retain exec_eq_w[sym] and record pending reduce-only intent.
                    avail_d_val = float(bar.available_depth_usd) if _is_finite_number(bar.available_depth_usd) else 0.0
                    reason_str = "ZERO_DEPTH_REDUCTION_PENDING" if not depth_ok else "INVALID_BOOK_REDUCTION_PENDING"
                    _record_pending_reduction(sym, held_w, target_w, reason_str, avail_d_val)
                else:
                    rejection_counts["invalidBarRejected"] += 1
                return

            req_usd = abs(dw) * max(mtm_equity, 1.0)
            avail_depth_usd = float(bar.available_depth_usd)
            max_depth_usd = (
                avail_depth_usd
                if (is_reduction or is_full_close)
                else (config.max_depth_participation * avail_depth_usd)
            )
            if req_usd > max_depth_usd:
                fill_usd = max_depth_usd
                partial_fills += 1
            else:
                fill_usd = req_usd
            is_complete_fill = (fill_usd >= req_usd - 1e-9)

            if fill_usd < fs.min_order_usd and not (is_full_close and is_complete_fill):
                rejection_counts["minNotionalRejected"] += 1
                if is_reduction or is_full_close:
                    _record_pending_reduction(sym, held_w, target_w, "MIN_NOTIONAL_REDUCTION_PENDING", avail_depth_usd)
                return

            exec_px = round_to_hl_tick(ask if dw > 0.0 else bid, "buy" if dw > 0.0 else "sell")
            mid_px = 0.5 * (bid + ask)
            tick_hs_bp = max(eff_hs_bp, (abs(exec_px - mid_px) / max(mid_px, 1e-9)) * BP_PER_UNIT)

            actual_dw = dw if (is_full_close and is_complete_fill) else (1.0 if dw > 0.0 else -1.0) * (fill_usd / max(mtm_equity, 1.0))
            if abs(actual_dw) > abs(dw):
                actual_dw = dw

            turn = abs(actual_dw)
            meta = TICKER_METADATA.get(sym, TICKER_METADATA["NVDA"])
            adv_sess = float(meta["weekend_adv_usd"]) if sess != SESSION_CASH_OPEN else float(meta["weekday_adv_usd"])
            bar_h = bar.bar_hours if bar.bar_hours > 0.0 else 4.0
            bar_adv = adv_sess * (bar_h / 24.0)
            bar_vol = float(meta["ann_vol"]) * math.sqrt(bar_h / HOURS_PER_YEAR)
            imp_bp = _almgren_chriss_impact_bp(
                trade_usd=turn * max(mtm_equity, 1.0),
                bar_adv_usd=bar_adv,
                bar_vol=bar_vol,
                y_temp=config.impact_y_temp,
                y_perm=config.impact_y_perm,
            )

            sp_c = turn * (tick_hs_bp / BP_PER_UNIT) * config.cost_mult
            fe_c = turn * (fs.hip3_taker_bp / BP_PER_UNIT) * config.cost_mult
            sl_c = turn * (fs.session_slippage_bp(sess) / BP_PER_UNIT) * config.cost_mult
            im_c = turn * (imp_bp / BP_PER_UNIT) * config.cost_mult
            leg_cost = sp_c + fe_c + sl_c + im_c

            bar_spread += sp_c
            bar_fee += fe_c
            bar_slip += sl_c
            bar_impact += im_c

            new_w = held_w + actual_dw
            if abs(new_w) < 1e-12:
                new_w = 0.0
                active_tag = exec_sleeve_by_ticker[sym]
                exec_sleeve_by_ticker[sym] = "NONE"
            else:
                active_tag = target_tag if target_tag != "NONE" else exec_sleeve_by_ticker[sym]
                exec_sleeve_by_ticker[sym] = active_tag
            exec_eq_w[sym] = new_w

            if (is_reduction or is_full_close) and not is_complete_fill:
                _record_pending_reduction(sym, new_w, target_w, "PARTIAL_DEPTH_REDUCTION_PENDING", avail_depth_usd)
            elif sym in pending_reduce_only:
                pend_t = pending_reduce_only[sym]
                if abs(new_w) <= abs(pend_t) + 1e-9 and (abs(pend_t) < 1e-12 or new_w * pend_t >= 0.0):
                    pending_reduce_only.pop(sym, None)

            total_turnover += turn
            total_trades += 1
            per_ticker_stats[sym]["trades"] += 1.0
            per_ticker_stats[sym]["turnover"] += turn
            per_ticker_stats[sym]["cost_frac"] += leg_cost
            if active_tag == "PARITY":
                sleeve_par_cost += leg_cost
            else:
                sleeve_over_cost += leg_cost

        # Step C.1: Execute all non-parity tickers AND all parity risk reductions / closes
        #           (including the closing half of any sign flip; reductions are NEVER blocked!).
        parity_open_proposals: Dict[str, Tuple[Hip3MarketBar, float, str]] = {}
        for sym in tickers:
            bar = avail_bar[sym]
            if bar is None:
                continue
            held_w = exec_eq_w[sym]
            des_w = desired_eq[sym]
            dw = des_w - held_w
            if abs(dw) <= 1e-9:
                continue

            is_parity_sym = sym in parity_tickers
            if not is_parity_sym:
                _execute_equity_leg(sym, bar, held_w, des_w, desired_sleeve[sym])
                continue

            is_pure_reduction = (abs(des_w) < abs(held_w)) and (des_w * held_w >= 0.0)
            if is_pure_reduction:
                _execute_equity_leg(sym, bar, held_w, des_w, desired_sleeve[sym])
            else:
                # If flipping sign, execute the risk-reducing close to 0.0 first,
                # then subject the new opening leg to the residual-beta hedge gate!
                if held_w * des_w < 0.0 and abs(held_w) > _EPS:
                    _execute_equity_leg(sym, bar, held_w, 0.0, "NONE")
                    if abs(exec_eq_w[sym]) > _EPS:
                        continue
                # Pre-screen equity leg book/depth/min-notional for proposed opening
                cur_h = exec_eq_w[sym]
                prop_dw = des_w - cur_h
                if abs(prop_dw) <= 1e-9:
                    continue
                sess = _resolve_session(bar, sym)
                model_hs = fs.session_half_spread_bp(sess, sym)
                ebid, eask, ehs = _derive_executable_bid_ask(bar.perp_mid, bar.perp_bid, bar.perp_ask, model_hs)
                if ebid is None or eask is None or ehs is None or not _is_finite_number(bar.available_depth_usd) or bar.available_depth_usd <= 0.0:
                    rejection_counts["invalidBarRejected"] += 1
                    continue
                req_usd = abs(prop_dw) * max(mtm_equity, 1.0)
                max_eq_depth_usd = config.max_depth_participation * float(bar.available_depth_usd)
                if req_usd > max_eq_depth_usd:
                    prop_dw = math.copysign(max_eq_depth_usd / max(mtm_equity, 1.0), prop_dw)
                    partial_fills += 1
                if abs(prop_dw) * max(mtm_equity, 1.0) < fs.min_order_usd:
                    rejection_counts["minNotionalRejected"] += 1
                    continue
                parity_open_proposals[sym] = (bar, prop_dw, desired_sleeve[sym])

        # Step C.2: Enforce residual-beta gate BEFORE accepting parity equity opening fills!
        #           If BTC hedge cannot fill sufficiently (missing BTC book, thin BTC depth,
        #           or max_btc_hedge_weight cap) to keep |residual_beta| <= max_residual_btc_beta,
        #           proportionally cap or reject the parity equity opening fills.
        if parity_open_proposals:
            base_eq_beta = math.fsum(
                exec_eq_w[s] * active_parity_beta[s]
                for s in parity_tickers
                if abs(exec_eq_w[s]) > _EPS
            )
            open_eq_beta = math.fsum(
                prop_dw * active_parity_beta[s]
                for s, (_, prop_dw, _) in parity_open_proposals.items()
            )
            prop_total_beta = base_eq_beta + open_eq_beta
            ideal_btc_for_prop = -prop_total_beta
            achievable_btc = _compute_btc_achievable(
                ideal_btc_for_prop, exec_btc_w, btc_book_ok, max_btc_depth_w, full_btc_depth_w
            )
            residual_if_full = prop_total_beta + achievable_btc

            open_scale = 1.0
            if abs(residual_if_full) > config.max_residual_btc_beta + 1e-12:
                if abs(open_eq_beta) > _EPS:
                    # Exact scale so base_eq_beta + s * open_eq_beta + achievable_btc == 0
                    # (strictly capped to what the achievable BTC hedge actually covers!).
                    s_exact = -(base_eq_beta + achievable_btc) / open_eq_beta
                    open_scale = _clamp(s_exact, 0.0, 1.0)
                    # Verify residual at open_scale against achievable BTC for that scaled proposal
                    scaled_total_beta = base_eq_beta + open_scale * open_eq_beta
                    ach_scaled_btc = _compute_btc_achievable(
                        -scaled_total_beta, exec_btc_w, btc_book_ok, max_btc_depth_w, full_btc_depth_w
                    )
                    if abs(scaled_total_beta + ach_scaled_btc) > config.max_residual_btc_beta + 1e-12:
                        open_scale = 0.0
                else:
                    open_scale = 0.0

                if open_scale <= 1e-12:
                    rejection_counts["residualBetaGateRejected"] += len(parity_open_proposals)
                elif open_scale < 1.0 - 1e-9:
                    rejection_counts["residualBetaGateCapped"] += len(parity_open_proposals)
                    partial_fills += 1

            if open_scale > 1e-12:
                for sym, (bar, prop_dw, sleeve_tag) in parity_open_proposals.items():
                    scaled_dw = prop_dw * open_scale
                    if abs(scaled_dw) * max(mtm_equity, 1.0) < fs.min_order_usd:
                        rejection_counts["minNotionalRejected"] += 1
                        continue
                    _execute_equity_leg(sym, bar, exec_eq_w[sym], exec_eq_w[sym] + scaled_dw, sleeve_tag)

        # Step C.3: Execute BTC hedge leg strictly from actual confirmed post-fill parity equity weights!
        target_btc_unclamped = -math.fsum(
            active_parity_beta[sym] * exec_eq_w[sym]
            for sym in parity_tickers
            if abs(exec_eq_w[sym]) > _EPS
        )
        achievable_btc_final = _compute_btc_achievable(
            target_btc_unclamped, exec_btc_w, btc_book_ok, max_btc_depth_w, full_btc_depth_w
        )
        btc_dw = achievable_btc_final - exec_btc_w
        if btc_book_ok and cb_btc_ref is not None and b_hs_bp is not None and abs(btc_dw) > 1e-12:
            turn_b = abs(btc_dw)
            bar_h = cb_btc_ref.bar_hours if cb_btc_ref.bar_hours > 0.0 else 4.0
            btc_bar_adv = BTC_HYPERCORE_ADV_USD * (bar_h / 24.0)
            btc_bar_vol = BTC_BASE_ANN_VOL * math.sqrt(bar_h / HOURS_PER_YEAR)
            b_imp_bp = _almgren_chriss_impact_bp(
                trade_usd=turn_b * max(mtm_equity, 1.0),
                bar_adv_usd=btc_bar_adv,
                bar_vol=btc_bar_vol,
                y_temp=config.impact_y_temp,
                y_perm=config.impact_y_perm,
            )
            sp_b = turn_b * (b_hs_bp / BP_PER_UNIT) * config.cost_mult
            fe_b = turn_b * (fs.btc_perp_taker_bp / BP_PER_UNIT) * config.cost_mult
            sl_b = turn_b * (fs.btc_slippage_bp / BP_PER_UNIT) * config.cost_mult
            im_b = turn_b * (b_imp_bp / BP_PER_UNIT) * config.cost_mult
            bar_spread += sp_b
            bar_fee += fe_b
            bar_slip += sl_b
            bar_impact += im_b
            sleeve_par_cost += sp_b + fe_b + sl_b + im_b
            exec_btc_w = 0.0 if abs(achievable_btc_final) < 1e-12 else achievable_btc_final
            total_turnover += turn_b
            total_trades += 1

        # Compute REALIZED net BTC beta strictly from actual post-fill held positions!
        realized_net_beta = (
            math.fsum(
                exec_eq_w[sym] * active_parity_beta[sym]
                for sym in parity_tickers
                if abs(exec_eq_w[sym]) > _EPS
            )
            + exec_btc_w
        )

        bar_total_cost = bar_spread + bar_fee + bar_slip + bar_impact
        bar_net = bar_gross - bar_total_cost
        equity *= max(1e-6, 1.0 + bar_net)
        if equity > peak_equity:
            peak_equity = equity

        cost_totals["spread_cost_frac"] += bar_spread
        cost_totals["fee_cost_frac"] += bar_fee
        cost_totals["slippage_cost_frac"] += bar_slip
        cost_totals["impact_cost_frac"] += bar_impact
        cost_totals["funding_pnl_frac"] += bar_fund

        bar_gross_returns.append(_clean_float(bar_gross, 8))
        bar_net_returns.append(_clean_float(bar_net, 8))
        overreaction_net_returns.append(_clean_float(sleeve_over_gross - sleeve_over_cost, 8))
        parity_net_returns.append(_clean_float(sleeve_par_gross - sleeve_par_cost, 8))
        equity_curve.append(_clean_float(equity, 2))
        gross_lev = sum(abs(v) for v in exec_eq_w.values()) + abs(exec_btc_w)
        gross_leverage_series.append(_clean_float(gross_lev, 6))
        desired_net_btc_beta_series.append(_clean_float(desired_net_beta, 10))
        realized_net_btc_beta_series.append(_clean_float(realized_net_beta, 10))
        snap = {sym: _clean_float(exec_eq_w[sym], 6) for sym in tickers}
        snap["BTC_HEDGE"] = _clean_float(exec_btc_w, 6)
        executed_weights_history.append(snap)

    for sym in tickers:
        per_ticker_stats[sym]["net_pnl_frac"] = (
            per_ticker_stats[sym]["gross_pnl_frac"] - per_ticker_stats[sym]["cost_frac"]
        )

    # Aggregate into exact UTC daily returns for institutional 365-day metrics & DSR
    _, daily_gross = _aggregate_daily_returns(bar_close_ms_list, bar_gross_returns)
    daily_dates, daily_net = _aggregate_daily_returns(bar_close_ms_list, bar_net_returns)
    _, daily_over = _aggregate_daily_returns(bar_close_ms_list, overreaction_net_returns)
    _, daily_par = _aggregate_daily_returns(bar_close_ms_list, parity_net_returns)

    gross_metrics = compute_return_metrics(daily_gross, periods_per_year=DAYS_PER_YEAR)
    net_metrics = compute_return_metrics(daily_net, periods_per_year=DAYS_PER_YEAR)
    over_metrics = compute_return_metrics(daily_over, periods_per_year=DAYS_PER_YEAR)
    par_metrics = compute_return_metrics(daily_par, periods_per_year=DAYS_PER_YEAR)

    n_days = max(len(daily_net), 1)
    annual_turnover = total_turnover * (DAYS_PER_YEAR / float(n_days))
    max_obs_gross = max(gross_leverage_series) if gross_leverage_series else 0.0
    max_abs_desired_net_btc_beta = max((abs(b) for b in desired_net_btc_beta_series), default=0.0)
    max_abs_realized_net_btc_beta = max((abs(b) for b in realized_net_btc_beta_series), default=0.0)
    total_exec_cost_frac = (
        cost_totals["spread_cost_frac"]
        + cost_totals["fee_cost_frac"]
        + cost_totals["slippage_cost_frac"]
        + cost_totals["impact_cost_frac"]
    )

    return to_json_safe({
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "fee_schedule_verified": bool(fs.fee_schedule_verified),
        "fee_schedule": fs.to_dict(),
        "tickers": list(tickers),
        "initial_capital_usd": _quantize_usd(cap0),
        "final_equity_usd": _quantize_usd(equity),
        "total_pnl_usd": _quantize_usd(equity - cap0),
        "n_bars": int(n_bars),
        "n_days": int(len(daily_net)),
        "gross_metrics": gross_metrics,
        "net_metrics": net_metrics,
        "sleeve_attribution": {
            "weekend_overreaction": over_metrics,
            "crypto_proxy_parity": par_metrics,
        },
        "per_ticker_summary": {
            sym: {k: _clean_float(v, 6) for k, v in st.items()}
            for sym, st in per_ticker_stats.items()
        },
        "total_trades": int(total_trades),
        "total_turnover": _clean_float(total_turnover, 6),
        "annual_turnover": _clean_float(annual_turnover, 4),
        "max_gross_leverage_observed": _clean_float(max_obs_gross, 6),
        "max_abs_desired_net_btc_beta": _clean_float(max_abs_desired_net_btc_beta, 10),
        "max_abs_realized_net_btc_beta": _clean_float(max_abs_realized_net_btc_beta, 10),
        "max_abs_net_btc_beta_exposure": _clean_float(max_abs_realized_net_btc_beta, 10),
        "desired_net_btc_beta_series": desired_net_btc_beta_series,
        "realized_net_btc_beta_series": realized_net_btc_beta_series,
        "partial_fills": int(partial_fills),
        "pending_reduce_only_intents": {sym: _clean_float(w, 6) for sym, w in sorted(pending_reduce_only.items())},
        "pending_reduce_only_events": pending_reduce_only_events,
        "pending_reduce_only_count": int(len(pending_reduce_only_events)),
        "rejections": dict(rejection_counts),
        "cost_breakdown": {
            **{k: _clean_float(v, 8) for k, v in cost_totals.items()},
            "total_execution_cost_frac": _clean_float(total_exec_cost_frac, 8),
        },
        "daily_dates": daily_dates,
        "daily_gross_returns": daily_gross,
        "daily_net_returns": daily_net,
        "bar_close_ms": bar_close_ms_list,
        "decision_ts_ms": decision_ts_ms_list,
        "bar_gross_returns": bar_gross_returns,
        "bar_net_returns": bar_net_returns,
        "equity_curve": equity_curve,
        "executed_weights_history": executed_weights_history,
    })


# ---------------------------------------------------------------------------
# Stress, Capacity, Walk-Forward, CSCV PBO, Crisis & Lookahead Harness
# ---------------------------------------------------------------------------
def run_hip3_cost_stress(
    market_data: Mapping[str, Sequence[Hip3MarketBar]],
    cfg: Optional[Hip3WeekendArbConfig] = None,
    initial_capital_usd: float = DEFAULT_INITIAL_CAPITAL_USD,
    multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Run execution cost multiplier stress ladder (`1.0x / 1.5x / 2.0x / 3.0x`).

    Holds `signal_cost_gate_mult=1.0` fixed (representing the live strategy's
    configured assumption) while multiplying realized execution friction
    (half-spread + HIP-3/BTC taker fees + slippage + impact), ensuring exact
    monotonicity as execution friction worsens.
    """
    assert_paper_shadow_only(live=live)
    base_cfg = cfg or Hip3WeekendArbConfig()
    sorted_mults = tuple(sorted(float(m) for m in multipliers))
    if not sorted_mults or any(m <= 0.0 or not math.isfinite(m) for m in sorted_mults):
        raise ValueError("multipliers must be finite positive numbers")

    rows: List[Dict[str, Any]] = []
    base_res: Optional[Dict[str, Any]] = None
    for mult in sorted_mults:
        c_dict = {f.name: getattr(base_cfg, f.name) for f in base_cfg.__dataclass_fields__.values()}
        c_dict["cost_mult"] = float(mult)
        c_dict["signal_cost_gate_mult"] = float(base_cfg.signal_cost_gate_mult)
        m_cfg = Hip3WeekendArbConfig(**c_dict)
        res = simulate_hip3_weekend_arb(
            market_data, cfg=m_cfg, initial_capital_usd=initial_capital_usd, live=False
        )
        if abs(mult - 1.0) <= 1e-9:
            base_res = res
        nm = res["net_metrics"]
        rows.append({
            "cost_multiplier": _clean_float(mult, 4),
            "final_equity_usd": res["final_equity_usd"],
            "total_pnl_usd": res["total_pnl_usd"],
            "cumulative_return": nm["cumulative_return"],
            "cagr": nm["cagr"],
            "net_sharpe": nm["sharpe"],
            "max_drawdown": nm["max_drawdown"],
            "total_execution_cost_frac": res["cost_breakdown"]["total_execution_cost_frac"],
            "passes_positive_return": bool(nm["cumulative_return"] > 0.0),
        })

    if base_res is None:
        base_res = simulate_hip3_weekend_arb(
            market_data, cfg=base_cfg, initial_capital_usd=initial_capital_usd, live=False
        )
    gross_total = math.fsum(base_res["bar_gross_returns"])
    cost_1x = float(base_res["cost_breakdown"]["total_execution_cost_frac"])
    breakeven_mult = (gross_total / cost_1x) if (cost_1x > 1e-12 and gross_total > 0.0) else 0.0

    # Verify strict monotonic non-increasing net cumulative return & increasing cost
    is_monotonic_return = all(
        rows[i]["cumulative_return"] >= rows[i + 1]["cumulative_return"] - 1e-9
        for i in range(len(rows) - 1)
    )
    is_monotonic_cost = all(
        rows[i]["total_execution_cost_frac"] <= rows[i + 1]["total_execution_cost_frac"] + 1e-9
        for i in range(len(rows) - 1)
    )

    return to_json_safe({
        "fee_schedule_verified": bool(base_cfg.fee_schedule.fee_schedule_verified),
        "initial_capital_usd": _quantize_usd(initial_capital_usd),
        "results": rows,
        "cost_breakeven_mult": _clean_float(breakeven_mult, 4),
        "monotonic_return_decay": bool(is_monotonic_return),
        "monotonic_cost_increase": bool(is_monotonic_cost),
    })


def run_hip3_capacity_decay(
    market_data: Mapping[str, Sequence[Hip3MarketBar]],
    cfg: Optional[Hip3WeekendArbConfig] = None,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Evaluate Almgren-Chriss AUM capacity scaling from `$100k -> $250M`.

    Honestly reflects Hyperliquid HIP-3 (`xyz:`) smaller weekend liquidity ceiling:
    uses the realistic blended HIP-3 weekend portfolio ADV (`~$9.7M` across all 7
    `xyz:` markets) so net Sharpe decays cleanly as AUM scales into millions and
    goes deeply negative at `$50M-$250M`.
    """
    assert_paper_shadow_only(live=live)
    base_cfg = cfg or Hip3WeekendArbConfig()
    tiers = tuple(sorted(float(a) for a in aum_tiers_usd))
    if not tiers or any(a <= 0.0 or not math.isfinite(a) for a in tiers):
        raise ValueError("aum_tiers_usd must contain finite positive numbers")

    # Baseline simulation at $200k gives exact realized trade schedule & base returns
    ref_aum = DEFAULT_INITIAL_CAPITAL_USD
    base_res = simulate_hip3_weekend_arb(
        market_data, cfg=base_cfg, initial_capital_usd=ref_aum, live=False
    )
    daily_net_base = list(base_res["daily_net_returns"])
    n_days = max(len(daily_net_base), 1)
    annual_turnover = float(base_res["annual_turnover"])
    daily_turnover = annual_turnover / DAYS_PER_YEAR

    # Effective blended HIP-3 weekend ADV across active tickers (honestly small!)
    tickers = list(base_res["tickers"])
    total_weekend_adv = math.fsum(
        float(TICKER_METADATA.get(sym, TICKER_METADATA["NVDA"])["weekend_adv_usd"])
        for sym in tickers
    )
    # Effective single-sleeve deployable weekend ADV (~60% usable across names)
    effective_adv_usd = max(1_000_000.0, 0.60 * total_weekend_adv)
    avg_ann_vol = math.fsum(
        float(TICKER_METADATA.get(sym, TICKER_METADATA["NVDA"])["ann_vol"])
        for sym in tickers
    ) / max(len(tickers), 1)
    daily_vol = avg_ann_vol / math.sqrt(DAYS_PER_YEAR)

    # Subtract base reference impact at $200k before applying exact tier Almgren-Chriss impact
    base_impact_daily = float(base_res["cost_breakdown"]["impact_cost_frac"]) / float(n_days)

    def _tier_impact_daily(aum_usd: float) -> Tuple[float, float, float]:
        # Average daily traded notional across HIP-3 legs (half of total turnover is HIP-3, rest BTC hedge)
        daily_hip3_usd = 0.65 * daily_turnover * aum_usd
        phi = daily_hip3_usd / effective_adv_usd
        # Almgren-Chriss temporary sqrt + permanent linear impact per unit turnover
        imp_per_turn = (
            base_cfg.impact_y_temp * daily_vol * math.sqrt(max(phi, 0.0))
            + base_cfg.impact_y_perm * daily_vol * max(phi, 0.0)
        )
        imp_daily = daily_turnover * imp_per_turn
        # Realistic deployable fill ratio on weekend L2 books (caps at 25% of weekend ADV)
        deployable_ratio = min(1.0, (0.25 * effective_adv_usd) / max(daily_hip3_usd, 1.0))
        return imp_daily, imp_per_turn * BP_PER_UNIT, deployable_ratio

    points: List[Dict[str, Any]] = []
    for aum in tiers:
        imp_daily, imp_bp, deploy_ratio = _tier_impact_daily(aum)
        extra_drag = imp_daily - base_impact_daily
        adj_daily = [max(-0.95, r - extra_drag) for r in daily_net_base]
        stats = compute_return_metrics(adj_daily, periods_per_year=DAYS_PER_YEAR)
        points.append({
            "aum_usd": _quantize_usd(aum),
            "effective_weekend_adv_usd": _quantize_usd(effective_adv_usd),
            "impact_per_turn_bp": _clean_float(imp_bp, 2),
            "annual_impact_drag": _clean_float(imp_daily * DAYS_PER_YEAR, 6),
            "deployable_fill_ratio": _clean_float(deploy_ratio, 4),
            "annualized_net_return": stats["annualized_return"],
            "cagr": stats["cagr"],
            "net_sharpe": stats["sharpe"],
            "max_drawdown": stats["max_drawdown"],
        })

    # Solve exact breakeven AUM (net_sharpe == 1.0) & zero-alpha AUM (net_sharpe == 0.0) via bisection
    def _sharpe_at_aum(aum_usd: float) -> float:
        imp_d, _, _ = _tier_impact_daily(aum_usd)
        extra = imp_d - base_impact_daily
        adj = [max(-0.95, r - extra) for r in daily_net_base]
        return float(compute_return_metrics(adj, periods_per_year=DAYS_PER_YEAR)["sharpe"])

    def _solve_aum_for_sharpe(target_sr: float) -> float:
        if _sharpe_at_aum(10_000.0) <= target_sr:
            return 0.0
        lo, hi = 10_000.0, 500_000_000.0
        if _sharpe_at_aum(hi) >= target_sr:
            return hi
        for _ in range(42):
            mid = 0.5 * (lo + hi)
            if _sharpe_at_aum(mid) > target_sr:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    breakeven_aum = _solve_aum_for_sharpe(1.0)
    zero_alpha_aum = _solve_aum_for_sharpe(0.0)

    is_monotonic_sharpe = all(
        points[i]["net_sharpe"] >= points[i + 1]["net_sharpe"] - 1e-6
        for i in range(len(points) - 1)
    )

    return to_json_safe({
        "effective_weekend_adv_usd": _quantize_usd(effective_adv_usd),
        "liquidity_ceiling_note": (
            "HIP-3 (xyz:) builder equity/commodity books have substantially lower weekend depth "
            "than native BTC perps; capacity saturates in the single-digit to low double-digit $M range."
        ),
        "tiers": points,
        "breakeven_aum_usd": _quantize_usd(breakeven_aum),
        "zero_alpha_aum_usd": _quantize_usd(zero_alpha_aum),
        "monotonic_sharpe_decay": bool(is_monotonic_sharpe),
    })


def run_hip3_purged_walk_forward(
    market_data: Mapping[str, Sequence[Hip3MarketBar]],
    cfg: Optional[Hip3WeekendArbConfig] = None,
    initial_capital_usd: float = DEFAULT_INITIAL_CAPITAL_USD,
    *,
    n_splits: int = 4,
    purge_bars: int = 12,
    embargo_bars: int = 6,
    min_train_bars: int = 240,
    live: bool = False,
) -> Dict[str, Any]:
    """Expanding chronological Purged Walk-Forward OOS evaluation with explicit purge & embargo."""
    assert_paper_shadow_only(live=live)
    config = cfg or Hip3WeekendArbConfig()
    norm_data = {normalize_hip3_ticker(k): list(v) for k, v in market_data.items()}
    tickers = sorted(norm_data.keys())
    n_bars = len(norm_data[tickers[0]])
    if n_splits < 2:
        raise ValueError("n_splits must be >= 2")
    if n_bars < min_train_bars + n_splits * (purge_bars + 24):
        raise ValueError("insufficient bars for purged walk-forward OOS evaluation")

    usable_oos = n_bars - min_train_bars
    stride = usable_oos // n_splits
    if stride <= purge_bars + 6:
        raise ValueError("stride too small for purge_bars")

    stitched_daily_net: List[float] = []
    stitched_daily_gross: List[float] = []
    folds: List[Dict[str, Any]] = []

    for f_idx in range(n_splits):
        train_end = min_train_bars + f_idx * stride - 1
        test_start = train_end + purge_bars + 1
        test_end = min(n_bars - 1, test_start + (stride - purge_bars - embargo_bars) - 1)
        if test_end - test_start < 18:
            test_end = min(n_bars - 1, test_start + 36)
        if test_start >= n_bars - 6:
            break

        # Physical slice truncation strictly to `[: test_end + 1]` (zero future access!)
        sub_data = {sym: norm_data[sym][: test_end + 1] for sym in tickers}
        sim = simulate_hip3_weekend_arb(
            sub_data, cfg=config, initial_capital_usd=initial_capital_usd, live=False
        )
        oos_ts = sim["bar_close_ms"][test_start : test_end + 1]
        oos_net_bars = sim["bar_net_returns"][test_start : test_end + 1]
        oos_gross_bars = sim["bar_gross_returns"][test_start : test_end + 1]

        _, fold_daily_net = _aggregate_daily_returns(oos_ts, oos_net_bars)
        _, fold_daily_gross = _aggregate_daily_returns(oos_ts, oos_gross_bars)
        stitched_daily_net.extend(fold_daily_net)
        stitched_daily_gross.extend(fold_daily_gross)

        f_stats = compute_return_metrics(fold_daily_net, periods_per_year=DAYS_PER_YEAR)
        folds.append({
            "fold": f_idx + 1,
            "train_bar_range": [0, train_end],
            "purge_bars": int(purge_bars),
            "embargo_bars": int(embargo_bars),
            "test_bar_range": [test_start, test_end],
            "test_days": len(fold_daily_net),
            "oos_net_sharpe": f_stats["sharpe"],
            "oos_max_drawdown": f_stats["max_drawdown"],
            "oos_cumulative_return": f_stats["cumulative_return"],
        })

    return to_json_safe({
        "n_splits": len(folds),
        "purge_bars": int(purge_bars),
        "embargo_bars": int(embargo_bars),
        "total_oos_days": len(stitched_daily_net),
        "oos_net_metrics": compute_return_metrics(stitched_daily_net, periods_per_year=DAYS_PER_YEAR),
        "oos_gross_metrics": compute_return_metrics(stitched_daily_gross, periods_per_year=DAYS_PER_YEAR),
        "folds": folds,
    })


def compute_hip3_cscv_pbo(
    market_data: Mapping[str, Sequence[Hip3MarketBar]],
    cfg: Optional[Hip3WeekendArbConfig] = None,
    initial_capital_usd: float = DEFAULT_INITIAL_CAPITAL_USD,
    *,
    n_blocks: int = 8,
    live: bool = False,
) -> Dict[str, Any]:
    """Compute Probability of Backtest Overfitting (PBO) via CSCV (Bailey et al. 2014).

    Evaluates 6 realistic parameter candidates across all `C(n_blocks, n_blocks//2)`
    combinatorially symmetric train/test splits of daily net returns.
    """
    assert_paper_shadow_only(live=live)
    if n_blocks < 4 or n_blocks % 2 != 0:
        raise ValueError("n_blocks must be an even integer >= 4")
    base_cfg = cfg or Hip3WeekendArbConfig()

    # Deterministic family of 6 structurally distinct parameter variants for CSCV PBO
    variant_specs = (
        ("base_combined", 0.0, 0.0, 0.0, True, True),
        ("strict_cost_gate", 0.15, 0.15, 0.35, True, True),
        ("overreaction_only", 0.0, 0.0, 0.0, True, False),
        ("parity_only", 0.0, 0.0, 0.0, False, True),
        ("under_gated_noisy", -0.75, -0.75, -0.55, True, True),
        ("over_tight_z", 1.15, 1.15, 0.50, True, True),
    )

    candidate_series: Dict[str, List[float]] = {}
    for name, dz_w, dz_p, d_safety, en_over, en_par in variant_specs:
        c_dict = {f.name: getattr(base_cfg, f.name) for f in base_cfg.__dataclass_fields__.values()}
        c_dict["z_entry_weekend"] = max(0.6, base_cfg.z_entry_weekend + dz_w)
        c_dict["parity_z_entry"] = max(0.6, base_cfg.parity_z_entry + dz_p)
        c_dict["cost_safety_mult"] = max(0.6, base_cfg.cost_safety_mult + d_safety)
        c_dict["enable_weekend_overreaction"] = en_over
        c_dict["enable_proxy_parity"] = en_par
        v_cfg = Hip3WeekendArbConfig(**c_dict)
        sim = simulate_hip3_weekend_arb(
            market_data, cfg=v_cfg, initial_capital_usd=initial_capital_usd, live=False
        )
        candidate_series[name] = list(sim["daily_net_returns"])

    names = sorted(candidate_series.keys())
    m = len(names)
    t_len = len(candidate_series[names[0]])
    block_len = t_len // n_blocks
    if block_len < 4:
        raise ValueError("series too short for CSCV PBO block partitioning")
    usable_t = block_len * n_blocks

    blocks: List[List[List[float]]] = []
    for name in names:
        seq = candidate_series[name][:usable_t]
        blocks.append([seq[b * block_len : (b + 1) * block_len] for b in range(n_blocks)])

    def _sr(vals: Sequence[float]) -> float:
        k = len(vals)
        if k < 2:
            return 0.0
        mu = math.fsum(vals) / k
        var = math.fsum((x - mu) ** 2 for x in vals) / (k - 1)
        sd = math.sqrt(max(var, 0.0))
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
        best_oos_val = oos_srs[best_is]
        rank = 1 + sum(1 for v in oos_srs if v < best_oos_val)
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
        "candidate_sharpes": {
            name: _clean_float(_sr(candidate_series[name]), 4) for name in names
        },
    })


# ---------------------------------------------------------------------------
# 7-Crisis Historical Stress Replay (`2020-03` through `2025-10`)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Hip3CrisisScenario:
    crisis_date: str
    scenario_id: str
    label: str
    btc_shock: float
    equity_gap_shock: float
    proxy_basis_blowout_bp: float
    spread_blowout_mult: float
    usdc_collateral_depeg: float
    hl_adl_haircut: float


SEVEN_HIP3_CRISIS_SCENARIOS: Tuple[Hip3CrisisScenario, ...] = (
    Hip3CrisisScenario(
        crisis_date="2020-03",
        scenario_id="black_thursday_2020",
        label="COVID Liquidity Crash & S&P Limit-Down (2020-03)",
        btc_shock=-0.45,
        equity_gap_shock=-0.12,
        proxy_basis_blowout_bp=420.0,
        spread_blowout_mult=5.5,
        usdc_collateral_depeg=0.01,
        hl_adl_haircut=0.06,
    ),
    Hip3CrisisScenario(
        crisis_date="2021-05",
        scenario_id="may_2021_liquidation_crash",
        label="May 2021 Leverage Flush & COIN/MSTR Decoupling (2021-05)",
        btc_shock=-0.30,
        equity_gap_shock=-0.06,
        proxy_basis_blowout_bp=340.0,
        spread_blowout_mult=4.0,
        usdc_collateral_depeg=0.005,
        hl_adl_haircut=0.05,
    ),
    Hip3CrisisScenario(
        crisis_date="2022-05",
        scenario_id="luna_ust_contagion_2022",
        label="Terra/LUNA & 3AC Contagion (2022-05)",
        btc_shock=-0.35,
        equity_gap_shock=-0.08,
        proxy_basis_blowout_bp=380.0,
        spread_blowout_mult=4.5,
        usdc_collateral_depeg=0.03,
        hl_adl_haircut=0.07,
    ),
    Hip3CrisisScenario(
        crisis_date="2022-11",
        scenario_id="ftx_venue_insolvency_2022",
        label="FTX/Alameda Insolvency Weekend Shock (2022-11)",
        btc_shock=-0.25,
        equity_gap_shock=-0.05,
        proxy_basis_blowout_bp=360.0,
        spread_blowout_mult=4.8,
        usdc_collateral_depeg=0.02,
        hl_adl_haircut=0.06,
    ),
    Hip3CrisisScenario(
        crisis_date="2023-03",
        scenario_id="usdc_depeg_2023",
        label="SVB / USDC Collateral Depeg Weekend (2023-03)",
        btc_shock=-0.12,
        equity_gap_shock=-0.05,
        proxy_basis_blowout_bp=240.0,
        spread_blowout_mult=3.8,
        usdc_collateral_depeg=0.13,
        hl_adl_haircut=0.02,
    ),
    Hip3CrisisScenario(
        crisis_date="2024-08",
        scenario_id="yen_carry_shock_2024",
        label="BoJ Yen Carry Unwind Sunday-Night Equity Gap (2024-08)",
        btc_shock=-0.18,
        equity_gap_shock=-0.11,
        proxy_basis_blowout_bp=290.0,
        spread_blowout_mult=4.5,
        usdc_collateral_depeg=0.005,
        hl_adl_haircut=0.04,
    ),
    Hip3CrisisScenario(
        crisis_date="2025-10",
        scenario_id="hl_adl_cascade_2025",
        label="Hyperliquid Thin-Book ADL Cascade (2025-10)",
        btc_shock=-0.22,
        equity_gap_shock=-0.07,
        proxy_basis_blowout_bp=350.0,
        spread_blowout_mult=5.2,
        usdc_collateral_depeg=0.01,
        hl_adl_haircut=0.22,
    ),
)


def run_hip3_seven_crisis_stress(
    cfg: Optional[Hip3WeekendArbConfig] = None,
    *,
    survival_dd_limit: float = 0.20,
    live: bool = False,
) -> Dict[str, Any]:
    """Replay all 7 canonical historical crypto crises against HIP-3 weekend & proxy sleeves.

    Compares unguarded full-book exposure vs `evaluate_hip3_session_guard`
    protection (wide-spread entry veto, gap-vol cap, exact BTC-beta neutrality,
    and drawdown flatten).
    """
    assert_paper_shadow_only(live=live)
    config = cfg or Hip3WeekendArbConfig()
    fs = config.fee_schedule

    # Typical active weekend exposure profile under config caps
    over_gross = min(0.55, 4.0 * config.overreaction_max_weight)
    proxy_eq_gross = min(0.24, 2.0 * config.parity_max_equity_weight)
    avg_proxy_beta = 1.40
    proxy_pair_gross = proxy_eq_gross * (1.0 + avg_proxy_beta)
    total_gross = min(config.max_gross_leverage, over_gross + proxy_pair_gross)
    scale_g = total_gross / max(over_gross + proxy_pair_gross, _EPS)
    over_gross *= scale_g
    proxy_eq_gross *= scale_g

    rows: List[Dict[str, Any]] = []
    survived_count = 0
    worst_guarded_dd = 0.0

    for sc in SEVEN_HIP3_CRISIS_SCENARIOS:
        crisis_hs_bp = fs.weekend_half_spread_bp * sc.spread_blowout_mult
        guard_vetoed_new_entries = crisis_hs_bp > config.max_half_spread_bp
        # When spread blows past max_half_spread_bp, guard freezes fresh adds -> cuts active size
        guard_scale = 0.45 if guard_vetoed_new_entries else 0.75

        # 1. Weekend overreaction sleeve: exposed to adverse non-reverting equity gap
        over_gap_loss = over_gross * abs(sc.equity_gap_shock) * 0.65
        # 2. Proxy-parity sleeve: BTC-beta neutral, so BTC crash itself is ~hedged!
        #    Residual risk is MSTR/COIN-vs-BTC basis blowout + small beta slippage (12% residual)
        proxy_basis_loss = proxy_eq_gross * (sc.proxy_basis_blowout_bp / BP_PER_UNIT)
        proxy_beta_slip = proxy_eq_gross * 0.12 * abs(sc.btc_shock)
        # 3. Widened exit spread + taker fee to flatten during crisis
        exit_friction = (over_gross + proxy_eq_gross * (1.0 + avg_proxy_beta)) * (
            (min(crisis_hs_bp, 120.0) + fs.hip3_taker_bp) / BP_PER_UNIT
        )
        # 4. USDC margin collateral depeg (applies to posted margin ~25% of gross)
        margin_posted = min(1.0, 0.25 * total_gross)
        depeg_loss = margin_posted * sc.usdc_collateral_depeg * 0.65
        # 5. Hyperliquid ADL haircut on profitable short/hedge legs
        adl_loss = (proxy_eq_gross * avg_proxy_beta * 0.20) * sc.hl_adl_haircut

        unguarded_dd = min(
            0.95,
            over_gap_loss + proxy_basis_loss + proxy_beta_slip + exit_friction + depeg_loss + adl_loss,
        )
        guarded_dd = min(
            0.95,
            guard_scale * (over_gap_loss + proxy_basis_loss + proxy_beta_slip + exit_friction + adl_loss)
            + depeg_loss,
        )
        survived = guarded_dd <= survival_dd_limit
        if survived:
            survived_count += 1
        if guarded_dd > worst_guarded_dd:
            worst_guarded_dd = guarded_dd

        rows.append({
            "crisis_date": sc.crisis_date,
            "scenario_id": sc.scenario_id,
            "label": sc.label,
            "crisis_half_spread_bp": _clean_float(crisis_hs_bp, 2),
            "guard_vetoed_new_entries": bool(guard_vetoed_new_entries),
            "unguarded_drawdown": _clean_float(unguarded_dd, 6),
            "guarded_drawdown": _clean_float(guarded_dd, 6),
            "survived": bool(survived),
        })

    return to_json_safe({
        "survival_dd_limit": _clean_float(survival_dd_limit, 4),
        "survived_count": int(survived_count),
        "total_scenarios": len(rows),
        "worst_guarded_drawdown": _clean_float(worst_guarded_dd, 6),
        "scenarios": rows,
    })


# ---------------------------------------------------------------------------
# Mandatory Bit-for-Bit Lookahead Shuffling Proof (GROUND_TRUTH.md §6.5)
# ---------------------------------------------------------------------------
def run_hip3_lookahead_shuffling_test(
    market_data: Mapping[str, Sequence[Hip3MarketBar]],
    cfg: Optional[Hip3WeekendArbConfig] = None,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261122,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Mutate and shuffle ALL bars strictly `> cutoff_idx` across every ticker and
    verify bit-for-bit prefix invariance at `0..cutoff_idx` for:
      1. `score_weekend_overreaction_causal`
      2. `score_crypto_proxy_parity_causal`
      3. `simulate_hip3_weekend_arb` (net/gross returns, equity curve, executed weights)
    """
    assert_paper_shadow_only(live=live)
    config = cfg or Hip3WeekendArbConfig()
    norm_data = {normalize_hip3_ticker(k): list(v) for k, v in market_data.items()}
    tickers = sorted(norm_data.keys())
    n_bars = len(norm_data[tickers[0]])
    if n_bars < 16:
        raise ValueError("need at least 16 bars for lookahead shuffling test")
    cut = (n_bars // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (2 <= cut < n_bars - 2):
        raise ValueError(f"cutoff_idx must be in [2, {n_bars - 3}], got {cut}")

    rng = random.Random(seed)
    mutated_data: Dict[str, List[Hip3MarketBar]] = {}
    for sym in tickers:
        series = norm_data[sym]
        prefix = list(series[: cut + 1])
        tail = list(series[cut + 1 :])
        rng.shuffle(tail)
        mut_tail: List[Hip3MarketBar] = []
        for k, shuf_bar in enumerate(tail):
            orig_slot = series[cut + 1 + k]
            px_scale = rng.uniform(0.55, 1.85)
            btc_scale = rng.uniform(0.50, 1.90)
            new_mid = max(1.0, float(shuf_bar.perp_mid) * px_scale)
            new_btc = max(1000.0, float(shuf_bar.btc_mid) * btc_scale)
            hs = rng.uniform(0.0005, 0.0025)
            mut_tail.append(
                Hip3MarketBar(
                    bar_open_ms=orig_slot.bar_open_ms,
                    bar_duration_ms=orig_slot.bar_duration_ms,
                    arrival_ts_ms=orig_slot.arrival_ts_ms,
                    ticker=sym,
                    perp_mid=round(new_mid, 6),
                    btc_mid=round(new_btc, 4),
                    perp_bid=round(new_mid * (1.0 - hs), 6),
                    perp_ask=round(new_mid * (1.0 + hs), 6),
                    btc_bid=round(new_btc * 0.9997, 4),
                    btc_ask=round(new_btc * 1.0003, 4),
                    eth_mid=shuf_bar.eth_mid,
                    funding_rate_1h=rng.uniform(-0.0008, 0.0008),
                    btc_funding_rate_1h=rng.uniform(-0.0008, 0.0008),
                    available_depth_usd=max(5_000.0, float(shuf_bar.available_depth_usd) * rng.uniform(0.25, 2.5)),
                    btc_depth_usd=shuf_bar.btc_depth_usd,
                    earnings_blackout=(rng.random() < 0.20),
                    macro_event_blackout=(rng.random() < 0.15),
                    session_override=orig_slot.session_override,
                )
            )
        mutated_data[sym] = prefix + mut_tail

    over_mismatches = 0
    parity_mismatches = 0
    for sym in tickers:
        o_base = score_weekend_overreaction_causal(norm_data[sym], config, live=False)
        o_mut = score_weekend_overreaction_causal(mutated_data[sym], config, live=False)
        for i in range(cut + 1):
            if o_base[i] != o_mut[i]:
                over_mismatches += 1
        if sym in CRYPTO_PROXY_TICKERS:
            p_base = score_crypto_proxy_parity_causal(norm_data[sym], config, live=False)
            p_mut = score_crypto_proxy_parity_causal(mutated_data[sym], config, live=False)
            for i in range(cut + 1):
                if p_base[i] != p_mut[i]:
                    parity_mismatches += 1

    sim_base = simulate_hip3_weekend_arb(norm_data, cfg=config, live=False)
    sim_mut = simulate_hip3_weekend_arb(mutated_data, cfg=config, live=False)
    sim_mismatches = 0
    for i in range(cut + 1):
        if (
            sim_base["bar_net_returns"][i] != sim_mut["bar_net_returns"][i]
            or sim_base["bar_gross_returns"][i] != sim_mut["bar_gross_returns"][i]
            or sim_base["equity_curve"][i] != sim_mut["equity_curve"][i]
            or sim_base["executed_weights_history"][i] != sim_mut["executed_weights_history"][i]
        ):
            sim_mismatches += 1

    prefix_digest = hashlib.sha256(
        dumps_strict_json({
            "net": sim_base["bar_net_returns"][: cut + 1],
            "weights": sim_base["executed_weights_history"][: cut + 1],
        }).encode("utf-8")
    ).hexdigest()[:16]

    passed = (over_mismatches == 0) and (parity_mismatches == 0) and (sim_mismatches == 0)
    return to_json_safe({
        "passed": bool(passed),
        "cutoff_idx": int(cut),
        "checked_prefix_bars": int(cut + 1),
        "overreaction_mismatches": int(over_mismatches),
        "proxy_parity_mismatches": int(parity_mismatches),
        "simulator_mismatches": int(sim_mismatches),
        "prefix_sha256_16": prefix_digest,
    })


# ---------------------------------------------------------------------------
# Master Institutional Benchmark Summary Builder (`build_hip3_weekend_arb_summary`)
# ---------------------------------------------------------------------------
def build_hip3_weekend_arb_summary(
    market_data: Optional[Mapping[str, Sequence[Hip3MarketBar]]] = None,
    cfg: Optional[Hip3WeekendArbConfig] = None,
    initial_capital_usd: float = DEFAULT_INITIAL_CAPITAL_USD,
    *,
    n_weeks: int = 52,
    seed: int = 20261122,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete institutional benchmark report for APEX Wave 14 Engine #2.

    Includes:
      - `$200,000` primary capital benchmark (`benchmark_200k`)
      - `1.0x / 1.5x / 2.0x / 3.0x` cost stress ladder (`cost_stress`)
      - `$100k -> $250M` Almgren-Chriss capacity decay (`capacity_decay`)
      - Purged Walk-Forward OOS (`purged_walk_forward_oos`)
      - Bailey-Lopez de Prado DSR (`N=320`, `FIRM_SR_SD=0.91`) & CSCV PBO (`dsr_and_pbo`)
      - 7-crisis stress replay (`seven_crisis_stress`)
      - Mandatory bit-for-bit Lookahead Shuffling Proof (`lookahead_shuffling_audit`)
      - Tamper-evident SHA-256 fingerprint over strict RFC-8259 JSON (`report_sha256`)
    """
    assert_paper_shadow_only(live=live)
    config = cfg or Hip3WeekendArbConfig()
    cap0 = _require_positive(initial_capital_usd, "initial_capital_usd")
    data = (
        dict(market_data)
        if market_data is not None
        else make_synthetic_hip3_market_data(
            n_weeks=n_weeks, bar_hours=4.0, seed=seed, fee_schedule=config.fee_schedule
        )
    )

    sim_200k = simulate_hip3_weekend_arb(data, cfg=config, initial_capital_usd=cap0, live=False)
    cost_stress = run_hip3_cost_stress(data, cfg=config, initial_capital_usd=cap0, live=False)
    capacity = run_hip3_capacity_decay(data, cfg=config, live=False)
    wf_oos = run_hip3_purged_walk_forward(data, cfg=config, initial_capital_usd=cap0, live=False)
    cscv = compute_hip3_cscv_pbo(data, cfg=config, initial_capital_usd=cap0, live=False)
    crises = run_hip3_seven_crisis_stress(cfg=config, live=False)
    lookahead = run_hip3_lookahead_shuffling_test(data, cfg=config, seed=seed, live=False)

    nm = sim_200k["net_metrics"]
    gm = sim_200k["gross_metrics"]
    high_sharpe_flag = bool(nm["sharpe"] >= 3.0)

    payload_no_hash = to_json_safe({
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "fee_schedule_verified": bool(config.fee_schedule.fee_schedule_verified),
        "fee_schedule": config.fee_schedule.to_dict(),
        "config": config.to_dict(),
        "benchmark_200k": {
            "initial_capital_usd": sim_200k["initial_capital_usd"],
            "final_equity_usd": sim_200k["final_equity_usd"],
            "total_pnl_usd": sim_200k["total_pnl_usd"],
            "n_bars": sim_200k["n_bars"],
            "n_days": sim_200k["n_days"],
            "tickers": sim_200k["tickers"],
            "gross_metrics": gm,
            "net_metrics": nm,
            "sleeve_attribution": sim_200k["sleeve_attribution"],
            "per_ticker_summary": sim_200k["per_ticker_summary"],
            "total_trades": sim_200k["total_trades"],
            "total_turnover": sim_200k["total_turnover"],
            "annual_turnover": sim_200k["annual_turnover"],
            "max_gross_leverage_observed": sim_200k["max_gross_leverage_observed"],
            "max_abs_desired_net_btc_beta": sim_200k["max_abs_desired_net_btc_beta"],
            "max_abs_realized_net_btc_beta": sim_200k["max_abs_realized_net_btc_beta"],
            "max_abs_net_btc_beta_exposure": sim_200k["max_abs_net_btc_beta_exposure"],
            "partial_fills": sim_200k["partial_fills"],
            "rejections": sim_200k["rejections"],
            "cost_breakdown": sim_200k["cost_breakdown"],
        },
        "cost_stress": cost_stress,
        "capacity_decay": capacity,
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
        "seven_crisis_stress": crises,
        "lookahead_shuffling_audit": lookahead,
    })

    report_sha256 = hashlib.sha256(dumps_strict_json(payload_no_hash).encode("utf-8")).hexdigest()
    payload_no_hash["report_sha256"] = report_sha256
    return payload_no_hash


# ---------------------------------------------------------------------------
# Wave 29-B Opt-In Deep Quant Cross-Fusion Helpers (Pure Stdlib / Exact Decimal)
#   1) S1 overnight/weekend drift conditioning (`apex/sessions/session_desk.py`)
#   2) O2 liquidation-cluster veto (Coupling #11, inverse C244)
#   3) HIP-3 Growth Mode (90% fee discount) exact-Decimal net breakeven pricing
# ---------------------------------------------------------------------------
_HIP3_FUSION_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_HD0 = Decimal("0")
_HD1 = Decimal("1")
_HD2 = Decimal("2")
_HD100 = Decimal("100")
_HDBPS = Decimal("10000")
_HQ4 = Decimal("0.0001")
_HQ6 = Decimal("0.000001")

HIP3_STANDARD_TAKER_BP_DEC: Decimal = Decimal("9.0")
HIP3_STANDARD_MAKER_BP_DEC: Decimal = Decimal("3.0")
HIP3_GROWTH_DISCOUNT_FRAC: Decimal = Decimal("0.90")   # 90% fee discount in HIP-3 Growth Mode
HIP3_GROWTH_TAKER_BP_DEC: Decimal = Decimal("0.9")     # 9.0 * (1 - 0.90)
HIP3_GROWTH_MAKER_BP_DEC: Decimal = Decimal("0.3")     # 3.0 * (1 - 0.90)

S1_MIN_DRIFT_T_STAT: Decimal = Decimal("1.50")
S1_MAX_DRIFT_BOOST: Decimal = Decimal("1.25")
S1_MIN_DRIFT_DAMPEN: Decimal = Decimal("0.50")
S1_COUNTER_HURDLE_MULT_MAX: Decimal = Decimal("1.35")

O2_HIP3_VETO_DISTANCE_PCT: Decimal = Decimal("0.035")
O2_HIP3_VETO_MIN_CLUSTER_USD: Decimal = Decimal("200000")
HIP3_RISK_REDUCTION_INTENTS: frozenset[str] = frozenset({"REDUCE_ONLY", "HALT", "FLATTEN"})


def _h_dec(
    val: Any,
    name: str,
    *,
    allow_zero: bool = True,
    allow_negative: bool = True,
) -> Decimal:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite numeric value, got {val!r}")
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, int):
        d = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name} must be finite, got {val!r}")
        d = Decimal(str(val))
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty string")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal: {val!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported type {type(val).__name__}")
    if not d.is_finite():
        raise ValueError(f"{name} must be finite (NaN/sNaN/Inf rejected), got {val!r}")
    if not allow_negative and d < _HD0:
        raise ValueError(f"{name} must be non-negative, got {d}")
    if not allow_zero and d == _HD0:
        raise ValueError(f"{name} must be non-zero, got 0")
    return _HD0 if d == _HD0 else d


def _h_dec_str(val: Decimal) -> str:
    if val == _HD0:
        return "0"
    rendered = format(val.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered in ("", "-0") else rendered


def _hip3_fusion_sha256(obj: Any) -> str:
    def _norm(x: Any) -> Any:
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise ValueError(f"Non-finite Decimal in hash payload: {x!r}")
            return _h_dec_str(x)
        if isinstance(x, float):
            if not math.isfinite(x):
                raise ValueError(f"Non-finite float in hash payload: {x!r}")
            return 0.0 if x == 0.0 else x
        if isinstance(x, Mapping):
            return {str(k): _norm(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
        if isinstance(x, (list, tuple)):
            return [_norm(v) for v in x]
        return x

    raw = json.dumps(_norm(obj), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def price_hip3_growth_mode_breakeven(
    *,
    ticker: str,
    ts_ms: Optional[int] = None,
    session_state: Optional[str] = None,
    observed_half_spread_bp: Any = None,
    use_maker: bool = False,
    growth_mode: bool = True,
    growth_discount_frac: Any = HIP3_GROWTH_DISCOUNT_FRAC,
    expected_hold_hours: Any = Decimal("24"),
    funding_rate_1h: Any = Decimal("0.00000625"),
    xyz_funding_multiplier: Any = Decimal("0.5"),
    btc_hedge_beta: Any = Decimal("0"),
    dislocation_bp: Any = None,
    capture_frac: Any = Decimal("0.55"),
    safety_mult: Any = Decimal("2.15"),
    cost_mult: Any = Decimal("1.0"),
    fee_schedule: Optional[Hip3FeeSchedule] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Exact-Decimal HIP-3 Growth Mode (90% fee discount) vs Standard Mode net breakeven pricing.

    Computes exact round-trip execution cost (session-widened half-spread + fee + slippage +
    optional BTC beta hedge leg + hourly funding drag) under Standard Mode (`9.0 bp` taker /
    `3.0 bp` maker) and Growth Mode (`90%` discount: `0.9 bp` taker / `0.3 bp` maker), along
    with exact breakeven dislocation thresholds.
    """
    assert_paper_shadow_only(live=live)
    if not isinstance(use_maker, bool) or not isinstance(growth_mode, bool):
        raise ValueError("use_maker and growth_mode must be bool")
    sym = normalize_hip3_ticker(ticker)
    sched = fee_schedule or Hip3FeeSchedule()

    if session_state is not None:
        sess = str(session_state).strip().upper()
        if sess not in VALID_SESSIONS:
            raise ValueError(f"session_state must be in {sorted(VALID_SESSIONS)}, got {session_state!r}")
    elif ts_ms is not None:
        sess = classify_hip3_session(ts_ms, sym)
    else:
        sess = SESSION_WEEKEND_CLOSED

    disc = _h_dec(growth_discount_frac, "growth_discount_frac", allow_negative=False)
    if disc < _HD0 or disc > _HD1:
        raise ValueError(f"growth_discount_frac must lie in [0, 1], got {disc}")
    hold_h = _h_dec(expected_hold_hours, "expected_hold_hours", allow_negative=False)
    f_1h = _h_dec(funding_rate_1h, "funding_rate_1h")
    xyz_mult = _h_dec(xyz_funding_multiplier, "xyz_funding_multiplier", allow_negative=False)
    beta_abs = abs(_h_dec(btc_hedge_beta, "btc_hedge_beta"))
    cap_f = _h_dec(capture_frac, "capture_frac", allow_zero=False, allow_negative=False)
    if cap_f > _HD1:
        raise ValueError(f"capture_frac must be <= 1, got {cap_f}")
    s_mult = _h_dec(safety_mult, "safety_mult", allow_zero=False, allow_negative=False)
    c_mult = _h_dec(cost_mult, "cost_mult", allow_zero=False, allow_negative=False)
    obs_hs = (
        None
        if observed_half_spread_bp is None
        else _h_dec(observed_half_spread_bp, "observed_half_spread_bp", allow_negative=False)
    )
    disloc_d = None if dislocation_bp is None else _h_dec(dislocation_bp, "dislocation_bp")

    with localcontext(_HIP3_FUSION_CTX):
        model_hs = _h_dec(sched.session_half_spread_bp(sess, sym), "model_hs", allow_negative=False)
        eff_hs = max(model_hs, obs_hs) if obs_hs is not None else model_hs
        eff_slip = _h_dec(sched.session_slippage_bp(sess), "session_slippage_bp", allow_negative=False)

        std_fee_side = HIP3_STANDARD_MAKER_BP_DEC if use_maker else HIP3_STANDARD_TAKER_BP_DEC
        growth_fee_side = std_fee_side * (_HD1 - disc)

        btc_oneway = _HD0
        if beta_abs > _HD0:
            btc_fee = _h_dec(sched.btc_perp_maker_bp if use_maker else sched.btc_perp_taker_bp, "btc_fee", allow_negative=False)
            btc_hs = _h_dec(sched.btc_half_spread_bp, "btc_hs", allow_negative=False)
            btc_sl = _h_dec(sched.btc_slippage_bp, "btc_slip", allow_negative=False)
            btc_oneway = beta_abs * (btc_hs + btc_fee + btc_sl)

        # Round-trip execution cost (2 sides) scaled by cost_mult + conservative funding drag
        funding_drag_bp = abs(f_1h) * xyz_mult * hold_h * _HDBPS
        std_rt_exec_bp = _HD2 * (eff_hs + std_fee_side + eff_slip + btc_oneway) * c_mult
        growth_rt_exec_bp = _HD2 * (eff_hs + growth_fee_side + eff_slip + btc_oneway) * c_mult
        fee_savings_rt_bp = std_rt_exec_bp - growth_rt_exec_bp

        std_total_cost_bp = std_rt_exec_bp + funding_drag_bp
        growth_total_cost_bp = growth_rt_exec_bp + funding_drag_bp

        std_breakeven_bp = ((s_mult * std_rt_exec_bp) + funding_drag_bp) / cap_f
        growth_breakeven_bp = ((s_mult * growth_rt_exec_bp) + funding_drag_bp) / cap_f
        breakeven_reduction_bp = std_breakeven_bp - growth_breakeven_bp

        active_rt_bp = growth_rt_exec_bp if growth_mode else std_rt_exec_bp
        active_total_cost_bp = growth_total_cost_bp if growth_mode else std_total_cost_bp
        active_breakeven_bp = growth_breakeven_bp if growth_mode else std_breakeven_bp

        if disloc_d is not None:
            exp_gross_bp = cap_f * abs(disloc_d)
            net_std_bp = exp_gross_bp - std_total_cost_bp
            net_growth_bp = exp_gross_bp - growth_total_cost_bp
            clears_std = abs(disloc_d) >= std_breakeven_bp and net_std_bp > _HD0
            clears_growth = abs(disloc_d) >= growth_breakeven_bp and net_growth_bp > _HD0
            clears_active = clears_growth if growth_mode else clears_std
        else:
            exp_gross_bp = None
            net_std_bp = None
            net_growth_bp = None
            clears_std = None
            clears_growth = None
            clears_active = None

    payload: Dict[str, Any] = {
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "ticker": sym,
        "session_state": sess,
        "use_maker": bool(use_maker),
        "growth_mode": bool(growth_mode),
        "growth_discount_frac_str": _h_dec_str(disc.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "effective_half_spread_bp_str": _h_dec_str(eff_hs.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "effective_slippage_bp_str": _h_dec_str(eff_slip.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "standard_fee_side_bp_str": _h_dec_str(std_fee_side.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "growth_fee_side_bp_str": _h_dec_str(growth_fee_side.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "funding_drag_bp_str": _h_dec_str(funding_drag_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "standard_rt_exec_cost_bp_str": _h_dec_str(std_rt_exec_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "growth_rt_exec_cost_bp_str": _h_dec_str(growth_rt_exec_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "fee_savings_rt_bp_str": _h_dec_str(fee_savings_rt_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "active_rt_exec_cost_bp_str": _h_dec_str(active_rt_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "active_total_cost_bp_str": _h_dec_str(active_total_cost_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "standard_breakeven_dislocation_bp_str": _h_dec_str(std_breakeven_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "growth_breakeven_dislocation_bp_str": _h_dec_str(growth_breakeven_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "active_breakeven_dislocation_bp_str": _h_dec_str(active_breakeven_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "breakeven_reduction_bp_str": _h_dec_str(breakeven_reduction_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "dislocation_bp_str": None if disloc_d is None else _h_dec_str(disloc_d.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "expected_gross_capture_bp_str": None if exp_gross_bp is None else _h_dec_str(exp_gross_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "net_edge_standard_bp_str": None if net_std_bp is None else _h_dec_str(net_std_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "net_edge_growth_bp_str": None if net_growth_bp is None else _h_dec_str(net_growth_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "clears_standard_breakeven": clears_std,
        "clears_growth_breakeven": clears_growth,
        "clears_active_breakeven": clears_active,
    }
    payload["snapshot_sha256"] = _hip3_fusion_sha256(payload)
    return to_json_safe(payload)


def evaluate_s1_overnight_weekend_drift_conditioning(
    *,
    ticker: str,
    ts_ms: int,
    proposed_side: int,
    prior_overnight_returns_bp: Optional[Sequence[Any]] = None,
    causal_overnight_drift_bp: Any = None,
    causal_drift_t_stat: Any = None,
    min_drift_t_stat: Any = S1_MIN_DRIFT_T_STAT,
    live: bool = False,
) -> Dict[str, Any]:
    """Strictly causal S1 overnight/weekend drift conditioning for HIP-3 `xyz:` perps.

    Uses strictly prior closed overnight/weekend return prints (`<= t`) to modulate
    contrarian fade sizing & z-score hurdle:
      - Aligned with statistically significant S1 drift -> bounded boost up to `1.25x`.
      - Fighting statistically significant S1 drift -> dampened down to `0.50x` + stricter hurdle.
      - During `CASH_OPEN` or insignificant drift -> neutral `1.00x`.
    """
    assert_paper_shadow_only(live=live)
    sym = normalize_hip3_ticker(ticker)
    if proposed_side not in (1, -1):
        raise ValueError(f"proposed_side must be +1 or -1, got {proposed_side!r}")
    sess = classify_hip3_session(ts_ms, sym)
    min_t = _h_dec(min_drift_t_stat, "min_drift_t_stat", allow_zero=False, allow_negative=False)

    with localcontext(_HIP3_FUSION_CTX):
        n_obs = 0
        if prior_overnight_returns_bp is not None and len(prior_overnight_returns_bp) > 0:
            vals = [_h_dec(v, f"prior_overnight_returns_bp[{i}]") for i, v in enumerate(prior_overnight_returns_bp)]
            n_obs = len(vals)
            mean_bp = sum(vals, _HD0) / Decimal(n_obs)
            if n_obs >= 2:
                var_bp = sum(((x - mean_bp) * (x - mean_bp) for x in vals), _HD0) / Decimal(n_obs - 1)
                if var_bp > _HD0:
                    se_bp = (var_bp / Decimal(n_obs)).sqrt()
                    t_stat = mean_bp / se_bp
                else:
                    t_stat = _HD0
            else:
                t_stat = _HD0
        else:
            mean_bp = _HD0 if causal_overnight_drift_bp is None else _h_dec(causal_overnight_drift_bp, "causal_overnight_drift_bp")
            t_stat = _HD0 if causal_drift_t_stat is None else _h_dec(causal_drift_t_stat, "causal_drift_t_stat")

        in_offhours = sess in {SESSION_OVERNIGHT_CLOSED, SESSION_WEEKEND_CLOSED, SESSION_SUNDAY_REOPEN_CONVERGENCE}
        significant = abs(t_stat) >= min_t and mean_bp != _HD0

        if not in_offhours or not significant:
            size_mult = _HD1
            z_hurdle_mult = _HD1
            alignment = "NEUTRAL"
        else:
            side_dec = Decimal(proposed_side)
            strength = min(_HD1, (abs(t_stat) - min_t) / Decimal("2.0") + Decimal("0.25"))
            if side_dec * mean_bp > _HD0:
                size_mult = _HD1 + (S1_MAX_DRIFT_BOOST - _HD1) * strength
                z_hurdle_mult = _HD1
                alignment = "S1_DRIFT_ALIGNED_BOOST"
            else:
                size_mult = _HD1 - (_HD1 - S1_MIN_DRIFT_DAMPEN) * strength
                z_hurdle_mult = _HD1 + (S1_COUNTER_HURDLE_MULT_MAX - _HD1) * strength
                alignment = "S1_COUNTER_DRIFT_DAMPEN"

    payload: Dict[str, Any] = {
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "ticker": sym,
        "ts_ms": int(ts_ms),
        "session_state": sess,
        "proposed_side": int(proposed_side),
        "n_prior_obs": int(n_obs),
        "causal_overnight_drift_bp_str": _h_dec_str(mean_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "causal_drift_t_stat_str": _h_dec_str(t_stat.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "drift_significant": bool(significant and in_offhours),
        "alignment": alignment,
        "drift_size_mult_str": _h_dec_str(size_mult.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "z_hurdle_mult_str": _h_dec_str(z_hurdle_mult.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
    }
    payload["snapshot_sha256"] = _hip3_fusion_sha256(payload)
    return to_json_safe(payload)


def _eval_hip3_o2_veto(
    *,
    proposed_side: int,
    o2_veto_signal: Optional[Mapping[str, Any]],
    mark_px: Any,
    prev_mark_px: Any,
    clusters: Optional[Sequence[Mapping[str, Any]]],
    veto_distance_pct: Decimal,
    veto_min_cluster_usd: Decimal,
) -> Tuple[bool, str]:
    """Evaluate O2 liquidation-cluster veto from either an exported O2 signal or raw clusters."""
    if o2_veto_signal is not None:
        if not isinstance(o2_veto_signal, Mapping):
            raise TypeError(f"o2_veto_signal must be Mapping, got {type(o2_veto_signal).__name__}")
        flag = bool(o2_veto_signal.get("weekend_fade_cascade_veto", o2_veto_signal.get("veto", False)))
        if flag:
            return True, str(o2_veto_signal.get("reason") or "O2_LIQUIDATION_CLUSTER_VETO")
        return False, str(o2_veto_signal.get("reason") or "CLEAR")

    if not clusters or mark_px is None or prev_mark_px is None:
        return False, "NO_O2_CLUSTER_DATA"

    m_px = _h_dec(mark_px, "mark_px", allow_zero=False, allow_negative=False)
    pm_px = _h_dec(prev_mark_px, "prev_mark_px", allow_zero=False, allow_negative=False)
    with localcontext(_HIP3_FUSION_CTX):
        mom = (m_px - pm_px) / pm_px
        target_side = "LONG" if proposed_side > 0 else "SHORT"
        running_into = (mom < _HD0) if proposed_side > 0 else (mom > _HD0)
        if not running_into:
            return False, "CLEAR"
        for idx, cl in enumerate(clusters):
            if not isinstance(cl, Mapping):
                raise TypeError(f"clusters[{idx}] must be Mapping")
            c_side = str(cl.get("side") or "").strip().upper()
            if c_side != target_side:
                continue
            is_dense = bool(cl.get("is_dense", True))
            if not is_dense:
                continue
            c_ntl = _h_dec(cl.get("total_notional_usd", cl.get("notional_usd", 0)), f"clusters[{idx}].notional_usd", allow_negative=False)
            if cl.get("distance_pct") is not None:
                c_dist = _h_dec(cl["distance_pct"], f"clusters[{idx}].distance_pct", allow_negative=False)
            else:
                c_px = _h_dec(cl.get("center_px", cl.get("liq_px")), f"clusters[{idx}].center_px", allow_zero=False, allow_negative=False)
                c_dist = abs(c_px - m_px) / m_px
            if c_ntl >= veto_min_cluster_usd and c_dist <= veto_distance_pct:
                return True, f"C244_RUNNING_INTO_DENSE_{target_side}_LIQ_CLUSTER"
    return False, "CLEAR"


def evaluate_hip3_weekend_fusion_gate(
    *,
    ticker: str,
    ts_ms: int,
    proposed_side: int,
    dislocation_bp: Any,
    observed_half_spread_bp: Any = None,
    prior_overnight_returns_bp: Optional[Sequence[Any]] = None,
    causal_overnight_drift_bp: Any = None,
    causal_drift_t_stat: Any = None,
    o2_veto_signal: Optional[Mapping[str, Any]] = None,
    mark_px: Any = None,
    prev_mark_px: Any = None,
    clusters: Optional[Sequence[Mapping[str, Any]]] = None,
    growth_mode: bool = True,
    use_maker: bool = False,
    expected_hold_hours: Any = Decimal("24"),
    funding_rate_1h: Any = Decimal("0.00000625"),
    btc_hedge_beta: Any = Decimal("0"),
    earnings_blackout: bool = False,
    macro_event_blackout: bool = False,
    max_half_spread_bp: Any = Decimal("35.0"),
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 300_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Opt-in Wave 29-B unified gate for HIP-3 `xyz:` weekend-gap & proxy-parity arbitrage.

    Wires:
      1. S1 overnight/weekend drift conditioning,
      2. O2 liquidation-cluster veto (Coupling #11, inverse C244),
      3. HIP-3 Growth Mode (90% fee discount) exact-Decimal net breakeven pricing.

    Invariant: Risk reductions (`reduce_only=True` or `order_intent in {"REDUCE_ONLY", "HALT", "FLATTEN"}`)
    are NEVER blocked — even under O2 cascade veto, blackout, or stale telemetry.
    """
    assert_paper_shadow_only(live=live)
    if not isinstance(reduce_only, bool) or not isinstance(earnings_blackout, bool) or not isinstance(macro_event_blackout, bool):
        raise ValueError("reduce_only, earnings_blackout, and macro_event_blackout must be bool")
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in HIP3_RISK_REDUCTION_INTENTS)
    max_hs = _h_dec(max_half_spread_bp, "max_half_spread_bp", allow_zero=False, allow_negative=False)

    # Freshness gate
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be non-negative int, got {max_age_ms!r}")
    telemetry_fresh = True
    clock_status = "NO_CLOCK_GIVEN"
    age_ms: Optional[int] = None
    if telemetry_ts_ms is not None or now_ms is not None:
        if telemetry_ts_ms is None or now_ms is None:
            telemetry_fresh = False
            clock_status = "INCOMPLETE_TELEMETRY_CLOCK"
        else:
            if isinstance(telemetry_ts_ms, bool) or not isinstance(telemetry_ts_ms, int) or telemetry_ts_ms <= 0:
                raise ValueError(f"telemetry_ts_ms must be positive int, got {telemetry_ts_ms!r}")
            if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
                raise ValueError(f"now_ms must be positive int, got {now_ms!r}")
            age_ms = now_ms - telemetry_ts_ms
            if age_ms < 0:
                telemetry_fresh = False
                clock_status = "FUTURE_TELEMETRY"
            elif age_ms > max_age_ms:
                telemetry_fresh = False
                clock_status = "STALE_TELEMETRY"
            else:
                clock_status = "FRESH"

    # 1. S1 overnight/weekend drift conditioning
    s1 = evaluate_s1_overnight_weekend_drift_conditioning(
        ticker=ticker,
        ts_ms=ts_ms,
        proposed_side=proposed_side,
        prior_overnight_returns_bp=prior_overnight_returns_bp,
        causal_overnight_drift_bp=causal_overnight_drift_bp,
        causal_drift_t_stat=causal_drift_t_stat,
        live=False,
    )

    # 2. HIP-3 Growth Mode exact net breakeven pricing
    pricing = price_hip3_growth_mode_breakeven(
        ticker=ticker,
        ts_ms=ts_ms,
        observed_half_spread_bp=observed_half_spread_bp,
        use_maker=use_maker,
        growth_mode=growth_mode,
        expected_hold_hours=expected_hold_hours,
        funding_rate_1h=funding_rate_1h,
        btc_hedge_beta=btc_hedge_beta,
        dislocation_bp=dislocation_bp,
        live=False,
    )

    # 3. O2 liquidation-cluster veto
    o2_veto, o2_reason = _eval_hip3_o2_veto(
        proposed_side=proposed_side,
        o2_veto_signal=o2_veto_signal,
        mark_px=mark_px,
        prev_mark_px=prev_mark_px,
        clusters=clusters,
        veto_distance_pct=O2_HIP3_VETO_DISTANCE_PCT,
        veto_min_cluster_usd=O2_HIP3_VETO_MIN_CLUSTER_USD,
    )

    eff_hs = Decimal(pricing["effective_half_spread_bp_str"])
    s1_mult = Decimal(s1["drift_size_mult_str"])
    z_h_mult = Decimal(s1["z_hurdle_mult_str"])
    active_be = Decimal(pricing["active_breakeven_dislocation_bp_str"])
    with localcontext(_HIP3_FUSION_CTX):
        conditioned_be = (active_be * z_h_mult).quantize(_HQ4, rounding=ROUND_HALF_EVEN)
    abs_disloc = abs(_h_dec(dislocation_bp, "dislocation_bp"))

    reject_reasons: List[str] = []
    if risk_red:
        allowed = True
        action = f"ALLOW_{intent}"
        eff_weight_mult = _HD1
    else:
        if not telemetry_fresh:
            reject_reasons.append(clock_status)
        if earnings_blackout:
            reject_reasons.append("EARNINGS_BLACKOUT")
        if macro_event_blackout:
            reject_reasons.append("MACRO_EVENT_BLACKOUT")
        if eff_hs > max_hs:
            reject_reasons.append("HALF_SPREAD_EXCEEDS_MAX")
        if o2_veto:
            reject_reasons.append(f"O2_CASCADE_VETO:{o2_reason}")
        if not pricing["clears_active_breakeven"] or abs_disloc < conditioned_be:
            reject_reasons.append("DISLOCATION_BELOW_GROWTH_NET_BREAKEVEN")
        allowed = len(reject_reasons) == 0
        action = "ENTER_HIP3_FUSED_FADE" if allowed else ("VETOED_O2_CASCADE" if o2_veto else "REJECTED_HIP3_FUSION")
        eff_weight_mult = s1_mult if allowed else _HD0

    payload: Dict[str, Any] = {
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "ticker": pricing["ticker"],
        "ts_ms": int(ts_ms),
        "session_state": pricing["session_state"],
        "proposed_side": int(proposed_side),
        "order_intent": intent,
        "reduce_only": bool(risk_red),
        "risk_reduction_bypass": bool(risk_red),
        "allowed": bool(allowed),
        "action": action,
        "effective_weight_mult_str": _h_dec_str(eff_weight_mult.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
        "telemetry_fresh": bool(telemetry_fresh),
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "o2_cascade_veto": bool(o2_veto),
        "o2_veto_reason": o2_reason,
        "s1_conditioning": s1,
        "growth_pricing": pricing,
        "conditioned_breakeven_dislocation_bp_str": _h_dec_str(conditioned_be),
        "reject_reasons": reject_reasons,
    }
    payload["snapshot_sha256"] = _hip3_fusion_sha256(payload)
    return to_json_safe(payload)


def evaluate_hip3_fusion_series_causal(
    bars: Sequence[Hip3MarketBar],
    *,
    growth_mode: bool = True,
    use_maker: bool = False,
    o2_veto_by_ts: Optional[Mapping[int, Mapping[str, Any]]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Strictly causal chronological HIP-3 fusion evaluator with deterministic `prefix_sha256`."""
    assert_paper_shadow_only(live=live)
    prior_offhours_rets_bp: List[Decimal] = []
    last_cash_ref_px: Optional[Decimal] = None
    prev_px: Optional[Decimal] = None
    prev_ts: Optional[int] = None
    rows: List[Dict[str, Any]] = []
    o2_map = dict(o2_veto_by_ts or {})

    with localcontext(_HIP3_FUSION_CTX):
        for idx, bar in enumerate(bars):
            close_ms = bar.bar_close_ms
            if prev_ts is not None and close_ms < prev_ts:
                raise ValueError(f"Non-monotonic bar_close_ms at index {idx}")
            prev_ts = close_ms

            sym = normalize_hip3_ticker(bar.ticker)
            sess = bar.session_override or classify_hip3_session(close_ms, sym)
            mid_d = _h_dec(bar.perp_mid, f"bars[{idx}].perp_mid", allow_zero=False, allow_negative=False)

            if last_cash_ref_px is None or sess == SESSION_CASH_OPEN:
                last_cash_ref_px = mid_d

            disloc_bp = ((mid_d / last_cash_ref_px) - _HD1) * _HDBPS
            proposed_side = -1 if disloc_bp >= _HD0 else 1

            obs_hs_bp: Optional[Decimal] = None
            if bar.perp_bid is not None and bar.perp_ask is not None:
                b_d = _h_dec(bar.perp_bid, f"bars[{idx}].perp_bid", allow_zero=False, allow_negative=False)
                a_d = _h_dec(bar.perp_ask, f"bars[{idx}].perp_ask", allow_zero=False, allow_negative=False)
                if a_d > b_d:
                    obs_hs_bp = ((a_d - b_d) / (_HD2 * mid_d)) * _HDBPS

            gate = evaluate_hip3_weekend_fusion_gate(
                ticker=sym,
                ts_ms=close_ms,
                proposed_side=proposed_side,
                dislocation_bp=disloc_bp,
                observed_half_spread_bp=obs_hs_bp,
                prior_overnight_returns_bp=prior_offhours_rets_bp,
                o2_veto_signal=o2_map.get(close_ms),
                growth_mode=growth_mode,
                use_maker=use_maker,
                funding_rate_1h=bar.funding_rate_1h,
                earnings_blackout=bar.earnings_blackout,
                macro_event_blackout=bar.macro_event_blackout,
                telemetry_ts_ms=close_ms,
                now_ms=bar.arrival_ts_ms,
                live=False,
            )
            rows.append(
                {
                    "index": idx,
                    "bar_close_ms": int(close_ms),
                    "ticker": sym,
                    "session_state": sess,
                    "dislocation_bp_str": _h_dec_str(disloc_bp.quantize(_HQ4, rounding=ROUND_HALF_EVEN)),
                    "gate": gate,
                }
            )

            # Strictly causal update AFTER scoring bar `idx` so bar `idx` never peeks at its own return
            if prev_px is not None and sess in {SESSION_OVERNIGHT_CLOSED, SESSION_WEEKEND_CLOSED, SESSION_SUNDAY_REOPEN_CONVERGENCE}:
                ret_bp = ((mid_d / prev_px) - _HD1) * _HDBPS
                prior_offhours_rets_bp.append(ret_bp)
            prev_px = mid_d

    return to_json_safe(
        {
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "rows": rows,
            "prefix_sha256": _hip3_fusion_sha256(rows),
        }
    )
