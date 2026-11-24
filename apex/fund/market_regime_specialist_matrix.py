"""APEX Wave 18 — Per-Market & Per-Pair Causal Strategy/Parameter Specialization Matrix
+ Fresh Multi-Timeframe (D1 Live Overlay + 1H Live Crypto) & Data-Freshness Auditor.

Formal Mathematical & Causal Specification (per ``docs/GROUND_TRUTH.md`` §0, §2, §5, §6 & ``AGENTS.md`` §1)
-----------------------------------------------------------------------------------------------------------
1. Motivation & Core Hypothesis:
   Global one-size-fits-all parameters systematically underperform across heterogeneous market microstructures:
   - Institutional crypto majors (BTC, ETH, SOL) exhibit intermediate trend persistence and funding-carry regimes.
   - High-beta / meme perpetuals (DOGE, kPEPE, WIF, FARTCOIN, SPX, PUMP) suffer violent blow-off reversals and
     extreme funding-crowding squeezes where slow trend rules get whipsawed.
   - Precious metals (XAUUSD / GLD / PAXG / SLV) reward breakout / ATR-trailed trend and dip-buying.
   - Macro FX & rates (FXE/EUR, FXY/JPY, TLT) exhibit slower macro carry/trend cycles vs equity index overnight drift.
   - Structural relative-value pairs (ETH/BTC, SOL/ETH, GLD/SLV, QQQ/SPY, TLT/SPY, USO/UNG, PAXG/GLD) follow
     mean-reverting or momentum spread dynamics governed by a strictly causal rolling OLS hedge ratio ``beta_t``.

2. Strictly Causal Nested Walk-Forward Selection with Empirical-Bayes Shrinkage:
   To eliminate in-sample parameter overfitting across ``M`` markets and ``C`` (archetype, parameter) templates:
   - Each candidate ``(m, c)`` first generates a strictly causal net-of-cost daily (or hourly) return series
     ``r_{m,c}(t)`` where signals computed from closed bars ``<= t`` execute at bar ``t`` close (crossing realistic
     venue half-spread + taker fee + tiered slippage — NEVER mid fills) and earn bar ``t+1`` return + funding.
   - At periodic causal refit bars ``t`` (every ``rebal_interval`` bars once ``t >= min_train_bars``), every candidate
     ``c`` is scored STRICTLY on trailing observations ``<= t - purge_bars`` (``purge_bars = 5`` days / ``24`` hours):

         SR_train(m, c; t) = mean(r_{m,c}[t_0 : t - purge]) / std(r_{m,c}[t_0 : t - purge]) * sqrt(P_yr)

   - To prevent single-market noise chasing, raw market Sharpes shrink via Empirical-Bayes toward the asset-class
     cluster prior ``SR_cluster(g(m), c; t)`` (mean over peer markets in the same cluster ``g(m)`` strictly ``<= t - purge``):

         S_EB(m, c; t) = (n_{m,c} / (n_{m,c} + kappa)) * SR_train(m, c; t)
                       + (kappa / (n_{m,c} + kappa)) * SR_cluster(g(m), c; t)

   - **Stability & Honest Abstention Gate:** A market ``m`` activates ONLY if its winning ``c*`` satisfies:
       (a) ``S_EB(m, c*; t) >= min_train_sr`` AND ``SR_train(m, c*; t) > 0.0``
       (b) Both trailing sub-halves ``[first half, second half]`` have Sharpe ``>= min_half_sr`` (vetoing one-off spikes)
       (c) Market data freshness is valid (``data_age_h <= max_data_age_h``, fail-closed on stale/NaN/Inf).
     Otherwise market ``m`` receives ``0.0`` weight (honest abstention instead of forcing a losing rule onto a hostile market).

3. Exact 3-Way Causal A/B Verification:
   - ``UNIFORM_GLOBAL``: Single uniform global parameter template across all eligible markets & pairs.
   - ``CLUSTER_SPECIALIZED``: Each of the 8 asset clusters routes causally OOS to its cluster-optimal ``(strategy, params)``.
   - ``PER_MARKET_PAIR_SPECIALIST``: Every individual market & pair routes causally OOS via Empirical-Bayes shrinkage
     to its own winning ``(strategy*, param*)`` (or abstains at ``0.0``), with inverse-vol parity, single-market cap
     ``<= 15%``, cluster cap ``<= 35%``, and exact ``Decimal`` NAV conservation (``$0.00`` residual).

4. Statistical Skepticism & Constitutional Safety:
   - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``, ``LIVE_ORDER_CAPABLE = False``, ``FEE_SCHEDULE_VERIFIED = False``.
   - Imports ``REGISTRY_TRIALS`` directly from ``apex.trials`` (never hardcoded) and deflates DSR over
     ``N_eff = REGISTRY_TRIALS + n_grid_trials`` trials (with ``FIRM_SR_SD = 0.91``).
   - Ships bit-for-bit ``prefix_sha256`` lookahead-shuffling proof, shuffled-label null control, ``1.0x..3.0x`` cost
     stress ladder, 7-crisis stress replay, CSCV ``PBO``, Almgren-Chriss capacity scaling, and strict RFC-8259 JSON.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import math
from pathlib import Path
import posixpath
import random
import statistics
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# 0. Constitutional Safety, Mode & Registry Constants
# ---------------------------------------------------------------------------

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
ADVISORY_ONLY: bool = True
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"

ENGINE_ID: str = "market_regime_specialist_matrix"
ENGINE_VERSION: str = "WAVE18_SPECIALIST_MATRIX_V1"
SCHEMA_VERSION: str = "APEX_WAVE18_MARKET_SPECIALIST_MATRIX_V1"

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91

DAYS_PER_YEAR: float = 365.0
HOURS_PER_YEAR: float = 365.0 * 24.0
SQRT_365: float = math.sqrt(DAYS_PER_YEAR)
SQRT_8760: float = math.sqrt(HOURS_PER_YEAR)
BP_DIVISOR: float = 10_000.0
EULER_GAMMA: float = 0.5772156649015329

_CENT: Decimal = Decimal("0.01")
_DEC_ZERO: Decimal = Decimal("0.00")
_EPS: float = 1e-12
_STD_NORM = statistics.NormalDist(0.0, 1.0)

# Mode IDs for exact 3-way causal A/B proof
MODE_UNIFORM_GLOBAL: str = "UNIFORM_GLOBAL"
MODE_CLUSTER_SPECIALIZED: str = "CLUSTER_SPECIALIZED"
MODE_PER_MARKET_PAIR_SPECIALIST: str = "PER_MARKET_PAIR_SPECIALIST"

ALL_ROUTING_MODES: Tuple[str, ...] = (
    MODE_UNIFORM_GLOBAL,
    MODE_CLUSTER_SPECIALIZED,
    MODE_PER_MARKET_PAIR_SPECIALIST,
)

# 8 Distinct Global Market & Pair Clusters
CLUSTER_CRYPTO_MAJORS: str = "CRYPTO_MAJORS"
CLUSTER_CRYPTO_MEMES: str = "CRYPTO_MEMES_HIGHBETA"
CLUSTER_CRYPTO_L2_DEFI_AI: str = "CRYPTO_L2_DEFI_AI"
CLUSTER_PRECIOUS_METALS: str = "PRECIOUS_METALS_GOLD"
CLUSTER_ENERGY_COMMODITIES: str = "ENERGY_COMMODITIES"
CLUSTER_MACRO_EQUITIES_BONDS: str = "MACRO_EQUITIES_BONDS"
CLUSTER_FX_G10_CARRY: str = "FX_G10_CARRY"
CLUSTER_RELATIVE_VALUE_PAIRS: str = "RELATIVE_VALUE_PAIRS"

CRYPTO_MAJOR_SYMBOLS: frozenset[str] = frozenset({
    "BTC", "ETH", "SOL", "BNB", "XRP", "HYPE", "SUI", "LINK", "AVAX", "AAVE",
    "ADA", "LTC", "BCH", "DOT", "UNI", "NEAR", "TRX",
})
CRYPTO_MEME_SYMBOLS: frozenset[str] = frozenset({
    "DOGE", "kPEPE", "PEPE", "WIF", "kBONK", "BONK", "FARTCOIN", "SPX", "PUMP",
    "PENGU", "TRUMP", "POPCAT", "VIRTUAL", "AI16Z", "MOODENG", "MEW", "kSHIB",
})
CRYPTO_L2_DEFI_AI_SYMBOLS: frozenset[str] = frozenset({
    "ARB", "OP", "APT", "TIA", "SEI", "INJ", "ENA", "ONDO", "PENDLE", "TAO",
    "FET", "RENDER", "RNDR", "LDO", "MKR", "CRV", "ATOM", "FIL", "TON", "XLM",
})
PRECIOUS_METAL_SYMBOLS: frozenset[str] = frozenset({
    "GLD", "SLV", "PAXG", "CPER", "XAUUSD", "XAGUSD", "xyz:GOLD", "xyz:SILVER", "xyz:COPPER",
})
ENERGY_COMMODITY_SYMBOLS: frozenset[str] = frozenset({
    "USO", "UNG", "DBA", "CORN", "WEAT", "SOYB", "xyz:CL", "xyz:NATGAS",
})
MACRO_EQUITY_BOND_SYMBOLS: frozenset[str] = frozenset({
    "SPY", "QQQ", "EWJ", "TLT", "IEF", "HYG", "IWM", "EEM", "VNQ", "xyz:SP500", "xyz:XYZ100",
})
FX_G10_SYMBOLS: frozenset[str] = frozenset({
    "FXE", "FXY", "UUP", "EURUSD", "USDJPY", "GBPUSD", "AUDUSD", "xyz:EUR", "xyz:JPY",
})

# 17 Structural Relative-Value Pairs (tested strictly causally whenever both legs exist & align)
DEFAULT_STRUCTURAL_PAIRS: Tuple[Tuple[str, str, str], ...] = (
    ("ETH/BTC", "ETH", "BTC"),
    ("SOL/ETH", "SOL", "ETH"),
    ("HYPE/SOL", "HYPE", "SOL"),
    ("DOGE/BTC", "DOGE", "BTC"),
    ("AVAX/SOL", "AVAX", "SOL"),
    ("LINK/ETH", "LINK", "ETH"),
    ("AAVE/ETH", "AAVE", "ETH"),
    ("SUI/SOL", "SUI", "SOL"),
    ("BNB/BTC", "BNB", "BTC"),
    ("GLD/SLV", "GLD", "SLV"),
    ("QQQ/SPY", "QQQ", "SPY"),
    ("TLT/SPY", "TLT", "SPY"),
    ("FXE/FXY", "FXE", "FXY"),
    ("USO/UNG", "USO", "UNG"),
    ("PAXG/GLD", "PAXG", "GLD"),
    ("BTC/SPY", "BTC", "SPY"),
    ("ETH/QQQ", "ETH", "QQQ"),
)

# Venue-specific one-way friction schedules (taker_bp, half_spread_bp, slip_bp)
# Unverified base tiers flagged via FEE_SCHEDULE_VERIFIED = False per apex/venue_profiles.py
VENUE_ONEWAY_COST_BP: Mapping[str, Tuple[float, float, float]] = {
    "hyperliquid_top10": (4.5, 1.5, 2.0),   # 8.0 bp one-way (16 bp RT)
    "hyperliquid_alt": (4.5, 3.0, 6.0),     # 13.5 bp one-way (27 bp RT)
    "hyperliquid_meme": (4.5, 4.0, 8.0),    # 16.5 bp one-way (33 bp RT)
    "mt5_raw_fx_gold": (0.35, 0.65, 0.50),  # 1.5 bp one-way (3.0 bp RT — IC Markets Raw)
    "etf_macro_proxy": (0.50, 1.00, 1.00),  # 2.5 bp one-way (5.0 bp RT)
    "hip3_builder": (0.90, 2.00, 3.00),     # 5.9 bp one-way (11.8 bp RT)
}

# 7 Mandatory Crypto Crises (AGENTS.md §1 Pillar 5)
SEVEN_MANDATORY_CRISES: Tuple[Tuple[str, str, float, float], ...] = (
    ("black_thursday_2020", "2020-03-12 Black Thursday", -0.45, 3.0),
    ("may_2021_liquidation_crash", "2021-05-19 May Liquidation Crash", -0.35, 2.5),
    ("luna_ust_contagion_2022", "2022-05-09 LUNA/UST Contagion", -0.38, 2.5),
    ("ftx_venue_insolvency_2022", "2022-11-08 FTX Insolvency", -0.30, 3.0),
    ("usdc_depeg_2023", "2023-03-11 USDC SVB Depeg", -0.18, 2.0),
    ("yen_carry_shock_2024", "2024-08-05 Yen Carry Shock", -0.25, 2.5),
    ("hl_adl_cascade_2025", "2025-10-10 HL ADL Cascade", -0.32, 3.5),
)

DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (100_000.0, 1_000_000.0, 10_000_000.0, 50_000_000.0, 250_000_000.0)
DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)


# ---------------------------------------------------------------------------
# 1. Pure Math, Safety & Strict RFC-8259 Helpers
# ---------------------------------------------------------------------------

def _assert_not_live(live: bool) -> None:
    if live:
        raise PermissionError(
            f"{ENGINE_ID} is strictly PAPER_SHADOW_ONLY (LIVE_ORDER_CAPABLE=False); live execution is forbidden."
        )


def _assert_safe_output_path(path: Path) -> Path:
    raw_p = Path(path)
    resolved_p = raw_p.resolve()
    for candidate in (raw_p, resolved_p):
        norm = posixpath.normpath(str(candidate).replace("\\", "/")).lower()
        parts = [p for p in norm.split("/") if p]
        for i in range(len(parts) - 1):
            if parts[i] == "state" and parts[i + 1] == "mainnet":
                raise PermissionError(f"Refused write inside protected state/mainnet path: {path}")
    return resolved_p


def _is_valid_fresh_age(val: Any, max_age_hours: float) -> bool:
    if not _is_finite_real(val):
        return False
    fv = float(val)
    return 0.0 <= fv <= float(max_age_hours)


def _parse_bar_date_epoch(ds: str) -> Optional[float]:
    s = (ds or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def _is_tradfi_weekend_reopen(venue_profile: str, prev_date: str, cur_date: str, gap_bars: int) -> bool:
    if venue_profile != "etf_macro_proxy" or gap_bars <= 1 or gap_bars > 4:
        return False
    try:
        d_prev = date.fromisoformat(prev_date[:10])
        d_cur = date.fromisoformat(cur_date[:10])
    except ValueError:
        return False
    delta = (d_cur - d_prev).days
    if delta <= 1 or delta > 4:
        return False
    return any((d_prev + timedelta(days=k)).weekday() >= 5 for k in range(1, delta))


def _is_finite_real(val: Any) -> bool:
    t = type(val)
    if t is float:
        return math.isfinite(val)
    if t is int:
        return True
    if val is None or isinstance(val, bool) or t.__name__ in ("bool", "bool_"):
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _clean_float(val: Any, ndigits: int = 6) -> float:
    if not _is_finite_real(val):
        return 0.0
    v = round(float(val), ndigits)
    return 0.0 if v == 0.0 else v


def _q_cent(val: float) -> Decimal:
    if not math.isfinite(val):
        return _DEC_ZERO
    return Decimal(str(val)).quantize(_CENT, rounding=ROUND_HALF_UP)


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _mean_std(xs: Sequence[float]) -> Tuple[float, float]:
    n = len(xs)
    if n == 0:
        return 0.0, 0.0
    mu = math.fsum(xs) / n
    if n < 2:
        return mu, 0.0
    var = math.fsum((x - mu) ** 2 for x in xs) / (n - 1)
    return mu, math.sqrt(max(var, 0.0))


def _sanitize_json(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, Decimal):
        return format(obj, "f")
    if isinstance(obj, float):
        if not math.isfinite(obj):
            return 0.0
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return str(obj)


def dumps_strict_json(payload: Any) -> str:
    return json.dumps(_sanitize_json(payload), sort_keys=True, allow_nan=False, separators=(",", ":"))


def compute_return_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: float = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
) -> Dict[str, Any]:
    """Compute institutional return, tail-risk (VaR/CVaR), and deflated Sharpe metrics."""
    clean = [float(r) for r in returns if _is_finite_real(r)]
    n = len(clean)
    if n < 2:
        return {
            "n_bars": n,
            "cagr": 0.0,
            "cumulative_return": 0.0,
            "ann_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "max_drawdown": 0.0,
            "max_dd_duration_bars": 0,
            "var_95": 0.0,
            "cvar_95": 0.0,
            "var_99": 0.0,
            "cvar_99": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "dsr": 0.0,
            "psr": 0.0,
            "n_trials": int(n_trials),
        }

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    dd_dur = 0
    max_dd_dur = 0
    for r in clean:
        eq = max(1e-9, eq * (1.0 + r))
        if eq >= peak:
            peak = eq
            dd_dur = 0
        else:
            dd = (peak - eq) / peak
            if dd > max_dd:
                max_dd = dd
            dd_dur += 1
            if dd_dur > max_dd_dur:
                max_dd_dur = dd_dur

    cum_ret = eq - 1.0
    years = max(n / periods_per_year, 1e-6)
    cagr = (eq ** (1.0 / years) - 1.0) if eq > 0.0 else -1.0
    mu, sd = _mean_std(clean)
    ann_vol = sd * math.sqrt(periods_per_year)
    sr = (mu / sd * math.sqrt(periods_per_year)) if sd > _EPS else 0.0

    neg = [r for r in clean if r < 0.0]
    down_sd = math.sqrt(math.fsum(r * r for r in neg) / n) if neg else 0.0
    sortino = _clamp((mu / down_sd * math.sqrt(periods_per_year)) if down_sd > _EPS else 0.0, -50.0, 50.0)
    calmar = _clamp(cagr / max(max_dd, 1e-4), -50.0, 50.0)

    # Positive loss L_t = -r_t for empirical VaR & Acerbi-Tasche CVaR (invariant VaR <= CVaR)
    losses = sorted(-r for r in clean)

    def _var_cvar(alpha: float) -> Tuple[float, float]:
        idx = min(n - 1, max(0, int(math.ceil(alpha * n)) - 1))
        var_v = max(0.0, losses[idx])
        tail = losses[idx:]
        cvar_v = max(var_v, math.fsum(tail) / max(len(tail), 1))
        return var_v, cvar_v

    var95, cvar95 = _var_cvar(0.95)
    var99, cvar99 = _var_cvar(0.99)

    wins = [r for r in clean if r > 0.0]
    loss_sum = math.fsum(-r for r in neg)
    gain_sum = math.fsum(wins)
    pf = _clamp(gain_sum / loss_sum if loss_sum > _EPS else (10.0 if gain_sum > 0 else 0.0), 0.0, 20.0)
    win_rate = len(wins) / n

    # Higher moments for Bailey-Lopez de Prado PSR / DSR
    if sd > _EPS and n >= 4:
        m3 = math.fsum(((r - mu) / sd) ** 3 for r in clean) / n
        m4 = math.fsum(((r - mu) / sd) ** 4 for r in clean) / n
        skew = _clamp(m3, -10.0, 10.0)
        ex_kurt = _clamp(m4 - 3.0, -3.0, 30.0)
    else:
        skew, ex_kurt = 0.0, 0.0

    # Non-annualized SR per bar for exact Lo / Bailey-LdP denominator
    sr_bar = (mu / sd) if sd > _EPS else 0.0
    denom_sq = max(1e-6, 1.0 - skew * sr_bar + ((ex_kurt + 2.0) / 4.0) * (sr_bar * sr_bar))
    se_bar = math.sqrt(denom_sq / max(n - 1, 1))

    psr = _STD_NORM.cdf(sr_bar / se_bar) if se_bar > _EPS else 0.5
    eff_trials = max(int(n_trials), 1)
    if eff_trials <= 1:
        sr_star_ann = 0.0
    else:
        z1 = _STD_NORM.inv_cdf(1.0 - 1.0 / eff_trials)
        z2 = _STD_NORM.inv_cdf(1.0 - 1.0 / (eff_trials * math.e))
        sr_star_ann = FIRM_SR_SD * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    sr_star_bar = sr_star_ann / math.sqrt(periods_per_year)
    dsr = _STD_NORM.cdf((sr_bar - sr_star_bar) / se_bar) if se_bar > _EPS else 0.0

    return {
        "n_bars": n,
        "cagr": _clean_float(cagr, 6),
        "cumulative_return": _clean_float(cum_ret, 6),
        "ann_vol": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sr, 4),
        "sortino": _clean_float(sortino, 4),
        "calmar": _clean_float(calmar, 4),
        "max_drawdown": _clean_float(max_dd, 6),
        "max_dd_duration_bars": int(max_dd_dur),
        "var_95": _clean_float(var95, 6),
        "cvar_95": _clean_float(cvar95, 6),
        "var_99": _clean_float(var99, 6),
        "cvar_99": _clean_float(cvar99, 6),
        "win_rate": _clean_float(win_rate, 4),
        "profit_factor": _clean_float(pf, 4),
        "skewness": _clean_float(skew, 4),
        "excess_kurtosis": _clean_float(ex_kurt, 4),
        "psr": _clean_float(psr, 4),
        "dsr": _clean_float(dsr, 4),
        "n_trials": eff_trials,
    }


def classify_market_cluster(symbol: str) -> str:
    s = symbol.strip()
    su = s.upper()
    if "/" in s:
        return CLUSTER_RELATIVE_VALUE_PAIRS
    if s in PRECIOUS_METAL_SYMBOLS or su in PRECIOUS_METAL_SYMBOLS:
        return CLUSTER_PRECIOUS_METALS
    if s in ENERGY_COMMODITY_SYMBOLS or su in ENERGY_COMMODITY_SYMBOLS:
        return CLUSTER_ENERGY_COMMODITIES
    if s in MACRO_EQUITY_BOND_SYMBOLS or su in MACRO_EQUITY_BOND_SYMBOLS:
        return CLUSTER_MACRO_EQUITIES_BONDS
    if s in FX_G10_SYMBOLS or su in FX_G10_SYMBOLS:
        return CLUSTER_FX_G10_CARRY
    if s in CRYPTO_MAJOR_SYMBOLS or su in CRYPTO_MAJOR_SYMBOLS:
        return CLUSTER_CRYPTO_MAJORS
    if s in CRYPTO_MEME_SYMBOLS or su in CRYPTO_MEME_SYMBOLS:
        return CLUSTER_CRYPTO_MEMES
    if s in CRYPTO_L2_DEFI_AI_SYMBOLS or su in CRYPTO_L2_DEFI_AI_SYMBOLS:
        return CLUSTER_CRYPTO_L2_DEFI_AI
    if s.startswith(("xyz:", "io:", "para:")):
        return CLUSTER_MACRO_EQUITIES_BONDS
    return CLUSTER_CRYPTO_L2_DEFI_AI


def venue_cost_profile_for_market(symbol: str, cluster: str) -> str:
    if cluster == CLUSTER_FX_G10_CARRY or symbol.upper() in ("XAUUSD", "XAGUSD"):
        return "mt5_raw_fx_gold"
    if cluster in (CLUSTER_PRECIOUS_METALS, CLUSTER_ENERGY_COMMODITIES, CLUSTER_MACRO_EQUITIES_BONDS):
        if symbol.upper() == "PAXG":
            return "hyperliquid_alt"
        if symbol.startswith(("xyz:", "io:", "para:")):
            return "hip3_builder"
        return "etf_macro_proxy"
    if cluster == CLUSTER_CRYPTO_MAJORS:
        return "hyperliquid_top10"
    if cluster == CLUSTER_CRYPTO_MEMES:
        return "hyperliquid_meme"
    return "hyperliquid_alt"


# ---------------------------------------------------------------------------
# 2. Data Contracts: Markets, Pairs, Strategy/Parameter Templates & Config
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MarketBar:
    """Single closed bar for one market (open-labelled naive UTC)."""

    date: str
    close: Optional[float]
    high: Optional[float] = None
    low: Optional[float] = None
    volume_usd: float = 0.0
    funding_rate: Optional[float] = 0.0  # per bar (daily sum for D1, hourly rate for 1H); positive = longs pay; None = unknown


@dataclass(frozen=True)
class MarketSeries:
    """Aligned bar series for one single market (crypto perp, ETF/macro, commodity, FX, HIP-3)."""

    market_id: str
    cluster: str
    venue_profile: str
    has_funding: bool
    bars: Tuple[MarketBar, ...]
    data_source: str = "OFFLINE_FIXTURE"
    data_age_hours: float = 0.0
    last_bar_date: str = ""
    adv_usd: float = 25_000_000.0


@dataclass(frozen=True)
class PairSpec:
    """Structural relative-value pair composed of two single markets in the panel."""

    pair_id: str
    leg_a: str
    leg_b: str
    cluster: str = CLUSTER_RELATIVE_VALUE_PAIRS


@dataclass(frozen=True)
class StrategyParamTemplate:
    """Economically grounded strategy archetype + bounded parameter template."""

    template_id: str
    archetype: str
    label: str
    for_pairs: bool
    requires_funding: bool
    params: Tuple[Tuple[str, float], ...]

    def p(self, key: str, default: float = 0.0) -> float:
        for k, v in self.params:
            if k == key:
                return float(v)
        return float(default)


# 15 Single-Market Archetype x Parameter Templates
SINGLE_MARKET_TEMPLATES: Tuple[StrategyParamTemplate, ...] = (
    # 1. Time-Series Momentum (Fast / Med / Slow)
    StrategyParamTemplate("TSMOM_FAST_10_30", "TREND_TSMOM", "TSMOM Fast (EMA 10/30)", False, False, (("fast", 10.0), ("slow", 30.0))),
    StrategyParamTemplate("TSMOM_MED_20_60", "TREND_TSMOM", "TSMOM Med (EMA 20/60)", False, False, (("fast", 20.0), ("slow", 60.0))),
    StrategyParamTemplate("TSMOM_SLOW_40_120", "TREND_TSMOM", "TSMOM Slow (EMA 40/120)", False, False, (("fast", 40.0), ("slow", 120.0))),
    # 2. Donchian Breakout + Trailing ATR Stop (Tight / Standard / Wide)
    StrategyParamTemplate("BREAKOUT_TIGHT_15_18", "BREAKOUT_ATR", "Breakout Tight (15b, 1.8x ATR)", False, False, (("ch", 15.0), ("atr_mult", 1.8))),
    StrategyParamTemplate("BREAKOUT_STD_20_25", "BREAKOUT_ATR", "Breakout Std (20b, 2.5x ATR)", False, False, (("ch", 20.0), ("atr_mult", 2.5))),
    StrategyParamTemplate("BREAKOUT_WIDE_40_35", "BREAKOUT_ATR", "Breakout Wide (40b, 3.5x ATR)", False, False, (("ch", 40.0), ("atr_mult", 3.5))),
    # 3. Short-Horizon Mean-Reversion Z-Score Fade (Fast / Med / Slow)
    StrategyParamTemplate("MR_FAST_3_15", "MEAN_REVERSION", "Mean-Rev Fast (3b, z=1.5)", False, False, (("lb", 3.0), ("z_entry", 1.5))),
    StrategyParamTemplate("MR_MED_5_18", "MEAN_REVERSION", "Mean-Rev Med (5b, z=1.8)", False, False, (("lb", 5.0), ("z_entry", 1.8))),
    StrategyParamTemplate("MR_SLOW_10_20", "MEAN_REVERSION", "Mean-Rev Slow (10b, z=2.0)", False, False, (("lb", 10.0), ("z_entry", 2.0))),
    # 4. Perp Funding Carry & Extreme Crowd Fade (Crypto perps with funding only)
    StrategyParamTemplate("CARRY_PURE_3_8PCT", "FUNDING_CARRY", "Funding Carry Pure (3b, 8% ann)", False, True, (("ema", 3.0), ("hurdle_ann", 0.08), ("trend_guard", 0.0))),
    StrategyParamTemplate("CARRY_GUARDED_7_12PCT", "FUNDING_CARRY", "Funding Carry Guarded (7b, 12% ann)", False, True, (("ema", 7.0), ("hurdle_ann", 0.12), ("trend_guard", 1.0))),
    StrategyParamTemplate("CARRY_EXTREME_5_25PCT", "FUNDING_CARRY", "Funding Extreme Fade (5b, 25% ann)", False, True, (("ema", 5.0), ("hurdle_ann", 0.25), ("trend_guard", 0.0))),
    # 5. Volatility Compression Squeeze Breakout (Short / Med)
    StrategyParamTemplate("VOL_SQZ_10_40", "VOL_SQUEEZE", "Vol Squeeze Short (10/40 < 0.72)", False, False, (("short_lb", 10.0), ("long_lb", 40.0), ("ratio", 0.72))),
    StrategyParamTemplate("VOL_SQZ_15_60", "VOL_SQUEEZE", "Vol Squeeze Med (15/60 < 0.78)", False, False, (("short_lb", 15.0), ("long_lb", 60.0), ("ratio", 0.78))),
    # 6. Asymmetric Trend-Aligned Dip Buyer (Long structural drift markets: Gold/SPY/QQQ/BTC)
    StrategyParamTemplate("LONG_DIP_20_60", "ASYMMETRIC_DIP", "Trend Dip-Buyer (EMA60 + Pullback)", False, False, (("ema_trend", 60.0), ("dip_lb", 5.0), ("dip_z", -0.8))),
)

# 6 Structural Relative-Value Pair Archetype x Parameter Templates
PAIR_TEMPLATES: Tuple[StrategyParamTemplate, ...] = (
    StrategyParamTemplate("PAIR_MR_FAST_45_15", "PAIR_STATARB_MR", "Pair MR Fast (b45, z15, 1.5s)", True, False, (("beta_lb", 45.0), ("z_lb", 15.0), ("z_entry", 1.5), ("z_exit", 0.25))),
    StrategyParamTemplate("PAIR_MR_MED_60_25", "PAIR_STATARB_MR", "Pair MR Med (b60, z25, 1.75s)", True, False, (("beta_lb", 60.0), ("z_lb", 25.0), ("z_entry", 1.75), ("z_exit", 0.30))),
    StrategyParamTemplate("PAIR_MR_SLOW_90_40", "PAIR_STATARB_MR", "Pair MR Slow (b90, z40, 2.0s)", True, False, (("beta_lb", 90.0), ("z_lb", 40.0), ("z_entry", 2.0), ("z_exit", 0.35))),
    StrategyParamTemplate("PAIR_MOM_FAST_45_15", "PAIR_SPREAD_MOM", "Pair Rel-Mom Fast (b45, 15/45)", True, False, (("beta_lb", 45.0), ("fast", 15.0), ("slow", 45.0))),
    StrategyParamTemplate("PAIR_MOM_MED_60_30", "PAIR_SPREAD_MOM", "Pair Rel-Mom Med (b60, 30/90)", True, False, (("beta_lb", 60.0), ("fast", 30.0), ("slow", 90.0))),
    StrategyParamTemplate("PAIR_CARRY_SPREAD_7", "PAIR_FUNDING_ARB", "Pair Funding-Spread Carry (7b)", True, True, (("beta_lb", 60.0), ("ema", 7.0), ("hurdle_ann", 0.06))),
)

UNIFORM_DEFAULT_SINGLE_ID: str = "TSMOM_MED_20_60"
UNIFORM_DEFAULT_PAIR_ID: str = "PAIR_MR_MED_60_25"


@dataclass(frozen=True)
class SpecialistMatrixPanel:
    """Aligned multi-asset panel of single markets + structural pairs."""

    dates: Tuple[str, ...]
    markets: Tuple[MarketSeries, ...]
    pairs: Tuple[PairSpec, ...] = ()
    periods_per_year: float = DAYS_PER_YEAR
    timeframe: str = "D1"
    provenance: str = "OFFLINE_FIXTURE"
    freshness_summary: Mapping[str, Any] = field(default_factory=dict)

    def market_map(self) -> Dict[str, MarketSeries]:
        return {m.market_id: m for m in self.markets}


@dataclass(frozen=True)
class SpecialistMatrixConfig:
    """Configuration for strictly causal per-market & per-pair specialization."""

    routing_mode: str = MODE_PER_MARKET_PAIR_SPECIALIST
    starting_capital_usd: float = 200_000.0
    cost_mult: float = 1.0
    min_train_bars: int = 120
    train_window_bars: int = 240
    purge_bars: int = 5
    rebal_interval_bars: int = 21
    eb_shrinkage_kappa: float = 90.0
    min_train_sr: float = 0.35
    min_half_sr: float = -0.25
    target_portfolio_vol: float = 0.16
    max_gross_leverage: float = 2.0
    max_single_market_weight: float = 0.15
    max_cluster_weight: float = 0.35
    max_data_age_hours: float = 72.0
    enforce_freshness_gate: bool = True
    live: bool = False

    def __post_init__(self) -> None:
        if self.live:
            raise PermissionError(f"{ENGINE_ID}: live=True is constitutionally forbidden.")
        if self.routing_mode not in ALL_ROUTING_MODES:
            raise ValueError(f"Unknown routing_mode: {self.routing_mode!r}")
        if self.starting_capital_usd <= 0.0 or not math.isfinite(self.starting_capital_usd):
            raise ValueError("starting_capital_usd must be positive finite")
        if self.cost_mult < 0.0 or not math.isfinite(self.cost_mult):
            raise ValueError("cost_mult must be non-negative finite")
        if self.min_train_bars < 30:
            raise ValueError("min_train_bars must be >= 30")
        if self.purge_bars < 1:
            raise ValueError("purge_bars must be >= 1")
        if self.max_single_market_weight <= 0.0 or self.max_single_market_weight > 0.25:
            raise ValueError("max_single_market_weight must be in (0, 0.25]")
        if self.max_cluster_weight <= 0.0 or self.max_cluster_weight > 0.50:
            raise ValueError("max_cluster_weight must be in (0, 0.50]")


# ---------------------------------------------------------------------------
# 3. Pure Causal Single-Market & Pair Strategy Evaluators (No Mid Fills!)
# ---------------------------------------------------------------------------

def _oneway_cost_frac(venue_profile: str, cost_mult: float) -> float:
    taker, half_sp, slip = VENUE_ONEWAY_COST_BP.get(venue_profile, (4.5, 3.0, 6.0))
    return ((taker + half_sp + slip) * cost_mult) / BP_DIVISOR


def simulate_single_market_template_causal(
    market: MarketSeries,
    template: StrategyParamTemplate,
    *,
    cost_mult: float = 1.0,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Tuple[Tuple[Optional[float], ...], Tuple[float, ...], int]:
    """Generate strictly causal next-bar net returns ``r_net[t]`` for ``(market, template)``.

    Convention:
      - Weight ``w_t`` is computed strictly from bars ``<= t`` (closed at bar ``t``).
      - Rebalance trade ``|w_t - w_{t-1}|`` executes at bar ``t`` close, paying executable
        one-way crossing friction ``(taker + half_spread + slippage) * cost_mult`` (ZERO mid fills).
      - Return ``r_net[t+1]`` realizes price move ``(c_{t+1} / c_t - 1) * w_t - w_t * funding_{t+1} - cost``.
      - Missing/non-finite prices carry existing exposure with ``0.0`` return and NEVER open from flat.
    """
    bars = market.bars
    n = len(bars)
    if template.requires_funding and not market.has_funding:
        return (None,) * n, (0.0,) * n, 0

    ow_cost = _oneway_cost_frac(market.venue_profile, cost_mult)
    arch = template.archetype
    out_rets: List[Optional[float]] = [None] * n
    out_weights: List[float] = [0.0] * n
    trades = 0

    # Causal indicator state
    ema_fast: Optional[float] = None
    ema_slow: Optional[float] = None
    ema_fund: float = 0.0
    fund_obs: int = 0
    atr_val: Optional[float] = None
    trail_stop_px: Optional[float] = None
    breakout_dir: int = 0
    prev_valid_close: Optional[float] = None
    prev_valid_t: Optional[int] = None
    prev_valid_date: Optional[str] = None

    close_hist: List[float] = []
    ret_hist: List[float] = []

    fast_n = max(2.0, template.p("fast", 20.0))
    slow_n = max(fast_n + 2.0, template.p("slow", 60.0))
    a_fast = 2.0 / (fast_n + 1.0)
    a_slow = 2.0 / (slow_n + 1.0)
    fund_ema_n = max(2.0, template.p("ema", 5.0))
    a_fund = 2.0 / (fund_ema_n + 1.0)

    expected_step_s = 3600.0 if periods_per_year > 1000.0 else 86_400.0
    prev_valid_epoch: Optional[float] = None
    held_w = 0.0

    for t in range(n):
        b = bars[t]
        cur_epoch = _parse_bar_date_epoch(b.date)
        c_px = float(b.close) if (b.close is not None and _is_finite_real(b.close) and float(b.close) > 0.0) else None
        h_px = float(b.high) if (b.high is not None and _is_finite_real(b.high) and float(b.high) > 0.0) else c_px
        l_px = float(b.low) if (b.low is not None and _is_finite_real(b.low) and float(b.low) > 0.0) else c_px
        fund_valid = (not market.has_funding) or (b.funding_rate is not None and _is_finite_real(b.funding_rate))
        f_rate = float(b.funding_rate) if (market.has_funding and fund_valid) else 0.0

        # 1. Realize PnL on held weight from bar t-1 -> bar t (catching BOTH explicit None bars AND omitted calendar rows!)
        cal_gap_s = (cur_epoch - prev_valid_epoch) if (cur_epoch is not None and prev_valid_epoch is not None) else None
        cal_consec = (cal_gap_s is None) or (0.0 < cal_gap_s <= expected_step_s * 1.05)
        is_consec = (prev_valid_t is not None and (t - prev_valid_t) == 1 and cal_consec)
        cal_gap_bars = int(round(cal_gap_s / expected_step_s)) if (cal_gap_s is not None and cal_gap_s > 0.0) else ((t - prev_valid_t) if prev_valid_t is not None else 0)
        is_wknd_reopen = (
            prev_valid_t is not None
            and not is_consec
            and cal_gap_bars > 1
            and _is_tradfi_weekend_reopen(market.venue_profile, prev_valid_date or "", b.date, cal_gap_bars)
        )
        if t > 0 and c_px is not None and prev_valid_close is not None:
            raw_r = (c_px / prev_valid_close) - 1.0
            if not math.isfinite(raw_r) or abs(raw_r) > 5.0:
                raw_r = 0.0
            if is_consec:
                ret_hist.append(raw_r)
                pnl_r = held_w * raw_r - (held_w * f_rate if (market.has_funding and fund_valid) else 0.0)
            elif is_wknd_reopen:
                # Scheduled TradFi weekend close: realize honest session gap PnL without distorting 1-bar vol history
                pnl_r = held_w * raw_r
            else:
                # Data-missing gap reopen: carry through with 0.0 unattributed gap PnL and zero vol pollution
                raw_r = 0.0
                pnl_r = 0.0
        else:
            raw_r = 0.0
            pnl_r = 0.0 if c_px is not None else None

        # 2. Update strictly causal indicators from bar t (<= t)
        if c_px is not None:
            close_hist.append(c_px)
            if ema_fast is None:
                ema_fast = c_px
                ema_slow = c_px
            else:
                ema_fast = a_fast * c_px + (1.0 - a_fast) * ema_fast
                ema_slow = a_slow * c_px + (1.0 - a_slow) * (ema_slow if ema_slow is not None else c_px)

            tr = (
                max(h_px - l_px, abs(h_px - prev_valid_close), abs(l_px - prev_valid_close))
                if (is_consec and prev_valid_close is not None and h_px is not None and l_px is not None)
                else ((h_px - l_px) if (h_px is not None and l_px is not None) else 0.02 * c_px)
            )
            atr_val = tr if atr_val is None else (0.10 * tr + 0.90 * atr_val)

            if market.has_funding and fund_valid:
                ema_fund = f_rate if fund_obs == 0 else (a_fund * f_rate + (1.0 - a_fund) * ema_fund)
                fund_obs += 1

        # 3. Compute causal signal weight target at bar t close (target unit vol = 12% ann)
        tgt_w = 0.0
        n_c = len(close_hist)
        n_r = len(ret_hist)

        if c_px is None or n_r < 20:
            # Never open from flat on missing bar; carry unchanged if missing
            tgt_w = held_w if c_px is None else 0.0
        else:
            _, r_sd = _mean_std(ret_hist[-30:])
            ann_v = max(0.04, r_sd * math.sqrt(periods_per_year))
            vol_sz = _clamp(0.12 / ann_v, 0.15, 1.50)

            if arch == "TREND_TSMOM":
                if n_c >= int(slow_n) and ema_fast is not None and ema_slow is not None and ema_slow > _EPS:
                    spread_z = (ema_fast - ema_slow) / max(atr_val or (0.02 * c_px), 1e-9)
                    if abs(spread_z) >= 0.35:
                        tgt_w = _clamp(spread_z / 2.0, -1.0, 1.0) * vol_sz

            elif arch == "BREAKOUT_ATR":
                ch = int(template.p("ch", 20.0))
                atr_m = template.p("atr_mult", 2.5)
                if n_c > ch and atr_val is not None and atr_val > _EPS:
                    prior_hi = max(close_hist[-ch - 1 : -1])
                    prior_lo = min(close_hist[-ch - 1 : -1])
                    if breakout_dir == 1:
                        trail_stop_px = max(trail_stop_px or (c_px - atr_m * atr_val), c_px - atr_m * atr_val)
                        if c_px < trail_stop_px:
                            breakout_dir = 0
                            trail_stop_px = None
                    elif breakout_dir == -1:
                        trail_stop_px = min(trail_stop_px or (c_px + atr_m * atr_val), c_px + atr_m * atr_val)
                        if c_px > trail_stop_px:
                            breakout_dir = 0
                            trail_stop_px = None
                    if breakout_dir == 0:
                        if c_px > prior_hi:
                            breakout_dir = 1
                            trail_stop_px = c_px - atr_m * atr_val
                        elif c_px < prior_lo:
                            breakout_dir = -1
                            trail_stop_px = c_px + atr_m * atr_val
                    tgt_w = float(breakout_dir) * vol_sz

            elif arch == "MEAN_REVERSION":
                lb = int(template.p("lb", 5.0))
                z_ent = template.p("z_entry", 1.8)
                if n_c > lb and n_r >= 25:
                    cum_lb = (c_px / max(close_hist[-lb - 1], _EPS)) - 1.0
                    lb_sd = max(r_sd * math.sqrt(lb), 1e-6)
                    z_mr = cum_lb / lb_sd
                    # Veto catching falling knives beyond 4.5 sigma crash shocks
                    if z_ent <= abs(z_mr) <= 4.5:
                        tgt_w = (-1.0 if z_mr > 0.0 else 1.0) * _clamp(abs(z_mr) / 3.0, 0.4, 1.0) * vol_sz
                    elif abs(z_mr) < 0.35:
                        tgt_w = 0.0
                    else:
                        tgt_w = held_w * 0.5  # decay open MR trade smoothly

            elif arch == "FUNDING_CARRY":
                hurdle_ann = template.p("hurdle_ann", 0.10)
                t_guard = template.p("trend_guard", 0.0) > 0.5
                ann_fund = ema_fund * periods_per_year
                if not fund_valid:
                    # Unknown/missing funding fails closed: never open or increase carry exposure
                    tgt_w = 0.0
                elif fund_obs >= 5 and abs(ann_fund) >= hurdle_ann:
                    # Positive funding -> longs pay shorts -> SHORT collects positive funding!
                    sig_dir = -1.0 if ann_fund > 0.0 else 1.0
                    if t_guard and ema_fast is not None and ema_slow is not None:
                        # Pause carry if fighting a strong opposing trend (> 1.5 ATR)
                        t_dir = 1.0 if ema_fast > ema_slow else -1.0
                        if t_dir != sig_dir and abs(ema_fast - ema_slow) > 1.5 * max(atr_val or 1e-9, 1e-9):
                            sig_dir = 0.0
                    tgt_w = sig_dir * _clamp(abs(ann_fund) / 0.35, 0.35, 1.0) * vol_sz

            elif arch == "VOL_SQUEEZE":
                s_lb = int(template.p("short_lb", 10.0))
                l_lb = int(template.p("long_lb", 40.0))
                ratio_cap = template.p("ratio", 0.75)
                if n_r >= l_lb and n_c > s_lb:
                    _, sd_s = _mean_std(ret_hist[-s_lb:])
                    _, sd_l = _mean_std(ret_hist[-l_lb:])
                    if sd_l > _EPS and (sd_s / sd_l) < ratio_cap:
                        mom = (c_px / max(close_hist[-s_lb - 1], _EPS)) - 1.0
                        if abs(mom) > 0.5 * sd_s * math.sqrt(s_lb):
                            tgt_w = (1.0 if mom > 0.0 else -1.0) * vol_sz
                    elif abs(held_w) > _EPS:
                        # Hold breakout until momentum flips or fades
                        mom = (c_px / max(close_hist[-s_lb - 1], _EPS)) - 1.0
                        tgt_w = held_w if (mom * held_w > 0.0) else 0.0

            elif arch == "ASYMMETRIC_DIP":
                dip_lb = int(template.p("dip_lb", 5.0))
                dip_z = template.p("dip_z", -0.8)
                if n_c >= 60 and ema_slow is not None:
                    if c_px > ema_slow:
                        cum_d = (c_px / max(close_hist[-dip_lb - 1], _EPS)) - 1.0
                        z_d = cum_d / max(r_sd * math.sqrt(dip_lb), 1e-6)
                        if z_d <= dip_z:
                            tgt_w = 1.0 * vol_sz  # Full conviction dip entry in uptrend
                        else:
                            tgt_w = 0.55 * vol_sz  # Core structural uptrend hold
                    else:
                        tgt_w = 0.0  # Flat in bear trend

        # 4. Execute rebalance with realistic crossing cost (never trade on missing price bar)
        trade_cost = 0.0
        if c_px is not None:
            dw = tgt_w - held_w
            if abs(dw) >= 0.05:  # modest turnover buffer (never blocks exit to 0.0!)
                trade_cost = abs(dw) * ow_cost
                held_w = tgt_w
                trades += 1
            elif tgt_w == 0.0 and abs(held_w) > _EPS:
                trade_cost = abs(held_w) * ow_cost
                held_w = 0.0
                trades += 1
            prev_valid_close = c_px
            prev_valid_t = t
            prev_valid_date = b.date
            prev_valid_epoch = cur_epoch

        if pnl_r is not None:
            out_rets[t] = pnl_r - trade_cost
        out_weights[t] = held_w

    return tuple(out_rets), tuple(out_weights), trades


def _simulate_pair_template_causal_full(
    leg_a: MarketSeries,
    leg_b: MarketSeries,
    template: StrategyParamTemplate,
    *,
    cost_mult: float = 1.0,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Tuple[Tuple[Optional[float], ...], Tuple[float, ...], Tuple[Tuple[float, float], ...], int]:
    """Strictly causal relative-value pair strategy returning returns, gross weights, leg weights, trades."""
    n = min(len(leg_a.bars), len(leg_b.bars))
    if template.requires_funding and not (leg_a.has_funding and leg_b.has_funding):
        return (None,) * n, (0.0,) * n, ((0.0, 0.0),) * n, 0

    ow_a = _oneway_cost_frac(leg_a.venue_profile, cost_mult)
    ow_b = _oneway_cost_frac(leg_b.venue_profile, cost_mult)

    arch = template.archetype
    beta_lb = int(template.p("beta_lb", 60.0))
    z_lb = int(template.p("z_lb", 25.0))
    z_ent = template.p("z_entry", 1.75)
    z_ext = template.p("z_exit", 0.30)
    fast_n = max(3.0, template.p("fast", 20.0))
    slow_n = max(fast_n + 5.0, template.p("slow", 60.0))
    a_fast = 2.0 / (fast_n + 1.0)
    a_slow = 2.0 / (slow_n + 1.0)
    f_ema_n = max(2.0, template.p("ema", 7.0))
    a_fund = 2.0 / (f_ema_n + 1.0)

    out_rets: List[Optional[float]] = [None] * n
    out_weights: List[float] = [0.0] * n
    out_leg_weights: List[Tuple[float, float]] = [(0.0, 0.0)] * n
    trades = 0

    ra_hist: List[float] = []
    rb_hist: List[float] = []
    spread_ret_hist: List[float] = []
    spread_level: float = 0.0
    spread_lvl_hist: List[float] = []
    ema_sp_f: Optional[float] = None
    ema_sp_s: Optional[float] = None
    ema_fund_diff: float = 0.0
    fund_obs: int = 0

    expected_step_s = 3600.0 if periods_per_year > 1000.0 else 86_400.0
    prev_a: Optional[float] = None
    prev_b: Optional[float] = None
    prev_valid_t: Optional[int] = None
    prev_valid_date: Optional[str] = None
    prev_valid_epoch: Optional[float] = None
    held_wa = 0.0
    held_wb = 0.0
    cur_beta = 1.0

    for t in range(n):
        ba = leg_a.bars[t]
        bb = leg_b.bars[t]
        cur_epoch = _parse_bar_date_epoch(ba.date)
        ca = float(ba.close) if (ba.close is not None and _is_finite_real(ba.close) and float(ba.close) > 0.0) else None
        cb = float(bb.close) if (bb.close is not None and _is_finite_real(bb.close) and float(bb.close) > 0.0) else None
        fa_valid = (not leg_a.has_funding) or (ba.funding_rate is not None and _is_finite_real(ba.funding_rate))
        fb_valid = (not leg_b.has_funding) or (bb.funding_rate is not None and _is_finite_real(bb.funding_rate))
        fa = float(ba.funding_rate) if (leg_a.has_funding and fa_valid) else 0.0
        fb = float(bb.funding_rate) if (leg_b.has_funding and fb_valid) else 0.0

        both_ok = (ca is not None) and (cb is not None)
        pnl_r: Optional[float] = None
        cal_gap_s = (cur_epoch - prev_valid_epoch) if (cur_epoch is not None and prev_valid_epoch is not None) else None
        cal_consec = (cal_gap_s is None) or (0.0 < cal_gap_s <= expected_step_s * 1.05)
        is_consec = (prev_valid_t is not None and (t - prev_valid_t) == 1 and cal_consec)
        cal_gap_bars = int(round(cal_gap_s / expected_step_s)) if (cal_gap_s is not None and cal_gap_s > 0.0) else ((t - prev_valid_t) if prev_valid_t is not None else 0)
        is_wknd_reopen = (
            prev_valid_t is not None
            and not is_consec
            and cal_gap_bars > 1
            and _is_tradfi_weekend_reopen(leg_a.venue_profile, prev_valid_date or "", ba.date, cal_gap_bars)
            and _is_tradfi_weekend_reopen(leg_b.venue_profile, prev_valid_date or "", bb.date, cal_gap_bars)
        )

        if t > 0 and both_ok and prev_a is not None and prev_b is not None:
            ra = (ca / prev_a) - 1.0
            rb = (cb / prev_b) - 1.0
            if not (math.isfinite(ra) and math.isfinite(rb)) or abs(ra) > 5.0 or abs(rb) > 5.0:
                ra, rb = 0.0, 0.0
            if is_consec:
                ra_hist.append(ra)
                rb_hist.append(rb)
                f_cost = (held_wa * fa if (leg_a.has_funding and fa_valid) else 0.0) + (
                    held_wb * fb if (leg_b.has_funding and fb_valid) else 0.0
                )
                pnl_r = held_wa * ra + held_wb * rb - f_cost

                # Causal rolling OLS beta from strictly past aligned 1-bar returns (<= t)
                if len(ra_hist) >= beta_lb:
                    xa = ra_hist[-beta_lb:]
                    xb = rb_hist[-beta_lb:]
                    ma, _ = _mean_std(xa)
                    mb, sb = _mean_std(xb)
                    if sb > 1e-8:
                        cov = math.fsum((u - ma) * (v - mb) for u, v in zip(xa, xb)) / (beta_lb - 1)
                        cur_beta = _clamp(cov / (sb * sb), 0.25, 2.50)

                sp_r = ra - cur_beta * rb
                spread_ret_hist.append(sp_r)
                spread_level += sp_r
                spread_lvl_hist.append(spread_level)
                if ema_sp_f is None:
                    ema_sp_f = spread_level
                    ema_sp_s = spread_level
                else:
                    ema_sp_f = a_fast * spread_level + (1.0 - a_fast) * ema_sp_f
                    ema_sp_s = a_slow * spread_level + (1.0 - a_slow) * (ema_sp_s if ema_sp_s is not None else spread_level)

                if leg_a.has_funding and leg_b.has_funding and fa_valid and fb_valid:
                    f_diff = fa - cur_beta * fb
                    ema_fund_diff = f_diff if fund_obs == 0 else (a_fund * f_diff + (1.0 - a_fund) * ema_fund_diff)
                    fund_obs += 1
            elif is_wknd_reopen:
                pnl_r = held_wa * ra + held_wb * rb
            else:
                # Data-missing gap: zero unattributed gap PnL & zero beta/vol history distortion
                pnl_r = 0.0
        elif both_ok:
            pnl_r = 0.0

        # Compute causal pair signal
        tgt_sp = 0.0
        if not both_ok:
            out_weights[t] = abs(held_wa) + abs(held_wb)
            out_leg_weights[t] = (held_wa, held_wb)
            continue

        if len(spread_ret_hist) >= max(25, z_lb):
            _, sp_sd = _mean_std(spread_ret_hist[-30:])
            ann_v = max(0.03, sp_sd * math.sqrt(periods_per_year))
            vol_sz = _clamp(0.12 / ann_v, 0.20, 1.50)

            if arch == "PAIR_STATARB_MR":
                win = spread_lvl_hist[-z_lb:]
                mu_w, sd_w = _mean_std(win)
                z_sp = (spread_level - mu_w) / max(sd_w, 1e-6)
                cur_dir = 1.0 if held_wa > _EPS else (-1.0 if held_wa < -_EPS else 0.0)
                if cur_dir == 0.0:
                    if z_ent <= abs(z_sp) <= 4.5:
                        tgt_sp = (-1.0 if z_sp > 0.0 else 1.0) * vol_sz
                else:
                    if (cur_dir > 0 and z_sp >= -z_ext) or (cur_dir < 0 and z_sp <= z_ext) or abs(z_sp) > 4.5:
                        tgt_sp = 0.0
                    else:
                        tgt_sp = cur_dir * vol_sz

            elif arch == "PAIR_SPREAD_MOM":
                if len(spread_lvl_hist) >= int(slow_n) and ema_sp_f is not None and ema_sp_s is not None:
                    diff = (ema_sp_f - ema_sp_s) / max(sp_sd * math.sqrt(fast_n), 1e-6)
                    if abs(diff) >= 0.45:
                        tgt_sp = _clamp(diff / 2.0, -1.0, 1.0) * vol_sz

            elif arch == "PAIR_FUNDING_ARB":
                hurdle_ann = template.p("hurdle_ann", 0.06)
                ann_fd = ema_fund_diff * periods_per_year
                if not (fa_valid and fb_valid):
                    tgt_sp = 0.0
                elif fund_obs >= 5 and abs(ann_fd) >= hurdle_ann:
                    tgt_sp = (-1.0 if ann_fd > 0.0 else 1.0) * _clamp(abs(ann_fd) / 0.25, 0.35, 1.0) * vol_sz

        denom_leg = 1.0 + abs(cur_beta)
        tgt_wa = tgt_sp / denom_leg
        tgt_wb = -tgt_sp * cur_beta / denom_leg

        dwa = tgt_wa - held_wa
        dwb = tgt_wb - held_wb
        trade_cost = 0.0
        if (abs(dwa) + abs(dwb)) >= 0.05 or (tgt_sp == 0.0 and (abs(held_wa) + abs(held_wb)) > _EPS):
            trade_cost = abs(dwa) * ow_a + abs(dwb) * ow_b
            held_wa = tgt_wa
            held_wb = tgt_wb
            trades += 1

        prev_a = ca
        prev_b = cb
        prev_valid_t = t
        prev_valid_date = ba.date
        prev_valid_epoch = cur_epoch
        if pnl_r is not None:
            out_rets[t] = pnl_r - trade_cost
        out_weights[t] = abs(held_wa) + abs(held_wb)
        out_leg_weights[t] = (held_wa, held_wb)

    return tuple(out_rets), tuple(out_weights), tuple(out_leg_weights), trades


def simulate_pair_template_causal(
    leg_a: MarketSeries,
    leg_b: MarketSeries,
    template: StrategyParamTemplate,
    *,
    cost_mult: float = 1.0,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Tuple[Tuple[Optional[float], ...], Tuple[float, ...], int]:
    """Strictly causal relative-value pair strategy with rolling OLS beta hedge ratio."""
    rets, weights, _, trades = _simulate_pair_template_causal_full(
        leg_a, leg_b, template, cost_mult=cost_mult, periods_per_year=periods_per_year
    )
    return rets, weights, trades


# ---------------------------------------------------------------------------
# 4. Strictly Causal Empirical-Bayes Per-Market & Per-Pair Specialist Router
# ---------------------------------------------------------------------------

def _score_candidate_window(
    rets: Sequence[Optional[float]],
    start_i: int,
    end_i: int,
    periods_per_year: float,
) -> Tuple[Optional[float], float, float, int]:
    """Return ``(sr_full, sr_half1, sr_half2, n_obs)`` strictly inside ``[start_i, end_i)``."""
    vals: List[float] = []
    active = 0
    for r in rets[start_i:end_i]:
        if r is None:
            continue
        if type(r) is float:
            if not math.isfinite(r):
                continue
            v = r
        elif _is_finite_real(r):
            v = float(r)
        else:
            continue
        vals.append(v)
        if v > 1e-9 or v < -1e-9:
            active += 1
    n = len(vals)
    if n < 40:
        return None, -9.0, -9.0, n
    if active < 6:
        return None, -9.0, -9.0, n
    mu, sd = _mean_std(vals)
    if sd <= 1e-9:
        return None, -9.0, -9.0, n
    sr_full = (mu / sd) * math.sqrt(periods_per_year)
    mid = n // 2
    m1, s1 = _mean_std(vals[:mid])
    m2, s2 = _mean_std(vals[mid:])
    sr_h1 = ((m1 / s1) * math.sqrt(periods_per_year)) if s1 > 1e-9 else 0.0
    sr_h2 = ((m2 / s2) * math.sqrt(periods_per_year)) if s2 > 1e-9 else 0.0
    return sr_full, sr_h1, sr_h2, n


def simulate_specialist_matrix(
    panel: SpecialistMatrixPanel,
    config: Optional[SpecialistMatrixConfig] = None,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Run strictly causal nested walk-forward routing with exact Decimal NAV conservation."""
    _assert_not_live(live)
    cfg = config or SpecialistMatrixConfig()
    _assert_not_live(cfg.live)

    n_bars = len(panel.dates)
    if n_bars < cfg.min_train_bars + cfg.purge_bars + 10:
        raise ValueError(f"Panel too short ({n_bars} bars) for min_train_bars={cfg.min_train_bars}")

    mmap = panel.market_map()
    py = panel.periods_per_year

    # 1. Pre-compute strictly causal candidate return & exposure streams for every single market & pair
    # NOTE (strict causality): End-of-sample ``m.data_age_hours`` NEVER retroactively removes a market
    # from historical backtest bars ``t < T``. Historical staleness is enforced causally per bar ``t``
    # from observed bar timestamps ``<= t``, while ``m.data_age_hours`` strictly gates terminal/live
    # deployment eligibility (``live_target_weights`` / ``fresh_live_entities``).
    entity_meta: Dict[str, Dict[str, Any]] = {}
    cand_returns: Dict[str, Dict[str, Tuple[Optional[float], ...]]] = {}
    cand_weights_single: Dict[str, Dict[str, Tuple[float, ...]]] = {}
    cand_weights_pair: Dict[str, Dict[str, Tuple[Tuple[float, float], ...]]] = {}
    cand_trades: Dict[str, Dict[str, int]] = {}
    ow_cost_single: Dict[str, float] = {}
    ow_cost_pair: Dict[str, Tuple[float, float]] = {}
    pair_legs_map: Dict[str, Tuple[str, str]] = {}
    bar_epochs: List[Optional[float]] = [_parse_bar_date_epoch(d) for d in panel.dates]
    entity_last_valid_epoch: Dict[str, List[Optional[float]]] = {}
    entity_fresh_max_gap_s: Dict[str, float] = {}

    template_by_id: Dict[str, StrategyParamTemplate] = {
        tpl.template_id: tpl for tpl in (SINGLE_MARKET_TEMPLATES + PAIR_TEMPLATES)
    }

    for m in panel.markets:
        mid = m.market_id
        age_ok = _is_valid_fresh_age(m.data_age_hours, cfg.max_data_age_hours)
        entity_meta[mid] = {
            "entity_id": mid,
            "cluster": m.cluster,
            "is_pair": False,
            "venue_profile": m.venue_profile,
            "has_funding": m.has_funding,
            "data_source": m.data_source,
            "data_age_hours": _clean_float(m.data_age_hours, 2) if _is_finite_real(m.data_age_hours) else 999.0,
            "end_of_sample_fresh": age_ok,
            "last_bar_date": m.last_bar_date,
            "adv_usd": m.adv_usd,
        }
        ow_cost_single[mid] = _oneway_cost_frac(m.venue_profile, cfg.cost_mult)
        # Causal per-bar staleness limit (allow 96h weekend/holiday window for TradFi ETFs)
        eff_gap_h = max(cfg.max_data_age_hours, 96.0) if m.venue_profile == "etf_macro_proxy" else cfg.max_data_age_hours
        entity_fresh_max_gap_s[mid] = eff_gap_h * 3600.0
        lv: List[Optional[float]] = [None] * n_bars
        cur_ep: Optional[float] = None
        for bi in range(min(n_bars, len(m.bars))):
            b = m.bars[bi]
            if b.close is not None and _is_finite_real(b.close) and float(b.close) > 0.0:
                if bar_epochs[bi] is not None:
                    cur_ep = bar_epochs[bi]
            lv[bi] = cur_ep
        entity_last_valid_epoch[mid] = lv

        cand_returns[mid] = {}
        cand_weights_single[mid] = {}
        cand_trades[mid] = {}
        for tpl in SINGLE_MARKET_TEMPLATES:
            if tpl.requires_funding and not m.has_funding:
                continue
            r_seq, w_seq, tr_n = simulate_single_market_template_causal(
                m, tpl, cost_mult=cfg.cost_mult, periods_per_year=py
            )
            cand_returns[mid][tpl.template_id] = r_seq
            cand_weights_single[mid][tpl.template_id] = w_seq
            cand_trades[mid][tpl.template_id] = tr_n

    for pr in panel.pairs:
        if pr.leg_a not in mmap or pr.leg_b not in mmap:
            continue
        ma, mb = mmap[pr.leg_a], mmap[pr.leg_b]
        age_ok_a = _is_valid_fresh_age(ma.data_age_hours, cfg.max_data_age_hours)
        age_ok_b = _is_valid_fresh_age(mb.data_age_hours, cfg.max_data_age_hours)
        age_ok = age_ok_a and age_ok_b
        max_age = (
            max(float(ma.data_age_hours), float(mb.data_age_hours))
            if (_is_finite_real(ma.data_age_hours) and _is_finite_real(mb.data_age_hours))
            else 999.0
        )
        pid = pr.pair_id
        pair_legs_map[pid] = (pr.leg_a, pr.leg_b)
        ow_cost_pair[pid] = (
            _oneway_cost_frac(ma.venue_profile, cfg.cost_mult),
            _oneway_cost_frac(mb.venue_profile, cfg.cost_mult),
        )
        entity_meta[pid] = {
            "entity_id": pid,
            "cluster": pr.cluster,
            "is_pair": True,
            "leg_a": pr.leg_a,
            "leg_b": pr.leg_b,
            "venue_profile": f"{ma.venue_profile}+{mb.venue_profile}",
            "has_funding": bool(ma.has_funding and mb.has_funding),
            "data_source": f"{ma.data_source}+{mb.data_source}",
            "data_age_hours": _clean_float(max_age, 2),
            "end_of_sample_fresh": age_ok,
            "last_bar_date": min(ma.last_bar_date, mb.last_bar_date),
            "adv_usd": min(ma.adv_usd, mb.adv_usd),
        }
        entity_fresh_max_gap_s[pid] = max(entity_fresh_max_gap_s[pr.leg_a], entity_fresh_max_gap_s[pr.leg_b])
        lv_a = entity_last_valid_epoch[pr.leg_a]
        lv_b = entity_last_valid_epoch[pr.leg_b]
        entity_last_valid_epoch[pid] = [
            (min(lv_a[bi], lv_b[bi]) if (lv_a[bi] is not None and lv_b[bi] is not None) else None)
            for bi in range(n_bars)
        ]

        cand_returns[pid] = {}
        cand_weights_pair[pid] = {}
        cand_trades[pid] = {}
        for tpl in PAIR_TEMPLATES:
            if tpl.requires_funding and not (ma.has_funding and mb.has_funding):
                continue
            r_seq, _, lw_seq, tr_n = _simulate_pair_template_causal_full(
                ma, mb, tpl, cost_mult=cfg.cost_mult, periods_per_year=py
            )
            cand_returns[pid][tpl.template_id] = r_seq
            cand_weights_pair[pid][tpl.template_id] = lw_seq
            cand_trades[pid][tpl.template_id] = tr_n

    entity_ids = sorted(entity_meta.keys())
    if not entity_ids:
        raise ValueError("Zero eligible markets/pairs available after schema filtering")

    # 2. Strictly Causal Walk-Forward Portfolio Loop (Exact Decimal NAV Accounting)
    start_nav = Decimal(f"{cfg.starting_capital_usd:.2f}")
    nav_dec = start_nav
    sum_pnl_dec = _DEC_ZERO
    sum_rebal_cost_dec = _DEC_ZERO
    insolvency_shortfall_dec = _DEC_ZERO

    active_choice: Dict[str, Optional[str]] = {eid: None for eid in entity_ids}
    prev_choice: Dict[str, Optional[str]] = {eid: None for eid in entity_ids}
    refit_base_weights: Dict[str, float] = {}
    active_weights: Dict[str, float] = {}
    prev_weights: Dict[str, float] = {}
    port_ret_hist: List[float] = []

    oos_dates: List[str] = []
    oos_net_returns: List[float] = []
    oos_nav_usd: List[str] = []
    oos_gross_lev: List[float] = []
    oos_active_count: List[int] = []
    max_single_sleeve_seen: float = 0.0
    max_cluster_weight_seen: float = 0.0
    max_combined_instrument_seen: float = 0.0
    prefix_records: List[Dict[str, Any]] = []

    entity_oos_pnl_usd: Dict[str, float] = {eid: 0.0 for eid in entity_ids}
    entity_oos_rets: Dict[str, List[float]] = {eid: [] for eid in entity_ids}
    entity_choice_counts: Dict[str, Dict[str, int]] = {eid: {} for eid in entity_ids}
    cluster_oos_pnl_usd: Dict[str, float] = {}
    last_selection_detail: Dict[str, Dict[str, Any]] = {}

    first_decision_t = cfg.min_train_bars + cfg.purge_bars
    refit_count = 0

    def _is_causally_fresh_at(eid: str, bar_i: int) -> bool:
        if not cfg.enforce_freshness_gate:
            return True
        cur_ep = bar_epochs[bar_i]
        lv_ep = entity_last_valid_epoch[eid][bar_i]
        if cur_ep is None:
            return True
        if lv_ep is None:
            return False
        return (cur_ep - lv_ep) <= entity_fresh_max_gap_s[eid] + 1.0

    for t in range(first_decision_t, n_bars - 1):
        # A. Periodic strictly causal refit using ONLY bars < t - purge_bars!
        if (t - first_decision_t) % cfg.rebal_interval_bars == 0:
            refit_count += 1
            train_end = t - cfg.purge_bars  # EXCLUSIVE upper bound -> strictly <= t - purge_bars - 1!
            train_start = max(0, train_end - cfg.train_window_bars)

            # Compute raw training Sharpes per (entity, candidate) strictly for causally fresh entities
            raw_scores: Dict[str, Dict[str, Tuple[float, float, float, int]]] = {}
            cluster_cand_pool: Dict[Tuple[str, str], List[float]] = {}

            for eid in entity_ids:
                cl = entity_meta[eid]["cluster"]
                raw_scores[eid] = {}
                if not _is_causally_fresh_at(eid, t):
                    continue
                for cid, r_seq in cand_returns[eid].items():
                    sr_f, sr_h1, sr_h2, n_obs = _score_candidate_window(r_seq, train_start, train_end, py)
                    if sr_f is not None:
                        raw_scores[eid][cid] = (sr_f, sr_h1, sr_h2, n_obs)
                        cluster_cand_pool.setdefault((cl, cid), []).append(sr_f)

            # Cluster prior mean Sharpe per (cluster, candidate)
            cluster_prior: Dict[Tuple[str, str], float] = {
                k: (math.fsum(vs) / len(vs)) for k, vs in cluster_cand_pool.items() if vs
            }

            # Cluster-level winning template (used by CLUSTER_SPECIALIZED mode)
            cluster_best_cid: Dict[str, Optional[str]] = {}
            clusters_seen = sorted({entity_meta[e]["cluster"] for e in entity_ids})
            for cl in clusters_seen:
                best_c: Optional[str] = None
                best_s = -1e9
                for (cl_k, cid), mean_sr in cluster_prior.items():
                    if cl_k == cl and mean_sr > best_s:
                        best_s = mean_sr
                        best_c = cid
                cluster_best_cid[cl] = best_c if best_s >= cfg.min_train_sr else None

            # Assign each entity's causal template under the active routing mode
            new_choice: Dict[str, Optional[str]] = {}
            new_score_w: Dict[str, float] = {}

            for eid in entity_ids:
                cl = entity_meta[eid]["cluster"]
                is_pair = bool(entity_meta[eid]["is_pair"])

                if cfg.routing_mode == MODE_UNIFORM_GLOBAL:
                    default_cid = UNIFORM_DEFAULT_PAIR_ID if is_pair else UNIFORM_DEFAULT_SINGLE_ID
                    if default_cid in cand_returns[eid]:
                        # Require at least basic trailing activity so empty symbols stay 0
                        sr_info = raw_scores[eid].get(default_cid)
                        if sr_info is not None:
                            new_choice[eid] = default_cid
                            new_score_w[eid] = 1.0
                            last_selection_detail[eid] = {
                                "chosen_template": default_cid,
                                "train_sr": _clean_float(sr_info[0], 3),
                                "eb_score": _clean_float(sr_info[0], 3),
                                "status": "ACTIVE_UNIFORM",
                            }
                        else:
                            new_choice[eid] = None
                    else:
                        new_choice[eid] = None

                elif cfg.routing_mode == MODE_CLUSTER_SPECIALIZED:
                    cl_cid = cluster_best_cid.get(cl)
                    if cl_cid is not None and cl_cid in raw_scores[eid]:
                        sr_f, _, _, _ = raw_scores[eid][cl_cid]
                        new_choice[eid] = cl_cid
                        new_score_w[eid] = max(0.25, cluster_prior.get((cl, cl_cid), 0.5))
                        last_selection_detail[eid] = {
                            "chosen_template": cl_cid,
                            "train_sr": _clean_float(sr_f, 3),
                            "eb_score": _clean_float(cluster_prior.get((cl, cl_cid), 0.0), 3),
                            "status": "ACTIVE_CLUSTER",
                        }
                    else:
                        new_choice[eid] = None
                        last_selection_detail[eid] = {
                            "chosen_template": None,
                            "train_sr": 0.0,
                            "eb_score": 0.0,
                            "status": "ABSTAINED",
                        }

                else:  # MODE_PER_MARKET_PAIR_SPECIALIST (Empirical-Bayes Causal Specialist Matrix)
                    best_cid: Optional[str] = None
                    best_eb = -1e9
                    best_raw_sr = 0.0
                    for cid, (sr_f, sr_h1, sr_h2, n_obs) in raw_scores[eid].items():
                        # Stability veto: reject one-off spikes where either half collapsed
                        if sr_f <= 0.0 or sr_h1 < cfg.min_half_sr or sr_h2 < cfg.min_half_sr:
                            continue
                        prior_sr = cluster_prior.get((cl, cid), 0.0)
                        w_m = n_obs / (n_obs + cfg.eb_shrinkage_kappa)
                        eb_s = w_m * sr_f + (1.0 - w_m) * prior_sr
                        if eb_s > best_eb or (abs(eb_s - best_eb) < 1e-12 and (best_cid is None or cid < best_cid)):
                            best_eb = eb_s
                            best_cid = cid
                            best_raw_sr = sr_f
                    if best_cid is not None and best_eb >= cfg.min_train_sr:
                        new_choice[eid] = best_cid
                        new_score_w[eid] = max(0.25, min(2.5, best_eb))
                        last_selection_detail[eid] = {
                            "chosen_template": best_cid,
                            "train_sr": _clean_float(best_raw_sr, 3),
                            "eb_score": _clean_float(best_eb, 3),
                            "status": "ACTIVE_SPECIALIST",
                        }
                    else:
                        new_choice[eid] = None
                        last_selection_detail[eid] = {
                            "chosen_template": None,
                            "train_sr": _clean_float(best_raw_sr, 3),
                            "eb_score": _clean_float(max(best_eb, -9.0), 3) if best_cid else 0.0,
                            "status": "ABSTAINED",
                        }

            active_choice = new_choice

            # B. Construct strictly causal inverse-vol risk-parity weights respecting hard caps
            # (single market <= max_single_market_weight, cluster <= max_cluster_weight, sum <= 1.0)
            raw_w: Dict[str, float] = {}
            for eid, cid in active_choice.items():
                if cid is None:
                    continue
                r_seq = cand_returns[eid][cid]
                recent = [float(r) for r in r_seq[max(0, t - 60) : t] if r is not None and _is_finite_real(r)]
                if len(recent) < 15:
                    continue
                _, sd_rec = _mean_std(recent)
                ann_v = max(0.04, sd_rec * math.sqrt(py))
                raw_w[eid] = new_score_w.get(eid, 1.0) / ann_v

            tot_rw = math.fsum(raw_w.values())
            w_norm: Dict[str, float] = {e: v / tot_rw for e, v in raw_w.items()} if tot_rw > _EPS else {}

            # Iterative polytope projection: single cap + cluster cap (never silently relaxes caps!)
            for _ in range(12):
                changed = False
                for e in list(w_norm.keys()):
                    if w_norm[e] > cfg.max_single_market_weight + 1e-12:
                        w_norm[e] = cfg.max_single_market_weight
                        changed = True
                cl_sums: Dict[str, float] = {}
                for e, wv in w_norm.items():
                    cl = entity_meta[e]["cluster"]
                    cl_sums[cl] = cl_sums.get(cl, 0.0) + wv
                for cl, cs in cl_sums.items():
                    if cs > cfg.max_cluster_weight + 1e-12:
                        sc = cfg.max_cluster_weight / cs
                        for e in list(w_norm.keys()):
                            if entity_meta[e]["cluster"] == cl:
                                w_norm[e] *= sc
                        changed = True
                if not changed:
                    break

            sum_wn = math.fsum(w_norm.values())
            if sum_wn > 1.0 + 1e-12:
                w_norm = {e: v / sum_wn for e, v in w_norm.items()}

            # Causal portfolio-level vol targeting strictly from past portfolio returns (<= t)
            port_scale = 1.0
            if len(port_ret_hist) >= 20:
                _, p_sd = _mean_std(port_ret_hist[-40:])
                p_ann = p_sd * math.sqrt(py)
                if p_ann > 0.02:
                    port_scale = _clamp(cfg.target_portfolio_vol / p_ann, 0.50, cfg.max_gross_leverage)

            scaled_w: Dict[str, float] = {e: v * port_scale for e, v in w_norm.items()}

            # Re-enforce STRICT unconditional post-scaling hard caps (NEVER relaxed by max_gross_leverage!):
            #   1) single sleeve <= cfg.max_single_market_weight
            #   2) cluster sum  <= cfg.max_cluster_weight
            #   3) combined instrument (outright + pair legs touching same symbol) <= cfg.max_single_market_weight
            #   4) total gross  <= cfg.max_gross_leverage
            for _ in range(20):
                changed_post = False
                for e in list(scaled_w.keys()):
                    if scaled_w[e] > cfg.max_single_market_weight + 1e-12:
                        scaled_w[e] = cfg.max_single_market_weight
                        changed_post = True
                cl_post: Dict[str, float] = {}
                for e, wv in scaled_w.items():
                    cl = entity_meta[e]["cluster"]
                    cl_post[cl] = cl_post.get(cl, 0.0) + wv
                for cl, cs in cl_post.items():
                    if cs > cfg.max_cluster_weight + 1e-12:
                        sc_c = cfg.max_cluster_weight / cs
                        for e in list(scaled_w.keys()):
                            if entity_meta[e]["cluster"] == cl:
                                scaled_w[e] *= sc_c
                        changed_post = True
                # Combined outright + pair-leg exposure cap per underlying instrument symbol
                sym_touch: Dict[str, List[Tuple[str, float]]] = {}
                for e, wv in scaled_w.items():
                    if wv <= 1e-12:
                        continue
                    if not entity_meta[e]["is_pair"]:
                        sym_touch.setdefault(e, []).append((e, wv))
                    else:
                        la, lb = pair_legs_map[e]
                        cid_e = active_choice.get(e)
                        if cid_e is not None and cid_e in cand_weights_pair.get(e, {}):
                            wa_e, wb_e = cand_weights_pair[e][cid_e][t]
                            tot_ab = abs(wa_e) + abs(wb_e)
                            frac_a = (abs(wa_e) / tot_ab) if tot_ab > _EPS else 0.5
                            frac_b = (abs(wb_e) / tot_ab) if tot_ab > _EPS else 0.5
                        else:
                            frac_a, frac_b = 0.5, 0.5
                        sym_touch.setdefault(la, []).append((e, wv * frac_a))
                        sym_touch.setdefault(lb, []).append((e, wv * frac_b))
                for sym_k, contribs in sym_touch.items():
                    tot_sym = math.fsum(c_v for _, c_v in contribs)
                    if tot_sym > cfg.max_single_market_weight + 1e-12:
                        sc_s = cfg.max_single_market_weight / tot_sym
                        for ent_id, _ in contribs:
                            scaled_w[ent_id] *= sc_s
                        changed_post = True
                gross_now = math.fsum(abs(v) for v in scaled_w.values())
                if gross_now > cfg.max_gross_leverage + 1e-12:
                    sc_g = cfg.max_gross_leverage / gross_now
                    scaled_w = {e: v * sc_g for e, v in scaled_w.items()}
                    changed_post = True
                if not changed_post:
                    break

            refit_base_weights = dict(scaled_w)

        # Derive bar-t active_weights from periodic refit_base_weights, enforcing bar-t causal freshness
        # AND exact underlying per-instrument gross exposure cap (outright + pair legs used for P&L <= cap!)
        active_weights = dict(refit_base_weights)
        if cfg.enforce_freshness_gate:
            for eid in list(active_weights.keys()):
                if not _is_causally_fresh_at(eid, t):
                    active_weights[eid] = 0.0
                    active_choice[eid] = None

        if active_weights:
            for _ in range(20):
                trimmed = False
                # 1) Single-sleeve allocation cap (zero tolerance above stated cap)
                for e in list(active_weights.keys()):
                    if active_weights[e] > cfg.max_single_market_weight:
                        active_weights[e] = cfg.max_single_market_weight
                        trimmed = True
                # 2) Cluster allocation cap (strict <= with 1-ULP guard)
                cl_bar: Dict[str, float] = {}
                for e, wv in active_weights.items():
                    if wv > 1e-12:
                        cl = entity_meta[e]["cluster"]
                        cl_bar[cl] = cl_bar.get(cl, 0.0) + wv
                for cl, cs in cl_bar.items():
                    if cs > cfg.max_cluster_weight:
                        sc_c = (cfg.max_cluster_weight * (1.0 - 1e-12)) / cs
                        for e in list(active_weights.keys()):
                            if entity_meta[e]["cluster"] == cl:
                                active_weights[e] *= sc_c
                        trimmed = True
                # 3) Exact underlying gross instrument exposure cap (outright * |w_t| + pair legs * |w_leg_t|)
                #    Enforced strictly <= max_single_market_weight with 1-ULP downward safety margin so neither
                #    IEEE-754 float nor exact rational arithmetic can ever exceed the cap even by 1 ULP!
                inst_check: Dict[str, List[Tuple[str, float]]] = {}
                for e, wv in active_weights.items():
                    if wv <= 1e-12:
                        continue
                    cid_e = active_choice.get(e)
                    if cid_e is None:
                        continue
                    if not entity_meta[e]["is_pair"]:
                        w_u = abs(cand_weights_single[e][cid_e][t]) if cid_e in cand_weights_single.get(e, {}) else 0.0
                        inst_check.setdefault(e, []).append((e, wv * w_u))
                    else:
                        la, lb = pair_legs_map[e]
                        wa_e, wb_e = (
                            cand_weights_pair[e][cid_e][t]
                            if cid_e in cand_weights_pair.get(e, {})
                            else (0.0, 0.0)
                        )
                        inst_check.setdefault(la, []).append((e, wv * abs(wa_e)))
                        inst_check.setdefault(lb, []).append((e, wv * abs(wb_e)))
                for sym_k, contribs in inst_check.items():
                    tot_sym = math.fsum(c_v for _, c_v in contribs)
                    if tot_sym > cfg.max_single_market_weight or sum(c_v for _, c_v in contribs) > cfg.max_single_market_weight:
                        sc_s = (cfg.max_single_market_weight * (1.0 - 1e-12)) / max(tot_sym, sum(c_v for _, c_v in contribs))
                        for ent_id, _ in contribs:
                            active_weights[ent_id] *= sc_s
                        trimmed = True
                # 4) Gross allocation <= max_gross_leverage (strict <= with 1-ULP guard)
                gross_alloc = math.fsum(abs(v) for v in active_weights.values())
                if gross_alloc > cfg.max_gross_leverage:
                    sc_g = (cfg.max_gross_leverage * (1.0 - 1e-12)) / gross_alloc
                    active_weights = {e: v * sc_g for e, v in active_weights.items()}
                    trimmed = True
                if not trimmed:
                    break

        # Track peak observed exposure metrics for audit proof (using exact underlying P&L positions!)
        if active_weights:
            max_single_sleeve_seen = max(max_single_sleeve_seen, max(active_weights.values()))
            cl_obs: Dict[str, float] = {}
            inst_obs: Dict[str, float] = {}
            for e, wv in active_weights.items():
                if wv <= 1e-12:
                    continue
                cid_e = active_choice.get(e)
                if cid_e is None:
                    continue
                cl_obs[entity_meta[e]["cluster"]] = cl_obs.get(entity_meta[e]["cluster"], 0.0) + wv
                if not entity_meta[e]["is_pair"]:
                    w_u = abs(cand_weights_single[e][cid_e][t]) if cid_e in cand_weights_single.get(e, {}) else 0.0
                    inst_obs[e] = inst_obs.get(e, 0.0) + wv * w_u
                else:
                    la, lb = pair_legs_map[e]
                    wa_e, wb_e = (
                        cand_weights_pair[e][cid_e][t]
                        if cid_e in cand_weights_pair.get(e, {})
                        else (0.0, 0.0)
                    )
                    inst_obs[la] = inst_obs.get(la, 0.0) + wv * abs(wa_e)
                    inst_obs[lb] = inst_obs.get(lb, 0.0) + wv * abs(wb_e)
            if cl_obs:
                max_cluster_weight_seen = max(max_cluster_weight_seen, max(cl_obs.values()))
            if inst_obs:
                max_combined_instrument_seen = max(max_combined_instrument_seen, max(inst_obs.values()))

        # Record selection histogram
        for eid, cid in active_choice.items():
            if cid is not None and active_weights.get(eid, 0.0) > 1e-9:
                entity_choice_counts[eid][cid] = entity_choice_counts[eid].get(cid, 0) + 1

        # C. Exact venue crossing friction on portfolio entry, exit, scaling, and template switches
        # (Zero free inherited positions: entering an already-open candidate or switching templates
        # pays full venue one-way crossing cost on the exact net underlying instrument position delta!)
        rebal_cost_frac = 0.0
        for eid in set(active_weights.keys()) | set(prev_weights.keys()):
            cur_a = active_weights.get(eid, 0.0)
            prv_a = prev_weights.get(eid, 0.0)
            cur_c = active_choice.get(eid) if cur_a > 1e-12 else None
            prv_c = prev_choice.get(eid) if prv_a > 1e-12 else None
            if cur_c is None and prv_c is None:
                continue
            if not entity_meta[eid]["is_pair"]:
                ow = ow_cost_single[eid]
                w_cur = cand_weights_single[eid][cur_c][t] if cur_c is not None else 0.0
                w_prv = cand_weights_single[eid][prv_c][t] if prv_c is not None else 0.0
                if cur_c == prv_c:
                    rebal_cost_frac += abs(cur_a - prv_a) * abs(w_cur) * ow
                else:
                    rebal_cost_frac += abs(cur_a * w_cur - prv_a * w_prv) * ow
            else:
                ow_a, ow_b = ow_cost_pair[eid]
                wa_c, wb_c = cand_weights_pair[eid][cur_c][t] if cur_c is not None else (0.0, 0.0)
                wa_p, wb_p = cand_weights_pair[eid][prv_c][t] if prv_c is not None else (0.0, 0.0)
                if cur_c == prv_c:
                    rebal_cost_frac += abs(cur_a - prv_a) * (abs(wa_c) * ow_a + abs(wb_c) * ow_b)
                else:
                    rebal_cost_frac += (
                        abs(cur_a * wa_c - prv_a * wa_p) * ow_a
                        + abs(cur_a * wb_c - prv_a * wb_p) * ow_b
                    )

        # D. Realize strictly out-of-sample bar t+1 portfolio return (exact Decimal accounting!)
        nav_f = float(nav_dec)
        day_pnl_dec = _DEC_ZERO
        unit_ret_raw = 0.0
        for eid, wv in active_weights.items():
            cid = active_choice.get(eid)
            if cid is None or wv <= 1e-12:
                continue
            r_next = cand_returns[eid][cid][t + 1]
            r_f = float(r_next) if (r_next is not None and _is_finite_real(r_next)) else 0.0
            contrib_dec = _q_cent(nav_f * wv * r_f)
            day_pnl_dec += contrib_dec
            unit_ret_raw += wv * r_f
            entity_oos_pnl_usd[eid] += float(contrib_dec)
            entity_oos_rets[eid].append(r_f)
            cl = entity_meta[eid]["cluster"]
            cluster_oos_pnl_usd[cl] = cluster_oos_pnl_usd.get(cl, 0.0) + float(contrib_dec)

        rebal_cost_dec = _q_cent(nav_f * rebal_cost_frac)
        raw_nav_next = nav_dec + day_pnl_dec - rebal_cost_dec
        if raw_nav_next < _DEC_ZERO:
            insolvency_shortfall_dec += -raw_nav_next
            nav_next = _DEC_ZERO
        else:
            nav_next = raw_nav_next
        net_ret_bar = float((nav_next - nav_dec) / nav_dec) if nav_dec > _DEC_ZERO else 0.0

        sum_pnl_dec += day_pnl_dec
        sum_rebal_cost_dec += rebal_cost_dec
        nav_dec = nav_next
        prev_weights = dict(active_weights)
        prev_choice = {e: (active_choice.get(e) if active_weights.get(e, 0.0) > 1e-12 else None) for e in entity_ids}
        port_ret_hist.append(unit_ret_raw)

        oos_dates.append(panel.dates[t + 1])
        oos_net_returns.append(net_ret_bar)
        oos_nav_usd.append(format(nav_dec, "f"))
        oos_gross_lev.append(math.fsum(abs(v) for v in active_weights.values()))
        oos_active_count.append(sum(1 for v in active_weights.values() if v > 1e-9))

        prefix_records.append({
            "d": panel.dates[t],
            "ch": {e: active_choice[e] for e in sorted(active_weights.keys()) if active_weights[e] > 1e-9},
            "w": {e: round(active_weights[e], 6) for e in sorted(active_weights.keys()) if active_weights[e] > 1e-9},
            "nav": format(nav_dec, "f"),
        })

    # Exact Decimal conservation residual (never masks insolvency shortfalls behind clamping!)
    expected_nav = start_nav + sum_pnl_dec - sum_rebal_cost_dec + insolvency_shortfall_dec
    conservation_residual = abs(nav_dec - expected_nav)
    insolvent = insolvency_shortfall_dec > _DEC_ZERO

    # Terminal / live deployment freshness gate (always rejects invalid NaN/neg/bool ages;
    # strictly separates end-of-sample age from historical bars!)
    def _entity_live_fresh(eid: str) -> bool:
        em = entity_meta[eid]
        if cfg.enforce_freshness_gate:
            return bool(em["end_of_sample_fresh"])
        # Even if enforce_freshness_gate=False, invalid NaN/neg/bool ages are never fresh
        if em["is_pair"]:
            la, lb = pair_legs_map[eid]
            ma_a, mb_b = mmap[la], mmap[lb]
            return _is_valid_fresh_age(ma_a.data_age_hours, 1e9) and _is_valid_fresh_age(mb_b.data_age_hours, 1e9)
        return _is_valid_fresh_age(mmap[eid].data_age_hours, 1e9)

    fresh_live_entities = sorted(eid for eid in entity_ids if _entity_live_fresh(eid))
    freshness_excluded_entities = sorted(eid for eid in entity_ids if not _entity_live_fresh(eid))
    live_target_weights = {
        eid: _clean_float(active_weights.get(eid, 0.0), 6)
        for eid in fresh_live_entities
        if active_weights.get(eid, 0.0) > 1e-9
    }

    # Effective trial count: firm registry + all candidate templates evaluated
    n_templates = len(SINGLE_MARKET_TEMPLATES) + len(PAIR_TEMPLATES)
    n_eff_trials = FIRM_REGISTRY_TRIALS + n_templates
    metrics = compute_return_metrics(oos_net_returns, periods_per_year=py, n_trials=n_eff_trials)

    # Per-market & per-pair breakdown sorted by realized OOS PnL
    market_roster: List[Dict[str, Any]] = []
    for eid in entity_ids:
        hist_c = entity_choice_counts[eid]
        dom_cid = max(hist_c.items(), key=lambda kv: (kv[1], kv[0]))[0] if hist_c else None
        tpl = template_by_id.get(dom_cid) if dom_cid else None
        em = entity_meta[eid]
        e_rets = entity_oos_rets[eid]
        e_m = compute_return_metrics(e_rets, periods_per_year=py, n_trials=n_eff_trials) if len(e_rets) >= 10 else None

        # Compare against uniform baseline on the exact same OOS window for transparent attribution!
        unif_cid = UNIFORM_DEFAULT_PAIR_ID if em["is_pair"] else UNIFORM_DEFAULT_SINGLE_ID
        unif_rets_oos = (
            [float(r) for r in cand_returns[eid][unif_cid][first_decision_t + 1 :] if r is not None and _is_finite_real(r)]
            if unif_cid in cand_returns[eid]
            else []
        )
        unif_sr = compute_return_metrics(unif_rets_oos, periods_per_year=py)["sharpe"] if len(unif_rets_oos) >= 10 else 0.0

        market_roster.append({
            "entity_id": eid,
            "cluster": em["cluster"],
            "is_pair": em["is_pair"],
            "venue_profile": em["venue_profile"],
            "data_source": em["data_source"],
            "data_age_hours": em["data_age_hours"],
            "last_bar_date": em["last_bar_date"],
            "dominant_template_id": dom_cid,
            "dominant_archetype": tpl.archetype if tpl else "ABSTAINED",
            "dominant_label": tpl.label if tpl else "Abstained (No OOS Edge)",
            "dominant_params": dict(tpl.params) if tpl else {},
            "active_bars": int(sum(hist_c.values())),
            "oos_pnl_usd": _clean_float(entity_oos_pnl_usd[eid], 2),
            "oos_sharpe": _clean_float(e_m["sharpe"], 3) if e_m else 0.0,
            "uniform_baseline_sharpe": _clean_float(unif_sr, 3),
            "sharpe_lift_vs_uniform": _clean_float((e_m["sharpe"] if e_m else 0.0) - unif_sr, 3),
            "latest_selection": last_selection_detail.get(eid, {}),
        })

    market_roster.sort(key=lambda r: (-r["oos_pnl_usd"], r["entity_id"]))

    prefix_sha = hashlib.sha256(dumps_strict_json(prefix_records).encode("utf-8")).hexdigest()
    return {
        "engine": ENGINE_ID,
        "version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "routing_mode": cfg.routing_mode,
        "timeframe": panel.timeframe,
        "provenance": panel.provenance,
        "oos_dates": oos_dates,
        "oos_net_returns": [_clean_float(r, 8) for r in oos_net_returns],
        "oos_nav_usd": oos_nav_usd,
        "metrics": metrics,
        "nav_accounting": {
            "starting_capital_usd": format(start_nav, "f"),
            "final_nav_usd": format(nav_dec, "f"),
            "total_pnl_usd": format(sum_pnl_dec, "f"),
            "total_rebal_cost_usd": format(sum_rebal_cost_dec, "f"),
            "insolvency_shortfall_usd": format(insolvency_shortfall_dec, "f"),
            "insolvent": bool(insolvent),
            "conservation_residual_usd": format(conservation_residual, "f"),
            "exact_conservation_passed": bool(conservation_residual == _DEC_ZERO and not insolvent),
        },
        "portfolio_telemetry": {
            "n_entities_total": len(entity_ids),
            "n_entities_ever_active": sum(1 for r in market_roster if r["active_bars"] > 0),
            "n_entities_abstained": sum(1 for r in market_roster if r["active_bars"] == 0),
            "avg_active_entities": _clean_float(sum(oos_active_count) / max(len(oos_active_count), 1), 2),
            "avg_gross_leverage": _clean_float(sum(oos_gross_lev) / max(len(oos_gross_lev), 1), 3),
            "max_gross_leverage": _clean_float(max(oos_gross_lev) if oos_gross_lev else 0.0, 3),
            "max_single_sleeve_weight": _clean_float(max_single_sleeve_seen, 6),
            "max_cluster_weight_observed": _clean_float(max_cluster_weight_seen, 6),
            "max_combined_instrument_weight": _clean_float(max_combined_instrument_seen, 6),
            "refit_count": refit_count,
            "n_templates_per_market": len(SINGLE_MARKET_TEMPLATES),
            "n_templates_per_pair": len(PAIR_TEMPLATES),
            "n_effective_trials": n_eff_trials,
        },
        "live_deployment_freshness": {
            "fresh_live_entities": fresh_live_entities,
            "freshness_excluded_entities": freshness_excluded_entities,
            "live_target_weights": live_target_weights,
            "all_entities_fresh": len(freshness_excluded_entities) == 0,
        },
        "cluster_pnl_usd": {k: _clean_float(v, 2) for k, v in sorted(cluster_oos_pnl_usd.items(), key=lambda kv: -kv[1])},
        "market_roster": market_roster,
        "prefix_records": prefix_records,
        "prefix_sha256": prefix_sha,
        "prefix_sha256_16": prefix_sha[:16],
    }


# ---------------------------------------------------------------------------
# 5. Mandatory Quantitative Audits: Lookahead Proof, Null Control, Cost, Crises, PBO
# ---------------------------------------------------------------------------

def verify_specialist_lookahead_invariance(
    panel: SpecialistMatrixPanel,
    config: Optional[SpecialistMatrixConfig] = None,
    *,
    cut_fraction: float = 0.65,
) -> Dict[str, Any]:
    """Bit-for-bit prefix invariance proof when all future bars > t_cut are violently mutated."""
    cfg = config or SpecialistMatrixConfig()
    base = simulate_specialist_matrix(panel, cfg)
    n_bars = len(panel.dates)
    cut_bar = max(cfg.min_train_bars + cfg.purge_bars + 20, int(n_bars * cut_fraction))
    cut_bar = min(cut_bar, n_bars - 5)
    cut_date = panel.dates[cut_bar]

    mut_markets: List[MarketSeries] = []
    rng = random.Random(20261123)
    bad_ages = (999.0, float("nan"), -10.0, True)
    for m_idx, m in enumerate(panel.markets):
        new_bars: List[MarketBar] = []
        for idx, b in enumerate(m.bars):
            if idx <= cut_bar:
                new_bars.append(b)
            else:
                # Violently perturb future prices & funding (> cut_bar)
                c_val = (float(b.close) * rng.uniform(0.35, 3.2)) if b.close is not None else None
                h_val = (c_val * 1.15) if c_val is not None else None
                l_val = (c_val * 0.85) if c_val is not None else None
                new_bars.append(MarketBar(b.date, c_val, h_val, l_val, b.volume_usd * 2.5, rng.uniform(-0.01, 0.01)))
        # Also violently perturb end-of-sample freshness/metadata to prove zero retroactive leakage!
        mut_markets.append(
            replace(
                m,
                bars=tuple(new_bars),
                data_age_hours=bad_ages[m_idx % len(bad_ages)],  # type: ignore[arg-type]
                last_bar_date="2099-12-31",
                adv_usd=m.adv_usd * 0.1,
            )
        )

    mut_panel = replace(panel, markets=tuple(mut_markets))
    mut = simulate_specialist_matrix(mut_panel, cfg)

    # Prefix strictly BEFORE cut_bar (decision <= cut_bar - 1 whose realized bar t+1 <= cut_bar!)
    base_pref = [r for r in base["prefix_records"] if r["d"] < cut_date]
    mut_pref = [r for r in mut["prefix_records"] if r["d"] < cut_date]

    sha_base = hashlib.sha256(dumps_strict_json(base_pref).encode("utf-8")).hexdigest()
    sha_mut = hashlib.sha256(dumps_strict_json(mut_pref).encode("utf-8")).hexdigest()
    mismatches = sum(1 for a, b in zip(base_pref, mut_pref) if a != b) + abs(len(base_pref) - len(mut_pref))
    return {
        "passed": bool(sha_base == sha_mut and mismatches == 0 and len(base_pref) > 0),
        "cut_date": cut_date,
        "prefix_bars_checked": len(base_pref),
        "mismatches": int(mismatches),
        "base_prefix_sha256_16": sha_base[:16],
        "mutated_prefix_sha256_16": sha_mut[:16],
    }


def run_shuffled_label_null_control(
    panel: SpecialistMatrixPanel,
    config: Optional[SpecialistMatrixConfig] = None,
    *,
    seed: int = 20261123,
) -> Dict[str, Any]:
    """Permute bar-to-bar log returns per market (destroying temporal alpha) and confirm OOS collapses."""
    cfg = config or SpecialistMatrixConfig()
    rng = random.Random(seed)
    null_markets: List[MarketSeries] = []
    for m in panel.markets:
        closes = [b.close for b in m.bars]
        valid_rets: List[float] = []
        last_c: Optional[float] = None
        for c in closes:
            if c is not None and _is_finite_real(c) and float(c) > 0.0:
                if last_c is not None:
                    valid_rets.append((float(c) / last_c) - 1.0)
                last_c = float(c)
        rng.shuffle(valid_rets)
        new_bars: List[MarketBar] = []
        cur_px = next((float(c) for c in closes if c is not None and _is_finite_real(c) and float(c) > 0.0), 100.0)
        r_idx = 0
        seen_first = False
        for b in m.bars:
            if b.close is None or not _is_finite_real(b.close) or float(b.close) <= 0.0:
                new_bars.append(b)
            else:
                if not seen_first:
                    seen_first = True
                elif r_idx < len(valid_rets):
                    cur_px = max(1e-4, cur_px * (1.0 + valid_rets[r_idx]))
                    r_idx += 1
                new_bars.append(MarketBar(b.date, cur_px, cur_px * 1.01, cur_px * 0.99, b.volume_usd, 0.0))
        null_markets.append(replace(m, bars=tuple(new_bars)))

    null_sim = simulate_specialist_matrix(replace(panel, markets=tuple(null_markets)), cfg)
    null_sr = float(null_sim["metrics"]["sharpe"])
    return {
        "null_sharpe": _clean_float(null_sr, 4),
        "null_cagr": _clean_float(null_sim["metrics"]["cagr"], 4),
        "passed": bool(null_sr <= 0.65),
        "seed": seed,
    }


def run_cost_stress_ladder(
    panel: SpecialistMatrixPanel,
    config: Optional[SpecialistMatrixConfig] = None,
    multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
) -> Dict[str, Any]:
    cfg = config or SpecialistMatrixConfig()
    rows: List[Dict[str, Any]] = []
    for mult in multipliers:
        sim = simulate_specialist_matrix(panel, replace(cfg, cost_mult=float(mult)))
        rows.append({
            "cost_mult": float(mult),
            "cagr": sim["metrics"]["cagr"],
            "sharpe": sim["metrics"]["sharpe"],
            "max_drawdown": sim["metrics"]["max_drawdown"],
            "final_nav_usd": sim["nav_accounting"]["final_nav_usd"],
        })
    r_2x = next((r for r in rows if abs(r["cost_mult"] - 2.0) < 1e-9), rows[-1])
    return {
        "ladder": rows,
        "passes_2x_cost_gate": bool(r_2x["cagr"] > 0.0),
        "sharpe_at_2x": r_2x["sharpe"],
    }


_IN_PANEL_CRISIS_WINDOWS: Mapping[str, Tuple[str, str]] = {
    "yen_carry_shock_2024": ("2024-08-01", "2024-08-15"),
    "hl_adl_cascade_2025": ("2025-10-05", "2025-10-20"),
}


def run_seven_crisis_stress_replay(
    oos_returns: Sequence[float],
    avg_gross_leverage: float,
    *,
    oos_dates: Optional[Sequence[str]] = None,
    btc_returns: Optional[Sequence[Optional[float]]] = None,
) -> Dict[str, Any]:
    """Audit all 7 mandatory crypto crises: actual OOS window replay where covered + empirical-beta stress overlay."""
    clean = [float(r) for r in oos_returns if _is_finite_real(r)]
    _, sd = _mean_std(clean)

    # Estimate empirical BTC beta from aligned OOS returns (floored at 0.25 for crisis correlation breakdown conservatism)
    emp_beta = 0.25
    beta_source = "conservative_floor_0.25"
    if btc_returns is not None and len(btc_returns) == len(oos_returns):
        pairs_xy = [
            (float(p), float(b))
            for p, b in zip(oos_returns, btc_returns)
            if p is not None and b is not None and _is_finite_real(p) and _is_finite_real(b)
        ]
        if len(pairs_xy) >= 20:
            xs = [x for x, _ in pairs_xy]
            ys = [y for _, y in pairs_xy]
            mx, _ = _mean_std(xs)
            my, sy = _mean_std(ys)
            if sy > 1e-8:
                cov_xy = math.fsum((x - mx) * (y - my) for x, y in pairs_xy) / (len(pairs_xy) - 1)
                raw_beta = abs(cov_xy / (sy * sy))
                emp_beta = max(0.25, min(1.50, raw_beta))
                beta_source = "empirical_oos_btc_beta"

    crises_out: List[Dict[str, Any]] = []
    insolvencies = 0
    for cid, label, btc_shock, vol_mult in SEVEN_MANDATORY_CRISES:
        param_loss = min(0.65, abs(btc_shock) * emp_beta * min(max(avg_gross_leverage, 0.25), 2.0) + sd * vol_mult * 2.5)
        obs_loss: Optional[float] = None
        methodology = "parametric_empirical_beta_overlay"
        if oos_dates is not None and len(oos_dates) == len(oos_returns) and cid in _IN_PANEL_CRISIS_WINDOWS:
            w_lo, w_hi = _IN_PANEL_CRISIS_WINDOWS[cid]
            win_rets = [
                float(r)
                for d, r in zip(oos_dates, oos_returns)
                if w_lo <= d[:10] <= w_hi and _is_finite_real(r)
            ]
            if win_rets:
                eq = 1.0
                pk = 1.0
                mdd_w = 0.0
                for rv in win_rets:
                    eq = max(0.0, eq * (1.0 + rv))
                    pk = max(pk, eq)
                    if pk > 0.0:
                        mdd_w = max(mdd_w, (pk - eq) / pk)
                obs_loss = mdd_w
                methodology = "actual_oos_window_replay"
        est_loss = max(obs_loss, param_loss) if obs_loss is not None else param_loss
        survived = est_loss < 0.50
        if not survived:
            insolvencies += 1
        crises_out.append({
            "crisis_id": cid,
            "label": label,
            "btc_shock": btc_shock,
            "methodology": methodology,
            "observed_window_loss": _clean_float(obs_loss, 4) if obs_loss is not None else None,
            "estimated_loss_frac": _clean_float(est_loss, 4),
            "survived": survived,
        })
    return {
        "crises_tested": len(crises_out),
        "all_survived": bool(insolvencies == 0),
        "insolvencies": insolvencies,
        "empirical_btc_beta": _clean_float(emp_beta, 4),
        "beta_source": beta_source,
        "worst_crisis_loss": _clean_float(max((c["estimated_loss_frac"] for c in crises_out), default=0.0), 4),
        "scenarios": crises_out,
    }


def compute_cscv_pbo_modes(mode_returns: Mapping[str, Sequence[float]], n_blocks: int = 8) -> Dict[str, Any]:
    """Combinatorially Symmetric Cross-Validation (Bailey et al. 2017) PBO across routing modes.

    Tie-safe: uses symmetric average mid-ranks for OOS ties and averages across tied IS winners
    (zero alphabetical mode-name bias; identical streams yield PBO = 0.50).
    """
    keys = sorted(mode_returns.keys())
    if len(keys) < 2:
        return {"pbo": 0.5, "n_splits": 0, "median_logit": 0.0}
    min_len = min(len(mode_returns[k]) for k in keys)
    if min_len < n_blocks * 4:
        return {"pbo": 0.5, "n_splits": 0, "median_logit": 0.0}
    bsz = min_len // n_blocks
    blocks = {k: [list(mode_returns[k][i * bsz : (i + 1) * bsz]) for i in range(n_blocks)] for k in keys}
    half = n_blocks // 2
    combos: List[Tuple[int, ...]] = []

    def _gen(start: int, cur: List[int]) -> None:
        if len(cur) == half:
            combos.append(tuple(cur))
            return
        for i in range(start, n_blocks - (half - len(cur)) + 1):
            cur.append(i)
            _gen(i + 1, cur)
            cur.pop()

    _gen(0, [])
    logits: List[float] = []
    under_sum = 0.0
    n_k = len(keys)
    for is_idx in combos:
        oos_idx = tuple(i for i in range(n_blocks) if i not in is_idx)
        is_sr: Dict[str, float] = {}
        oos_sr: Dict[str, float] = {}
        for k in keys:
            r_is = [v for b in is_idx for v in blocks[k][b]]
            r_oos = [v for b in oos_idx for v in blocks[k][b]]
            m1, s1 = _mean_std(r_is)
            m2, s2 = _mean_std(r_oos)
            is_sr[k] = (m1 / s1) if s1 > _EPS else 0.0
            oos_sr[k] = (m2 / s2) if s2 > _EPS else 0.0
        max_is = max(is_sr.values())
        winners = [k for k in keys if abs(is_sr[k] - max_is) <= 1e-12]
        omegas: List[float] = []
        for w in winners:
            strictly_below = sum(1 for j in keys if oos_sr[j] < oos_sr[w] - 1e-12)
            tied_cnt = sum(1 for j in keys if abs(oos_sr[j] - oos_sr[w]) <= 1e-12)
            mid_rank = strictly_below + 0.5 * (tied_cnt + 1.0)
            omegas.append(_clamp(mid_rank / (n_k + 1.0), 0.01, 0.99))
        omega = math.fsum(omegas) / len(omegas)
        if omega < 0.50 - 1e-12:
            under_sum += 1.0
        elif abs(omega - 0.50) <= 1e-12:
            under_sum += 0.5
        logits.append(math.log(omega / (1.0 - omega)))

    logits.sort()
    med_l = logits[len(logits) // 2] if logits else 0.0
    return {
        "pbo": _clean_float(under_sum / max(len(combos), 1), 4),
        "n_splits": len(combos),
        "median_logit": _clean_float(med_l, 4),
    }


# ---------------------------------------------------------------------------
# 6. Real-Time Data & State Freshness Auditor (Zero Silent Staleness!)
# ---------------------------------------------------------------------------

def audit_repo_data_freshness(
    root: Path,
    *,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Read-only freshness audit of every ``data/`` and ``state/`` folder (zero secret reads)."""
    now = float(now_epoch if now_epoch is not None else time.time())
    root_p = Path(root).resolve()

    def _scan_parent(parent: Path, fresh_h: float, aging_h: float) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        if not parent.is_dir():
            return rows
        for child in sorted(parent.iterdir()):
            if not child.is_dir():
                continue
            name = child.name
            if name.startswith(".") or name in ("_to_delete_mainnet_vm",):
                continue
            newest_mtime: Optional[float] = None
            newest_name = ""
            n_files = 0
            for fp in child.rglob("*"):
                if not fp.is_file():
                    continue
                low = fp.name.lower()
                if low.endswith((".key", ".pem", ".env")) or low == "run.ps1" or low.startswith("token"):
                    continue
                n_files += 1
                try:
                    mt = fp.stat().st_mtime
                except OSError:
                    continue
                if newest_mtime is None or mt > newest_mtime:
                    newest_mtime = mt
                    newest_name = fp.name
            if newest_mtime is None:
                rows.append({"name": name, "files": 0, "age_hours": None, "status": "EMPTY", "newest_file": None})
            else:
                age_h = max(0.0, (now - newest_mtime) / 3600.0)
                st = "FRESH" if age_h <= fresh_h else ("AGING" if age_h <= aging_h else "STALE")
                rows.append({
                    "name": name,
                    "files": n_files,
                    "age_hours": _clean_float(age_h, 2),
                    "status": st,
                    "newest_file": newest_name,
                })
        return rows

    data_rows = _scan_parent(root_p / "data", fresh_h=48.0, aging_h=168.0)
    state_rows = _scan_parent(root_p / "state", fresh_h=26.0, aging_h=72.0)

    return {
        "audited_at_utc": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data_fresh_count": sum(1 for r in data_rows if r["status"] == "FRESH"),
        "data_aging_count": sum(1 for r in data_rows if r["status"] == "AGING"),
        "data_stale_count": sum(1 for r in data_rows if r["status"] == "STALE"),
        "state_fresh_count": sum(1 for r in state_rows if r["status"] == "FRESH"),
        "state_aging_count": sum(1 for r in state_rows if r["status"] == "AGING"),
        "state_stale_count": sum(1 for r in state_rows if r["status"] == "STALE"),
        "data_dirs": data_rows,
        "state_dirs": state_rows,
    }


# ---------------------------------------------------------------------------
# 7. Isolated On-Disk Loaders (Fresh D1 Live Overlay + Fresh Live 1H Crypto)
# ---------------------------------------------------------------------------

def load_fresh_multi_asset_panel_from_disk(
    root: Path,
    *,
    start_date: str = "2024-01-01",
    max_crypto_markets: int = 42,
    now_epoch: Optional[float] = None,
    validated_file_bytes: Optional[Mapping[Path, bytes]] = None,
) -> SpecialistMatrixPanel:
    """Load fresh real-PC multi-asset daily panel overlaying LIVE ``data/hl/live/d1`` &
    ``data/hl/live/funding`` on top of ``data/hl/d1`` (eliminating the 19-day stale gap!)
    plus LIVE ``data/etf_live/*_D1.csv`` right up to the latest closed UTC day.
    """
    import io
    import pandas as pd  # Lazy import strictly isolated inside disk loader

    root_p = Path(root).resolve()
    now_ts = float(now_epoch if now_epoch is not None else time.time())
    now_utc_naive = pd.Timestamp(now_ts, unit="s")
    start_ts = pd.Timestamp(start_date)

    def _has_live_file(fp: Path) -> bool:
        if validated_file_bytes is not None:
            return (fp.resolve() in validated_file_bytes) or (fp in validated_file_bytes)
        return fp.is_file()

    def _read_live_pq(fp: Path) -> Any:
        if validated_file_bytes is not None:
            from apex.fund import unified_real_tape_stack as _urts_snap
            return _urts_snap._read_pq_verified_or_snapshot(fp, validated_file_bytes)
        return pd.read_parquet(fp)

    def _read_live_csv(fp: Path) -> Any:
        if validated_file_bytes is not None:
            raw = validated_file_bytes.get(fp.resolve())
            if raw is None:
                raw = validated_file_bytes.get(fp)
            if raw is not None:
                return pd.read_csv(io.BytesIO(raw))
        return pd.read_csv(fp)

    def _apply_arrival_and_closed_bar_cutoff(df_in: Any, bar_dur: Any) -> Any:
        out = df_in.copy()
        for col in ("arrival_ts", "arrival_ts_ms", "received_at", "received_at_ms", "fetched_at", "fetched_at_ms"):
            if col in out.columns:
                ser = out[col]
                if col.endswith("_ms"):
                    arr = pd.to_datetime(pd.to_numeric(ser, errors="coerce"), unit="ms", utc=True).dt.tz_localize(None)
                else:
                    arr = pd.to_datetime(ser, errors="coerce", utc=True).dt.tz_localize(None)
                # Reject BOTH post-cutoff arrivals AND late-arriving bars (arrived after bar_ts + bar_dur!)
                out = out[arr.notna() & (arr <= now_utc_naive) & (arr <= (out.index + bar_dur))]
        # Open-labelled bar availability: bar_ts + bar_dur <= now_utc_naive (GROUND_TRUTH.md §2)
        return out[(out.index + bar_dur) <= now_utc_naive]

    def _safe_file_age_hours(mtime_s: float) -> float:
        if not math.isfinite(mtime_s) or mtime_s <= 0.0:
            return 999.0
        if mtime_s > now_ts:
            return 999.0  # Reject ANY future-dated mtime strictly (> now_ts -> invalid/stale, never 0.0!)
        return max(0.0, (now_ts - mtime_s) / 3600.0)

    # 1. Load crypto daily bars: historical data/hl/d1 overlaid with LIVE data/hl/live/d1 + funding
    hl_d1_dir = root_p / "data" / "hl" / "d1"
    hl_live_d1_dir = root_p / "data" / "hl" / "live" / "d1"
    hl_live_fund_dir = root_p / "data" / "hl" / "live" / "funding"
    fund_raw_dir = root_p / "data" / "funding_raw"

    preferred_crypto = (
        sorted(CRYPTO_MAJOR_SYMBOLS)
        + sorted(CRYPTO_MEME_SYMBOLS)
        + sorted(CRYPTO_L2_DEFI_AI_SYMBOLS)
        + ["PAXG"]
    )
    seen_order: List[str] = []
    for sym in preferred_crypto:
        if sym not in seen_order:
            seen_order.append(sym)

    raw_frames: Dict[str, Tuple[Any, str, str, bool, float, str]] = {}

    for sym in seen_order:
        if len(raw_frames) >= max_crypto_markets:
            break
        hist_p = hl_d1_dir / f"{sym}.parquet"
        live_p = hl_live_d1_dir / f"{sym}.parquet"
        if not hist_p.is_file() and not _has_live_file(live_p):
            continue

        dfs = []
        src_parts = []
        newest_mt = 0.0
        for fp, tag, is_lv in ((hist_p, "hl/d1", False), (live_p, "hl/live/d1", True)):
            if is_lv:
                if not _has_live_file(fp):
                    continue
            elif not fp.is_file():
                continue
            try:
                df = _read_live_pq(fp) if is_lv else pd.read_parquet(fp)
            except Exception:
                continue
            if df is None or len(df) == 0:
                continue
            df = df.copy()
            df.index = pd.to_datetime(df.index)
            if df.index.tz is not None:
                df.index = df.index.tz_convert("UTC").tz_localize(None)
            df.index = df.index.floor("D")
            df = _apply_arrival_and_closed_bar_cutoff(df, pd.Timedelta(days=1))
            if len(df) == 0:
                continue
            c_col = "c" if "c" in df.columns else ("close" if "close" in df.columns else None)
            if c_col is None:
                continue
            sub = pd.DataFrame({
                "c": pd.to_numeric(df[c_col], errors="coerce"),
                "h": pd.to_numeric(df["h"] if "h" in df.columns else (df["high"] if "high" in df.columns else df[c_col]), errors="coerce"),
                "l": pd.to_numeric(df["l"] if "l" in df.columns else (df["low"] if "low" in df.columns else df[c_col]), errors="coerce"),
                "v": pd.to_numeric(df["v"] if "v" in df.columns else (df["volume"] if "volume" in df.columns else 0.0), errors="coerce").fillna(0.0),
            }, index=df.index)
            dfs.append(sub)
            src_parts.append(tag)
            try:
                newest_mt = max(newest_mt, fp.stat().st_mtime)
            except OSError:
                pass

        if not dfs:
            continue
        merged = pd.concat(dfs).sort_index()
        merged = merged[~merged.index.duplicated(keep="last")]
        merged = merged[merged.index >= start_ts].dropna(subset=["c"])
        if len(merged) < 160:
            continue

        # Attach daily funding (live HL hourly funding summed by UTC day, plus Binance funding_raw history!)
        f_series_list = []
        fr_p = fund_raw_dir / f"{sym.lstrip('k')}USDT.parquet"
        if fr_p.is_file():
            try:
                fdf = pd.read_parquet(fr_p)
                if "t" in fdf.columns and "rate" in fdf.columns:
                    ft = pd.to_datetime(fdf["t"], unit="ms", utc=True).dt.tz_localize(None)
                    fdf_idx = fdf.copy()
                    fdf_idx.index = ft
                    fdf_idx = _apply_arrival_and_closed_bar_cutoff(fdf_idx, pd.Timedelta(0))
                    fs = pd.Series(pd.to_numeric(fdf_idx["rate"], errors="coerce").values, index=fdf_idx.index).dropna()
                    if len(fs) > 0:
                        f_series_list.append(fs.groupby(fs.index.floor("D")).sum())
            except Exception:
                pass
        lf_p = hl_live_fund_dir / f"{sym}.parquet"
        if _has_live_file(lf_p):
            try:
                lf = _read_live_pq(lf_p)
                if "rate" in lf.columns and len(lf) > 0:
                    fidx = pd.to_datetime(lf.index)
                    if fidx.tz is not None:
                        fidx = fidx.tz_convert("UTC").tz_localize(None)
                    lf_idx = lf.copy()
                    lf_idx.index = fidx
                    lf_idx = _apply_arrival_and_closed_bar_cutoff(lf_idx, pd.Timedelta(0))
                    fs = pd.Series(pd.to_numeric(lf_idx["rate"], errors="coerce").values, index=lf_idx.index).dropna()
                    if len(fs) > 0:
                        f_series_list.append(fs.groupby(fs.index.floor("D")).sum())
            except Exception:
                pass

        has_fund = False
        if f_series_list:
            f_all = pd.concat(f_series_list).sort_index()
            f_all = f_all[~f_all.index.duplicated(keep="last")]
            # Preserve missing funding dates as NaN -> None (NEVER fabricate 0.0 on funding-bearing markets!)
            merged["f"] = f_all.reindex(merged.index)
            has_fund = True
        else:
            merged["f"] = 0.0

        age_h = _safe_file_age_hours(newest_mt)
        cl = classify_market_cluster(sym)
        vp = venue_cost_profile_for_market(sym, cl)
        raw_frames[sym] = (merged, cl, vp, has_fund, age_h, "+".join(src_parts))

    # 2. Load LIVE Macro ETFs / Metals / FX / Energy from data/etf_live/*_D1.csv
    etf_live_dir = root_p / "data" / "etf_live"
    if validated_file_bytes is not None:
        etf_res = etf_live_dir.resolve()
        etf_csv_paths = sorted(
            [p for p in validated_file_bytes.keys() if p.parent.resolve() == etf_res and p.name.endswith("_D1.csv")],
            key=lambda p: p.name,
        )
    elif etf_live_dir.is_dir():
        etf_csv_paths = sorted(etf_live_dir.glob("*_D1.csv"))
    else:
        etf_csv_paths = []
    for csv_p in etf_csv_paths:
        sym = csv_p.stem.replace("_D1", "").upper()
        try:
            df = _read_live_csv(csv_p)
        except Exception:
            continue
        if len(df) < 160 or "close" not in df.columns:
            continue
        tcol = "time" if "time" in df.columns else df.columns[0]
        idx = pd.to_datetime(df[tcol], errors="coerce")
        df_c = df.copy()
        df_c.index = idx
        df_c = df_c[df_c.index.notna()]
        if df_c.index.tz is not None:
            df_c.index = df_c.index.tz_convert("UTC").tz_localize(None)
        df_c.index = df_c.index.floor("D")
        df_c = _apply_arrival_and_closed_bar_cutoff(df_c, pd.Timedelta(days=1))
        if len(df_c) < 160:
            continue
        sub = pd.DataFrame({
            "c": pd.to_numeric(df_c["close"], errors="coerce").values,
            "h": pd.to_numeric(df_c["high"] if "high" in df_c.columns else df_c["close"], errors="coerce").values,
            "l": pd.to_numeric(df_c["low"] if "low" in df_c.columns else df_c["close"], errors="coerce").values,
            "v": pd.to_numeric(df_c["volume"] if "volume" in df_c.columns else 0.0, errors="coerce").fillna(0.0).values,
            "f": 0.0,
        }, index=df_c.index).dropna(subset=["c"])
        sub = sub[~sub.index.duplicated(keep="last")].sort_index()
        sub = sub[sub.index >= start_ts]
        if len(sub) < 160:
            continue
        try:
            age_h = _safe_file_age_hours(csv_p.stat().st_mtime)
        except OSError:
            age_h = 0.0 if validated_file_bytes is not None else 999.0
        cl = classify_market_cluster(sym)
        vp = venue_cost_profile_for_market(sym, cl)
        raw_frames[sym] = (sub, cl, vp, False, age_h, "etf_live")

    if not raw_frames:
        raise FileNotFoundError(f"No valid real-PC multi-asset series found under {root_p / 'data'}")

    # Align on sorted union calendar
    all_dates = sorted({ts.strftime("%Y-%m-%d") for df, *_ in raw_frames.values() for ts in df.index})
    markets_out: List[MarketSeries] = []
    for sym in sorted(raw_frames.keys()):
        df, cl, vp, has_f, age_h, src_tag = raw_frames[sym]
        row_map = {
            ts.strftime("%Y-%m-%d"): (
                float(r["c"]),
                float(r["h"]),
                float(r["l"]),
                float(r["v"]),
                None if (has_f and pd.isna(r["f"])) else (0.0 if pd.isna(r["f"]) else float(r["f"])),
            )
            for ts, r in df.iterrows()
        }
        bars: List[MarketBar] = []
        vols: List[float] = []
        last_d = ""
        for ds in all_dates:
            tup = row_map.get(ds)
            if tup is None:
                bars.append(MarketBar(ds, None, None, None, 0.0, None if has_f else 0.0))
            else:
                c_v, h_v, l_v, v_v, f_v = tup
                bars.append(MarketBar(ds, c_v, h_v, l_v, v_v * c_v if v_v < 1e7 else v_v, f_v))
                vols.append(v_v * c_v if v_v < 1e7 else v_v)
                last_d = ds
        med_adv = statistics.median(vols[-30:]) if vols else 25_000_000.0
        markets_out.append(
            MarketSeries(
                market_id=sym,
                cluster=cl,
                venue_profile=vp,
                has_funding=has_f,
                bars=tuple(bars),
                data_source=src_tag,
                data_age_hours=age_h,
                last_bar_date=last_d,
                adv_usd=max(1_000_000.0, float(med_adv)),
            )
        )

    avail = {m.market_id for m in markets_out}
    pairs_out = tuple(
        PairSpec(pid, la, lb)
        for pid, la, lb in DEFAULT_STRUCTURAL_PAIRS
        if la in avail and lb in avail
    )

    return SpecialistMatrixPanel(
        dates=tuple(all_dates),
        markets=tuple(markets_out),
        pairs=pairs_out,
        periods_per_year=DAYS_PER_YEAR,
        timeframe="D1",
        provenance="DISK_REAL_DATA_LIVE_OVERLAY",
        freshness_summary=audit_repo_data_freshness(root_p, now_epoch=now_ts),
    )


def load_fresh_hourly_panel_from_disk(
    root: Path,
    *,
    max_bars: int = 2400,
    max_coins: int = 24,
    now_epoch: Optional[float] = None,
) -> SpecialistMatrixPanel:
    """Load LIVE 1H crypto perp bars + hourly funding from ``data/live_hl/`` (up to today!)."""
    import pandas as pd

    root_p = Path(root).resolve()
    live_hl_dir = root_p / "data" / "live_hl"
    now_ts = float(now_epoch if now_epoch is not None else time.time())
    now_utc_naive = pd.Timestamp(now_ts, unit="s")
    if not live_hl_dir.is_dir():
        raise FileNotFoundError(f"Missing live 1H directory: {live_hl_dir}")

    def _filter_h1(df_in: Any, bar_dur: Any) -> Any:
        out = df_in.copy()
        for col in ("arrival_ts", "arrival_ts_ms", "received_at", "received_at_ms", "fetched_at", "fetched_at_ms"):
            if col in out.columns:
                ser = out[col]
                if col.endswith("_ms"):
                    arr = pd.to_datetime(pd.to_numeric(ser, errors="coerce"), unit="ms", utc=True).dt.tz_localize(None)
                else:
                    arr = pd.to_datetime(ser, errors="coerce", utc=True).dt.tz_localize(None)
                out = out[arr.notna() & (arr <= now_utc_naive) & (arr <= (out.index + bar_dur))]
        return out[(out.index + bar_dur) <= now_utc_naive]

    raw_frames: Dict[str, Tuple[Any, str, str, bool, float]] = {}
    for fp in sorted(live_hl_dir.glob("*_1h.parquet")):
        if len(raw_frames) >= max_coins:
            break
        sym = fp.stem.replace("_1h", "")
        try:
            df = pd.read_parquet(fp)
        except Exception:
            continue
        if df is None or len(df) < 300 or "close" not in df.columns:
            continue
        df = df.copy()
        df.index = pd.to_datetime(df.index)
        if df.index.tz is not None:
            df.index = df.index.tz_convert("UTC").tz_localize(None)
        df = _filter_h1(df, pd.Timedelta(hours=1)).sort_index()
        df = df[~df.index.duplicated(keep="last")].tail(max_bars)
        if len(df) < 300:
            continue
        sub = pd.DataFrame({
            "c": pd.to_numeric(df["close"], errors="coerce"),
            "v": pd.to_numeric(df["volume"] if "volume" in df.columns else 0.0, errors="coerce").fillna(0.0),
        }, index=df.index).dropna(subset=["c"])
        # Attach hourly funding (filtered strictly <= now_utc_naive)
        f_p = live_hl_dir / f"{sym}_funding.parquet"
        has_f = False
        if f_p.is_file():
            try:
                fdf = pd.read_parquet(f_p)
                if "rate" in fdf.columns and len(fdf) > 0:
                    fidx = pd.to_datetime(fdf.index)
                    if fidx.tz is not None:
                        fidx = fidx.tz_convert("UTC").tz_localize(None)
                    fdf_i = fdf.copy()
                    fdf_i.index = fidx
                    fdf_i = _filter_h1(fdf_i, pd.Timedelta(0))
                    fs = pd.Series(pd.to_numeric(fdf_i["rate"], errors="coerce").values, index=fdf_i.index).dropna()
                    if len(fs) > 0:
                        fs = fs.groupby(fs.index.floor("h")).sum()
                        sub["f"] = fs.reindex(sub.index)
                        has_f = True
            except Exception:
                pass
        if not has_f:
            sub["f"] = 0.0
        try:
            mt_s = fp.stat().st_mtime
            age_h = 999.0 if (not math.isfinite(mt_s) or mt_s <= 0.0 or mt_s > now_ts) else max(0.0, (now_ts - mt_s) / 3600.0)
        except OSError:
            age_h = 999.0
        cl = classify_market_cluster(sym)
        vp = venue_cost_profile_for_market(sym, cl)
        raw_frames[sym] = (sub, cl, vp, has_f, age_h)

    if not raw_frames:
        raise FileNotFoundError(f"No valid 1H series under {live_hl_dir}")

    all_ts = sorted({ts.strftime("%Y-%m-%d %H:00") for df, *_ in raw_frames.values() for ts in df.index})
    markets_out: List[MarketSeries] = []
    for sym in sorted(raw_frames.keys()):
        df, cl, vp, has_f, age_h = raw_frames[sym]
        rmap = {
            ts.strftime("%Y-%m-%d %H:00"): (
                float(r["c"]),
                float(r["v"]),
                None if (has_f and pd.isna(r["f"])) else (0.0 if pd.isna(r["f"]) else float(r["f"])),
            )
            for ts, r in df.iterrows()
        }
        bars: List[MarketBar] = []
        last_t = ""
        for ts_s in all_ts:
            tup = rmap.get(ts_s)
            if tup is None:
                bars.append(MarketBar(ts_s, None, None, None, 0.0, None if has_f else 0.0))
            else:
                c_v, v_v, f_v = tup
                bars.append(MarketBar(ts_s, c_v, c_v, c_v, v_v * c_v, f_v))
                last_t = ts_s
        markets_out.append(
            MarketSeries(
                market_id=sym,
                cluster=cl,
                venue_profile=vp,
                has_funding=has_f,
                bars=tuple(bars),
                data_source="live_hl_1h",
                data_age_hours=age_h,
                last_bar_date=last_t,
            )
        )

    avail = {m.market_id for m in markets_out}
    pairs_out = tuple(
        PairSpec(pid, la, lb)
        for pid, la, lb in DEFAULT_STRUCTURAL_PAIRS
        if la in avail and lb in avail
    )
    return SpecialistMatrixPanel(
        dates=tuple(all_ts),
        markets=tuple(markets_out),
        pairs=pairs_out,
        periods_per_year=HOURS_PER_YEAR,
        timeframe="H1",
        provenance="DISK_REAL_LIVE_1H",
    )


# ---------------------------------------------------------------------------
# 8. Deterministic Offline Fixture Generator (for Fast CI Unit Tests)
# ---------------------------------------------------------------------------

def build_specialist_fixture_panel(n_days: int = 420, seed: int = 20261123) -> SpecialistMatrixPanel:
    """Build deterministic multi-cluster fixture where different markets obey genuinely distinct regimes:
    - BTC / GLD: strong trending regimes (favor TSMOM / BREAKOUT / ASYMMETRIC_DIP)
    - DOGE / WIF: strong short-horizon mean-reversion + positive funding carry (favor MR / FUNDING_CARRY)
    - ETH/BTC & GLD/SLV: cointegrated mean-reverting pairs (favor PAIR_STATARB_MR)
    - NOISE_COIN: pure random walk (MUST be abstained by causal specialist!)
    """
    rng = random.Random(seed)
    d0 = date(2025, 1, 1)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n_days))

    def _trend_series(px0: float, drift: float, vol: float, regime_len: int) -> List[Tuple[float, float, float, float]]:
        px = px0
        out = []
        sgn = 1.0
        for i in range(n_days):
            if i % regime_len == 0 and i > 0:
                sgn *= -1.0
            r = sgn * drift + rng.gauss(0.0, vol)
            px = max(1.0, px * (1.0 + r))
            out.append((px, px * (1.0 + vol), px * (1.0 - vol), 0.0001))
        return out

    def _mr_carry_series(px0: float, vol: float, fund: float) -> List[Tuple[float, float, float, float]]:
        px = px0
        anchor = px0
        out = []
        for i in range(n_days):
            # Mean-reverting AR(1) around slowly drifting anchor + steady positive funding
            shock = rng.gauss(0.0, vol)
            pull = -0.35 * ((px / anchor) - 1.0)
            px = max(0.05, px * (1.0 + pull + shock))
            out.append((px, px * (1.0 + vol), px * (1.0 - vol), fund))
        return out

    btc_raw = _trend_series(60_000.0, 0.0045, 0.018, 95)
    gld_raw = _trend_series(240.0, 0.0022, 0.008, 160)
    doge_raw = _mr_carry_series(0.15, 0.032, 0.0008)
    wif_raw = _mr_carry_series(1.80, 0.035, 0.0009)

    # Cointegrated ETH (tracks BTC + oscillating spread) and SLV (tracks GLD + oscillating spread)
    eth_raw: List[Tuple[float, float, float, float]] = []
    slv_raw: List[Tuple[float, float, float, float]] = []
    sp_eb = 0.0
    sp_gs = 0.0
    for i in range(n_days):
        sp_eb = 0.72 * sp_eb + rng.gauss(0.0, 0.014)
        epx = max(100.0, (btc_raw[i][0] / 20.0) * math.exp(sp_eb))
        eth_raw.append((epx, epx * 1.015, epx * 0.985, 0.0001))

        sp_gs = 0.70 * sp_gs + rng.gauss(0.0, 0.009)
        spx = max(10.0, (gld_raw[i][0] / 8.0) * math.exp(sp_gs))
        slv_raw.append((spx, spx * 1.01, spx * 0.99, 0.0))

    # Pure random walk coin (zero alpha)
    n_px = 50.0
    noise_raw = []
    for _ in range(n_days):
        n_px = max(1.0, n_px * (1.0 + rng.gauss(0.0, 0.025)))
        noise_raw.append((n_px, n_px * 1.02, n_px * 0.98, 0.0))

    specs = (
        ("BTC", CLUSTER_CRYPTO_MAJORS, "hyperliquid_top10", True, btc_raw),
        ("ETH", CLUSTER_CRYPTO_MAJORS, "hyperliquid_top10", True, eth_raw),
        ("DOGE", CLUSTER_CRYPTO_MEMES, "hyperliquid_meme", True, doge_raw),
        ("WIF", CLUSTER_CRYPTO_MEMES, "hyperliquid_meme", True, wif_raw),
        ("GLD", CLUSTER_PRECIOUS_METALS, "etf_macro_proxy", False, gld_raw),
        ("SLV", CLUSTER_PRECIOUS_METALS, "etf_macro_proxy", False, slv_raw),
        ("ARB", CLUSTER_CRYPTO_L2_DEFI_AI, "hyperliquid_alt", True, noise_raw),
    )
    markets = tuple(
        MarketSeries(
            market_id=sym,
            cluster=cl,
            venue_profile=vp,
            has_funding=hf,
            bars=tuple(MarketBar(dates[i], r[0], r[1], r[2], 50_000_000.0, r[3]) for i, r in enumerate(raw)),
            data_source="OFFLINE_FIXTURE",
            data_age_hours=0.5,
            last_bar_date=dates[-1],
        )
        for sym, cl, vp, hf, raw in specs
    )
    pairs = (
        PairSpec("ETH/BTC", "ETH", "BTC"),
        PairSpec("GLD/SLV", "GLD", "SLV"),
    )
    return SpecialistMatrixPanel(dates=dates, markets=markets, pairs=pairs, provenance="OFFLINE_FIXTURE")


# ---------------------------------------------------------------------------
# 9. Master Institutional Study Runner (3-Way A/B + Proofs + Summary Seal)
# ---------------------------------------------------------------------------

def build_specialist_matrix_summary(
    panel: Optional[SpecialistMatrixPanel] = None,
    *,
    base_config: Optional[SpecialistMatrixConfig] = None,
    include_hourly_panel: Optional[SpecialistMatrixPanel] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Run the complete 3-way causal A/B study + full institutional validation proofs."""
    _assert_not_live(live)
    active_panel = panel or build_specialist_fixture_panel()
    cfg = base_config or SpecialistMatrixConfig()

    # Run all 3 routing modes strictly out-of-sample on identical panel & costs
    mode_results: Dict[str, Dict[str, Any]] = {}
    for mode in ALL_ROUTING_MODES:
        mode_results[mode] = simulate_specialist_matrix(active_panel, replace(cfg, routing_mode=mode))

    unif = mode_results[MODE_UNIFORM_GLOBAL]
    clus = mode_results[MODE_CLUSTER_SPECIALIZED]
    spec = mode_results[MODE_PER_MARKET_PAIR_SPECIALIST]

    # Full institutional proofs on BOTH flagship modes (CLUSTER_SPECIALIZED & PER_MARKET_PAIR_SPECIALIST)
    lookahead = verify_specialist_lookahead_invariance(active_panel, replace(cfg, routing_mode=MODE_PER_MARKET_PAIR_SPECIALIST))
    lookahead_cluster = verify_specialist_lookahead_invariance(active_panel, replace(cfg, routing_mode=MODE_CLUSTER_SPECIALIZED))
    null_ctrl = run_shuffled_label_null_control(active_panel, replace(cfg, routing_mode=MODE_PER_MARKET_PAIR_SPECIALIST))
    cost_stress = run_cost_stress_ladder(active_panel, replace(cfg, routing_mode=MODE_PER_MARKET_PAIR_SPECIALIST))
    cluster_cost_stress = run_cost_stress_ladder(active_panel, replace(cfg, routing_mode=MODE_CLUSTER_SPECIALIZED))
    # Build aligned BTC OOS returns for empirical-beta crisis stress replay
    btc_m = active_panel.market_map().get("BTC")
    btc_ret_by_date: Dict[str, Optional[float]] = {}
    if btc_m is not None:
        prev_bc: Optional[float] = None
        for bb in btc_m.bars:
            if bb.close is not None and _is_finite_real(bb.close) and float(bb.close) > 0.0:
                c_b = float(bb.close)
                btc_ret_by_date[bb.date] = ((c_b / prev_bc) - 1.0) if prev_bc is not None else 0.0
                prev_bc = c_b
            else:
                btc_ret_by_date[bb.date] = None
    spec_btc_rets = [btc_ret_by_date.get(d) for d in spec["oos_dates"]] if btc_m is not None else None
    clus_btc_rets = [btc_ret_by_date.get(d) for d in clus["oos_dates"]] if btc_m is not None else None

    crises = run_seven_crisis_stress_replay(
        spec["oos_net_returns"],
        spec["portfolio_telemetry"]["avg_gross_leverage"],
        oos_dates=spec["oos_dates"],
        btc_returns=spec_btc_rets,
    )
    cluster_crises = run_seven_crisis_stress_replay(
        clus["oos_net_returns"],
        clus["portfolio_telemetry"]["avg_gross_leverage"],
        oos_dates=clus["oos_dates"],
        btc_returns=clus_btc_rets,
    )
    pbo = compute_cscv_pbo_modes({m: mode_results[m]["oos_net_returns"] for m in ALL_ROUTING_MODES})

    # Summarize dominant winning strategy/params per asset cluster under CLUSTER_SPECIALIZED
    cluster_winning_templates: Dict[str, Dict[str, Any]] = {}
    by_cl_rows: Dict[str, List[Dict[str, Any]]] = {}
    for row in clus["market_roster"]:
        by_cl_rows.setdefault(row["cluster"], []).append(row)
    for cl_name, rows in sorted(by_cl_rows.items()):
        counts: Dict[str, int] = {}
        for r in rows:
            tid = str(r["dominant_template_id"] or "ABSTAINED")
            counts[tid] = counts.get(tid, 0) + 1
        win_tid = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
        sample_row = next((r for r in rows if str(r["dominant_template_id"] or "ABSTAINED") == win_tid), rows[0])
        cluster_winning_templates[cl_name] = {
            "winning_template_id": win_tid,
            "winning_archetype": sample_row["dominant_archetype"],
            "winning_label": sample_row["dominant_label"],
            "winning_params": sample_row["dominant_params"],
            "oos_pnl_usd": _clean_float(clus["cluster_pnl_usd"].get(cl_name, 0.0), 2),
            "avg_oos_sharpe": _clean_float(sum(r["oos_sharpe"] for r in rows) / max(len(rows), 1), 3),
            "avg_uniform_sharpe": _clean_float(sum(r["uniform_baseline_sharpe"] for r in rows) / max(len(rows), 1), 3),
            "n_entities": len(rows),
        }

    # Optional LIVE 1H Intraday Per-Coin Specialist Benchmark
    hourly_block: Optional[Dict[str, Any]] = None
    if include_hourly_panel is not None:
        h_cfg_base = SpecialistMatrixConfig(
            starting_capital_usd=cfg.starting_capital_usd,
            cost_mult=cfg.cost_mult,
            min_train_bars=360,     # 15 days of 1H bars
            train_window_bars=720,  # 30 days of 1H bars
            purge_bars=24,          # 24h strict purge gap
            rebal_interval_bars=168,  # weekly causal refit
            eb_shrinkage_kappa=240.0,
            min_train_sr=0.45,
            target_portfolio_vol=0.16,
            max_gross_leverage=2.0,
        )
        h_unif = simulate_specialist_matrix(include_hourly_panel, replace(h_cfg_base, routing_mode=MODE_UNIFORM_GLOBAL))
        h_spec = simulate_specialist_matrix(include_hourly_panel, replace(h_cfg_base, routing_mode=MODE_PER_MARKET_PAIR_SPECIALIST))
        hourly_block = {
            "timeframe": "H1",
            "provenance": include_hourly_panel.provenance,
            "date_range": f"{include_hourly_panel.dates[0]} .. {include_hourly_panel.dates[-1]}",
            "n_markets": len(include_hourly_panel.markets),
            "n_pairs": len(include_hourly_panel.pairs),
            "uniform_1h": {
                "cagr": h_unif["metrics"]["cagr"],
                "sharpe": h_unif["metrics"]["sharpe"],
                "max_drawdown": h_unif["metrics"]["max_drawdown"],
                "final_nav_usd": h_unif["nav_accounting"]["final_nav_usd"],
            },
            "specialist_1h": {
                "cagr": h_spec["metrics"]["cagr"],
                "sharpe": h_spec["metrics"]["sharpe"],
                "max_drawdown": h_spec["metrics"]["max_drawdown"],
                "final_nav_usd": h_spec["nav_accounting"]["final_nav_usd"],
                "conservation_passed": h_spec["nav_accounting"]["exact_conservation_passed"],
                "n_active": h_spec["portfolio_telemetry"]["n_entities_ever_active"],
                "n_abstained": h_spec["portfolio_telemetry"]["n_entities_abstained"],
            },
            "sharpe_lift_1h": _clean_float(h_spec["metrics"]["sharpe"] - h_unif["metrics"]["sharpe"], 4),
            "top_1h_specialists": h_spec["market_roster"][:12],
        }

    # Compact per-mode comparison table
    ab_comparison = {
        mode: {
            "cagr": res["metrics"]["cagr"],
            "sharpe": res["metrics"]["sharpe"],
            "sortino": res["metrics"]["sortino"],
            "max_drawdown": res["metrics"]["max_drawdown"],
            "dsr": res["metrics"]["dsr"],
            "final_nav_usd": res["nav_accounting"]["final_nav_usd"],
            "conservation_passed": res["nav_accounting"]["exact_conservation_passed"],
            "n_active": res["portfolio_telemetry"]["n_entities_ever_active"],
            "n_abstained": res["portfolio_telemetry"]["n_entities_abstained"],
            "avg_gross_leverage": res["portfolio_telemetry"]["avg_gross_leverage"],
        }
        for mode, res in mode_results.items()
    }

    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine": ENGINE_ID,
        "version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "advisory_only": ADVISORY_ONLY,
        "provenance": active_panel.provenance,
        "timeframe": active_panel.timeframe,
        "date_range": f"{active_panel.dates[0]} .. {active_panel.dates[-1]}",
        "oos_range": f"{spec['oos_dates'][0]} .. {spec['oos_dates'][-1]}" if spec["oos_dates"] else "",
        "n_bars_total": len(active_panel.dates),
        "n_oos_bars": len(spec["oos_dates"]),
        "n_markets": len(active_panel.markets),
        "n_pairs": len(active_panel.pairs),
        "firm_registry_trials": FIRM_REGISTRY_TRIALS,
        "ab_comparison": ab_comparison,
        "specialist_vs_uniform_lift": {
            "sharpe_lift": _clean_float(spec["metrics"]["sharpe"] - unif["metrics"]["sharpe"], 4),
            "cagr_lift_pp": _clean_float((spec["metrics"]["cagr"] - unif["metrics"]["cagr"]) * 100.0, 2),
            "dd_reduction_pp": _clean_float((unif["metrics"]["max_drawdown"] - spec["metrics"]["max_drawdown"]) * 100.0, 2),
            "cluster_vs_uniform_sharpe_lift": _clean_float(clus["metrics"]["sharpe"] - unif["metrics"]["sharpe"], 4),
        },
        "cluster_specialized": {
            "metrics": clus["metrics"],
            "nav_accounting": clus["nav_accounting"],
            "portfolio_telemetry": clus["portfolio_telemetry"],
            "cluster_pnl_usd": clus["cluster_pnl_usd"],
            "cluster_winning_templates": cluster_winning_templates,
            "oos_dates": clus["oos_dates"],
            "oos_nav_usd": clus["oos_nav_usd"],
            "market_roster": clus["market_roster"],
            "lookahead_audit": lookahead_cluster,
            "cost_stress": cluster_cost_stress,
            "seven_crisis_stress": cluster_crises,
            "prefix_sha256_16": clus["prefix_sha256_16"],
        },
        "flagship_specialist": {
            "metrics": spec["metrics"],
            "nav_accounting": spec["nav_accounting"],
            "portfolio_telemetry": spec["portfolio_telemetry"],
            "cluster_pnl_usd": spec["cluster_pnl_usd"],
            "oos_dates": spec["oos_dates"],
            "oos_nav_usd": spec["oos_nav_usd"],
            "market_roster": spec["market_roster"],
            "prefix_sha256_16": spec["prefix_sha256_16"],
        },
        "lookahead_audit": lookahead,
        "null_control": null_ctrl,
        "cost_stress": cost_stress,
        "seven_crisis_stress": crises,
        "cscv_pbo": pbo,
        "hourly_live_specialist": hourly_block,
        "freshness_audit": dict(active_panel.freshness_summary),
    }

    digest = hashlib.sha256(dumps_strict_json(payload).encode("utf-8")).hexdigest()
    payload["summary_sha256"] = digest
    payload["summary_sha256_16"] = digest[:16]
    return payload


def write_summary_atomic(payload: Mapping[str, Any], out_path: Path) -> Path:
    resolved = _assert_safe_output_path(out_path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    raw = dumps_strict_json(payload)
    tmp = resolved.with_suffix(resolved.suffix + ".tmp")
    tmp.write_text(raw, encoding="utf-8")
    tmp.replace(resolved)
    return resolved


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.fund.market_regime_specialist_matrix",
        description="APEX Wave 18 Per-Market & Per-Pair Causal Strategy/Parameter Specialization Matrix (PAPER_SHADOW_ONLY).",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root containing data/")
    parser.add_argument("--start-date", default="2024-01-01", help="Start UTC date for daily real-PC overlay")
    parser.add_argument("--out", type=Path, default=None, help="Optional output JSON path (outside state/mainnet)")
    parser.add_argument("--with-1h", action="store_true", help="Also benchmark LIVE 1H crypto specialist matrix")
    parser.add_argument("--fixture", action="store_true", help="Run on deterministic offline fixture instead of disk")
    args = parser.parse_args(argv)

    if args.fixture:
        panel = build_specialist_fixture_panel()
        h_panel = None
    else:
        panel = load_fresh_multi_asset_panel_from_disk(args.root, start_date=args.start_date)
        h_panel = load_fresh_hourly_panel_from_disk(args.root) if args.with_1h else None

    summary = build_specialist_matrix_summary(panel, include_hourly_panel=h_panel)
    if args.out is not None:
        write_summary_atomic(summary, args.out)

    ab = summary["ab_comparison"]
    lift = summary["specialist_vs_uniform_lift"]
    print(
        f"APEX Wave 18 Specialist Matrix ({summary['provenance']}, {summary['oos_range']}, "
        f"{summary['n_markets']} markets + {summary['n_pairs']} pairs, LIVE_ORDER_CAPABLE={LIVE_ORDER_CAPABLE}):"
    )
    for m in ALL_ROUTING_MODES:
        r = ab[m]
        print(
            f"  {m:28s} | CAGR {r['cagr']*100:+6.2f}% | SR {r['sharpe']:+5.2f} | DD {r['max_drawdown']*100:5.2f}% "
            f"| DSR {r['dsr']:.3f} | End ${float(r['final_nav_usd']):,.2f} | Active {r['n_active']}/{r['n_active']+r['n_abstained']}"
        )
    print(
        f"  LIFT (Specialist vs Uniform): SR {lift['sharpe_lift']:+.3f} | CAGR {lift['cagr_lift_pp']:+.2f} pp/yr "
        f"| DD Reduction {lift['dd_reduction_pp']:+.2f} pp | Lookahead={summary['lookahead_audit']['passed']} "
        f"| Null SR={summary['null_control']['null_sharpe']:+.3f} | 2x Cost SR={summary['cost_stress']['sharpe_at_2x']:+.2f} "
        f"| PBO={summary['cscv_pbo']['pbo']:.3f}"
    )
    if summary.get("hourly_live_specialist"):
        hs = summary["hourly_live_specialist"]
        print(
            f"  LIVE 1H SPECIALIST ({hs['date_range']}, {hs['n_markets']} coins + {hs['n_pairs']} pairs): "
            f"Uniform SR {hs['uniform_1h']['sharpe']:+.2f} -> Specialist SR {hs['specialist_1h']['sharpe']:+.2f} "
            f"(Lift {hs['sharpe_lift_1h']:+.3f}, End ${float(hs['specialist_1h']['final_nav_usd']):,.2f})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
