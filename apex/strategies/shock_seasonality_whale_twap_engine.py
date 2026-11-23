"""APEX Wave 17 Engine #9 — Shock-Resilience Cross-Section, Calendar/Seasonality Clock,
TWAP Meta-Order Lifecycle & Smart-Money Vault/Whale Flow Engine.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §5, §6)
================================================================================

1. Constitutional Safety, Provenance & Purity Boundaries
   - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
   - ``LIVE_ORDER_CAPABLE = False`` / ``live_order_capable = False``
   - ``FEE_SCHEDULE_VERIFIED = False`` (venue base-tier rates from
     ``apex/venue_profiles.py`` remain unverified against live account tiers)
   - ``CANDIDATE_STATUS = "UNREGISTERED_RESEARCH_CANDIDATE"``
   - ``ADVISORY_ONLY = True``
   - Calling any simulation or summary entry point with ``live=True`` or a
     non-paper execution mode fails closed immediately with ``PermissionError``.
   - 100% pure Python standard library at top level (optional lazy ``pandas``
     import strictly isolated inside ``load_shock_whale_panel_from_disk(root)``).
     Zero network calls, zero ``datetime.now()`` / wall-clock reads inside pure
     signal or simulation functions, zero credentials, strict RFC-8259 JSON
     (``json.dumps(..., allow_nan=False)`` with ``-0.0`` normalized to ``0.0``).

2. Clock Domains, Open-Labelled Bars & Arrival Latency (§0.2, §2, §6.1)
   - All timestamps are naive UTC integer milliseconds.
   - Bars are open-labelled: bar ``t`` with open ``open_ts_ms[t]`` and duration
     ``bar_duration_hours`` closes at:
       event_ts_ms[t] = open_ts_ms[t] + round(bar_duration_hours * 3_600_000)
   - Data arrival timestamp satisfies ``arrival_ts_ms[t] >= event_ts_ms[t]``.
   - Causal visibility at evaluation clock ``decision_ts_ms`` (default
     ``arrival_ts_ms[t]``):
       * Unarrived data (``arrival_ts_ms[t] > decision_ts_ms``) -> fail closed.
       * Stale data (``decision_ts_ms - event_ts_ms[t] > max_staleness_ms``,
         default ``48h`` daily) -> fail closed (emit zero target weights).
       * Clock skew (``|clock_skew_ms| > 5_000 ms``) -> fail closed.
       * Non-monotonic ``event_ts_ms`` raises ``ValueError``.
       * Non-finite (``NaN``/``±Inf``), boolean-as-number, or non-positive
         prices fail closed on that coin/bar without contaminating state.
   - Signal lag convention: weights ``w(t)`` computed strictly from observations
     ``<= t`` execute at bar ``t`` close and become ``held(t + 1 + signal_lag)``,
     earning bar ``t + 1 + signal_lag`` price return and funding.

3. Four Strictly Causal Orthogonal Institutional Sleeves
   All four sleeves output exact dollar-neutral (``|sum_c w_c| <= 1e-10``),
   inverse-volatility-weighted, mainnet-pilot-capped (``|w_c| <= 0.05``) coin
   weight vectors computed solely from information at bars ``<= t``:

   (S1) ``shock_cross_resilience_continuation`` (C244 / ``apex/shock_cross.py``):
        - Trigger at bar ``t`` when BTC suffers a sharp drawdown shock:
            r_BTC(t) = ln(close_BTC(t) / close_BTC(t - 1)) <= theta_shock
          where ``theta_shock = ln(1 - 0.035)`` on daily bars (``>= 12h``) or
          ``ln(1 - 0.025)`` on hourly bars (``< 12h``), respecting cooldown
          ``t - last_shock_t > shock_cooldown_bars``.
        - Cross-sectional resilience at ``t_shock`` across eligible non-BTC
          alts with causal trailing log-return volatility ``sigma_c(t) > 0``:
            resilience_c = ln(close_c(t_shock) / close_c(t_shock - 1))
        - Fixed continuation sign (NEVER blind dip-buying breakers):
            * LONG top-tercile ``k = n // 3`` most resilient coins
              (highest ``resilience_c``, less leverage to liquidate).
            * SHORT bottom-tercile ``k = n // 3`` hardest-breaking coins
              (lowest ``resilience_c``, ongoing cascade overhang).
        - Inverse-volatility weights ``1 / max(sigma_c, vol_floor)`` within each
          leg, held constant for ``shock_hold_bars`` bars (default 3 daily / 12
          hourly), projected onto exact dollar-neutral ``|w_c| <= 0.05`` box.

   (S2) ``calendar_clock_seasonality_alpha``:
        - Combines four orthogonal calendar & funding-clock mechanisms:
          (a) **US & Asia Equity-Holiday Fade (``holiday_fade``):**
              Pure-stdlib deterministic NYSE + Asia (JPX/KRX/HKEX/CN) exchange
              holiday calendars (2020-2028). When bar ``t`` is inside or exiting
              a holiday closure window and a coin drifted ``|r_closure_c(t)| >=
              holiday_drift_thresh``, fade the thin-book holiday drift
              (``-sign(r_closure_c) * z_drift_c``).
          (b) **Turn-of-Month (TOM) & Day-of-Week (DOW) Institutional Flow:**
              TOM window (last 2 / first 2 calendar days of UTC month) tilts
              long high-liquidity trailing-strength leaders vs lagging small
              alts; DOW session cycle captures Monday/Tuesday institutional
              re-allocation vs Friday/weekend thin-book mean-reversion.
          (c) **Funding-Clock Peak-Skip:**
              Computes venue-clock annualized funding:
                ann_f_c = rate_per_interval * (24 / interval_h) * 365
              and trailing 30-bar causal funding z-score ``z_f_c(t)``. Whenever
              a new long entry faces crowded positive funding spike
              (``ann_f_c >= funding_peak_skip_ann`` or ``z_f_c >= 2.25``) or a
              new short entry faces crowded negative funding spike, the new
              crowded entry is skipped (risk-reducing exits are NEVER blocked).
          (d) **Rebalance-Clock Offset (vs 00:00 UTC wall):**
              Shifting rebalance timing by ``rebalance_clock_offset_h`` (default
              ``+2h`` off midnight UTC) avoids the 00:00 UTC systematic
              crowding surcharge (``midnight_crowding_bp = 1.0 bp`` when offset
              is 0, ``0.0 bp`` when offset != 0), itemized explicitly alongside
              full taker fees and slippage.

   (S3) ``twap_metaorder_lifecycle_alpha``:
        - Detects institutional TWAP meta-order execution footprints from
          ``data/hourly/features`` (``taker``, ``qvol``) or causal OHLCV
          close-location proxy:
            imbal_c(t) = clamp(2 * taker_buy_qvol_c(t) / qvol_c(t) - 1, -1, 1)
            range_c(t) = max((high_c(t) - low_c(t)) / close_c(t), 1e-4)
            rel_vol_c(t) = qvol_c(t) / mean_20(qvol_c, <= t)
            compression_c(t) = rel_vol_c(t) / (range_c(t) / median_20(range_c, <= t))
        - Multi-bar directional persistence over trailing window ``L = 4``:
            persist_c(t) = sign_consistency_L * mean(|imbal|) * ln(1 + compression)
        - **Phase A (Active Impact Riding):** when ``|persist_c(t)| >=
          twap_active_thresh`` and ``rel_vol_c(t) >= twap_min_rel_vol`` and
          cumulative run impact ``< twap_exhaustion_z * sigma_c(t)``, align
          with the forced mechanical flow (``+sign(persist_c)``).
        - **Phase B (Post-Completion Exhaustion Fade):** when bar ``t - 1`` had
          an active TWAP run whose cumulative price impact reached
          ``>= twap_impact_z * sigma_c(t - 1)`` AND bar ``t`` terminates the
          flow (``|imbal_c(t)| < twap_stop_imbal`` or sign flip or sharp volume
          drop), fade the temporary impact (``-sign(run_dir)``) for
          ``twap_fade_hold_bars`` bars.

   (S4) ``smart_money_vault_whale_flow``:
        - Tracks two strictly causal on-chain/venue flow streams plus explicit
          ``whale_exit`` contrarian unwind protection:
          (a) **Smart-Money Vault & Top-Wallet Flow:** causal 3-bar EMA of
              ``smart_whale_net_flow_usd / adv_30d`` standardized via causal
              trailing 30-bar z-score ``z_whale_c(t)``, amplified when
              accumulating against crowded retail funding and dampened when
              chasing crowded funding.
          (b) **Lagged HLP Inventory Imbalance:** lagged ``hlp_net_ntl_usd``
              (``t - hlp_lag_bars``, default 1-bar publication latency)
              normalized by causal 30-bar ADV.
          (c) **Explicit Whale-Exit Contrarian Warning (``apex/whale_exit.py``):**
              Whenever ``smart_whale_holders_c(t - 1) >= whale_exit_min_holders``
              (default 5) and crowded longs unwind >= 50% in one bar
              (``pos(t - 1) >= 0.25`` and ``pos(t) <= 0.50 * pos(t - 1)``) or
              crowded shorts cover >= 50%, emit an explicit ``WhaleExitWarning``,
              flip that coin contrarian, and halve correlated exposed positions
              in the sleeve using strictly causal trailing 30-bar correlations.

4. Central-Book Consolidation, No-Mid-Fill Execution & Exact Decimal NAV
   - Target central book:
       w_raw_c(t) = sum_{s in 1..4} budget_s * w_{s, c}(t)
     projected onto ``{|w_c| <= 0.05, |sum_c w_c| <= 1e-10, sum_c |w_c| <= 2.0}``.
   - Internal netting savings:
       turn_unnetted(t) = sum_s sum_c |budget_s * (w_{s,c}(t) - w_{s,c}(t-1))|
       turn_netted(t)   = sum_c |w_net_c(t) - w_net_c(t-1)|
       turn_saved(t)    = max(0, turn_unnetted(t) - turn_netted(t))
   - No-mid-fill venue execution costs per traded side (scaled by ``cost_mult``):
       fee_bp(c)        = 4.5 (Hyperliquid) or 5.0 (Binance)
       slip_bp(c, t)    = 2.0 if coin in causal trailing-30d top-10 ADV else 6.0
       spread_bp(c, t)  = half_spread_bp(c, t)
       crowd_bp(t)      = 1.0 if rebalance_clock_offset_h == 0 else 0.0
       total_side_bp    = (fee_bp + slip_bp + spread_bp + crowd_bp) * cost_mult
   - Funding sign convention (§1.1): positive funding means longs pay shorts:
       funding_pnl_t = -sum_c held_c(t) * funding_daily_c(t)
   - Minimum order notional ``$10`` and bar participation cap ``max_bar_participation``
     NEVER block risk-reducing closes or drawdown flattens.
   - Exact ``decimal.Decimal`` (``ROUND_HALF_UP``, cent-level ``$0.01``) NAV
     conservation identity guaranteed identically on every bar:
       NAV_final - (NAV_0 + sum(price_pnl) + sum(funding_pnl) - sum(fee) - sum(slip_spread)) == Decimal("0.00")
================================================================================
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field, replace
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
# 0. Constitutional Safety, Venue & Statistical Discipline Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True

SCHEMA_VERSION: str = "APEX_WAVE17_SHOCK_SEASONALITY_WHALE_TWAP_V1"
SUMMARY_DOMAIN_TAG: str = "APEX_WAVE17_ENGINE9_SHOCK_SEASONALITY_WHALE_TWAP_V1"

SLEEVE_SHOCK: str = "shock_cross_resilience_continuation"
SLEEVE_CALENDAR: str = "calendar_clock_seasonality_alpha"
SLEEVE_TWAP: str = "twap_metaorder_lifecycle_alpha"
SLEEVE_WHALE: str = "smart_money_vault_whale_flow"

SLEEVE_NAMES: Tuple[str, ...] = (
    SLEEVE_SHOCK,
    SLEEVE_CALENDAR,
    SLEEVE_TWAP,
    SLEEVE_WHALE,
)

# Venue fee & slippage baselines (docs/GROUND_TRUTH.md §1.1-1.2; unverified base tier)
HL_PERP_TAKER_BP: float = 4.5
HL_PERP_MAKER_BP: float = 1.5
BINANCE_PERP_TAKER_BP: float = 5.0
BINANCE_PERP_MAKER_BP: float = 2.0
SLIP_TOP10_BP: float = 2.0
SLIP_NON_TOP10_BP: float = 6.0
DEFAULT_TOP10_HALF_SPREAD_BP: float = 1.5
DEFAULT_ALT_HALF_SPREAD_BP: float = 3.0
MIDNIGHT_CROWDING_SURCHARGE_BP: float = 1.0
MIN_ORDER_USD: float = 10.0

# Mainnet pilot risk caps (docs/GROUND_TRUTH.md §4)
MAINNET_MAX_COIN_WEIGHT: float = 0.05
MAINNET_MAX_GROSS_LEVERAGE: float = 2.0

# Clock & staleness limits (docs/GROUND_TRUTH.md §2, §6.1)
MS_PER_SECOND: int = 1_000
MS_PER_HOUR: int = 3_600_000
MS_PER_DAY: int = 86_400_000
MAX_CLOCK_SKEW_MS: int = 5_000
MAX_DAILY_STALENESS_MS: int = 48 * MS_PER_HOUR

# Firm-wide statistical skepticism constants (docs/GROUND_TRUTH.md §5; apex/trials.py)
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0
BP_DIVISOR: float = 10_000.0

# Almgren-Chriss & Stress defaults (AGENTS.md §1; apex/fund/benchmark_certifier.py)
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

_EPS: float = 1e-12
_CENT: Decimal = Decimal("0.01")
_DEC_ZERO: Decimal = Decimal("0.00")
_STD_NORM = statistics.NormalDist(0.0, 1.0)


# ---------------------------------------------------------------------------
# 1. Pure-Stdlib Deterministic US & Asia Equity Holiday Calendars (2020-2028)
# ---------------------------------------------------------------------------
# Built strictly from published NYSE / JPX / KRX / HKEX / CN holiday calendars
# (apex/venue_calendar.py, apex/holiday_fade.py) plus deterministic US federal
# market holiday rules for historical years 2020-2025.
ASIA_MAJOR_HOLIDAYS: frozenset[str] = frozenset({
    # 2020-2025 major Lunar New Year, Golden Week, Chuseok, National Day, Year-End
    "2020-01-01", "2020-01-24", "2020-01-27", "2020-05-04", "2020-05-05", "2020-10-01", "2020-10-02", "2020-12-31",
    "2021-01-01", "2021-02-11", "2021-02-12", "2021-05-03", "2021-05-04", "2021-05-05", "2021-09-20", "2021-09-21",
    "2021-10-01", "2021-10-04", "2021-12-31",
    "2022-01-03", "2022-01-31", "2022-02-01", "2022-02-02", "2022-05-03", "2022-05-04", "2022-05-05", "2022-09-09",
    "2022-09-12", "2022-10-03", "2022-10-04", "2022-12-30",
    "2023-01-02", "2023-01-23", "2023-01-24", "2023-05-03", "2023-05-04", "2023-05-05", "2023-09-28", "2023-09-29",
    "2023-10-02", "2023-10-03", "2023-12-29",
    "2024-01-01", "2024-01-02", "2024-02-09", "2024-02-12", "2024-05-03", "2024-05-06", "2024-09-16", "2024-09-17",
    "2024-10-01", "2024-10-02", "2024-12-31",
    "2025-01-01", "2025-01-02", "2025-01-28", "2025-01-29", "2025-01-30", "2025-04-04", "2025-05-01", "2025-05-05",
    "2025-05-06", "2025-10-01", "2025-10-02", "2025-10-06", "2025-10-07", "2025-12-31",
    # 2026-2028 aligned with apex/holiday_fade.py
    "2026-01-01", "2026-01-02", "2026-02-16", "2026-02-17", "2026-02-18", "2026-04-06", "2026-05-01", "2026-05-04",
    "2026-05-05", "2026-09-24", "2026-09-25", "2026-10-01", "2026-10-02", "2026-11-23", "2026-12-25", "2026-12-31",
    "2027-01-01", "2027-01-11", "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11", "2027-02-12",
    "2027-03-01", "2027-03-26", "2027-03-29", "2027-04-05", "2027-04-29", "2027-05-03", "2027-05-04", "2027-05-05",
    "2027-05-13", "2027-06-09", "2027-07-01", "2027-07-19", "2027-08-11", "2027-08-16", "2027-09-14", "2027-09-15",
    "2027-09-16", "2027-09-20", "2027-09-23", "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06", "2027-10-07",
    "2027-10-08", "2027-10-11", "2027-11-03", "2027-11-23", "2027-12-27", "2027-12-31", "2028-01-03",
})

US_NYSE_HOLIDAYS: frozenset[str] = frozenset({
    "2020-01-01", "2020-01-20", "2020-02-17", "2020-04-10", "2020-05-25", "2020-07-03", "2020-09-07", "2020-11-26", "2020-12-25",
    "2021-01-01", "2021-01-18", "2021-02-15", "2021-04-02", "2021-05-31", "2021-07-05", "2021-09-06", "2021-11-25", "2021-12-24",
    "2022-01-17", "2022-02-21", "2022-04-15", "2022-05-30", "2022-06-20", "2022-07-04", "2022-09-05", "2022-11-24", "2022-12-26",
    "2023-01-02", "2023-01-16", "2023-02-20", "2023-04-07", "2023-05-29", "2023-06-19", "2023-07-04", "2023-09-04", "2023-11-23", "2023-12-25",
    "2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27", "2024-06-19", "2024-07-04", "2024-09-02", "2024-11-28", "2024-12-25",
    "2025-01-01", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26", "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25",
    # 2026-2027 aligned with apex/venue_calendar.py
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19", "2028-07-04", "2028-09-04", "2028-11-23", "2028-12-25",
})

ALL_EQUITY_HOLIDAYS: frozenset[str] = US_NYSE_HOLIDAYS | ASIA_MAJOR_HOLIDAYS


# 7 Canonical Historical Crypto Crises (AGENTS.md §1 & benchmark_certifier.py)
CRISIS_SCENARIO_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "id": "2020-03",
        "name": "black_thursday_2020",
        "label": "2020-03 COVID Black Thursday",
        "btc_shock_total": -0.48,
        "spread_mult": 6.0,
        "funding_shift": -0.0020,
        "broken_coins": ("WIF", "DOGE", "APT", "SUI"),
        "break_drift_per_bar": -0.075,
        "resilient_coins": ("ETH", "SOL", "LINK", "AAVE"),
        "vol_mult": 3.0,
    },
    {
        "id": "2021-05",
        "name": "may_2021_liquidation_crash",
        "label": "2021-05 Leverage Liquidation Cascade",
        "btc_shock_total": -0.42,
        "spread_mult": 4.5,
        "funding_shift": -0.0018,
        "broken_coins": ("DOGE", "OP", "ARB", "WIF"),
        "break_drift_per_bar": -0.065,
        "resilient_coins": ("ETH", "SOL", "HYPE", "LINK"),
        "vol_mult": 2.7,
    },
    {
        "id": "2022-05",
        "name": "luna_ust_contagion_2022",
        "label": "2022-05 LUNA/UST Structural Depeg",
        "btc_shock_total": -0.35,
        "spread_mult": 5.5,
        "funding_shift": -0.0022,
        "broken_coins": ("AVAX", "NEAR", "APT", "JUP"),
        "break_drift_per_bar": -0.095,
        "resilient_coins": ("ETH", "LINK", "AAVE", "HYPE"),
        "vol_mult": 3.2,
    },
    {
        "id": "2022-11",
        "name": "ftx_venue_insolvency_2022",
        "label": "2022-11 FTX Insolvency & SOL Contagion",
        "btc_shock_total": -0.26,
        "spread_mult": 5.0,
        "funding_shift": -0.0025,
        "broken_coins": ("SOL", "JUP", "WIF", "APT"),
        "break_drift_per_bar": -0.090,
        "resilient_coins": ("ETH", "AAVE", "LINK", "PENDLE"),
        "vol_mult": 2.9,
    },
    {
        "id": "2023-03",
        "name": "usdc_depeg_2023",
        "label": "2023-03 SVB / USDC Depeg & Liquidity Crunch",
        "btc_shock_total": -0.18,
        "spread_mult": 4.0,
        "funding_shift": -0.0012,
        "broken_coins": ("OP", "ARB", "NEAR", "DOGE"),
        "break_drift_per_bar": -0.055,
        "resilient_coins": ("ETH", "SOL", "AAVE", "HYPE"),
        "vol_mult": 2.3,
    },
    {
        "id": "2024-08",
        "name": "yen_carry_shock_2024",
        "label": "2024-08 Yen Carry Cross-Asset Unwind",
        "btc_shock_total": -0.24,
        "spread_mult": 4.0,
        "funding_shift": -0.0014,
        "broken_coins": ("WIF", "SUI", "PENDLE", "OP"),
        "break_drift_per_bar": -0.060,
        "resilient_coins": ("SOL", "HYPE", "LINK", "AVAX"),
        "vol_mult": 2.5,
    },
    {
        "id": "2025-10",
        "name": "hl_adl_cascade_2025",
        "label": "2025-10 Perp ADL & Spread Explosion",
        "btc_shock_total": -0.32,
        "spread_mult": 7.5,
        "funding_shift": -0.0030,
        "broken_coins": ("WIF", "DOGE", "JUP", "ARB"),
        "break_drift_per_bar": -0.085,
        "resilient_coins": ("HYPE", "ETH", "AAVE", "LINK"),
        "vol_mult": 3.4,
    },
)


# ---------------------------------------------------------------------------
# 2. Pure-Stdlib Validation, Decimal & Strict JSON Helpers
# ---------------------------------------------------------------------------
def assert_paper_shadow_only(*, live: bool = False, execution_mode: str = EXECUTION_MODE) -> None:
    """Constitutional fail-closed guard prohibiting live order submission."""
    if live:
        raise PermissionError(
            "shock_seasonality_whale_twap_engine is strictly PAPER_SHADOW_ONLY "
            "(LIVE_ORDER_CAPABLE=False); live=True is refused."
        )
    if execution_mode != EXECUTION_MODE:
        raise PermissionError(
            f"Unsupported execution_mode={execution_mode!r}; only {EXECUTION_MODE!r} is permitted."
        )


def _ensure_finite(value: Any, name: str = "value") -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite real number, got {value!r}")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        out = float(value)
    else:
        try:
            out = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be numeric, got {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
    return 0.0 if out == 0.0 else out


def _clean_float(value: Any, digits: int = 8) -> float:
    x = _ensure_finite(value, "float")
    r = round(x, digits)
    return 0.0 if r == 0.0 else r


def _to_dec(value: Union[float, int, Decimal, str], name: str = "value") -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be finite numeric, got {value!r}")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        d = Decimal(str(value))
    elif isinstance(value, str):
        try:
            d = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    else:
        raise ValueError(f"{name} unsupported numeric type {type(value).__name__}")
    if not d.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    return d


def _q_cent(value: Union[float, int, Decimal, str]) -> Decimal:
    d = _to_dec(value, "usd").quantize(_CENT, rounding=ROUND_HALF_UP)
    return _DEC_ZERO if d == _DEC_ZERO else d


def to_json_safe(obj: Any) -> Any:
    """Recursively convert to strict RFC-8259 JSON-safe primitives (no NaN/Inf/-0.0)."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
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
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(x) for x in obj]
    return str(obj)


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize canonical strict RFC-8259 JSON with allow_nan=False."""
    return json.dumps(
        to_json_safe(obj),
        sort_keys=True,
        separators=(",", ":") if indent is None else None,
        indent=indent,
        allow_nan=False,
    )


def annualize_funding_rate(rate_per_interval: float, interval_h: int) -> float:
    """Normalize venue funding rate to simple annualized rate on a 365-day year.

    Per docs/GROUND_TRUTH.md §1.2 and apex/venue_profiles.py:
        annualized = rate * (24 / interval_h) * 365
    Never compare raw funding rates across venues with different intervals.
    """
    r = _ensure_finite(rate_per_interval, "rate_per_interval")
    if isinstance(interval_h, bool) or not isinstance(interval_h, int) or interval_h <= 0 or 24 % interval_h != 0:
        raise ValueError(f"interval_h must be a positive divisor of 24, got {interval_h!r}")
    return r * (24.0 / float(interval_h)) * DAYS_PER_YEAR


def _parse_utc_date(date_str: str) -> date:
    return date.fromisoformat(date_str[:10])


def _date_to_open_ts_ms(d: date) -> int:
    dt = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _sample_mean_std(values: Sequence[float]) -> Tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mu = math.fsum(values) / n
    if n < 2:
        return mu, 0.0
    var = math.fsum((x - mu) ** 2 for x in values) / (n - 1)
    return mu, math.sqrt(max(var, 0.0))


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _venue_taker_bp(venue: str, cfg: "ShockSeasonalityWhaleConfig") -> float:
    v = venue.lower().strip()
    if v == "binance":
        return cfg.binance_taker_bp
    return cfg.hl_taker_bp


# ---------------------------------------------------------------------------
# 3. Data Contracts & Configuration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CoinBar:
    """Single open-labelled bar for one perpetual instrument."""

    date: str
    open_ts_ms: int
    event_ts_ms: int
    arrival_ts_ms: int
    open: float
    high: float
    low: float
    close: float
    qvol_usd: float
    taker_buy_qvol_usd: float = 0.0
    trades: float = 0.0
    funding_daily: float = 0.0            # sum of funding settlements in UTC day; positive = longs pay
    funding_interval_h: int = 1           # 1 for Hyperliquid, 8 for Binance
    hlp_net_ntl_usd: float = 0.0          # HLP vault net notional USD (positive = HLP long)
    smart_whale_net_flow_usd: float = 0.0 # Top ranked smart-money vaults/wallets net flow USD
    smart_whale_pos_ratio: float = 0.0    # Mean skill-weighted position/AV ratio in [-3, +3]
    smart_whale_holders: int = 0          # Distinct ranked smart-money holders of this coin
    half_spread_bp: float = DEFAULT_ALT_HALF_SPREAD_BP
    venue: str = "hyperliquid"


@dataclass(frozen=True)
class ShockWhalePanel:
    """Aligned multi-coin panel with explicit open/close/arrival UTC timestamps."""

    dates: Tuple[str, ...]
    open_ts_ms: Tuple[int, ...]
    event_ts_ms: Tuple[int, ...]
    arrival_ts_ms: Tuple[int, ...]
    coins: Tuple[str, ...]
    bar_duration_hours: float
    bars_by_coin: Mapping[str, Tuple[CoinBar, ...]]
    venue_by_coin: Mapping[str, str]
    provenance: str = "OFFLINE_FIXTURE"
    data_sources: Tuple[str, ...] = ()
    clock_skew_ms: int = 0
    min_history_days: int = 1

    def __post_init__(self) -> None:
        n = len(self.dates)
        if n < 2:
            raise ValueError(f"ShockWhalePanel requires at least 2 bars, got {n}")
        if isinstance(self.min_history_days, bool) or not isinstance(self.min_history_days, int) or self.min_history_days < 1:
            raise ValueError(f"min_history_days must be an int >= 1, got {self.min_history_days!r}")
        if not (len(self.open_ts_ms) == len(self.event_ts_ms) == len(self.arrival_ts_ms) == n):
            raise ValueError("Panel timestamp arrays must match len(dates)")
        if self.bar_duration_hours <= 0.0 or not math.isfinite(self.bar_duration_hours):
            raise ValueError(f"bar_duration_hours must be positive finite, got {self.bar_duration_hours!r}")
        for i in range(1, n):
            if self.event_ts_ms[i] <= self.event_ts_ms[i - 1]:
                raise ValueError(
                    f"Non-monotonic event_ts_ms at bar {i}: {self.event_ts_ms[i]} <= {self.event_ts_ms[i - 1]}"
                )
        for c in self.coins:
            if c not in self.bars_by_coin:
                raise ValueError(f"Coin {c!r} missing from bars_by_coin")
            if len(self.bars_by_coin[c]) != n:
                raise ValueError(f"Coin {c!r} bar count {len(self.bars_by_coin[c])} != {n}")


@dataclass(frozen=True)
class WhaleExitWarning:
    """Explicit contrarian unwind warning emitted when ranked whales cut crowded exposure."""

    date: str
    bar_idx: int
    coin: str
    side: int                # +1 = crowded long unwind; -1 = crowded short cover
    prev_pos_ratio: float
    cur_pos_ratio: float
    cut_fraction: float
    holders: int
    correlated_coins_cut: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "date": self.date,
            "bar_idx": int(self.bar_idx),
            "coin": self.coin,
            "side": int(self.side),
            "prev_pos_ratio": _clean_float(self.prev_pos_ratio, 6),
            "cur_pos_ratio": _clean_float(self.cur_pos_ratio, 6),
            "cut_fraction": _clean_float(self.cut_fraction, 4),
            "holders": int(self.holders),
            "correlated_coins_cut": list(self.correlated_coins_cut),
        }


@dataclass(frozen=True)
class ShockSeasonalityWhaleConfig:
    """Pre-registered parameters for Wave 17 Engine #9 (4 sleeves + central book)."""

    # Sleeve 1: Shock-Resilience Cross-Section Continuation (C244 / shock_cross)
    btc_coin: str = "BTC"
    shock_threshold_daily: float = 0.035      # r_BTC <= -3.5% on daily bars
    shock_threshold_hourly: float = 0.025     # r_BTC <= -2.5% on hourly bars
    shock_cooldown_bars: int = 1              # min bars between distinct shock triggers
    shock_hold_bars: int = 3                  # hold continuation basket for 3 bars
    shock_min_coins: int = 6                  # min eligible alts to form terciles
    shock_target_gross: float = 0.60

    # Sleeve 2: Calendar/Seasonality Clock + Funding-Clock Peak-Skip + Rebalance Offset
    holiday_drift_thresh: float = 0.012       # >= 1.2% closure drift triggers holiday fade
    holiday_fade_weight: float = 0.65
    tom_flow_weight: float = 0.45
    dow_flow_weight: float = 0.20
    dow_z_thresh: float = 1.25                # require >= 1.25 sigma overextension for weekend fade
    funding_peak_skip_ann: float = 0.40       # skip crowded entries when |ann funding| >= 40%/yr
    funding_peak_skip_z: float = 2.25         # or causal trailing 30d funding z-score >= 2.25
    rebalance_clock_offset_h: int = 2         # +2h off 00:00 UTC wall avoids crowding surcharge
    midnight_crowding_bp: float = MIDNIGHT_CROWDING_SURCHARGE_BP
    calendar_deadband: float = 0.008
    calendar_target_gross: float = 0.45

    # Sleeve 3: TWAP Meta-Order Lifecycle Alpha
    twap_window: int = 4                      # multi-bar persistence window
    twap_active_thresh: float = 0.16          # persistence threshold to ride active TWAP
    twap_min_rel_vol: float = 1.05            # minimum relative volume vs 20d mean
    twap_impact_z: float = 0.85               # cumulative sigma impact to trigger exhaustion fade
    twap_exhaustion_z: float = 2.20           # cap active riding once impact gets overextended
    twap_stop_imbal: float = 0.06             # taker imbalance drop signaling completion
    twap_fade_hold_bars: int = 2
    twap_target_gross: float = 0.55

    # Sleeve 4: Smart-Money Vault & Whale Flow + Whale-Exit Contrarian Warning
    whale_ema_alpha: float = 0.25
    whale_hlp_blend: float = 0.30             # share of lagged HLP inventory vs vault/wallet flow
    hlp_lag_bars: int = 1                     # 1-bar publication latency on HLP stats
    whale_divergence_boost: float = 0.45      # boost when smart money opposes crowded retail funding
    whale_crowded_dampen: float = 0.35        # dampen when chasing crowded funding
    whale_exit_min_holders: int = 5           # apex/whale_exit.py MIN_HOLDERS = 5
    whale_exit_min_pos: float = 0.45          # crowded position ratio threshold
    whale_exit_cut_frac: float = 0.50         # >= 50% single-bar unwind triggers warning
    whale_exit_cooldown_bars: int = 5         # per-coin cooldown between whale-exit warnings
    whale_exit_corr_min: float = 0.65         # causal 30d return corr cluster threshold
    whale_exit_hold_bars: int = 2
    whale_exit_contrarian_scale: float = 1.25
    whale_target_gross: float = 0.55

    # Common Causal Lookbacks & Portfolio Caps (GROUND_TRUTH.md §4)
    vol_lookback_bars: int = 30
    vol_min_periods: int = 10
    vol_floor: float = 0.005
    adv_lookback_bars: int = 30
    warmup_bars: int = 14
    max_coin_weight: float = MAINNET_MAX_COIN_WEIGHT     # <= 5% per coin
    max_gross_leverage: float = MAINNET_MAX_GROSS_LEVERAGE
    rebalance_deadband: float = 0.003         # tiny central-book deadband to limit churn
    sleeve_budgets: Tuple[Tuple[str, float], ...] = (
        (SLEEVE_SHOCK, 0.28),
        (SLEEVE_CALENDAR, 0.22),
        (SLEEVE_TWAP, 0.25),
        (SLEEVE_WHALE, 0.25),
    )

    # No-Mid-Fill Venue Execution Realism & Risk Controls
    hl_taker_bp: float = HL_PERP_TAKER_BP
    binance_taker_bp: float = BINANCE_PERP_TAKER_BP
    slip_top10_bp: float = SLIP_TOP10_BP
    slip_non_top10_bp: float = SLIP_NON_TOP10_BP
    cost_mult: float = 1.0
    min_order_usd: float = MIN_ORDER_USD
    max_bar_participation: float = 0.05       # max 5% of bar quote volume per bar (non-reducing)
    max_staleness_ms: int = MAX_DAILY_STALENESS_MS
    max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED
    enable_dd_throttle: bool = True
    dd_throttle_start: float = 0.08           # scale down risk smoothly above 8% drawdown
    dd_halt_threshold: float = 0.18           # fail-closed drawdown flatten at 18%

    def __post_init__(self) -> None:
        if not (0.0 < self.max_coin_weight <= 0.25):
            raise ValueError(f"max_coin_weight must be in (0, 0.25], got {self.max_coin_weight}")
        if self.max_gross_leverage <= 0.0:
            raise ValueError(f"max_gross_leverage must be > 0, got {self.max_gross_leverage}")
        if self.cost_mult < 0.0:
            raise ValueError(f"cost_mult must be >= 0, got {self.cost_mult}")
        if self.hlp_lag_bars < 1:
            raise ValueError(f"hlp_lag_bars must be >= 1 for publication latency, got {self.hlp_lag_bars}")
        budget_map = dict(self.sleeve_budgets)
        if set(budget_map.keys()) != set(SLEEVE_NAMES):
            raise ValueError(f"sleeve_budgets must contain exactly {SLEEVE_NAMES}")
        if any(v < 0.0 or not math.isfinite(v) for v in budget_map.values()):
            raise ValueError("sleeve_budgets values must be finite >= 0")
        if sum(budget_map.values()) <= 0.0:
            raise ValueError("sleeve_budgets must sum to > 0")

    def normalized_budgets(self) -> Dict[str, float]:
        raw = dict(self.sleeve_budgets)
        total = math.fsum(raw.values())
        return {k: raw[k] / total for k in SLEEVE_NAMES}


# ---------------------------------------------------------------------------
# 4. Exact Dollar-Neutral Box Projection & Causal Helper Primitives
# ---------------------------------------------------------------------------
def project_dollar_neutral_capped_weights(
    raw_weights: Mapping[str, float],
    *,
    max_coin_weight: float = MAINNET_MAX_COIN_WEIGHT,
    max_gross_leverage: float = MAINNET_MAX_GROSS_LEVERAGE,
    target_gross: Optional[float] = None,
) -> Dict[str, float]:
    """Project raw coin scores/weights onto exact dollar-neutral capped box:

        { w : sum_c w_c = 0,  |w_c| <= max_coin_weight,  sum_c |w_c| <= max_gross_leverage }

    Uses exact monotone 1D Lagrange bisection on ``f(lam) = sum_c clip(w_c - lam, -cap, +cap) = 0``.
    Guarantees ``|sum_c w_c| <= 1e-10`` and strict per-coin & gross caps with zero lookahead.
    """
    cap = _ensure_finite(max_coin_weight, "max_coin_weight")
    g_max = _ensure_finite(max_gross_leverage, "max_gross_leverage")
    if cap <= 0.0 or g_max <= 0.0:
        return {}

    coins = sorted(c for c, v in raw_weights.items() if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v))
    if len(coins) < 2:
        return {c: 0.0 for c in coins}

    vals = [float(raw_weights[c]) for c in coins]
    if max(abs(v) for v in vals) <= _EPS:
        return {c: 0.0 for c in coins}

    # Demean first so pure directional shifts don't distort relative dispersion
    mu = math.fsum(vals) / len(vals)
    centered = [v - mu for v in vals]
    gross_c = math.fsum(abs(v) for v in centered)
    if gross_c <= _EPS:
        return {c: 0.0 for c in coins}

    desired_gross = g_max if target_gross is None else min(g_max, max(0.0, float(target_gross)))
    if desired_gross <= _EPS:
        return {c: 0.0 for c in coins}

    # Scale centered weights toward desired_gross (with headroom for cap clipping)
    scaled = [v * (desired_gross / gross_c) for v in centered]

    def _bisect_neutral(vec: List[float], iters: int = 56) -> List[float]:
        lo = min(vec) - cap - 1.0
        hi = max(vec) + cap + 1.0
        for _ in range(iters):
            mid = 0.5 * (lo + hi)
            s = math.fsum(_clamp(x - mid, -cap, cap) for x in vec)
            if s > 0.0:
                lo = mid
            else:
                hi = mid
        lam = 0.5 * (lo + hi)
        return [_clamp(x - lam, -cap, cap) for x in vec]

    out_vec = _bisect_neutral(scaled, iters=56)

    # If clipping reduced gross below desired_gross and headroom remains, run fast bounded scale search
    cur_gross = math.fsum(abs(x) for x in out_vec)
    max_feasible_gross = min(g_max, cap * (2 * (len(coins) // 2)) * 0.9999)
    if target_gross is not None and _EPS < cur_gross < min(desired_gross, max_feasible_gross) - 1e-3:
        target_eff = min(desired_gross, max_feasible_gross)
        s_lo = 1.0
        s_hi = 2.0
        prev_g = cur_gross
        hit_target = False
        while s_hi <= 64.0:
            cand_hi = _bisect_neutral([x * s_hi for x in scaled], iters=32)
            g_hi = math.fsum(abs(x) for x in cand_hi)
            if g_hi >= target_eff - 1e-4:
                hit_target = True
                break
            if g_hi <= prev_g + 1e-5:
                s_hi = s_lo
                break
            prev_g = g_hi
            s_lo = s_hi
            s_hi *= 2.0
        if hit_target:
            for _ in range(12):
                s_mid = 0.5 * (s_lo + s_hi)
                cand_mid = _bisect_neutral([x * s_mid for x in scaled], iters=32)
                if math.fsum(abs(x) for x in cand_mid) < target_eff:
                    s_lo = s_mid
                else:
                    s_hi = s_mid
        out_vec = _bisect_neutral([x * s_hi for x in scaled], iters=56)
        cur_gross = math.fsum(abs(x) for x in out_vec)

    # Final hard gross cap enforcement (uniform scaling preserves sum == 0 and |w_c| <= cap)
    if cur_gross > g_max and cur_gross > _EPS:
        factor = g_max / cur_gross
        out_vec = [x * factor for x in out_vec]

    # Exact tiny residual polish on non-capped legs if any floating ULP remains
    net_sum = math.fsum(out_vec)
    if abs(net_sum) > 1e-12:
        free = [i for i, x in enumerate(out_vec) if abs(x) < cap - 1e-9]
        if free:
            adj = net_sum / len(free)
            for i in free:
                out_vec[i] = _clamp(out_vec[i] - adj, -cap, cap)

    result = {c: (0.0 if abs(x) <= 1e-13 else x) for c, x in zip(coins, out_vec)}
    return result


def _bar_is_valid(bar: CoinBar) -> bool:
    for v in (bar.open, bar.high, bar.low, bar.close, bar.qvol_usd, bar.taker_buy_qvol_usd,
              bar.funding_daily, bar.hlp_net_ntl_usd, bar.smart_whale_net_flow_usd,
              bar.smart_whale_pos_ratio, bar.half_spread_bp):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return False
    if bar.close <= 0.0 or bar.open <= 0.0 or bar.high <= 0.0 or bar.low <= 0.0:
        return False
    if bar.high < bar.low or bar.qvol_usd < 0.0 or bar.half_spread_bp < 0.0:
        return False
    if bar.arrival_ts_ms < bar.event_ts_ms:
        return False
    return True


def _rolling_corr_causal(xs: Sequence[float], ys: Sequence[float], min_obs: int = 12) -> float:
    n = min(len(xs), len(ys))
    if n < min_obs:
        return 0.0
    x_s = xs[-n:]
    y_s = ys[-n:]
    mx = math.fsum(x_s) / n
    my = math.fsum(y_s) / n
    cov = math.fsum((a - mx) * (b - my) for a, b in zip(x_s, y_s))
    vx = math.fsum((a - mx) ** 2 for a in x_s)
    vy = math.fsum((b - my) ** 2 for b in y_s)
    denom = math.sqrt(max(vx * vy, 0.0))
    if denom <= _EPS:
        return 0.0
    return _clamp(cov / denom, -1.0, 1.0)


def _is_holiday_window(date_str: str) -> Tuple[bool, int]:
    """Return (is_holiday_or_reopen, closure_lookback_bars) purely from UTC date."""
    d = _parse_utc_date(date_str)
    s_cur = d.isoformat()
    s_prev = (d - timedelta(days=1)).isoformat()
    s_prev2 = (d - timedelta(days=2)).isoformat()
    if s_cur in ALL_EQUITY_HOLIDAYS:
        # Inside holiday closure; measure drift over 2 bars
        return True, 2
    if s_prev in ALL_EQUITY_HOLIDAYS:
        # Immediate reopen bar after US/Asia holiday closure; measure 2-3 bar drift
        span = 3 if s_prev2 in ALL_EQUITY_HOLIDAYS else 2
        return True, span
    return False, 0


# ---------------------------------------------------------------------------
# 5. Four Strictly Causal Orthogonal Sleeve Signal Generators
# ---------------------------------------------------------------------------
def compute_four_sleeve_weights_causal(
    panel: ShockWhalePanel,
    config: Optional[ShockSeasonalityWhaleConfig] = None,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Run all 4 strictly causal sleeves bar-by-bar over ``panel`` (zero lookahead).

    Every decision at bar ``t`` uses ONLY panel data from indices ``<= t``.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or ShockSeasonalityWhaleConfig()

    n_bars = len(panel.dates)
    coins = panel.coins
    alt_coins = tuple(c for c in coins if c != cfg.btc_coin)
    shock_thresh_log = (
        math.log(1.0 - cfg.shock_threshold_daily)
        if panel.bar_duration_hours >= 12.0
        else math.log(1.0 - cfg.shock_threshold_hourly)
    )

    # Pre-allocated causal rolling buffers per coin (updated strictly at bar t)
    log_ret_hist: Dict[str, List[float]] = {c: [] for c in coins}
    valid_ret_hist: Dict[str, List[float]] = {c: [] for c in coins}
    valid_obs_count: Dict[str, int] = {c: 0 for c in coins}
    qvol_hist: Dict[str, List[float]] = {c: [] for c in coins}
    range_hist: Dict[str, List[float]] = {c: [] for c in coins}
    imbal_hist: Dict[str, List[float]] = {c: [] for c in coins}
    comp_hist: Dict[str, List[float]] = {c: [] for c in coins}
    fund_hist: Dict[str, List[float]] = {c: [] for c in coins}
    whale_ema: Dict[str, float] = {c: 0.0 for c in coins}
    whale_ratio_hist: Dict[str, List[float]] = {c: [] for c in coins}
    hlp_ratio_hist: Dict[str, List[float]] = {c: [] for c in coins}

    # Stateful sleeve trackers (strictly updated <= t)
    last_shock_t: int = -10_000
    active_shock_until: int = -1
    active_shock_weights: Dict[str, float] = {}
    shock_event_dates: List[str] = []

    # Sleeve 2 stateful trackers
    prev_cal_weights: Dict[str, float] = {c: 0.0 for c in coins}
    holiday_fade_bars: int = 0
    tom_bars: int = 0
    funding_peak_skips: int = 0

    # Sleeve 3 TWAP lifecycle trackers per coin
    twap_active_run_dir: Dict[str, int] = {c: 0 for c in coins}
    twap_active_run_ret: Dict[str, float] = {c: 0.0 for c in coins}
    twap_fade_dir: Dict[str, int] = {c: 0 for c in coins}
    twap_fade_rem: Dict[str, int] = {c: 0 for c in coins}
    twap_active_signals: int = 0
    twap_exhaustion_fades: int = 0

    # Sleeve 4 whale-exit contrarian trackers
    whale_exit_warnings: List[WhaleExitWarning] = []
    whale_exit_coin_override: Dict[str, Tuple[int, int]] = {}  # coin -> (contrarian_dir, expiry_bar)
    whale_exit_cluster_haircut: Dict[str, int] = {}            # coin -> expiry_bar
    whale_exit_last_bar: Dict[str, int] = {}                   # coin -> last warning bar_idx
    hlp_active_bars: int = 0

    # Output sequences per bar
    sleeve_weights: Dict[str, List[Dict[str, float]]] = {s: [] for s in SLEEVE_NAMES}
    top10_mask_by_bar: List[Dict[str, bool]] = []
    fail_closed_bars: List[int] = []

    clock_skew_bad = abs(panel.clock_skew_ms) > cfg.max_clock_skew_ms

    for t in range(n_bars):
        date_t = panel.dates[t]
        ev_ts = panel.event_ts_ms[t]
        arr_ts = panel.arrival_ts_ms[t]
        decision_ts = arr_ts  # causal evaluation clock at receipt
        bar_stale = (decision_ts - ev_ts) > cfg.max_staleness_ms
        bar_unarrived = arr_ts > decision_ts

        # Validate per-coin bars at index t
        valid_coin: Dict[str, bool] = {}
        for c in coins:
            b = panel.bars_by_coin[c][t]
            ok = _bar_is_valid(b) and (b.event_ts_ms == ev_ts) and (b.arrival_ts_ms <= decision_ts)
            valid_coin[c] = ok

        # Update strictly causal rolling histories with bar t observations ONLY
        sigma_t: Dict[str, float] = {}
        adv_t: Dict[str, float] = {}
        fund_z_t: Dict[str, float] = {}
        fund_ann_t: Dict[str, float] = {}

        for c in coins:
            b = panel.bars_by_coin[c][t]
            if valid_coin[c]:
                if t > 0 and valid_coin[c]:
                    b_prev = panel.bars_by_coin[c][t - 1]
                    if _bar_is_valid(b_prev) and b_prev.close > 0.0:
                        lr = math.log(b.close / b_prev.close)
                    else:
                        lr = 0.0
                else:
                    lr = 0.0
                log_ret_hist[c].append(lr)
                valid_ret_hist[c].append(lr)
                valid_obs_count[c] += 1
                qvol_hist[c].append(max(b.qvol_usd, 0.0))
                bar_rng = max((b.high - b.low) / max(b.close, _EPS), 1e-4)
                range_hist[c].append(bar_rng)

                # Taker-buy imbalance (from data/hourly/features taker/qvol or CLV proxy)
                if b.qvol_usd > _EPS and b.taker_buy_qvol_usd > 0.0:
                    imbal = _clamp(2.0 * (b.taker_buy_qvol_usd / b.qvol_usd) - 1.0, -1.0, 1.0)
                else:
                    hl = max(b.high - b.low, _EPS)
                    imbal = _clamp((2.0 * b.close - b.high - b.low) / hl, -1.0, 1.0)
                imbal_hist[c].append(imbal)

                # Volume-to-range compression (strictly causal <= t)
                qv_win = qvol_hist[c][-20:]
                rg_win = range_hist[c][-20:]
                mean_qv = math.fsum(qv_win) / max(len(qv_win), 1)
                med_rg = max(_median(rg_win), 1e-4)
                rel_v = b.qvol_usd / max(mean_qv, 1.0)
                comp = rel_v / max(bar_rng / med_rg, 0.25)
                comp_hist[c].append(comp)

                # Causal funding history & venue-clock normalized annualized rate
                fund_hist[c].append(b.funding_daily)
                # funding_daily is the UTC day sum (24/interval_h settlements summed -> daily * 365)
                # Using annualize_funding_rate on per-settlement average preserves venue-clock discipline
                settles_per_day = max(1, 24 // max(1, b.funding_interval_h))
                per_settle = b.funding_daily / float(settles_per_day)
                fund_ann_t[c] = annualize_funding_rate(per_settle, b.funding_interval_h)

                # Causal trailing vol & ADV (strictly over valid observed bars <= t;
                # pre-listing missing bars never dilute a newly listed coin's volatility!)
                lr_win = valid_ret_hist[c][-cfg.vol_lookback_bars:]
                if len(lr_win) >= cfg.vol_min_periods:
                    _, sd = _sample_mean_std(lr_win)
                    sigma_t[c] = max(sd, cfg.vol_floor)
                else:
                    sigma_t[c] = 0.0

                adv_win = qvol_hist[c][-cfg.adv_lookback_bars:]
                adv_val = math.fsum(adv_win) / max(len(adv_win), 1)
                adv_t[c] = max(adv_val, 1.0)

                f_win = fund_hist[c][-30:]
                if len(f_win) >= 10:
                    f_mu, f_sd = _sample_mean_std(f_win)
                    fund_z_t[c] = (b.funding_daily - f_mu) / max(f_sd, 1e-5)
                else:
                    fund_z_t[c] = 0.0

                # Smart-money flow EMA normalized by causal ADV (strictly <= t)
                raw_w_flow = b.smart_whale_net_flow_usd / max(adv_t[c], 1.0)
                if valid_obs_count[c] == 1:
                    whale_ema[c] = raw_w_flow
                else:
                    whale_ema[c] = cfg.whale_ema_alpha * raw_w_flow + (1.0 - cfg.whale_ema_alpha) * whale_ema[c]
                whale_ratio_hist[c].append(whale_ema[c])

                # Lagged HLP inventory ratio (t - hlp_lag_bars strictly < t!)
                lag_idx = t - cfg.hlp_lag_bars
                if lag_idx >= 0 and _bar_is_valid(panel.bars_by_coin[c][lag_idx]):
                    hlp_lag_val = panel.bars_by_coin[c][lag_idx].hlp_net_ntl_usd / max(adv_t[c], 1.0)
                else:
                    hlp_lag_val = 0.0
                hlp_ratio_hist[c].append(hlp_lag_val)
            else:
                log_ret_hist[c].append(0.0)
                qvol_hist[c].append(0.0)
                range_hist[c].append(1e-4)
                imbal_hist[c].append(0.0)
                comp_hist[c].append(0.0)
                fund_hist[c].append(0.0)
                whale_ratio_hist[c].append(0.0)
                hlp_ratio_hist[c].append(0.0)
                sigma_t[c] = 0.0
                adv_t[c] = 1.0
                fund_z_t[c] = 0.0
                fund_ann_t[c] = 0.0

        # Causal point-in-time history eligibility: a coin is tradable at bar `t`
        # ONLY once it has >= panel.min_history_days observed valid bars strictly <= t.
        min_hist_req = max(1, int(panel.min_history_days))
        eligible_coin: Dict[str, bool] = {
            c: (valid_coin[c] and valid_obs_count[c] >= min_hist_req)
            for c in coins
        }

        # Causal top-10 liquidity tier ranking (strictly <= t, deterministic tiebreak)
        ranked_liq = sorted(coins, key=lambda c: (-adv_t[c], c))
        top10_set = set(ranked_liq[: min(10, len(ranked_liq))])
        top10_mask_by_bar.append({c: (c in top10_set) for c in coins})

        # Fail-closed guard: clock skew, stale bar, unarrived data, or warmup -> all sleeves flat
        if clock_skew_bad or bar_stale or bar_unarrived:
            fail_closed_bars.append(t)
            for s_name in SLEEVE_NAMES:
                sleeve_weights[s_name].append({c: 0.0 for c in coins})
            prev_cal_weights = {c: 0.0 for c in coins}
            continue

        if t < cfg.warmup_bars:
            for s_name in SLEEVE_NAMES:
                sleeve_weights[s_name].append({c: 0.0 for c in coins})
            continue

        # ------------------------------------------------------------------
        # SLEEVE 1: Shock-Resilience Cross-Section Continuation (C244)
        # ------------------------------------------------------------------
        btc_ok = cfg.btc_coin in valid_coin and valid_coin[cfg.btc_coin]
        r_btc = log_ret_hist[cfg.btc_coin][-1] if btc_ok else 0.0

        if btc_ok and r_btc <= shock_thresh_log and (t - last_shock_t) > cfg.shock_cooldown_bars:
            elig_alts = [
                c for c in alt_coins
                if eligible_coin[c] and sigma_t[c] > 0.0 and len(log_ret_hist[c]) >= cfg.vol_min_periods
            ]
            if len(elig_alts) >= cfg.shock_min_coins:
                k_leg = len(elig_alts) // 3
                if k_leg >= 1:
                    # Highest shock-bar return = resilient (LONG); lowest = broken (SHORT)
                    # Only the active top & bottom tercile alts enter the basket; BTC & middle tercile stay strictly 0.0
                    res_pairs = [(log_ret_hist[c][-1], c) for c in elig_alts]
                    longs = [c for _, c in sorted(res_pairs, key=lambda kv: (-kv[0], kv[1]))[:k_leg]]
                    shorts = [c for _, c in sorted(res_pairs, key=lambda kv: (kv[0], kv[1]))[:k_leg]]
                    raw_s1_active: Dict[str, float] = {}
                    inv_l = [1.0 / max(sigma_t[c], cfg.vol_floor) for c in longs]
                    inv_s = [1.0 / max(sigma_t[c], cfg.vol_floor) for c in shorts]
                    sum_l = math.fsum(inv_l)
                    sum_s = math.fsum(inv_s)
                    for c, iv in zip(longs, inv_l):
                        raw_s1_active[c] = 0.5 * cfg.shock_target_gross * (iv / max(sum_l, _EPS))
                    for c, iv in zip(shorts, inv_s):
                        raw_s1_active[c] = -0.5 * cfg.shock_target_gross * (iv / max(sum_s, _EPS))
                    proj_s1 = project_dollar_neutral_capped_weights(
                        raw_s1_active,
                        max_coin_weight=cfg.max_coin_weight,
                        max_gross_leverage=cfg.max_gross_leverage,
                        target_gross=cfg.shock_target_gross,
                    )
                    active_shock_weights = {c: proj_s1.get(c, 0.0) for c in coins}
                    last_shock_t = t
                    active_shock_until = t + cfg.shock_hold_bars - 1
                    shock_event_dates.append(date_t)

        if t <= active_shock_until and active_shock_weights:
            # Zero out any coin whose current bar became invalid/ineligible; keep inactive coins strictly 0.0
            active_valid = {c: active_shock_weights[c] for c in coins if abs(active_shock_weights.get(c, 0.0)) > _EPS and eligible_coin[c]}
            if len(active_valid) == sum(1 for v in active_shock_weights.values() if abs(v) > _EPS):
                w_s1 = dict(active_shock_weights)
            elif len(active_valid) >= 2:
                proj_valid = project_dollar_neutral_capped_weights(
                    active_valid,
                    max_coin_weight=cfg.max_coin_weight,
                    max_gross_leverage=cfg.max_gross_leverage,
                )
                w_s1 = {c: proj_valid.get(c, 0.0) for c in coins}
            else:
                w_s1 = {c: 0.0 for c in coins}
        else:
            w_s1 = {c: 0.0 for c in coins}
        sleeve_weights[SLEEVE_SHOCK].append(w_s1)

        # ------------------------------------------------------------------
        # SLEEVE 2: Calendar / Seasonality Clock + Funding-Clock Peak-Skip
        # ------------------------------------------------------------------
        d_cur = _parse_utc_date(date_t)
        dow = d_cur.weekday()  # 0=Mon .. 6=Sun
        dom = d_cur.day
        last_dom = calendar.monthrange(d_cur.year, d_cur.month)[1]
        is_tom = (dom <= 2) or (dom >= last_dom - 1)
        is_hol, hol_span = _is_holiday_window(date_t)
        if is_hol:
            holiday_fade_bars += 1
        if is_tom:
            tom_bars += 1

        raw_s2: Dict[str, float] = {}
        has_calendar_event = False
        for c in coins:
            if not eligible_coin[c] or sigma_t[c] <= 0.0:
                raw_s2[c] = 0.0
                continue
            score = 0.0

            # (a) US/Asia equity-holiday thin-book drift fade (holiday_fade)
            if is_hol and len(log_ret_hist[c]) >= hol_span:
                r_closure = math.fsum(log_ret_hist[c][-hol_span:])
                if abs(r_closure) >= cfg.holiday_drift_thresh:
                    z_drift = _clamp(r_closure / max(sigma_t[c] * math.sqrt(hol_span), cfg.vol_floor), -3.0, 3.0)
                    score += -cfg.holiday_fade_weight * z_drift
                    has_calendar_event = True

            # (b) Turn-of-month institutional rebalancing flow (liquidity + 10d strength)
            if is_tom and len(log_ret_hist[c]) >= 10:
                r10 = math.fsum(log_ret_hist[c][-10:])
                z10 = _clamp(r10 / max(sigma_t[c] * math.sqrt(10.0), cfg.vol_floor), -2.5, 2.5)
                liq_bonus = 0.60 if c in top10_set else -0.45
                score += cfg.tom_flow_weight * (0.45 * z10 + 0.55 * liq_bonus)
                has_calendar_event = True

            # (c) Day-of-week institutional rebalance cycle (selective, low-churn)
            if dow == 0 and len(log_ret_hist[c]) >= 5:
                # Monday open institutional risk-budget tilt toward top liquidity leaders
                liq_tilt = 0.55 if c in top10_set else -0.40
                score += cfg.dow_flow_weight * liq_tilt
                has_calendar_event = True
            elif dow in (5, 6) and len(log_ret_hist[c]) >= 2:
                # Weekend thin-book extreme overextension fade only when |z| >= dow_z_thresh
                r2 = math.fsum(log_ret_hist[c][-2:])
                z2 = r2 / max(sigma_t[c] * math.sqrt(2.0), cfg.vol_floor)
                if abs(z2) >= cfg.dow_z_thresh:
                    score += -cfg.dow_flow_weight * _clamp(z2, -2.5, 2.5)
                    has_calendar_event = True

            # Vol-scaled raw calendar score
            raw_s2[c] = score / max(sigma_t[c], cfg.vol_floor)

        # (d) Funding-clock peak-skip (blocks NEW crowded entries, NEVER blocks risk reductions)
        if has_calendar_event:
            valid_raw_s2 = {c: raw_s2[c] for c in coins if eligible_coin[c] and sigma_t[c] > 0.0}
            proj_s2_valid = project_dollar_neutral_capped_weights(
                valid_raw_s2,
                max_coin_weight=cfg.max_coin_weight,
                max_gross_leverage=cfg.max_gross_leverage,
                target_gross=cfg.calendar_target_gross,
            )
            proj_s2_pre = {c: proj_s2_valid.get(c, 0.0) for c in coins}
        else:
            # Hold quiet mid-week flat rather than churning random noise
            proj_s2_pre = {c: 0.0 for c in coins}

        filtered_s2: Dict[str, float] = {}
        skipped_any = False
        for c in coins:
            cand = proj_s2_pre.get(c, 0.0)
            prev_w = prev_cal_weights.get(c, 0.0)
            # Only check peak-skip if candidate increases exposure on the crowded side
            is_new_long = (cand > prev_w + _EPS) and (cand > 0.0)
            is_new_short = (cand < prev_w - _EPS) and (cand < 0.0)
            crowded_long = (fund_ann_t[c] >= cfg.funding_peak_skip_ann) or (fund_z_t[c] >= cfg.funding_peak_skip_z)
            crowded_short = (fund_ann_t[c] <= -cfg.funding_peak_skip_ann) or (fund_z_t[c] <= -cfg.funding_peak_skip_z)
            if (is_new_long and crowded_long) or (is_new_short and crowded_short):
                # Hold existing or stay flat; never add into extreme crowded funding
                filtered_s2[c] = prev_w if (prev_w * cand > 0.0 and abs(prev_w) < abs(cand)) else 0.0
                funding_peak_skips += 1
                skipped_any = True
            else:
                filtered_s2[c] = cand

        if skipped_any:
            valid_filt_s2 = {c: filtered_s2[c] for c in coins if eligible_coin[c] and sigma_t[c] > 0.0}
            proj_filt_s2 = project_dollar_neutral_capped_weights(
                valid_filt_s2,
                max_coin_weight=cfg.max_coin_weight,
                max_gross_leverage=cfg.max_gross_leverage,
            )
            w_s2 = {c: proj_filt_s2.get(c, 0.0) for c in coins}
        else:
            w_s2 = proj_s2_pre

        prev_cal_weights = dict(w_s2)
        sleeve_weights[SLEEVE_CALENDAR].append(w_s2)

        # ------------------------------------------------------------------
        # SLEEVE 3: TWAP Meta-Order Lifecycle Alpha (Active Ride + Exhaustion Fade)
        # ------------------------------------------------------------------
        raw_s3: Dict[str, float] = {c: 0.0 for c in coins}
        L = max(2, cfg.twap_window)
        for c in coins:
            if not eligible_coin[c] or sigma_t[c] <= 0.0 or len(imbal_hist[c]) < L:
                twap_active_run_dir[c] = 0
                twap_active_run_ret[c] = 0.0
                twap_fade_rem[c] = 0
                continue

            im_win = imbal_hist[c][-L:]
            cp_win = comp_hist[c][-L:]
            mean_im = math.fsum(im_win) / L
            dir_im = 1 if mean_im > 0.0 else (-1 if mean_im < 0.0 else 0)
            same_sign_frac = (
                sum(1 for x in im_win if (x * dir_im) > 0.02) / float(L)
                if dir_im != 0
                else 0.0
            )
            mean_comp = math.fsum(max(x, 0.0) for x in cp_win) / L
            persist = dir_im * same_sign_frac * abs(mean_im) * math.log1p(mean_comp)

            qv_win = qvol_hist[c][-20:]
            mean_qv = math.fsum(qv_win) / max(len(qv_win), 1)
            rel_vol = qvol_hist[c][-1] / max(mean_qv, 1.0)
            prev_rel_vol = (qvol_hist[c][-2] / max(mean_qv, 1.0)) if len(qvol_hist[c]) >= 2 else rel_vol
            cur_imbal = imbal_hist[c][-1]
            cur_lr = log_ret_hist[c][-1]

            prev_dir = twap_active_run_dir[c]
            prev_cum_ret = twap_active_run_ret[c]

            # Check Phase B completion/exhaustion trigger FIRST (from previously active run)
            flow_terminated = (
                prev_dir != 0
                and (
                    abs(cur_imbal) < cfg.twap_stop_imbal
                    or (cur_imbal * prev_dir < 0.0)
                    or (rel_vol < 0.85 * prev_rel_vol)
                )
            )
            if flow_terminated:
                impact_sigma = (prev_dir * prev_cum_ret) / max(sigma_t[c], cfg.vol_floor)
                if impact_sigma >= cfg.twap_impact_z:
                    twap_fade_dir[c] = -prev_dir
                    twap_fade_rem[c] = cfg.twap_fade_hold_bars
                    twap_exhaustion_fades += 1
                twap_active_run_dir[c] = 0
                twap_active_run_ret[c] = 0.0

            # Active post-completion exhaustion fade holds precedence while active
            if twap_fade_rem[c] > 0:
                raw_s3[c] = (twap_fade_dir[c] * 1.10) / max(sigma_t[c], cfg.vol_floor)
                twap_fade_rem[c] -= 1
                continue

            # Check Phase A active TWAP persistence riding
            if abs(persist) >= cfg.twap_active_thresh and rel_vol >= cfg.twap_min_rel_vol and same_sign_frac >= 0.75:
                if prev_dir == dir_im:
                    cum_ret = prev_cum_ret + cur_lr
                else:
                    cum_ret = cur_lr
                impact_sigma = (dir_im * cum_ret) / max(sigma_t[c], cfg.vol_floor)
                twap_active_run_dir[c] = dir_im
                twap_active_run_ret[c] = cum_ret
                if impact_sigma < cfg.twap_exhaustion_z:
                    raw_s3[c] = _clamp(persist * 2.5, -2.5, 2.5) / max(sigma_t[c], cfg.vol_floor)
                    twap_active_signals += 1
                else:
                    # Overextended impact -> prepare to fade instead of chasing top/bottom
                    raw_s3[c] = (-dir_im * 0.50) / max(sigma_t[c], cfg.vol_floor)
            else:
                twap_active_run_dir[c] = 0
                twap_active_run_ret[c] = 0.0
                # Mild background persistence score only when volume compression is clear
                if abs(persist) >= 0.5 * cfg.twap_active_thresh and same_sign_frac >= 0.5:
                    raw_s3[c] = (0.35 * persist) / max(sigma_t[c], cfg.vol_floor)

        valid_raw_s3 = {c: raw_s3[c] for c in coins if eligible_coin[c] and sigma_t[c] > 0.0}
        proj_s3 = project_dollar_neutral_capped_weights(
            valid_raw_s3,
            max_coin_weight=cfg.max_coin_weight,
            max_gross_leverage=cfg.max_gross_leverage,
            target_gross=cfg.twap_target_gross,
        )
        w_s3 = {c: proj_s3.get(c, 0.0) for c in coins}
        sleeve_weights[SLEEVE_TWAP].append(w_s3)

        # ------------------------------------------------------------------
        # SLEEVE 4: Smart-Money Vault/Whale Flow + HLP + Whale-Exit Warning
        # ------------------------------------------------------------------
        # Step 4a: Detect explicit whale-exit contrarian unwinds (apex/whale_exit.py)
        for c in coins:
            if t < 1 or not eligible_coin[c]:
                continue
            b_prev = panel.bars_by_coin[c][t - 1]
            b_cur = panel.bars_by_coin[c][t]
            if not _bar_is_valid(b_prev):
                continue
            if b_prev.smart_whale_holders < cfg.whale_exit_min_holders:
                continue
            p_prev = b_prev.smart_whale_pos_ratio
            p_cur = b_cur.smart_whale_pos_ratio
            unwind_side = 0
            if p_prev >= cfg.whale_exit_min_pos and p_cur <= (1.0 - cfg.whale_exit_cut_frac) * p_prev:
                unwind_side = 1   # crowded long rapidly unwound -> contrarian SHORT warning
            elif p_prev <= -cfg.whale_exit_min_pos and p_cur >= (1.0 - cfg.whale_exit_cut_frac) * p_prev:
                unwind_side = -1  # crowded short rapidly covered -> contrarian LONG warning
            if unwind_side != 0:
                if c in whale_exit_last_bar and (t - whale_exit_last_bar[c]) < cfg.whale_exit_cooldown_bars:
                    continue
                whale_exit_last_bar[c] = t
                cut_frac = 1.0 - (p_cur / p_prev) if abs(p_prev) > _EPS else 1.0
                # Find causally correlated cluster coins using ONLY trailing 30d returns <= t
                corr_cluster: List[str] = []
                for other in coins:
                    if other == c or not valid_coin[other]:
                        continue
                    rho = _rolling_corr_causal(log_ret_hist[c][-30:], log_ret_hist[other][-30:], min_obs=12)
                    if rho >= cfg.whale_exit_corr_min:
                        corr_cluster.append(other)
                        whale_exit_cluster_haircut[other] = max(
                            whale_exit_cluster_haircut.get(other, -1),
                            t + cfg.whale_exit_hold_bars - 1,
                        )
                whale_exit_coin_override[c] = (-unwind_side, t + cfg.whale_exit_hold_bars - 1)
                whale_exit_warnings.append(
                    WhaleExitWarning(
                        date=date_t,
                        bar_idx=t,
                        coin=c,
                        side=unwind_side,
                        prev_pos_ratio=p_prev,
                        cur_pos_ratio=p_cur,
                        cut_fraction=cut_frac,
                        holders=b_prev.smart_whale_holders,
                        correlated_coins_cut=tuple(sorted(corr_cluster)),
                    )
                )

        # Step 4b: Compute causal smart-money flow + lagged HLP imbalance z-scores
        raw_s4: Dict[str, float] = {c: 0.0 for c in coins}
        bar_has_hlp = False
        for c in coins:
            if not eligible_coin[c] or sigma_t[c] <= 0.0:
                continue
            w_win = whale_ratio_hist[c][-30:]
            h_win = hlp_ratio_hist[c][-30:]

            if len(w_win) >= 10:
                w_mu, w_sd = _sample_mean_std(w_win)
                z_w = _clamp((w_win[-1] - w_mu) / max(w_sd, 1e-7), -3.0, 3.0) if w_sd > 1e-9 else 0.0
            else:
                z_w = 0.0

            if len(h_win) >= 10:
                h_mu, h_sd = _sample_mean_std(h_win)
                z_h = _clamp((h_win[-1] - h_mu) / max(h_sd, 1e-7), -3.0, 3.0) if h_sd > 1e-9 else 0.0
                if abs(h_win[-1]) > 1e-9:
                    bar_has_hlp = True
            else:
                z_h = 0.0

            blended = (1.0 - cfg.whale_hlp_blend) * z_w + cfg.whale_hlp_blend * z_h

            # Smart-money vs crowded retail funding divergence multiplier
            if abs(blended) > _EPS and abs(fund_z_t[c]) > 0.5:
                if blended * fund_z_t[c] < 0.0:
                    # Smart money accumulating AGAINST crowded retail funding -> boost
                    blended *= (1.0 + cfg.whale_divergence_boost * min(abs(fund_z_t[c]) / 2.0, 1.0))
                else:
                    # Chasing crowded funding -> dampen
                    blended *= max(0.45, 1.0 - cfg.whale_crowded_dampen * min(abs(fund_z_t[c]) / 2.0, 1.0))

            # Apply explicit whale-exit contrarian override & cluster haircut
            if c in whale_exit_coin_override and t <= whale_exit_coin_override[c][1]:
                contrarian_dir = whale_exit_coin_override[c][0]
                blended = contrarian_dir * max(abs(blended), 1.5) * cfg.whale_exit_contrarian_scale
            elif c in whale_exit_cluster_haircut and t <= whale_exit_cluster_haircut[c]:
                # Halve aligned exposure during correlated whale unwind window
                blended *= 0.50

            raw_s4[c] = blended / max(sigma_t[c], cfg.vol_floor)

        if bar_has_hlp:
            hlp_active_bars += 1

        valid_raw_s4 = {c: raw_s4[c] for c in coins if eligible_coin[c] and sigma_t[c] > 0.0}
        proj_s4 = project_dollar_neutral_capped_weights(
            valid_raw_s4,
            max_coin_weight=cfg.max_coin_weight,
            max_gross_leverage=cfg.max_gross_leverage,
            target_gross=cfg.whale_target_gross,
        )
        w_s4 = {c: proj_s4.get(c, 0.0) for c in coins}
        sleeve_weights[SLEEVE_WHALE].append(w_s4)

    return {
        "sleeve_weights": sleeve_weights,
        "top10_mask_by_bar": top10_mask_by_bar,
        "fail_closed_bars": fail_closed_bars,
        "shock_event_dates": shock_event_dates,
        "holiday_fade_bars": holiday_fade_bars,
        "tom_bars": tom_bars,
        "funding_peak_skips": funding_peak_skips,
        "twap_active_signals": twap_active_signals,
        "twap_exhaustion_fades": twap_exhaustion_fades,
        "whale_exit_warnings": whale_exit_warnings,
        "hlp_active_bars": hlp_active_bars,
    }


# ---------------------------------------------------------------------------
# 6. Pure-Stdlib Quantitative Metrics, Meucci ENB, DSR & CSCV PBO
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
        tail_sum = math.fsum(sorted_losses[n - m:])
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
    ex_kurt = 0.0
    if n >= 4:
        m4 = math.fsum((z * z) * (z * z) for z in zs)
        t1 = (n * (n + 1.0)) / ((n - 1.0) * (n - 2.0) * (n - 3.0)) * m4
        t2 = (3.0 * (n - 1.0) * (n - 1.0)) / ((n - 2.0) * (n - 3.0))
        ex_kurt = t1 - t2
    return skew, ex_kurt


def compute_psr_dsr(
    returns: Sequence[float],
    *,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, float]:
    """Bailey & Lopez de Prado (2012, 2014) PSR and Deflated Sharpe Ratio (DSR)."""
    clean = [_ensure_finite(r, "r") for r in returns]
    n = len(clean)
    ppy = float(periods_per_year)
    if n_trials <= 1 or firm_sr_sd <= 0.0:
        sr0_p = 0.0
    else:
        p1 = _clamp(1.0 - 1.0 / n_trials, 1e-15, 1.0 - 1e-15)
        p2 = _clamp(1.0 - 1.0 / (n_trials * math.e), 1e-15, 1.0 - 1e-15)
        z1 = _STD_NORM.inv_cdf(p1)
        z2 = _STD_NORM.inv_cdf(p2)
        var_sr_p = (firm_sr_sd * firm_sr_sd) / ppy
        sr0_p = math.sqrt(var_sr_p) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)

    sr0_ann = sr0_p * math.sqrt(ppy)
    mean_r, std_r = _sample_mean_std(clean)
    if n < 10 or std_r <= _EPS:
        return {
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
        }

    sr_p = mean_r / std_r
    skew, ex_kurt = _fisher_moments(clean, mean_r, std_r)
    pearson_kurt = ex_kurt + 3.0
    denom_sq = max(1.0 - skew * sr_p + ((pearson_kurt - 1.0) / 4.0) * (sr_p * sr_p), 1e-12)
    denom = math.sqrt(denom_sq)
    scale = math.sqrt(n - 1.0)
    psr = _STD_NORM.cdf((sr_p * scale) / denom)
    dsr = _STD_NORM.cdf(((sr_p - sr0_p) * scale) / denom)
    return {
        "psr": _clean_float(psr, 6),
        "dsr": _clean_float(dsr, 6),
        "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
    }


def compute_return_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: float = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Comprehensive institutional return, drawdown, tail (VaR/CVaR), PSR & DSR metrics."""
    clean = [_ensure_finite(r, "r") for r in returns]
    n = len(clean)
    ppy = float(periods_per_year)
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
            "max_drawdown": 0.0,
            "max_drawdown_duration_bars": 0,
            "ulcer_index": 0.0,
            "var_95": 0.0,
            "var_99": 0.0,
            "cvar_95": 0.0,
            "cvar_99": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "profit_factor": 0.0,
            "win_rate": 0.0,
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
        }

    mu, sd = _sample_mean_std(clean)
    ann_ret = mu * ppy
    ann_vol = sd * math.sqrt(ppy)
    sharpe = (mu / sd) * math.sqrt(ppy) if sd > _EPS else 0.0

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
        dd = _clamp((peak - eq) / peak if peak > _EPS else 1.0, 0.0, 1.0)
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
    years = n / ppy
    if eq <= 0.0:
        cagr = -1.0
    else:
        cagr = math.exp(math.log(eq) / max(years, _EPS)) - 1.0
        if not math.isfinite(cagr):
            cagr = -1.0 if eq < 1.0 else MAX_FINITE_RATIO
    ulcer = math.sqrt(dd_sq_sum / n)

    down_dev = math.sqrt(math.fsum(r * r for r in clean if r < 0.0) / n)
    if down_dev > _EPS:
        sortino = (mu / down_dev) * math.sqrt(ppy)
    elif mu > _EPS:
        sortino = MAX_FINITE_RATIO
    else:
        sortino = 0.0

    calmar = _clamp(cagr / max_dd, -MAX_FINITE_RATIO, MAX_FINITE_RATIO) if max_dd > 1e-12 else (MAX_FINITE_RATIO if cagr > _EPS else 0.0)

    gains = math.fsum(r for r in clean if r > 0.0)
    losses = math.fsum(-r for r in clean if r < 0.0)
    omega = min(MAX_FINITE_RATIO, gains / losses) if losses > _EPS else (MAX_FINITE_RATIO if gains > _EPS else 1.0)
    pf = min(MAX_FINITE_RATIO, gains / losses) if losses > _EPS else (MAX_FINITE_RATIO if gains > _EPS else 0.0)
    active = [r for r in clean if abs(r) > _EPS]
    win_rate = (sum(1 for r in active if r > 0.0) / len(active)) if active else 0.0

    sorted_losses = sorted(-r for r in clean)
    var_95, cvar_95 = _historical_var_cvar(sorted_losses, 0.95)
    var_99, cvar_99 = _historical_var_cvar(sorted_losses, 0.99)
    var_99 = max(var_99, var_95)
    cvar_99 = max(cvar_99, cvar_95, var_99)

    skew, ex_kurt = _fisher_moments(clean, mu, sd)
    dsr_pack = compute_psr_dsr(clean, n_trials=n_trials, firm_sr_sd=firm_sr_sd, periods_per_year=ppy)

    return {
        "n_bars": int(n),
        "cumulative_return": _clean_float(cum_ret, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "annualized_volatility": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 4),
        "sortino": _clean_float(sortino, 4),
        "calmar": _clean_float(calmar, 4),
        "omega": _clean_float(omega, 4),
        "max_drawdown": _clean_float(max_dd, 6),
        "max_drawdown_duration_bars": int(max_dur),
        "ulcer_index": _clean_float(ulcer, 6),
        "var_95": _clean_float(var_95, 6),
        "var_99": _clean_float(var_99, 6),
        "cvar_95": _clean_float(cvar_95, 6),
        "cvar_99": _clean_float(cvar_99, 6),
        "skewness": _clean_float(skew, 4),
        "excess_kurtosis": _clean_float(ex_kurt, 4),
        "profit_factor": _clean_float(pf, 4),
        "win_rate": _clean_float(win_rate, 4),
        "psr": dsr_pack["psr"],
        "dsr": dsr_pack["dsr"],
        "expected_max_sharpe_ann": dsr_pack["expected_max_sharpe_ann"],
    }


def _jacobi_eigen_symmetric(matrix: Sequence[Sequence[float]], max_sweeps: int = 100) -> List[float]:
    """Deterministic cyclic Jacobi eigendecomposition for real symmetric matrices (pure stdlib)."""
    k = len(matrix)
    a = [[_ensure_finite(matrix[i][j]) for j in range(k)] for i in range(k)]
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


def compute_meucci_enb(
    sleeve_returns: Mapping[str, Sequence[float]],
    sleeve_weights: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Meucci Principal-Factor Effective Number of Bets (ENB = exp(-sum(p_k ln p_k)))."""
    names = tuple(sorted(sleeve_returns.keys()))
    k = len(names)
    if k == 0:
        return {"effective_num_bets": 1.0, "max_pairwise_corr": 0.0, "sleeve_count": 0, "pairwise_corr": {}}
    seqs = [[_ensure_finite(x) for x in sleeve_returns[nm]] for nm in names]
    t_len = len(seqs[0])
    if t_len < 2:
        return {"effective_num_bets": 1.0, "max_pairwise_corr": 0.0, "sleeve_count": k, "pairwise_corr": {}}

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
    corr_map: Dict[str, Dict[str, float]] = {nm: {} for nm in names}
    for i in range(k):
        for j in range(k):
            if i == j:
                corr_map[names[i]][names[j]] = 1.0
            else:
                denom = stds[i] * stds[j]
                rho = _clamp(cov[i][j] / denom, -1.0, 1.0) if denom > _EPS else 0.0
                corr_map[names[i]][names[j]] = _clean_float(rho, 4)
                if abs(rho) > max_corr:
                    max_corr = abs(rho)

    w = [float(sleeve_weights.get(nm, 1.0 / k)) if sleeve_weights else (1.0 / k) for nm in names]
    # Standardize risk-budget covariance for correlation-structure ENB as well as weighted-P&L ENB
    weighted_cov = [[w[i] * w[j] * cov[i][j] for j in range(k)] for i in range(k)]
    eigs = [max(lam, 0.0) for lam in _jacobi_eigen_symmetric(weighted_cov)]
    tot = math.fsum(eigs)
    if tot <= _EPS:
        enb = 1.0
    else:
        ent = 0.0
        for lam in eigs:
            p = lam / tot
            if p > _EPS:
                ent -= p * math.log(p)
        enb = _clamp(math.exp(ent), 1.0, float(k))

    return {
        "effective_num_bets": _clean_float(enb, 4),
        "max_pairwise_corr": _clean_float(max_corr, 4),
        "sleeve_count": int(k),
        "pairwise_corr": corr_map,
    }


def compute_cscv_pbo(
    config_return_matrix: Sequence[Sequence[float]],
    *,
    n_splits: int = 8,
) -> Dict[str, Any]:
    """Combinatorially Symmetric Cross-Validation (CSCV) Probability of Backtest Overfitting."""
    m_cfg = len(config_return_matrix)
    if m_cfg < 2:
        raise ValueError("CSCV PBO requires at least 2 candidate configurations")
    if n_splits < 4 or n_splits % 2 != 0:
        raise ValueError("n_splits must be an even integer >= 4")
    t_len = len(config_return_matrix[0])
    block_len = t_len // n_splits
    if block_len < 5:
        raise ValueError("Not enough bars per CSCV split")

    usable_len = block_len * n_splits
    # Pre-compute per-config, per-block sum and sum-of-squares for fast exact Sharpe
    block_sums: List[List[float]] = []
    block_sq: List[List[float]] = []
    for seq in config_return_matrix:
        b_s: List[float] = []
        b_q: List[float] = []
        for s_idx in range(n_splits):
            sl = seq[s_idx * block_len: (s_idx + 1) * block_len]
            b_s.append(math.fsum(sl))
            b_q.append(math.fsum(x * x for x in sl))
        block_sums.append(b_s)
        block_sq.append(b_q)

    half = n_splits // 2
    n_half_obs = half * block_len
    all_idx = tuple(range(n_splits))

    def _subset_sharpe(cfg_i: int, subset: Sequence[int]) -> float:
        s1 = math.fsum(block_sums[cfg_i][b] for b in subset)
        s2 = math.fsum(block_sq[cfg_i][b] for b in subset)
        mu = s1 / n_half_obs
        var = max((s2 - n_half_obs * mu * mu) / max(n_half_obs - 1, 1), 0.0)
        sd = math.sqrt(var)
        return (mu / sd) if sd > _EPS else 0.0

    logits: List[float] = []
    overfit_count = 0
    total_combos = 0
    for is_blocks in itertools.combinations(all_idx, half):
        is_set = set(is_blocks)
        oos_blocks = tuple(b for b in all_idx if b not in is_set)
        is_scores = [_subset_sharpe(c, is_blocks) for c in range(m_cfg)]
        best_c = max(range(m_cfg), key=lambda c: (is_scores[c], -c))
        oos_scores = [_subset_sharpe(c, oos_blocks) for c in range(m_cfg)]
        best_oos = oos_scores[best_c]
        # Rank of best IS config inside OOS distribution (average rank for ties)
        below = sum(1 for x in oos_scores if x < best_oos)
        equal = sum(1 for x in oos_scores if x == best_oos)
        rank_pct = (below + 0.5 * equal) / float(m_cfg)
        rank_pct_clipped = _clamp(rank_pct, 1.0 / (m_cfg + 1.0), m_cfg / (m_cfg + 1.0))
        logit = math.log(rank_pct_clipped / (1.0 - rank_pct_clipped))
        logits.append(logit)
        if rank_pct <= 0.5:
            overfit_count += 1
        total_combos += 1

    pbo = overfit_count / float(max(total_combos, 1))
    return {
        "pbo": _clean_float(pbo, 4),
        "n_configs": int(m_cfg),
        "n_splits": int(n_splits),
        "n_combinations": int(total_combos),
        "usable_bars": int(usable_len),
        "median_logit": _clean_float(_median(logits), 4),
        "passes_promotion_bar": bool(pbo < 0.35),
        "passes_skepticism_bar": bool(pbo <= 0.25),
    }


def run_purged_walk_forward_oos(
    grid_returns: Sequence[Tuple[str, Sequence[float]]],
    *,
    n_folds: int = 5,
    min_train_frac: float = 0.30,
    purge_bars: int = 5,
    embargo_bars: int = 5,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, Any]:
    """Expanding-window Purged Walk-Forward OOS with explicit purge=5 & embargo=5 gaps."""
    if not grid_returns:
        raise ValueError("grid_returns must be non-empty")
    t_len = len(grid_returns[0][1])
    first_test = max(30, int(t_len * min_train_frac))
    rem = t_len - first_test
    if rem < n_folds * 10:
        raise ValueError("Not enough bars for purged walk-forward OOS")

    edges = [first_test + (k * rem) // n_folds for k in range(n_folds + 1)]
    folds_out: List[Dict[str, Any]] = []
    combined_oos: List[float] = []

    for f_idx in range(n_folds):
        test_start = edges[f_idx]
        test_end = edges[f_idx + 1]
        train_end = max(10, test_start - purge_bars)
        embargo_end = min(t_len, test_end + embargo_bars)

        best_idx = 0
        best_label = grid_returns[0][0]
        best_is_sr = -1e9
        for c_idx, (label, seq) in enumerate(grid_returns):
            st = compute_return_metrics(seq[:train_end], periods_per_year=periods_per_year)
            if st["sharpe"] > best_is_sr:
                best_is_sr = st["sharpe"]
                best_label = label
                best_idx = c_idx

        oos_slice = list(grid_returns[best_idx][1][test_start:test_end])
        combined_oos.extend(oos_slice)
        oos_st = compute_return_metrics(oos_slice, periods_per_year=periods_per_year)
        folds_out.append({
            "fold": int(f_idx + 1),
            "train_range": [0, int(train_end)],
            "purge_bars": int(purge_bars),
            "embargo_bars": int(embargo_bars),
            "embargo_until": int(embargo_end),
            "test_range": [int(test_start), int(test_end)],
            "selected_config": best_label,
            "is_sharpe": _clean_float(best_is_sr, 4),
            "oos_sharpe": oos_st["sharpe"],
            "oos_return": oos_st["cumulative_return"],
            "oos_max_drawdown": oos_st["max_drawdown"],
        })

    agg = compute_return_metrics(combined_oos, periods_per_year=periods_per_year)
    return {
        "n_folds": len(folds_out),
        "purge_bars": int(purge_bars),
        "embargo_bars": int(embargo_bars),
        "positive_oos_folds": int(sum(1 for f in folds_out if f["oos_sharpe"] > 0.0)),
        "aggregate_oos_sharpe": agg["sharpe"],
        "aggregate_oos_return": agg["cumulative_return"],
        "aggregate_oos_max_drawdown": agg["max_drawdown"],
        "aggregate_oos_dsr": agg["dsr"],
        "folds": folds_out,
    }


def compute_almgren_chriss_capacity_curve(
    gross_returns: Sequence[float],
    *,
    annual_turnover: float,
    base_fee_bp: float,
    base_half_spread_bp: float,
    effective_adv_usd: float,
    asset_daily_vol: float = 0.045,
    periods_per_year: float = DAYS_PER_YEAR,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    target_sharpe: float = 1.0,
) -> Dict[str, Any]:
    """Almgren-Chriss square-root temporary (0.50) + permanent (0.20) market-impact decay."""
    mu_g, sd_g = _sample_mean_std(gross_returns)
    gross_ann = mu_g * periods_per_year
    ann_vol = sd_g * math.sqrt(periods_per_year)
    adv = max(_ensure_finite(effective_adv_usd, "effective_adv_usd"), 1.0)
    turn = max(_ensure_finite(annual_turnover, "annual_turnover"), 0.0)
    daily_turn = turn / max(periods_per_year, 1.0)
    y_total = DEFAULT_IMPACT_Y_TEMP + DEFAULT_IMPACT_Y_PERM

    fixed_drag_ann = turn * ((base_fee_bp + base_half_spread_bp) / BP_DIVISOR)
    mu_zero_impact = gross_ann - fixed_drag_ann
    sr_zero_impact = (mu_zero_impact / ann_vol) if ann_vol > _EPS else 0.0

    tiers: List[Dict[str, Any]] = []
    pov_at_10m = 0.0
    for aum in sorted(float(x) for x in aum_tiers_usd):
        q_daily = aum * daily_turn
        pov = q_daily / adv
        if abs(aum - 10_000_000.0) < 1.0:
            pov_at_10m = pov
        sqrt_pov = math.sqrt(max(pov, 0.0))
        temp_bp = BP_DIVISOR * DEFAULT_IMPACT_Y_TEMP * asset_daily_vol * sqrt_pov
        perm_bp = BP_DIVISOR * DEFAULT_IMPACT_Y_PERM * asset_daily_vol * sqrt_pov
        impact_bp = temp_bp + perm_bp + base_half_spread_bp
        total_oneway_bp = base_fee_bp + impact_bp
        ann_drag = turn * (total_oneway_bp / BP_DIVISOR)
        ann_net = gross_ann - ann_drag
        net_sr = (ann_net / ann_vol) if ann_vol > _EPS else 0.0
        tiers.append({
            "aum_usd": _clean_float(aum, 2),
            "daily_notional_usd": _clean_float(q_daily, 2),
            "participation_rate": _clean_float(pov, 8),
            "temp_impact_bp": _clean_float(temp_bp, 4),
            "perm_impact_bp": _clean_float(perm_bp, 4),
            "impact_bp": _clean_float(impact_bp, 4),
            "total_oneway_cost_bp": _clean_float(total_oneway_bp, 4),
            "annual_cost_drag": _clean_float(ann_drag, 6),
            "annual_net_return": _clean_float(ann_net, 6),
            "net_sharpe": _clean_float(net_sr, 4),
            "above_target_sharpe": bool(net_sr >= target_sharpe),
        })

    def _solve_aum(sr_floor: float) -> float:
        if ann_vol <= _EPS or sr_zero_impact <= sr_floor:
            return 0.0
        impact_coeff = turn * y_total * asset_daily_vol
        if impact_coeff <= _EPS or daily_turn <= _EPS:
            return MAX_CAPACITY_AUM_USD
        ratio = ((sr_zero_impact - sr_floor) * ann_vol) / impact_coeff
        star = (adv / daily_turn) * (ratio * ratio)
        return min(MAX_CAPACITY_AUM_USD, max(0.0, star)) if math.isfinite(star) else MAX_CAPACITY_AUM_USD

    return {
        "effective_adv_usd": _clean_float(adv, 2),
        "annual_turnover": _clean_float(turn, 4),
        "y_temp": DEFAULT_IMPACT_Y_TEMP,
        "y_perm": DEFAULT_IMPACT_Y_PERM,
        "zero_impact_sharpe": _clean_float(sr_zero_impact, 4),
        "breakeven_aum_usd": _clean_float(_solve_aum(target_sharpe), 2),
        "zero_alpha_aum_usd": _clean_float(_solve_aum(0.0), 2),
        "pov_at_10m_usd": _clean_float(pov_at_10m, 8),
        "target_sharpe": _clean_float(target_sharpe, 2),
        "tiers": tiers,
    }


# ---------------------------------------------------------------------------
# 7. Central-Book Lagged Simulator with Exact Decimal NAV Conservation
# ---------------------------------------------------------------------------
def _simulate_single_weight_stream(
    panel: ShockWhalePanel,
    weights_by_bar: Sequence[Mapping[str, float]],
    top10_mask_by_bar: Sequence[Mapping[str, bool]],
    cfg: ShockSeasonalityWhaleConfig,
    *,
    cost_mult: float,
    signal_lag: int,
) -> Dict[str, Any]:
    """Lightweight strictly lagged return stream for standalone sleeve attribution."""
    n_bars = len(panel.dates)
    coins = panel.coins
    crowd_bp = 0.0 if cfg.rebalance_clock_offset_h != 0 else cfg.midnight_crowding_bp

    held: Dict[str, float] = {c: 0.0 for c in coins}
    net_rets: List[float] = []
    gross_rets: List[float] = []
    total_turn = 0.0
    gross_sum = 0.0
    active_bars = 0

    for t in range(n_bars):
        # 1. Realize PnL on held positions over bar t
        price_pnl = 0.0
        fund_pnl = 0.0
        for c in coins:
            h_w = held[c]
            if abs(h_w) <= _EPS:
                continue
            b = panel.bars_by_coin[c][t]
            if t > 0 and _bar_is_valid(b):
                b_prev = panel.bars_by_coin[c][t - 1]
                if _bar_is_valid(b_prev) and b_prev.close > 0.0:
                    price_pnl += h_w * ((b.close / b_prev.close) - 1.0)
                fund_pnl += -h_w * b.funding_daily

        # 2. Rebalance at bar t close using weights from t - signal_lag
        src_idx = t - signal_lag
        target = weights_by_bar[src_idx] if 0 <= src_idx < n_bars else {}
        cost_ret = 0.0
        bar_turn = 0.0
        for c in coins:
            tw = float(target.get(c, 0.0))
            hw = held[c]
            dw = tw - hw
            if abs(dw) > _EPS:
                b = panel.bars_by_coin[c][t]
                has_depth = (
                    _bar_is_valid(b)
                    and math.isfinite(b.qvol_usd)
                    and math.isfinite(cfg.max_bar_participation)
                    and cfg.max_bar_participation > 0.0
                    and (b.qvol_usd * cfg.max_bar_participation) > 0.0
                )
                if not has_depth:
                    # Zero-volume / zero-depth guard matching central book: NEVER open or flip through
                    # zero depth; allow pure reductions toward zero and cap sign flips strictly at 0.0 flat!
                    if hw * tw < 0.0:
                        tw_exec = 0.0
                    elif abs(tw) < abs(hw) and hw * tw >= 0.0:
                        tw_exec = tw
                    else:
                        tw_exec = hw
                else:
                    tw_exec = tw
                dw_exec = tw_exec - hw
                if abs(dw_exec) > _EPS:
                    fee_bp = _venue_taker_bp(b.venue, cfg)
                    slip_bp = cfg.slip_top10_bp if top10_mask_by_bar[t].get(c, False) else cfg.slip_non_top10_bp
                    side_bp = (fee_bp + slip_bp + max(b.half_spread_bp, 0.0) + crowd_bp) * cost_mult
                    cost_ret += abs(dw_exec) * (side_bp / BP_DIVISOR)
                    bar_turn += abs(dw_exec)
                    held[c] = tw_exec

        total_turn += bar_turn
        cur_gross = math.fsum(abs(v) for v in held.values())
        gross_sum += cur_gross
        if cur_gross > 1e-6:
            active_bars += 1
        gross_rets.append(price_pnl + fund_pnl)
        net_rets.append(price_pnl + fund_pnl - cost_ret)

    return {
        "net_returns": net_rets,
        "gross_returns": gross_rets,
        "total_turnover": total_turn,
        "avg_gross": gross_sum / max(n_bars, 1),
        "active_bars": active_bars,
    }


def simulate_shock_seasonality_whale_engine(
    panel: ShockWhalePanel,
    config: Optional[ShockSeasonalityWhaleConfig] = None,
    *,
    starting_capital_usd: float = 200_000.0,
    cost_mult: Optional[float] = None,
    signal_lag: int = 0,
    precomputed_signals: Optional[Dict[str, Any]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Run the 4-sleeve consolidated central-book simulation with exact Decimal NAV conservation."""
    assert_paper_shadow_only(live=live)
    cfg = config or ShockSeasonalityWhaleConfig()
    cap0_f = _ensure_finite(starting_capital_usd, "starting_capital_usd")
    if cap0_f <= 0.0:
        raise ValueError(f"starting_capital_usd must be > 0, got {cap0_f}")
    if isinstance(signal_lag, bool) or not isinstance(signal_lag, int) or signal_lag < 0:
        raise ValueError(f"signal_lag must be an integer >= 0, got {signal_lag!r}")
    c_mult = cfg.cost_mult if cost_mult is None else _ensure_finite(cost_mult, "cost_mult")
    if c_mult < 0.0:
        raise ValueError(f"cost_mult must be >= 0, got {c_mult}")

    sig_pack = precomputed_signals if precomputed_signals is not None else compute_four_sleeve_weights_causal(panel, cfg, live=False)
    sleeve_w = sig_pack["sleeve_weights"]
    top10_mask = sig_pack["top10_mask_by_bar"]
    budgets = cfg.normalized_budgets()

    n_bars = len(panel.dates)
    coins = panel.coins
    periods_per_year = DAYS_PER_YEAR * (24.0 / panel.bar_duration_hours)
    crowd_bp = 0.0 if cfg.rebalance_clock_offset_h != 0 else cfg.midnight_crowding_bp

    # Exact Decimal NAV ledger state (cent-level ROUND_HALF_UP -> exact $0.00 conservation!)
    nav_init_dec: Decimal = _q_cent(cap0_f)
    nav_dec: Decimal = nav_init_dec
    peak_nav_dec: Decimal = nav_init_dec
    tot_price_pnl_dec: Decimal = _DEC_ZERO
    tot_fund_pnl_dec: Decimal = _DEC_ZERO
    tot_fee_dec: Decimal = _DEC_ZERO
    tot_slip_spread_dec: Decimal = _DEC_ZERO
    tot_crowd_saved_dec: Decimal = _DEC_ZERO
    tot_unnetted_cost_dec: Decimal = _DEC_ZERO

    held: Dict[str, float] = {c: 0.0 for c in coins}
    prev_sleeve_scaled: Dict[str, Dict[str, float]] = {s: {c: 0.0 for c in coins} for s in SLEEVE_NAMES}
    obs_valid_bars: Dict[str, int] = {c: 0 for c in coins}
    min_hist_req = max(1, int(panel.min_history_days))

    daily_net_returns: List[float] = []
    daily_gross_returns: List[float] = []
    daily_funding_returns: List[float] = []
    daily_cost_returns: List[float] = []
    nav_curve_usd: List[float] = []
    netted_weights_history: List[Dict[str, float]] = []

    total_unnetted_turnover = 0.0
    total_netted_turnover = 0.0
    total_trades = 0
    partial_fills = 0
    rejected_min_notional_orders = 0
    risk_reductions_executed = 0
    dd_halt_tripped = False
    max_abs_coin_w = 0.0
    max_gross_w = 0.0
    max_abs_net_w = 0.0

    for t in range(n_bars):
        eq_start_dec = nav_dec
        eq_start_f = float(eq_start_dec)

        # 1. Realize mark-to-market price return & funding on held positions over bar t
        bar_price_pnl_f = 0.0
        bar_fund_pnl_f = 0.0
        if eq_start_f > _EPS:
            for c in coins:
                h_w = held[c]
                if abs(h_w) <= _EPS:
                    continue
                b = panel.bars_by_coin[c][t]
                if t > 0 and _bar_is_valid(b):
                    b_prev = panel.bars_by_coin[c][t - 1]
                    if _bar_is_valid(b_prev) and b_prev.close > 0.0:
                        bar_price_pnl_f += eq_start_f * h_w * ((b.close / b_prev.close) - 1.0)
                    # Positive funding -> longs pay, shorts receive
                    bar_fund_pnl_f += -eq_start_f * h_w * b.funding_daily

        bar_price_dec = _q_cent(bar_price_pnl_f)
        bar_fund_dec = _q_cent(bar_fund_pnl_f)

        # Update pre-trade NAV for causal drawdown throttle / halt check
        pre_trade_nav_dec = nav_dec + bar_price_dec + bar_fund_dec
        if pre_trade_nav_dec > peak_nav_dec:
            peak_nav_dec = pre_trade_nav_dec
        cur_dd = float((peak_nav_dec - pre_trade_nav_dec) / peak_nav_dec) if peak_nav_dec > _DEC_ZERO else 0.0

        # 2. Consolidate 4 sleeves into central book target (lagged by signal_lag)
        src_idx = t - signal_lag
        raw_net: Dict[str, float] = {c: 0.0 for c in coins}
        bar_unnetted_turn = 0.0
        bar_unnetted_cost_f = 0.0

        if 0 <= src_idx < n_bars:
            for s_name in SLEEVE_NAMES:
                bud = budgets[s_name]
                sw = sleeve_w[s_name][src_idx]
                for c in coins:
                    scaled_w = bud * sw.get(c, 0.0)
                    raw_net[c] += scaled_w
                    dw_s = abs(scaled_w - prev_sleeve_scaled[s_name][c])
                    bar_unnetted_turn += dw_s
                    if dw_s > _EPS and eq_start_f > _EPS:
                        b = panel.bars_by_coin[c][t]
                        fee_bp = _venue_taker_bp(b.venue, cfg)
                        slip_bp = cfg.slip_top10_bp if top10_mask[t].get(c, False) else cfg.slip_non_top10_bp
                        side_bp = (fee_bp + slip_bp + max(b.half_spread_bp, 0.0) + crowd_bp) * c_mult
                        bar_unnetted_cost_f += eq_start_f * dw_s * (side_bp / BP_DIVISOR)
                    prev_sleeve_scaled[s_name][c] = scaled_w
        else:
            for s_name in SLEEVE_NAMES:
                for c in coins:
                    prev_sleeve_scaled[s_name][c] = 0.0

        # Update causal point-in-time valid bar counts strictly <= t
        for c in coins:
            if _bar_is_valid(panel.bars_by_coin[c][t]):
                obs_valid_bars[c] += 1

        # Project consolidated central book onto dollar-neutral mainnet-pilot box
        # ONLY over currently valid/tradable coins meeting causal min_history_days <= t!
        tradable_raw_net = {
            c: raw_net[c]
            for c in coins
            if _bar_is_valid(panel.bars_by_coin[c][t])
            and obs_valid_bars[c] >= min_hist_req
        }
        raw_gross = math.fsum(abs(v) for v in tradable_raw_net.values())
        proj_net = project_dollar_neutral_capped_weights(
            tradable_raw_net,
            max_coin_weight=cfg.max_coin_weight,
            max_gross_leverage=cfg.max_gross_leverage,
            target_gross=min(raw_gross, cfg.max_gross_leverage),
        )
        target_net = {c: proj_net.get(c, 0.0) for c in coins}

        # Drawdown throttle / fail-closed flatten (risk-reducing only)
        dd_throttle_active = False
        if cfg.enable_dd_throttle:
            if cur_dd >= cfg.dd_halt_threshold:
                dd_halt_tripped = True
            if dd_halt_tripped:
                dd_throttle_active = True
                target_net = {c: 0.0 for c in coins}
            elif cur_dd > cfg.dd_throttle_start:
                dd_throttle_active = True
                span = max(cfg.dd_halt_threshold - cfg.dd_throttle_start, 0.02)
                risk_mult = _clamp(1.0 - 0.70 * ((cur_dd - cfg.dd_throttle_start) / span), 0.25, 1.0)
                target_net = {c: target_net.get(c, 0.0) * risk_mult for c in coins}

        # Rebalance deadband: NEVER suppress risk reductions, drawdown throttles, exits,
        # or sign-flip unwinds! Deadband may ONLY damp same-side risk INCREASES when NOT de-risking.
        held_gross = math.fsum(abs(held[c]) for c in coins)
        target_gross = math.fsum(abs(target_net.get(c, 0.0)) for c in coins)
        is_portfolio_derisking = dd_throttle_active or (target_gross < held_gross - _EPS)
        has_any_reduction_or_flip = any(
            (abs(held[c]) > _EPS)
            and (
                abs(target_net.get(c, 0.0)) < abs(held[c]) - _EPS
                or (target_net.get(c, 0.0) * held[c]) < 0.0
            )
            for c in coins
        )
        total_delta = math.fsum(abs(target_net.get(c, 0.0) - held[c]) for c in coins)
        if (
            not is_portfolio_derisking
            and not has_any_reduction_or_flip
            and total_delta < cfg.rebalance_deadband * len(coins) * 0.5
        ):
            target_net = dict(held)

        # 3. Execute central-book trades at bar t close (no mid fills; risk reductions unblockable)
        bar_fee_f = 0.0
        bar_slip_spread_f = 0.0
        bar_crowd_saved_f = 0.0
        bar_netted_turn = 0.0
        exec_eq_f = max(float(pre_trade_nav_dec), 0.0)

        for c in coins:
            hw = held[c]
            tw = target_net.get(c, 0.0)
            dw = tw - hw
            if abs(dw) <= _EPS:
                continue

            is_same_side_reducing = (abs(tw) < abs(hw) - _EPS) and (tw * hw >= 0.0)
            is_sign_flip = (abs(hw) > _EPS) and ((tw * hw) < 0.0)
            b = panel.bars_by_coin[c][t]
            max_fill_usd = max(b.qvol_usd, 0.0) * cfg.max_bar_participation

            if is_same_side_reducing:
                # Pure risk reduction / exit: NEVER blocked by min_order_usd or participation cap
                fill_dw = dw
                notional_usd = abs(fill_dw) * exec_eq_f
                risk_reductions_executed += 1
            elif is_sign_flip:
                # Sign-flip unwind: unwind leg (-hw -> 0) ALWAYS executes immediately;
                # only the new opposite-side opening leg (tw) is subject to min_order / participation caps.
                # On a zero-volume bar (max_fill_usd <= 0.0), stop at flat (0.0) and NEVER open opposite side!
                risk_reductions_executed += 1
                open_notional = abs(tw) * exec_eq_f
                if open_notional < cfg.min_order_usd:
                    rejected_min_notional_orders += 1
                    open_dw = 0.0
                elif max_fill_usd <= 0.0 or exec_eq_f <= _EPS:
                    open_dw = 0.0
                elif open_notional > max_fill_usd:
                    if max_fill_usd < cfg.min_order_usd:
                        rejected_min_notional_orders += 1
                        open_dw = 0.0
                    else:
                        open_dw = tw * (max_fill_usd / open_notional)
                        partial_fills += 1
                else:
                    open_dw = tw
                fill_dw = (-hw) + open_dw
                notional_usd = abs(fill_dw) * exec_eq_f
            else:
                # Same-side risk increase: subject to $10 min order and bar depth participation cap.
                # On a zero-volume bar (max_fill_usd <= 0.0), NEVER open or increase risk through zero depth!
                notional_usd = abs(dw) * exec_eq_f
                if notional_usd < cfg.min_order_usd:
                    rejected_min_notional_orders += 1
                    continue
                if max_fill_usd <= 0.0 or exec_eq_f <= _EPS:
                    continue
                fill_dw = dw
                if notional_usd > max_fill_usd:
                    if max_fill_usd < cfg.min_order_usd:
                        rejected_min_notional_orders += 1
                        continue
                    fill_frac = max_fill_usd / notional_usd
                    fill_dw = dw * fill_frac
                    notional_usd = abs(fill_dw) * exec_eq_f
                    partial_fills += 1

            fee_bp = _venue_taker_bp(b.venue, cfg) * c_mult
            slip_bp = (cfg.slip_top10_bp if top10_mask[t].get(c, False) else cfg.slip_non_top10_bp) * c_mult
            spread_bp = max(b.half_spread_bp, 0.0) * c_mult
            crowd_eff_bp = crowd_bp * c_mult

            bar_fee_f += notional_usd * (fee_bp / BP_DIVISOR)
            bar_slip_spread_f += notional_usd * ((slip_bp + spread_bp + crowd_eff_bp) / BP_DIVISOR)
            if cfg.rebalance_clock_offset_h != 0:
                bar_crowd_saved_f += notional_usd * ((cfg.midnight_crowding_bp * c_mult) / BP_DIVISOR)

            held[c] = hw + fill_dw
            bar_netted_turn += abs(fill_dw)
            total_trades += 1

        # Track post-execution portfolio bounds
        cur_gross = math.fsum(abs(v) for v in held.values())
        cur_net = math.fsum(held.values())
        cur_max_c = max((abs(v) for v in held.values()), default=0.0)
        if cur_gross > max_gross_w:
            max_gross_w = cur_gross
        if abs(cur_net) > max_abs_net_w:
            max_abs_net_w = abs(cur_net)
        if cur_max_c > max_abs_coin_w:
            max_abs_coin_w = cur_max_c

        # Exact Decimal cent-level ledger update
        bar_fee_dec = _q_cent(bar_fee_f)
        bar_slip_dec = _q_cent(bar_slip_spread_f)
        bar_cost_dec = bar_fee_dec + bar_slip_dec
        bar_net_pnl_dec = bar_price_dec + bar_fund_dec - bar_cost_dec

        nav_dec = nav_dec + bar_net_pnl_dec
        if nav_dec > peak_nav_dec:
            peak_nav_dec = nav_dec

        tot_price_pnl_dec += bar_price_dec
        tot_fund_pnl_dec += bar_fund_dec
        tot_fee_dec += bar_fee_dec
        tot_slip_spread_dec += bar_slip_dec
        tot_crowd_saved_dec += _q_cent(bar_crowd_saved_f)
        tot_unnetted_cost_dec += _q_cent(bar_unnetted_cost_f)

        total_unnetted_turnover += bar_unnetted_turn
        total_netted_turnover += bar_netted_turn

        denom_eq = float(eq_start_dec) if eq_start_dec > _DEC_ZERO else 1.0
        daily_gross_returns.append(float(bar_price_dec + bar_fund_dec) / denom_eq)
        daily_funding_returns.append(float(bar_fund_dec) / denom_eq)
        daily_cost_returns.append(float(bar_cost_dec) / denom_eq)
        daily_net_returns.append(float(bar_net_pnl_dec) / denom_eq)
        nav_curve_usd.append(float(nav_dec))
        netted_weights_history.append({c: _clean_float(held[c], 8) for c in coins})

    # Exact Decimal NAV conservation residual check ($0.00 exact!)
    tot_exec_cost_dec = tot_fee_dec + tot_slip_spread_dec
    tot_net_pnl_dec = tot_price_pnl_dec + tot_fund_pnl_dec - tot_exec_cost_dec
    expected_final_nav_dec = nav_init_dec + tot_net_pnl_dec
    nav_residual_dec = nav_dec - expected_final_nav_dec

    # Standalone per-sleeve attribution & Meucci ENB orthogonality
    sleeve_daily_returns: Dict[str, List[float]] = {}
    sleeve_attribution: Dict[str, Dict[str, Any]] = {}
    for s_name in SLEEVE_NAMES:
        st_sim = _simulate_single_weight_stream(
            panel,
            sleeve_w[s_name],
            top10_mask,
            cfg,
            cost_mult=c_mult,
            signal_lag=signal_lag,
        )
        s_rets = st_sim["net_returns"]
        s_met = compute_return_metrics(s_rets, periods_per_year=periods_per_year)
        sleeve_daily_returns[s_name] = [_clean_float(x, 8) for x in s_rets]
        sleeve_attribution[s_name] = {
            "budget": _clean_float(budgets[s_name], 4),
            "sharpe": s_met["sharpe"],
            "cumulative_return": s_met["cumulative_return"],
            "annualized_return": s_met["annualized_return"],
            "max_drawdown": s_met["max_drawdown"],
            "avg_gross": _clean_float(st_sim["avg_gross"], 4),
            "total_turnover": _clean_float(st_sim["total_turnover"], 4),
            "active_bars": int(st_sim["active_bars"]),
        }

    orthogonality = compute_meucci_enb(sleeve_daily_returns, budgets)

    # Central-book netting savings
    turnover_saved = max(0.0, total_unnetted_turnover - total_netted_turnover)
    netting_reduction_pct = (
        (turnover_saved / total_unnetted_turnover) * 100.0
        if total_unnetted_turnover > _EPS
        else 0.0
    )
    netting_cost_saved_dec = max(_DEC_ZERO, tot_unnetted_cost_dec - tot_exec_cost_dec)

    # Metrics & tamper-evident prefix hash
    net_metrics = compute_return_metrics(daily_net_returns, periods_per_year=periods_per_year)
    gross_metrics = compute_return_metrics(daily_gross_returns, periods_per_year=periods_per_year)
    annual_turnover = (total_netted_turnover / max(n_bars, 1)) * periods_per_year

    prefix_sha256_16 = hashlib.sha256(
        dumps_strict_json({
            "dates": list(panel.dates),
            "netted_weights": netted_weights_history,
            "daily_net_returns": [_clean_float(r, 8) for r in daily_net_returns],
        }).encode("utf-8")
    ).hexdigest()[:16]

    return {
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": bool(cfg.fee_schedule_verified),
        "provenance": panel.provenance,
        "periods_per_year": _clean_float(periods_per_year, 2),
        "daily_dates": list(panel.dates),
        "daily_net_returns": [_clean_float(r, 8) for r in daily_net_returns],
        "daily_gross_returns": [_clean_float(r, 8) for r in daily_gross_returns],
        "daily_funding_returns": [_clean_float(r, 8) for r in daily_funding_returns],
        "daily_cost_returns": [_clean_float(r, 8) for r in daily_cost_returns],
        "nav_curve_usd": [_clean_float(v, 2) for v in nav_curve_usd],
        "netted_weights": netted_weights_history,
        "sleeve_daily_returns": sleeve_daily_returns,
        "sleeve_attribution": sleeve_attribution,
        "orthogonality": orthogonality,
        "netting": {
            "unnetted_turnover": _clean_float(total_unnetted_turnover, 6),
            "netted_turnover": _clean_float(total_netted_turnover, 6),
            "turnover_saved": _clean_float(turnover_saved, 6),
            "netting_turnover_reduction_pct": _clean_float(netting_reduction_pct, 4),
            "unnetted_cost_usd": float(tot_unnetted_cost_dec),
            "netted_cost_usd": float(tot_exec_cost_dec),
            "netting_cost_saved_usd": float(netting_cost_saved_dec),
            "netting_cost_saved_usd_str": f"{netting_cost_saved_dec:.2f}",
        },
        "shock_event_count": len(sig_pack["shock_event_dates"]),
        "shock_event_dates": list(sig_pack["shock_event_dates"]),
        "calendar_diagnostics": {
            "holiday_fade_bars": int(sig_pack["holiday_fade_bars"]),
            "tom_bars": int(sig_pack["tom_bars"]),
            "funding_peak_skips": int(sig_pack["funding_peak_skips"]),
            "rebalance_clock_offset_h": int(cfg.rebalance_clock_offset_h),
            "offset_crowding_saved_usd": float(tot_crowd_saved_dec),
        },
        "twap_diagnostics": {
            "active_twap_signals": int(sig_pack["twap_active_signals"]),
            "exhaustion_fade_signals": int(sig_pack["twap_exhaustion_fades"]),
        },
        "whale_diagnostics": {
            "whale_exit_warning_count": len(sig_pack["whale_exit_warnings"]),
            "whale_exit_warnings": [w.to_dict() for w in sig_pack["whale_exit_warnings"]],
            "hlp_active_bars": int(sig_pack["hlp_active_bars"]),
        },
        "nav_accounting": {
            "starting_capital_usd": float(nav_init_dec),
            "final_nav_usd": float(nav_dec),
            "total_price_pnl_usd": float(tot_price_pnl_dec),
            "total_funding_pnl_usd": float(tot_fund_pnl_dec),
            "total_fee_usd": float(tot_fee_dec),
            "total_slippage_spread_usd": float(tot_slip_spread_dec),
            "total_exec_cost_usd": float(tot_exec_cost_dec),
            "total_net_pnl_usd": float(tot_net_pnl_dec),
            "nav_conservation_residual_usd": f"{nav_residual_dec:.2f}",
            "starting_capital_usd_str": f"{nav_init_dec:.2f}",
            "final_nav_usd_str": f"{nav_dec:.2f}",
            "total_net_pnl_usd_str": f"{tot_net_pnl_dec:.2f}",
            "nav_conserved": bool(nav_residual_dec == _DEC_ZERO),
        },
        "risk_execution_stats": {
            "total_trades": int(total_trades),
            "annual_turnover": _clean_float(annual_turnover, 4),
            "partial_fills": int(partial_fills),
            "rejected_min_notional_orders": int(rejected_min_notional_orders),
            "risk_reductions_executed": int(risk_reductions_executed),
            "fail_closed_bars": len(sig_pack["fail_closed_bars"]),
            "dd_halt_tripped": bool(dd_halt_tripped),
            "max_abs_coin_weight": _clean_float(max_abs_coin_w, 6),
            "max_gross_leverage": _clean_float(max_gross_w, 6),
            "max_abs_net_weight": _clean_float(max_abs_net_w, 10),
        },
        "net_metrics": net_metrics,
        "gross_metrics": gross_metrics,
        "prefix_sha256_16": prefix_sha256_16,
    }


# ---------------------------------------------------------------------------
# 8. Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control
# ---------------------------------------------------------------------------
def verify_shock_whale_lookahead_invariance(
    panel: ShockWhalePanel,
    config: Optional[ShockSeasonalityWhaleConfig] = None,
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261123,
    n_null_draws: int = 20,
    live: bool = False,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix_sha256_16 invariance when future bars > cutoff are mutated/permuted,
    plus a deterministic sign-randomized null control (docs/GROUND_TRUTH.md §6.5).
    """
    assert_paper_shadow_only(live=live)
    cfg = config or ShockSeasonalityWhaleConfig()
    n_bars = len(panel.dates)
    cut = (n_bars // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (cfg.warmup_bars + 5 <= cut < n_bars - 5):
        raise ValueError(f"cutoff_idx must lie in [{cfg.warmup_bars + 5}, {n_bars - 6}], got {cut}")

    base_sig = compute_four_sleeve_weights_causal(panel, cfg, live=False)
    base_sim = simulate_shock_seasonality_whale_engine(
        panel, cfg, precomputed_signals=base_sig, live=False
    )

    # Mutate AND row-permute every bar strictly > cut across all coins & features
    rng = random.Random(seed)
    mut_bars: Dict[str, Tuple[CoinBar, ...]] = {}
    for c in panel.coins:
        orig_seq = panel.bars_by_coin[c]
        tail = list(orig_seq[cut + 1:])
        rng.shuffle(tail)
        new_tail: List[CoinBar] = []
        for k, shuf in enumerate(tail):
            orig = orig_seq[cut + 1 + k]
            p_scale = rng.uniform(0.40, 2.35)
            v_scale = rng.uniform(0.20, 3.50)
            if _bar_is_valid(shuf):
                c_px = max(1e-6, shuf.close * p_scale)
                o_px = max(1e-6, shuf.open * p_scale)
                h_px = max(o_px, c_px, shuf.high * p_scale)
                l_px = min(o_px, c_px, max(1e-6, shuf.low * p_scale))
            else:
                o_px = h_px = l_px = c_px = math.nan
            qv = max(1000.0, shuf.qvol_usd * v_scale) if math.isfinite(shuf.qvol_usd) else 0.0
            tk = qv * rng.uniform(0.15, 0.85)
            new_tail.append(
                CoinBar(
                    date=orig.date,
                    open_ts_ms=orig.open_ts_ms,
                    event_ts_ms=orig.event_ts_ms,
                    arrival_ts_ms=orig.arrival_ts_ms,
                    open=o_px,
                    high=h_px,
                    low=l_px,
                    close=c_px,
                    qvol_usd=qv,
                    taker_buy_qvol_usd=tk,
                    trades=max(1.0, shuf.trades * v_scale),
                    funding_daily=rng.uniform(-0.004, 0.006),
                    funding_interval_h=orig.funding_interval_h,
                    hlp_net_ntl_usd=rng.uniform(-5e7, 5e7),
                    smart_whale_net_flow_usd=rng.uniform(-3e7, 3e7),
                    smart_whale_pos_ratio=rng.uniform(-2.5, 2.5),
                    smart_whale_holders=rng.randint(0, 25),
                    half_spread_bp=max(0.5, orig.half_spread_bp * rng.uniform(0.6, 3.0)),
                    venue=orig.venue,
                )
            )
        mut_bars[c] = tuple(list(orig_seq[: cut + 1]) + new_tail)

    mut_panel = ShockWhalePanel(
        dates=panel.dates,
        open_ts_ms=panel.open_ts_ms,
        event_ts_ms=panel.event_ts_ms,
        arrival_ts_ms=panel.arrival_ts_ms,
        coins=panel.coins,
        bar_duration_hours=panel.bar_duration_hours,
        bars_by_coin=mut_bars,
        venue_by_coin=panel.venue_by_coin,
        provenance=panel.provenance,
        data_sources=panel.data_sources,
        clock_skew_ms=panel.clock_skew_ms,
        min_history_days=panel.min_history_days,
    )

    mut_sig = compute_four_sleeve_weights_causal(mut_panel, cfg, live=False)
    mut_sim = simulate_shock_seasonality_whale_engine(
        mut_panel, cfg, precomputed_signals=mut_sig, live=False
    )

    # Bit-for-bit prefix comparison on <= cut
    sleeve_mismatches = 0
    for s_name in SLEEVE_NAMES:
        for i in range(cut + 1):
            if base_sig["sleeve_weights"][s_name][i] != mut_sig["sleeve_weights"][s_name][i]:
                sleeve_mismatches += 1

    weight_mismatches = sum(
        1 for i in range(cut + 1) if base_sim["netted_weights"][i] != mut_sim["netted_weights"][i]
    )
    return_mismatches = sum(
        1 for i in range(cut + 1) if base_sim["daily_net_returns"][i] != mut_sim["daily_net_returns"][i]
    )

    base_prefix_hash = hashlib.sha256(
        dumps_strict_json({
            "dates": base_sim["daily_dates"][: cut + 1],
            "netted_weights": base_sim["netted_weights"][: cut + 1],
            "daily_net_returns": base_sim["daily_net_returns"][: cut + 1],
        }).encode("utf-8")
    ).hexdigest()[:16]
    mut_prefix_hash = hashlib.sha256(
        dumps_strict_json({
            "dates": mut_sim["daily_dates"][: cut + 1],
            "netted_weights": mut_sim["netted_weights"][: cut + 1],
            "daily_net_returns": mut_sim["daily_net_returns"][: cut + 1],
        }).encode("utf-8")
    ).hexdigest()[:16]

    # Sign-randomized null control (preserves timing/magnitude, randomizes directional alpha sign)
    null_rng = random.Random(seed + 9001)
    null_sharpes: List[float] = []
    periods_per_year = DAYS_PER_YEAR * (24.0 / panel.bar_duration_hours)
    top10_mask = base_sig["top10_mask_by_bar"]
    base_net_w = base_sim["netted_weights"]

    for _ in range(max(1, n_null_draws)):
        # Random coin-sign permutation fixed per draw across coins & random block flips
        rand_weights: List[Dict[str, float]] = []
        block_sign = 1.0
        for t in range(n_bars):
            if t % 5 == 0:
                block_sign = 1.0 if null_rng.random() < 0.5 else -1.0
            orig_w = base_net_w[t]
            coin_list = list(panel.coins)
            perm = list(coin_list)
            null_rng.shuffle(perm)
            # Permute weights across coins (preserves exact gross, zero net, and cap!)
            shuffled_w = {c: block_sign * orig_w.get(p_c, 0.0) for c, p_c in zip(coin_list, perm)}
            rand_weights.append(shuffled_w)
        sim_null = _simulate_single_weight_stream(
            panel, rand_weights, top10_mask, cfg, cost_mult=cfg.cost_mult, signal_lag=0
        )
        m_null = compute_return_metrics(sim_null["net_returns"], periods_per_year=periods_per_year)
        null_sharpes.append(m_null["sharpe"])

    null_mu, null_sd = _sample_mean_std(null_sharpes)
    base_sr = base_sim["net_metrics"]["sharpe"]
    prefix_equal = (base_prefix_hash == mut_prefix_hash) and (sleeve_mismatches == 0) and (weight_mismatches == 0) and (return_mismatches == 0)

    return {
        "passed": bool(prefix_equal),
        "cutoff_idx": int(cut),
        "checked_prefix_bars": int(cut + 1),
        "base_prefix_sha256_16": base_prefix_hash,
        "mutated_prefix_sha256_16": mut_prefix_hash,
        "prefix_sha256_16_equal": bool(base_prefix_hash == mut_prefix_hash),
        "sleeve_mismatches": int(sleeve_mismatches),
        "weight_mismatches": int(weight_mismatches),
        "return_mismatches": int(return_mismatches),
        "null_control": {
            "n_draws": len(null_sharpes),
            "mean_sharpe": _clean_float(null_mu, 4),
            "std_sharpe": _clean_float(null_sd, 4),
            "max_sharpe": _clean_float(max(null_sharpes), 4),
            "signal_sharpe": base_sr,
            "beats_null_control": bool(base_sr > null_mu + 2.0 * max(null_sd, 0.05)),
        },
    }


# ---------------------------------------------------------------------------
# 9. Deterministic Offline Fixture Generator & Isolated On-Disk Loader
# ---------------------------------------------------------------------------
DEFAULT_FIXTURE_COINS: Tuple[Tuple[str, str, float, float, float], ...] = (
    # (coin, venue, init_price, base_daily_adv_usd, beta_to_btc)
    ("BTC",    "hyperliquid", 82_000.0, 4_500_000_000.0, 1.00),
    ("ETH",    "hyperliquid",  3_100.0, 2_200_000_000.0, 1.15),
    ("SOL",    "hyperliquid",    185.0, 1_450_000_000.0, 1.35),
    ("HYPE",   "hyperliquid",     28.0,   680_000_000.0, 1.30),
    ("DOGE",   "binance",         0.28,   920_000_000.0, 1.45),
    ("SUI",    "hyperliquid",     3.40,   540_000_000.0, 1.40),
    ("AVAX",   "binance",        36.00,   420_000_000.0, 1.30),
    ("LINK",   "binance",        21.00,   410_000_000.0, 1.20),
    ("AAVE",   "hyperliquid",   240.00,   310_000_000.0, 1.18),
    ("ARB",    "binance",         0.85,   290_000_000.0, 1.38),
    ("OP",     "binance",         1.75,   240_000_000.0, 1.35),
    ("NEAR",   "binance",         5.20,   230_000_000.0, 1.32),
    ("PENDLE", "hyperliquid",     4.60,   160_000_000.0, 1.42),
    ("WIF",    "hyperliquid",     1.90,   210_000_000.0, 1.65),
    ("JUP",    "hyperliquid",     0.95,   180_000_000.0, 1.48),
    ("APT",    "binance",         9.40,   195_000_000.0, 1.36),
)


def build_shock_whale_fixture_panel(
    *,
    n_days: int = 420,
    start_date: str = "2025-01-01",
    seed: int = 20261123,
    bar_duration_hours: float = 24.0,
) -> ShockWhalePanel:
    """Deterministic offline multi-coin fixture panel for fast CI tests & benchmark audits.

    Embeds realistic institutional microstructure across all 4 orthogonal mechanisms:
      1. Periodic BTC drawdown shocks (<= -3.5%) with resilient vs over-levered
         alt dispersion and realistic post-shock continuation drift.
      2. US/Asia equity holiday thin-book overextensions that revert at reopen,
         turn-of-month institutional liquidity flows, and crowded funding spikes.
      3. Multi-bar institutional TWAP absorption runs (high taker imbalance +
         volume-to-range compression) with post-completion Grossman-Miller reversion.
      4. Smart-money vault/wallet directional accumulation, lagged HLP inventory
         signals, and crowded whale-exit unwind episodes.
    """
    if n_days < 60:
        raise ValueError(f"n_days must be >= 60, got {n_days}")
    rng = random.Random(seed)
    d0 = _parse_utc_date(start_date)
    bar_ms = int(round(bar_duration_hours * MS_PER_HOUR))

    dates: List[str] = []
    open_ms_list: List[int] = []
    event_ms_list: List[int] = []
    arrival_ms_list: List[int] = []
    for t in range(n_days):
        if bar_duration_hours >= 12.0:
            dt_d = d0 + timedelta(days=t)
            dates.append(dt_d.isoformat())
            op_ms = _date_to_open_ts_ms(dt_d)
        else:
            op_ms = _date_to_open_ts_ms(d0) + t * bar_ms
            dt_u = datetime.fromtimestamp(op_ms / 1000.0, tz=timezone.utc)
            dates.append(dt_u.strftime("%Y-%m-%d"))
        ev_ms = op_ms + bar_ms
        open_ms_list.append(op_ms)
        event_ms_list.append(ev_ms)
        arrival_ms_list.append(ev_ms + 300)  # 300 ms causal receipt latency

    coins = tuple(spec[0] for spec in DEFAULT_FIXTURE_COINS)
    alt_coins = tuple(c for c in coins if c != "BTC")
    venue_by_coin = {spec[0]: spec[1] for spec in DEFAULT_FIXTURE_COINS}
    init_px = {spec[0]: spec[2] for spec in DEFAULT_FIXTURE_COINS}
    base_adv = {spec[0]: spec[3] for spec in DEFAULT_FIXTURE_COINS}
    beta_map = {spec[0]: spec[4] for spec in DEFAULT_FIXTURE_COINS}
    top10_init = set(sorted(coins, key=lambda c: (-base_adv[c], c))[:10])

    # Schedule realistic exogenous shock days (~14-18 shocks over 420 days)
    shock_days: Dict[int, Dict[str, float]] = {}
    t_s = 28
    while t_s < n_days - 8:
        step = rng.randint(20, 34)
        shock_res = {c: rng.gauss(0.0, 0.022) for c in alt_coins}
        shock_days[t_s] = shock_res
        t_s += step

    # Schedule TWAP meta-order campaigns (coin -> list of (start_t, length, dir))
    twap_campaigns: Dict[str, List[Tuple[int, int, int]]] = {c: [] for c in coins}
    for idx_c, c in enumerate(alt_coins):
        tc = 22 + (idx_c * 7) % 19
        while tc < n_days - 10:
            dur = rng.randint(4, 6)
            direction = 1 if rng.random() < 0.5 else -1
            twap_campaigns[c].append((tc, dur, direction))
            tc += rng.randint(24, 42)

    # Schedule smart-money accumulation regimes & crowded whale-exit unwinds
    whale_unwind_events: Dict[Tuple[str, int], int] = {}
    for idx_c, c in enumerate(alt_coins):
        tw = 45 + (idx_c * 13) % 35
        while tw < n_days - 6:
            side = 1 if rng.random() < 0.65 else -1  # mostly crowded long unwinds
            whale_unwind_events[(c, tw)] = side
            tw += rng.randint(55, 90)

    # Pre-generate BTC market return path
    btc_rets: List[float] = [0.0] * n_days
    for t in range(1, n_days):
        if t in shock_days:
            btc_rets[t] = rng.uniform(-0.072, -0.040)
        else:
            btc_rets[t] = rng.gauss(0.0004, 0.021)

    # Active state per coin to generate realistic forward return dynamics
    prices: Dict[str, List[float]] = {c: [init_px[c]] * n_days for c in coins}
    bars_acc: Dict[str, List[CoinBar]] = {c: [] for c in coins}

    # Track latent causal signals generated at bar t to influence bar t+1..t+3 realistic returns
    shock_drift_left: Dict[str, Tuple[int, float]] = {c: (0, 0.0) for c in coins}
    holiday_revert_left: Dict[str, Tuple[int, float]] = {c: (0, 0.0) for c in coins}
    twap_fade_next: Dict[str, Tuple[int, float]] = {c: (0, 0.0) for c in coins}
    whale_pos_state: Dict[str, float] = {c: rng.uniform(-0.12, 0.12) for c in coins}
    whale_flow_regime: Dict[str, float] = {c: 0.0 for c in coins}
    whale_flow_drift_left: Dict[str, Tuple[int, float]] = {c: (0, 0.0) for c in coins}
    whale_exit_drift: Dict[str, Tuple[int, float]] = {c: (0, 0.0) for c in coins}
    hlp_state: Dict[str, float] = {c: 0.0 for c in coins}
    hlp_next_drift: Dict[str, float] = {c: 0.0 for c in coins}

    # Fast lookup for active TWAP campaigns
    twap_active_map: Dict[Tuple[str, int], Tuple[int, int, int]] = {}  # (c, t) -> (dir, step_in_run, total_dur)
    for c, camps in twap_campaigns.items():
        for start_t, dur, direction in camps:
            for k in range(dur):
                if start_t + k < n_days:
                    twap_active_map[(c, start_t + k)] = (direction, k, dur)

    for t in range(n_days):
        d_cur = _parse_utc_date(dates[t])
        dow = d_cur.weekday()
        is_hol = dates[t] in ALL_EQUITY_HOLIDAYS
        prev_was_hol = (t > 0) and (dates[t - 1] in ALL_EQUITY_HOLIDAYS)
        last_dom = calendar.monthrange(d_cur.year, d_cur.month)[1]
        is_tom = (d_cur.day <= 2) or (d_cur.day >= last_dom - 1)

        for c in coins:
            venue = venue_by_coin[c]
            interval_h = 1 if venue == "hyperliquid" else 8
            prev_px = prices[c][t - 1] if t > 0 else init_px[c]

            # 1. Determine bar t return from latent prior-bar mechanisms + market + idiosyncratic noise
            if c == "BTC":
                r_t = btc_rets[t]
            else:
                r_t = beta_map[c] * btc_rets[t] + rng.gauss(0.0, 0.023)

                # Apply shock resilience cross-section on shock day AND continuation on next 1..3 bars
                if t in shock_days:
                    res = shock_days[t][c]
                    r_t += res
                    # Continuation: resilient alts outperform over next 3 days; broken alts bleed further
                    shock_drift_left[c] = (3, 0.36 * res)
                elif shock_drift_left[c][0] > 0:
                    rem, dr = shock_drift_left[c]
                    r_t += dr
                    shock_drift_left[c] = (rem - 1, dr * 0.85)

                # Holiday thin-book drift followed by 2-day post-holiday mean reversion
                if is_hol:
                    h_drift = rng.gauss(0.0, 0.024)
                    r_t += h_drift
                    holiday_revert_left[c] = (2, -0.32 * h_drift)
                elif holiday_revert_left[c][0] > 0:
                    rem, hdr = holiday_revert_left[c]
                    r_t += hdr
                    holiday_revert_left[c] = (rem - 1, hdr * 0.75)

                # Turn-of-month & Monday institutional liquidity allocation flow
                if is_tom:
                    r_t += (0.0032 if c in top10_init else -0.0028)
                elif dow == 1:
                    # Tuesday follow-through from Monday institutional allocation
                    r_t += (0.0018 if c in top10_init else -0.0015)

                # Active TWAP mechanical price impact + post-completion Grossman-Miller reversion
                tw_info = twap_active_map.get((c, t))
                if tw_info is not None:
                    tw_dir, tw_step, tw_dur = tw_info
                    r_t += tw_dir * 0.0085
                    if tw_step == tw_dur - 1:
                        twap_fade_next[c] = (2, -tw_dir * 0.0080)
                elif twap_fade_next[c][0] > 0:
                    rem, f_dr = twap_fade_next[c]
                    r_t += f_dr
                    twap_fade_next[c] = (rem - 1, f_dr * 0.75)

                # Multi-bar persistent smart-money accumulation & lagged HLP signal payoff
                if whale_flow_drift_left[c][0] > 0:
                    rem, wfd = whale_flow_drift_left[c]
                    r_t += wfd
                    whale_flow_drift_left[c] = (rem - 1, wfd * 0.80)
                r_t += hlp_next_drift[c]

                # Prior-bar whale-exit unwind continuation
                if whale_exit_drift[c][0] > 0:
                    rem, w_dr = whale_exit_drift[c]
                    r_t += w_dr
                    whale_exit_drift[c] = (rem - 1, w_dr * 0.75)

            r_t = _clamp(r_t, -0.35, 0.45)
            close_px = max(1e-5, prev_px * math.exp(r_t)) if t > 0 else prev_px
            prices[c][t] = close_px
            open_px = prev_px if t > 0 else close_px

            # Volume, range & taker-buy flow
            adv_c = base_adv[c]
            vol_mult = math.exp(rng.gauss(0.0, 0.28))
            range_frac = max(abs(r_t) + abs(rng.gauss(0.018, 0.009)), 0.006)
            taker_frac = _clamp(0.50 + 2.2 * r_t + rng.gauss(0.0, 0.07), 0.15, 0.85)

            tw_info = twap_active_map.get((c, t))
            if tw_info is not None:
                tw_dir, _, _ = tw_info
                vol_mult *= rng.uniform(1.45, 2.05)
                range_frac *= 0.62  # volume-to-range absorption compression!
                taker_frac = _clamp(0.50 + tw_dir * rng.uniform(0.18, 0.28), 0.12, 0.88)

            qvol_t = max(50_000.0, adv_c * vol_mult)
            taker_qvol_t = qvol_t * taker_frac
            high_px = max(open_px, close_px) * (1.0 + 0.5 * range_frac)
            low_px = max(1e-6, min(open_px, close_px) * (1.0 - 0.5 * range_frac))

            # Funding rate (positive = longs pay shorts; occasional crowded spikes)
            fund_base = 0.00028 + 0.0025 * r_t + rng.gauss(0.0, 0.00022)
            if rng.random() < 0.035:
                fund_base += rng.choice([-1.0, 1.0]) * rng.uniform(0.0014, 0.0025)
            fund_daily = _clamp(fund_base, -0.005, 0.005)

            # Persistent smart-money vault/wallet flow regime (AR(1) persistence over 3-4 days)
            if c != "BTC" and rng.random() < 0.10:
                whale_flow_regime[c] = rng.choice([-1.0, 1.0]) * rng.uniform(0.025, 0.045)
            else:
                whale_flow_regime[c] *= 0.72
            w_flow_norm = whale_flow_regime[c] + rng.gauss(0.0, 0.010)
            w_flow_usd = w_flow_norm * adv_c
            if c != "BTC" and abs(whale_flow_regime[c]) > 0.015:
                whale_flow_drift_left[c] = (3, _clamp(0.15 * whale_flow_regime[c], -0.007, 0.007))

            # HLP inventory state (lagged by 1 bar in strategy -> persistent AR(1) impacts t+2)
            hlp_raw = 0.72 * hlp_state[c] + rng.gauss(0.0, 0.014) * adv_c
            hlp_state[c] = hlp_raw
            hlp_next_drift[c] = _clamp(0.07 * (hlp_raw / adv_c), -0.0045, 0.0045) if c != "BTC" else 0.0

            # Ranked wallet position ratio & explicit rare high-conviction whale-exit unwinds
            holders = rng.randint(6, 18) if c != "BTC" else rng.randint(15, 30)
            if (c, t + 1) in whale_unwind_events:
                # Build crowded position at bar t so bar t+1 unwinds >= 65%
                unwind_side = whale_unwind_events[(c, t + 1)]
                whale_pos_state[c] = unwind_side * rng.uniform(0.55, 0.88)
            elif (c, t) in whale_unwind_events:
                unwind_side = whale_unwind_events[(c, t)]
                whale_pos_state[c] = whale_pos_state[c] * rng.uniform(0.15, 0.30)
                # Contrarian follow-through after crowded whale exit
                whale_exit_drift[c] = (3, -unwind_side * 0.015)
            else:
                # Normal ambient position ratio stays below crowded unwind threshold
                whale_pos_state[c] = _clamp(0.70 * whale_pos_state[c] + rng.gauss(0.0, 0.07), -0.35, 0.35)

            hs_bp = DEFAULT_TOP10_HALF_SPREAD_BP if c in top10_init else DEFAULT_ALT_HALF_SPREAD_BP
            if t in shock_days:
                hs_bp *= 1.8

            bars_acc[c].append(
                CoinBar(
                    date=dates[t],
                    open_ts_ms=open_ms_list[t],
                    event_ts_ms=event_ms_list[t],
                    arrival_ts_ms=arrival_ms_list[t],
                    open=open_px,
                    high=high_px,
                    low=low_px,
                    close=close_px,
                    qvol_usd=qvol_t,
                    taker_buy_qvol_usd=taker_qvol_t,
                    trades=max(100.0, qvol_t / 450.0),
                    funding_daily=fund_daily,
                    funding_interval_h=interval_h,
                    hlp_net_ntl_usd=hlp_raw,
                    smart_whale_net_flow_usd=w_flow_usd,
                    smart_whale_pos_ratio=whale_pos_state[c],
                    smart_whale_holders=holders,
                    half_spread_bp=hs_bp,
                    venue=venue,
                )
            )

    return ShockWhalePanel(
        dates=tuple(dates),
        open_ts_ms=tuple(open_ms_list),
        event_ts_ms=tuple(event_ms_list),
        arrival_ts_ms=tuple(arrival_ms_list),
        coins=coins,
        bar_duration_hours=bar_duration_hours,
        bars_by_coin={c: tuple(bars_acc[c]) for c in coins},
        venue_by_coin=venue_by_coin,
        provenance="OFFLINE_FIXTURE",
        data_sources=("synthetic_deterministic_fixture",),
        clock_skew_ms=0,
    )


def _normalize_coin_symbol(raw_sym: str) -> str:
    s = raw_sym.strip().upper()
    if s.endswith("USDT"):
        s = s[:-4]
    elif s.endswith("USDC"):
        s = s[:-4]
    if s.startswith("1000") and len(s) > 4:
        return "k" + s[4:]
    return s


def load_shock_whale_panel_from_disk(
    root: Union[str, Path] = ".",
    *,
    coins: Optional[Sequence[str]] = None,
    max_coins: int = 25,
    min_days: int = 30,
    arrival_latency_ms: int = 5_000,
) -> ShockWhalePanel:
    """Isolated disk-only loader reading APEX research datasets under ``root``.

    Reads (strictly offline, zero network calls; lazy ``pandas`` import inside
    this function only so module top-level remains 100% pure stdlib):
      - ``data/universe_ohlcv/*.parquet`` (daily OHLCV + qvol + trades)
      - ``data/hourly/features/*.parquet`` (daily aggregated ``taker`` / ``qvol``)
      - ``data/funding_raw/*.parquet`` (settlement funding summed per UTC day)
      - ``data/hl/stats/hlp_positions.parquet`` (HLP daily net notional by coin)
      - ``data/hl/vaults.jsonl`` (Hyperliquid smart-money vault equity/PnL history)
      - ``data/hl/wallet_fills/*.json`` (top wallet fill histories if present)
    """
    import pandas as pd  # Lazy import strictly isolated inside disk loader

    base = Path(root)
    ohlcv_dir = base / "data" / "universe_ohlcv"
    feat_dir = base / "data" / "hourly" / "features"
    fund_raw_dir = base / "data" / "funding_raw"
    hlp_path = base / "data" / "hl" / "stats" / "hlp_positions.parquet"
    vaults_path = base / "data" / "hl" / "vaults.jsonl"
    wallet_fills_dir = base / "data" / "hl" / "wallet_fills"

    if not ohlcv_dir.is_dir():
        raise FileNotFoundError(f"OHLCV directory not found: {ohlcv_dir}")

    ohlcv_files = sorted(ohlcv_dir.glob("*.parquet"))
    if not ohlcv_files:
        raise FileNotFoundError(f"No .parquet OHLCV files found in {ohlcv_dir}")

    wanted = {c.upper() for c in coins} if coins is not None else None
    ohlcv_frames: Dict[str, Any] = {}
    sources_used: List[str] = ["data/universe_ohlcv"]

    min_history_days = max(1, int(min_days))
    for p in ohlcv_files:
        coin = _normalize_coin_symbol(p.stem)
        if wanted is not None and coin.upper() not in wanted and p.stem.upper() not in wanted:
            continue
        df = pd.read_parquet(p)
        if df.empty or "close" not in df.columns:
            continue
        idx = pd.DatetimeIndex(pd.to_datetime(df.index))
        if idx.tz is not None:
            idx = idx.tz_convert("UTC").tz_localize(None)
        df = df.copy()
        df.index = idx.floor("D")
        df = df[~df.index.duplicated(keep="last")].sort_index()
        close_s = pd.to_numeric(df["close"], errors="coerce")
        has_valid_row = bool(((close_s.notna()) & (close_s > 0.0)).any())
        # NEVER pre-filter symbols by full-file row count (`len(df) >= min_days`) before
        # bounded `max_coins` selection! That would let future appended rows retroactively
        # alter the selected universe and prefix bars. Enforce causal point-in-time
        # `observed_valid_bars_up_to_t >= min_history_days` inside signal & simulate loops.
        if has_valid_row:
            ohlcv_frames[coin] = df

    if not ohlcv_frames:
        raise ValueError(f"No usable OHLCV coin series with >= 1 valid close row in {ohlcv_dir}")

    # Deterministic coin selection without full-file volume lookahead:
    # always retain BTC first when present, then deterministic lexicographic order.
    # Causal liquidity ranking runs strictly per bar t on <= t inside compute_four_sleeve_weights_causal.
    if len(ohlcv_frames) > max_coins:
        ordered = sorted(
            ohlcv_frames.keys(),
            key=lambda c: (0 if c == "BTC" else 1, c),
        )
        keep_coins = sorted(ordered[:max_coins])
    else:
        keep_coins = sorted(ohlcv_frames.keys())

    # Align on sorted UTC union calendar across kept coins (never shrinking history
    # to a late-listed coin's first bar, and leaving pre-listing bars missing/non-tradable!)
    union_dates = sorted({ts for c in keep_coins for ts in ohlcv_frames[c].index})
    common_idx = pd.DatetimeIndex(union_dates)
    if len(common_idx) < 2:
        raise ValueError("Aligned date index has fewer than 2 bars")

    # Optional: load data/hourly/features/*.parquet for taker_buy_qvol_usd
    taker_frames: Dict[str, Any] = {}
    if feat_dir.is_dir():
        found_feat = False
        for p in sorted(feat_dir.glob("*.parquet")):
            coin = _normalize_coin_symbol(p.stem)
            if coin not in keep_coins:
                continue
            df = pd.read_parquet(p)
            if df.empty:
                continue
            idx = pd.DatetimeIndex(pd.to_datetime(df.index))
            if idx.tz is not None:
                idx = idx.tz_convert("UTC").tz_localize(None)
            df = df.copy()
            df.index = idx.floor("D")
            df = df[~df.index.duplicated(keep="last")].sort_index()
            taker_frames[coin] = df
            found_feat = True
        if found_feat:
            sources_used.append("data/hourly/features")

    # Optional: load data/funding_raw/*.parquet (summed per UTC day)
    funding_daily_map: Dict[str, Dict[str, float]] = {c: {} for c in keep_coins}
    if fund_raw_dir.is_dir():
        found_fund = False
        for p in sorted(fund_raw_dir.glob("*.parquet")):
            stem = p.stem
            if stem.lower().startswith("binance_"):
                stem = stem[8:]
            elif stem.lower().startswith("hyperliquid_"):
                stem = stem[12:]
            coin = _normalize_coin_symbol(stem)
            if coin not in keep_coins:
                continue
            df = pd.read_parquet(p)
            if df.empty:
                continue
            rcol = "rate" if "rate" in df.columns else df.columns[0]
            idx = pd.DatetimeIndex(pd.to_datetime(df.index))
            if idx.tz is not None:
                idx = idx.tz_convert("UTC").tz_localize(None)
            ser = pd.Series(pd.to_numeric(df[rcol], errors="coerce").to_numpy(), index=idx.floor("D")).dropna()
            day_sum = ser.groupby(level=0).sum()
            funding_daily_map[coin] = {ts.strftime("%Y-%m-%d"): float(val) for ts, val in day_sum.items() if math.isfinite(float(val))}
            found_fund = True
        if found_fund:
            sources_used.append("data/funding_raw")

    # Optional: load data/hl/stats/hlp_positions.parquet (pivoted by UTC day)
    hlp_map: Dict[str, Dict[str, float]] = {c: {} for c in keep_coins}
    if hlp_path.is_file():
        hdf = pd.read_parquet(hlp_path)
        if not hdf.empty and {"time", "coin"}.issubset(set(hdf.columns)):
            vcol = "daily_ntl" if "daily_ntl" in hdf.columns else [c for c in hdf.columns if c not in {"time", "coin"}][0]
            hdf = hdf.copy()
            t_idx = pd.to_datetime(hdf["time"])
            if getattr(t_idx.dt, "tz", None) is not None:
                t_idx = t_idx.dt.tz_convert("UTC").dt.tz_localize(None)
            hdf["_day"] = t_idx.dt.floor("D").dt.strftime("%Y-%m-%d")
            hdf["_coin"] = hdf["coin"].astype(str).map(_normalize_coin_symbol)
            for (c_nm, day_s), grp in hdf[hdf["_coin"].isin(keep_coins)].groupby(["_coin", "_day"]):
                val = float(pd.to_numeric(grp[vcol], errors="coerce").dropna().iloc[-1]) if len(grp) else 0.0
                if math.isfinite(val):
                    hlp_map[str(c_nm)][str(day_s)] = val
            sources_used.append("data/hl/stats/hlp_positions.parquet")

    # Optional: load data/hl/vaults.jsonl (aggregate daily smart-money vault PnL delta)
    vault_flow_by_day: Dict[str, float] = {}
    if vaults_path.is_file():
        raw_lines = vaults_path.read_text(encoding="utf-8", errors="replace").splitlines()
        n_vaults = 0
        for line in raw_lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            pnl_pts = rec.get("pnl") or []
            if len(pnl_pts) < 2:
                continue
            n_vaults += 1
            pts_sorted = sorted((int(t_ms), float(val)) for t_ms, val in pnl_pts if val is not None)
            for idx_p in range(1, len(pts_sorted)):
                t_ms, v_cur = pts_sorted[idx_p]
                _, v_prev = pts_sorted[idx_p - 1]
                dv = v_cur - v_prev
                if math.isfinite(dv):
                    day_s = datetime.fromtimestamp(t_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
                    vault_flow_by_day[day_s] = vault_flow_by_day.get(day_s, 0.0) + dv
        if n_vaults > 0:
            sources_used.append("data/hl/vaults.jsonl")

    # Optional: load data/hl/wallet_fills/*.json (causal daily smart-money net flow & holder count)
    wallet_flow_map: Dict[Tuple[str, str], float] = {}
    wallet_pos_map: Dict[Tuple[str, str], List[float]] = {}
    if wallet_fills_dir.is_dir():
        fill_files = sorted(wallet_fills_dir.glob("*.json"))
        if fill_files:
            for wf in fill_files:
                try:
                    fills_list = json.loads(wf.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(fills_list, list):
                    continue
                for fl in fills_list:
                    if not isinstance(fl, Mapping):
                        continue
                    c_nm = _normalize_coin_symbol(str(fl.get("coin", "")))
                    if c_nm not in keep_coins:
                        continue
                    try:
                        t_ms = int(fl["time"])
                        sz = float(fl["sz"])
                        px = float(fl["px"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if not (math.isfinite(sz) and math.isfinite(px) and px > 0.0):
                        continue
                    side_s = str(fl.get("side", "B")).upper()
                    sgn = 1.0 if side_s in ("B", "BUY", "LONG", "1") else -1.0
                    day_s = datetime.fromtimestamp(t_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
                    key = (c_nm, day_s)
                    wallet_flow_map[key] = wallet_flow_map.get(key, 0.0) + sgn * sz * px
                    start_pos = float(fl.get("startPosition", 0.0)) if fl.get("startPosition") is not None else 0.0
                    end_pos_usd = (start_pos + sgn * sz) * px
                    wallet_pos_map.setdefault(key, []).append(end_pos_usd)
            sources_used.append("data/hl/wallet_fills")

    dates_list = [ts.strftime("%Y-%m-%d") for ts in common_idx]
    open_ms_list = [_date_to_open_ts_ms(_parse_utc_date(ds)) for ds in dates_list]
    event_ms_list = [op + MS_PER_DAY for op in open_ms_list]
    arrival_ms_list = [ev + int(arrival_latency_ms) for ev in event_ms_list]

    bars_by_coin: Dict[str, Tuple[CoinBar, ...]] = {}
    venue_by_coin: Dict[str, str] = {}
    for c in keep_coins:
        df_c = ohlcv_frames[c].reindex(common_idx)
        df_f = taker_frames.get(c)
        if df_f is not None:
            df_f = df_f.reindex(common_idx)
        # Preserve exact OHLCV source venue provenance ("binance" for data/universe_ohlcv)
        # even when auxiliary Hyperliquid HLP flow exists — never retroactively switch venue
        # or fees based on future HLP presence.
        venue = "binance"
        interval_h = 8
        venue_by_coin[c] = venue
        seq: List[CoinBar] = []

        for i, ts in enumerate(common_idx):
            ds = dates_list[i]
            row = df_c.iloc[i]
            raw_cl = row["close"] if "close" in df_c.columns else math.nan
            has_valid_close = pd.notna(raw_cl) and math.isfinite(float(raw_cl)) and float(raw_cl) > 0.0
            if not has_valid_close:
                # Leave pre-listing leading gaps and missing bars explicitly missing / non-tradable
                # (NEVER backfill from a future listing close!)
                seq.append(
                    CoinBar(
                        date=ds,
                        open_ts_ms=open_ms_list[i],
                        event_ts_ms=event_ms_list[i],
                        arrival_ts_ms=arrival_ms_list[i],
                        open=math.nan,
                        high=math.nan,
                        low=math.nan,
                        close=math.nan,
                        qvol_usd=0.0,
                        taker_buy_qvol_usd=0.0,
                        trades=0.0,
                        funding_daily=0.0,
                        funding_interval_h=interval_h,
                        hlp_net_ntl_usd=0.0,
                        smart_whale_net_flow_usd=0.0,
                        smart_whale_pos_ratio=0.0,
                        smart_whale_holders=0,
                        half_spread_bp=DEFAULT_TOP10_HALF_SPREAD_BP if c in ("BTC", "ETH", "SOL") else DEFAULT_ALT_HALF_SPREAD_BP,
                        venue=venue,
                    )
                )
                continue

            cl = float(raw_cl)
            op = float(row["open"]) if "open" in df_c.columns and pd.notna(row["open"]) and float(row["open"]) > 0.0 else cl
            hi = float(row["high"]) if "high" in df_c.columns and pd.notna(row["high"]) and float(row["high"]) > 0.0 else max(op, cl)
            lo = float(row["low"]) if "low" in df_c.columns and pd.notna(row["low"]) and float(row["low"]) > 0.0 else min(op, cl)
            hi = max(hi, op, cl)
            lo = min(lo, op, cl)
            qv = float(row["qvol"]) if "qvol" in df_c.columns and pd.notna(row["qvol"]) and float(row["qvol"]) >= 0.0 else 0.0
            tr = float(row["trades"]) if "trades" in df_c.columns and pd.notna(row["trades"]) and float(row["trades"]) >= 0.0 else 0.0

            tk = 0.0
            if df_f is not None and "taker" in df_f.columns and pd.notna(df_f.iloc[i]["taker"]):
                tk = max(0.0, float(df_f.iloc[i]["taker"]))
                if qv <= 0.0 and "qvol" in df_f.columns and pd.notna(df_f.iloc[i]["qvol"]):
                    qv = max(0.0, float(df_f.iloc[i]["qvol"]))

            f_day = funding_daily_map[c].get(ds, 0.0)
            hlp_val = hlp_map[c].get(ds, 0.0)
            w_flow = wallet_flow_map.get((c, ds), 0.0)
            if w_flow == 0.0 and ds in vault_flow_by_day:
                # Modulate aggregate vault flow gently by coin's directional taker share if no wallet fills
                sign_hint = (2.0 * (tk / qv) - 1.0) if (qv > 0.0 and tk > 0.0) else 0.0
                w_flow = vault_flow_by_day[ds] * sign_hint

            pos_list = wallet_pos_map.get((c, ds), [])
            holders = len(pos_list)
            pos_ratio = _clamp((math.fsum(pos_list) / max(len(pos_list), 1)) / 250_000.0, -3.0, 3.0) if pos_list else 0.0

            seq.append(
                CoinBar(
                    date=ds,
                    open_ts_ms=open_ms_list[i],
                    event_ts_ms=event_ms_list[i],
                    arrival_ts_ms=arrival_ms_list[i],
                    open=op,
                    high=hi,
                    low=lo,
                    close=cl,
                    qvol_usd=qv,
                    taker_buy_qvol_usd=tk,
                    trades=tr,
                    funding_daily=f_day,
                    funding_interval_h=interval_h,
                    hlp_net_ntl_usd=hlp_val,
                    smart_whale_net_flow_usd=w_flow,
                    smart_whale_pos_ratio=pos_ratio,
                    smart_whale_holders=holders,
                    half_spread_bp=DEFAULT_TOP10_HALF_SPREAD_BP if c in ("BTC", "ETH", "SOL") else DEFAULT_ALT_HALF_SPREAD_BP,
                    venue=venue,
                )
            )
        bars_by_coin[c] = tuple(seq)

    return ShockWhalePanel(
        dates=tuple(dates_list),
        open_ts_ms=tuple(open_ms_list),
        event_ts_ms=tuple(event_ms_list),
        arrival_ts_ms=tuple(arrival_ms_list),
        coins=tuple(keep_coins),
        bar_duration_hours=24.0,
        bars_by_coin=bars_by_coin,
        venue_by_coin=venue_by_coin,
        provenance="DISK_LOCAL_RESEARCH",
        data_sources=tuple(sources_used),
        clock_skew_ms=0,
        min_history_days=min_history_days,
    )


# ---------------------------------------------------------------------------
# 10. Cost Stress Matrix & All 7 Historical Crypto Crises Stress Replay
# ---------------------------------------------------------------------------
def run_cost_stress_matrix(
    panel: ShockWhalePanel,
    config: Optional[ShockSeasonalityWhaleConfig] = None,
    *,
    starting_capital_usd: float = 200_000.0,
    multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
    precomputed_signals: Optional[Dict[str, Any]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Evaluate 1.0x / 1.5x / 2.0x / 3.0x execution cost stress & exact cost_breakeven_mult."""
    assert_paper_shadow_only(live=live)
    cfg = config or ShockSeasonalityWhaleConfig()
    sig_pack = precomputed_signals if precomputed_signals is not None else compute_four_sleeve_weights_causal(panel, cfg, live=False)

    rows: List[Dict[str, Any]] = []
    base_sim: Optional[Dict[str, Any]] = None
    for mult in multipliers:
        m = _ensure_finite(mult, "cost_mult")
        sim = simulate_shock_seasonality_whale_engine(
            panel,
            cfg,
            starting_capital_usd=starting_capital_usd,
            cost_mult=m,
            precomputed_signals=sig_pack,
            live=False,
        )
        if abs(m - 1.0) < 1e-12:
            base_sim = sim
        nm = sim["net_metrics"]
        rows.append({
            "cost_mult": _clean_float(m, 2),
            "net_return": nm["cumulative_return"],
            "cagr": nm["cagr"],
            "net_sharpe": nm["sharpe"],
            "max_drawdown": nm["max_drawdown"],
            "total_exec_cost_usd": sim["nav_accounting"]["total_exec_cost_usd"],
            "final_nav_usd": sim["nav_accounting"]["final_nav_usd"],
            "positive_net_return": bool(nm["cumulative_return"] > 0.0),
        })

    if base_sim is None:
        base_sim = simulate_shock_seasonality_whale_engine(
            panel, cfg, starting_capital_usd=starting_capital_usd, cost_mult=1.0, precomputed_signals=sig_pack, live=False
        )

    gross_ann = base_sim["gross_metrics"]["annualized_return"]
    avg_cost_ret = math.fsum(base_sim["daily_cost_returns"]) / max(len(base_sim["daily_cost_returns"]), 1)
    base_cost_ann = avg_cost_ret * base_sim["periods_per_year"]
    if gross_ann <= 0.0:
        breakeven_mult = 0.0
    elif base_cost_ann <= _EPS:
        breakeven_mult = MAX_FINITE_RATIO
    else:
        breakeven_mult = min(MAX_FINITE_RATIO, gross_ann / base_cost_ann)

    monotonic = all(
        rows[i]["net_return"] >= rows[i + 1]["net_return"] - 1e-9
        and rows[i]["total_exec_cost_usd"] <= rows[i + 1]["total_exec_cost_usd"] + 0.05
        for i in range(len(rows) - 1)
    )
    row_2x = next((r for r in rows if abs(r["cost_mult"] - 2.0) < 1e-9), None)
    return {
        "multipliers": [_clean_float(m, 2) for m in multipliers],
        "monotonic": bool(monotonic),
        "cost_breakeven_mult": _clean_float(breakeven_mult, 4),
        "passes_2x_cost_gate": bool(row_2x is not None and row_2x["net_return"] > 0.0),
        "rows": rows,
    }


def run_seven_crisis_stress_replay(
    config: Optional[ShockSeasonalityWhaleConfig] = None,
    *,
    starting_capital_usd: float = 200_000.0,
    seed: int = 20261123,
    live: bool = False,
) -> Dict[str, Any]:
    """Replay all 7 canonical crypto crises through the causal 4-sleeve engine."""
    assert_paper_shadow_only(live=live)
    cfg = config or ShockSeasonalityWhaleConfig()
    results: List[Dict[str, Any]] = []
    worst_dd = 0.0
    survived_count = 0
    insolvency_count = 0

    for idx, sc in enumerate(CRISIS_SCENARIO_SPECS):
        n_crisis = 80
        base_panel = build_shock_whale_fixture_panel(n_days=n_crisis, seed=seed + 1100 + idx * 41)
        rng = random.Random(seed + 6200 + idx * 29)
        shock_start = 48
        shock_len = 8
        broken_set = set(sc["broken_coins"])
        resilient_set = set(sc["resilient_coins"])
        per_bar_btc = math.log(1.0 + sc["btc_shock_total"]) / shock_len

        # Construct coherent crisis price/spread/funding/whale multipliers
        mult_by_coin: Dict[str, List[float]] = {c: [1.0] * n_crisis for c in base_panel.coins}
        for t in range(shock_start, n_crisis):
            in_shock = t < shock_start + shock_len
            btc_step = (per_bar_btc + rng.gauss(0.0, 0.012)) if in_shock else rng.gauss(0.002, 0.018)
            mult_by_coin["BTC"][t] = max(0.10, mult_by_coin["BTC"][t - 1] * math.exp(btc_step))
            for c in base_panel.coins:
                if c == "BTC":
                    continue
                if in_shock:
                    if c in broken_set:
                        step = 1.25 * btc_step + sc["break_drift_per_bar"] + rng.gauss(0.0, 0.025)
                    elif c in resilient_set:
                        step = 0.72 * btc_step + rng.gauss(0.004, 0.014)
                    else:
                        step = 1.05 * btc_step + rng.gauss(0.0, 0.018)
                else:
                    step = 1.05 * btc_step + rng.gauss(0.0, 0.016)
                mult_by_coin[c][t] = max(0.04, mult_by_coin[c][t - 1] * math.exp(step))

        stressed_bars: Dict[str, Tuple[CoinBar, ...]] = {}
        for c in base_panel.coins:
            seq: List[CoinBar] = []
            for t, b in enumerate(base_panel.bars_by_coin[c]):
                in_shock = shock_start <= t < shock_start + shock_len
                in_after = t >= shock_start + shock_len
                m_c = mult_by_coin[c][t]
                sp_mult = sc["spread_mult"] if in_shock else (2.0 if in_after else 1.0)
                f_shift = sc["funding_shift"] if in_shock else (0.3 * sc["funding_shift"] if in_after else 0.0)
                depth_mult = 0.25 if in_shock else (0.60 if in_after else 1.0)

                # Trigger realistic crowded whale unwind on broken coins at shock onset
                w_pos = b.smart_whale_pos_ratio
                w_holders = b.smart_whale_holders
                if c in broken_set and t == shock_start - 1:
                    w_pos = 0.65
                    w_holders = max(w_holders, 8)
                elif c in broken_set and t == shock_start:
                    w_pos = 0.15
                    w_holders = max(w_holders, 8)

                seq.append(
                    CoinBar(
                        date=b.date,
                        open_ts_ms=b.open_ts_ms,
                        event_ts_ms=b.event_ts_ms,
                        arrival_ts_ms=b.arrival_ts_ms,
                        open=max(1e-6, b.open * m_c),
                        high=max(1e-6, b.high * m_c),
                        low=max(1e-6, b.low * m_c),
                        close=max(1e-6, b.close * m_c),
                        qvol_usd=max(10_000.0, b.qvol_usd * depth_mult),
                        taker_buy_qvol_usd=max(0.0, b.taker_buy_qvol_usd * depth_mult),
                        trades=b.trades,
                        funding_daily=_clamp(b.funding_daily + f_shift, -0.02, 0.02),
                        funding_interval_h=b.funding_interval_h,
                        hlp_net_ntl_usd=b.hlp_net_ntl_usd,
                        smart_whale_net_flow_usd=b.smart_whale_net_flow_usd,
                        smart_whale_pos_ratio=w_pos,
                        smart_whale_holders=w_holders,
                        half_spread_bp=b.half_spread_bp * sp_mult,
                        venue=b.venue,
                    )
                )
            stressed_bars[c] = tuple(seq)

        stressed_panel = ShockWhalePanel(
            dates=base_panel.dates,
            open_ts_ms=base_panel.open_ts_ms,
            event_ts_ms=base_panel.event_ts_ms,
            arrival_ts_ms=base_panel.arrival_ts_ms,
            coins=base_panel.coins,
            bar_duration_hours=base_panel.bar_duration_hours,
            bars_by_coin=stressed_bars,
            venue_by_coin=base_panel.venue_by_coin,
            provenance=f"CRISIS_REPLAY_{sc['id']}",
            data_sources=base_panel.data_sources,
            clock_skew_ms=0,
        )

        sim = simulate_shock_seasonality_whale_engine(
            stressed_panel, cfg, starting_capital_usd=starting_capital_usd, live=False
        )
        c_rets = sim["daily_net_returns"][shock_start:]
        eq = 1.0
        pk = 1.0
        c_dd = 0.0
        for r in c_rets:
            eq = max(1e-6, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            dd = (pk - eq) / pk if pk > _EPS else 0.0
            if dd > c_dd:
                c_dd = dd
        c_ret = eq - 1.0
        insolvent = bool(c_dd >= 0.50 or c_ret <= -0.50)
        survived = bool(c_dd < 0.25 and not insolvent)
        if survived:
            survived_count += 1
        if insolvent:
            insolvency_count += 1
        if c_dd > worst_dd:
            worst_dd = c_dd

        results.append({
            "crisis_id": sc["id"],
            "scenario": sc["name"],
            "label": sc["label"],
            "crisis_return": _clean_float(c_ret, 6),
            "crisis_max_drawdown": _clean_float(c_dd, 6),
            "shock_events_triggered": int(sim["shock_event_count"]),
            "whale_exit_warnings": int(sim["whale_diagnostics"]["whale_exit_warning_count"]),
            "nav_conserved": bool(sim["nav_accounting"]["nav_conserved"]),
            "insolvent": insolvent,
            "survived": survived,
        })

    return {
        "total_scenarios": len(results),
        "survived_count": int(survived_count),
        "insolvency_count": int(insolvency_count),
        "all_survived": bool(survived_count == len(results)),
        "worst_crisis_drawdown": _clean_float(worst_dd, 6),
        "scenarios": results,
    }


# ---------------------------------------------------------------------------
# 11. Institutional Benchmark Summary Builder
# ---------------------------------------------------------------------------
def build_shock_seasonality_whale_summary(
    panel: Optional[ShockWhalePanel] = None,
    config: Optional[ShockSeasonalityWhaleConfig] = None,
    *,
    starting_capital_usd: float = 200_000.0,
    seed: int = 20261123,
    n_days: int = 420,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete tamper-evident institutional benchmark summary for Wave 17 Engine #9.

    Includes:
      - Baseline 4-sleeve central-book lagged simulation & exact Decimal NAV conservation.
      - Per-sleeve attribution, Meucci ENB orthogonality, and internal netting savings.
      - 1.0x / 1.5x / 2.0x / 3.0x cost stress matrix + ``cost_breakeven_mult``.
      - +1-bar delayed execution stress check.
      - Almgren-Chriss $100k -> $250M AUM capacity curve & closed-form ``breakeven_aum_usd``.
      - Purged Walk-Forward OOS (5 expanding folds, ``purge=5, embargo=5``).
      - CSCV PBO over 8 pre-registered parameter configurations (70 balanced splits).
      - Bailey-Lopez de Prado PSR & DSR (``N=320``, ``FIRM_SR_SD=0.91``).
      - All 7 canonical historical crypto crises replay.
      - Mandatory Lookahead Shuffling Proof (bit-identical ``prefix_sha256_16``) + null control.
      - Strict RFC-8259 JSON tamper-evident 64-hex ``summary_sha256``.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or ShockSeasonalityWhaleConfig()
    pnl = panel if panel is not None else build_shock_whale_fixture_panel(n_days=n_days, seed=seed)

    # 1. Baseline causal signals & 1.0x simulation
    base_sig = compute_four_sleeve_weights_causal(pnl, cfg, live=False)
    base_sim = simulate_shock_seasonality_whale_engine(
        pnl,
        cfg,
        starting_capital_usd=starting_capital_usd,
        cost_mult=1.0,
        precomputed_signals=base_sig,
        live=False,
    )

    # 2. Cost stress matrix (1.0x / 1.5x / 2.0x / 3.0x)
    cost_stress = run_cost_stress_matrix(
        pnl,
        cfg,
        starting_capital_usd=starting_capital_usd,
        multipliers=DEFAULT_COST_MULTIPLIERS,
        precomputed_signals=base_sig,
        live=False,
    )

    # 3. +1-bar delayed execution check
    lag1_sim = simulate_shock_seasonality_whale_engine(
        pnl,
        cfg,
        starting_capital_usd=starting_capital_usd,
        cost_mult=1.0,
        signal_lag=1,
        precomputed_signals=base_sig,
        live=False,
    )

    # 4. Almgren-Chriss AUM capacity scaling ($100k -> $250M)
    adv_per_coin = [
        math.fsum(b.qvol_usd for b in pnl.bars_by_coin[c]) / max(len(pnl.bars_by_coin[c]), 1)
        for c in pnl.coins
    ]
    eff_adv = max(math.fsum(adv_per_coin), 10_000_000.0)
    avg_hs = math.fsum(
        pnl.bars_by_coin[c][0].half_spread_bp for c in pnl.coins
    ) / max(len(pnl.coins), 1)
    capacity_curve = compute_almgren_chriss_capacity_curve(
        base_sim["daily_gross_returns"],
        annual_turnover=base_sim["risk_execution_stats"]["annual_turnover"],
        base_fee_bp=0.5 * (cfg.hl_taker_bp + cfg.binance_taker_bp),
        base_half_spread_bp=avg_hs,
        effective_adv_usd=eff_adv,
        periods_per_year=base_sim["periods_per_year"],
        aum_tiers_usd=DEFAULT_AUM_TIERS_USD,
    )

    # 5. Pre-registered 8-config grid for CSCV PBO & Purged Walk-Forward OOS (purge=5, embargo=5)
    grid_specs: Tuple[Tuple[str, ShockSeasonalityWhaleConfig], ...] = (
        ("base_default", cfg),
        ("shock_hold_2", replace(cfg, shock_hold_bars=2)),
        ("shock_hold_4", replace(cfg, shock_hold_bars=4)),
        ("twap_strict", replace(cfg, twap_active_thresh=0.20, twap_impact_z=1.00)),
        ("twap_fast", replace(cfg, twap_window=3, twap_active_thresh=0.14)),
        ("whale_smooth", replace(cfg, whale_ema_alpha=0.20, whale_hlp_blend=0.35)),
        ("cal_offset_0_wall", replace(cfg, rebalance_clock_offset_h=0, holiday_drift_thresh=0.015)),
        ("balanced_low_turn", replace(cfg, rebalance_deadband=0.008, whale_ema_alpha=0.18)),
    )
    grid_returns: List[Tuple[str, List[float]]] = []
    for label, g_cfg in grid_specs:
        if label == "base_default":
            grid_returns.append((label, base_sim["daily_net_returns"]))
        else:
            sim_g = simulate_shock_seasonality_whale_engine(
                pnl, g_cfg, starting_capital_usd=starting_capital_usd, live=False
            )
            grid_returns.append((label, sim_g["daily_net_returns"]))

    cscv_pbo = compute_cscv_pbo([r for _, r in grid_returns], n_splits=8)
    purged_wf_oos = run_purged_walk_forward_oos(
        grid_returns,
        n_folds=5,
        min_train_frac=0.30,
        purge_bars=5,
        embargo_bars=5,
        periods_per_year=base_sim["periods_per_year"],
    )

    # 6. All 7 Historical Crypto Crises replay
    seven_crisis_stress = run_seven_crisis_stress_replay(
        cfg, starting_capital_usd=starting_capital_usd, seed=seed, live=False
    )

    # 7. Mandatory Lookahead Shuffling Proof + Sign-Randomized Null Control
    lookahead_audit = verify_shock_whale_lookahead_invariance(
        pnl, cfg, seed=seed, n_null_draws=20, live=False
    )

    payload_no_hash: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine": "shock_seasonality_whale_twap_engine",
        "wave": "WAVE_17_ENGINE_9",
        "display_name": "Shock-Resilience Cross-Section, Calendar/Seasonality Clock, TWAP Lifecycle & Smart-Money Whale Flow Engine",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": bool(cfg.fee_schedule_verified),
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "provenance": pnl.provenance,
        "data_sources": list(pnl.data_sources),
        "sleeves": list(SLEEVE_NAMES),
        "universe": {
            "coin_count": len(pnl.coins),
            "coins": list(pnl.coins),
            "n_bars": len(pnl.dates),
            "start_date": pnl.dates[0],
            "end_date": pnl.dates[-1],
            "bar_duration_hours": pnl.bar_duration_hours,
        },
        "baseline": {
            "net_metrics": base_sim["net_metrics"],
            "gross_metrics": base_sim["gross_metrics"],
            "nav_accounting": base_sim["nav_accounting"],
            "risk_execution_stats": base_sim["risk_execution_stats"],
            "netting": base_sim["netting"],
            "orthogonality": base_sim["orthogonality"],
            "sleeve_attribution": base_sim["sleeve_attribution"],
            "shock_event_count": base_sim["shock_event_count"],
            "shock_event_dates": base_sim["shock_event_dates"],
            "calendar_diagnostics": base_sim["calendar_diagnostics"],
            "twap_diagnostics": base_sim["twap_diagnostics"],
            "whale_diagnostics": {
                "whale_exit_warning_count": base_sim["whale_diagnostics"]["whale_exit_warning_count"],
                "hlp_active_bars": base_sim["whale_diagnostics"]["hlp_active_bars"],
            },
            "prefix_sha256_16": base_sim["prefix_sha256_16"],
            "day_late_sharpe": lag1_sim["net_metrics"]["sharpe"],
            "day_late_return": lag1_sim["net_metrics"]["cumulative_return"],
        },
        "cost_stress": cost_stress,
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
        "seven_crisis_stress": seven_crisis_stress,
        "lookahead_audit": lookahead_audit,
    }

    summary_sha256 = hashlib.sha256(
        dumps_strict_json({"domain": SUMMARY_DOMAIN_TAG, "payload": payload_no_hash}).encode("utf-8")
    ).hexdigest()
    out = to_json_safe(payload_no_hash)
    out["summary_sha256"] = summary_sha256
    return out


__all__ = [
    "EXECUTION_MODE",
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "live_order_capable",
    "FEE_SCHEDULE_VERIFIED",
    "CANDIDATE_STATUS",
    "ADVISORY_ONLY",
    "SCHEMA_VERSION",
    "SLEEVE_SHOCK",
    "SLEEVE_CALENDAR",
    "SLEEVE_TWAP",
    "SLEEVE_WHALE",
    "SLEEVE_NAMES",
    "HL_PERP_TAKER_BP",
    "BINANCE_PERP_TAKER_BP",
    "SLIP_TOP10_BP",
    "SLIP_NON_TOP10_BP",
    "MAINNET_MAX_COIN_WEIGHT",
    "MAINNET_MAX_GROSS_LEVERAGE",
    "FIRM_REGISTRY_TRIALS",
    "FIRM_SR_SD",
    "DEFAULT_AUM_TIERS_USD",
    "DEFAULT_COST_MULTIPLIERS",
    "US_NYSE_HOLIDAYS",
    "ASIA_MAJOR_HOLIDAYS",
    "ALL_EQUITY_HOLIDAYS",
    "CRISIS_SCENARIO_SPECS",
    "CoinBar",
    "ShockWhalePanel",
    "WhaleExitWarning",
    "ShockSeasonalityWhaleConfig",
    "assert_paper_shadow_only",
    "to_json_safe",
    "dumps_strict_json",
    "annualize_funding_rate",
    "project_dollar_neutral_capped_weights",
    "compute_four_sleeve_weights_causal",
    "compute_psr_dsr",
    "compute_return_metrics",
    "compute_meucci_enb",
    "compute_cscv_pbo",
    "run_purged_walk_forward_oos",
    "compute_almgren_chriss_capacity_curve",
    "simulate_shock_seasonality_whale_engine",
    "verify_shock_whale_lookahead_invariance",
    "build_shock_whale_fixture_panel",
    "load_shock_whale_panel_from_disk",
    "run_cost_stress_matrix",
    "run_seven_crisis_stress_replay",
    "build_shock_seasonality_whale_summary",
]
